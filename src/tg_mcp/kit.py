"""What every group of tools shares: registration by access level, the send list, the journal,
and the shape of the answers.

A tool module has one function, ``register(kit)``, that adds its tools.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import itertools
import json
import logging
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import Tool
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field
from telethon import errors, functions, utils
from telethon.tl import types

from .config import Access, Config
from .export import ExportJob
from .guard import AuditLog, Denied, Question, SendList, inside, not_secret
from .media import MediaError
from .mentions import tag_reason
from .serialize import chat_brief, display_name, has_login_codes, iso, message_dict
from .serialize import topic_id as topic_of
from .store import Store
from .telegram import ChatNotFound, Telegram
from .transcribe import TranscribeError, Transcriber

log = logging.getLogger("tg_mcp.kit")

MAX_TEXT = 4096
MAX_CAPTION = 1024
MAX_ANSWER = 40_000  # characters of messages in one answer; clients cut or refuse much longer ones
# The end of a ban when it is sent. Telegram's limit is 30 seconds; the rest is for a lost connection,
# after which Telethon sends the same bytes again.
CLOSEST, FARTHEST = timedelta(minutes=2), timedelta(days=366)
FOREVER = datetime(2038, 1, 1, tzinfo=UTC)  # what the apps set for "forever"
HEARTBEAT_S = 30.0  # clients drop a call that stays silent for minutes

Chat = Annotated[
    str | int,
    Field(
        description='Chat: numeric id (as returned by other tools), "@username", t.me link, or "me" for Saved Messages'
    ),
]
MessageId = Annotated[int, Field(description="Message id inside the chat")]
TopicId = Annotated[int | None, Field(description="Forum topic id (see list_topics); omit outside forums")]

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
LOCAL = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
# Also for tools that replace something the owner had there: a draft, a reaction, somebody's rights.
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)


class App:
    """Everything a tool needs, created once per server process."""

    def __init__(self, cfg: Config, store: Store, tg: Telegram, transport: str):
        self.cfg = cfg
        self.store = store
        self.tg = tg
        self.transport = transport
        self.audit = AuditLog(cfg.audit_path)
        self.send_list = SendList(cfg.send_to, store)
        self.question = Question()
        # Folders, privacy switches and rights are read, changed and sent back whole: one at a time,
        # or two calls at once would undo each other.
        self.changing = asyncio.Lock()
        self.transcriber = Transcriber(cfg, store)
        self.exports: dict[str, ExportJob] = {}
        self.export_tasks: set[asyncio.Task] = set()

    @property
    def client(self):
        return self.tg.client

    async def close(self) -> None:
        """Stop background work before the Telegram connection goes away."""
        for task in self.export_tasks:
            task.cancel()
        await asyncio.gather(*self.export_tasks, return_exceptions=True)
        self.transcriber.close()


def reply(data: Any) -> CallToolResult:
    text = json.dumps(data, ensure_ascii=False, default=str)
    return CallToolResult(content=[TextContent(type="text", text=text)])


@contextlib.asynccontextmanager
async def heartbeat(ctx: Context):
    """Report progress for as long as the body runs, so that the client keeps waiting too."""

    async def beat() -> None:
        for n in itertools.count(1):
            await asyncio.sleep(HEARTBEAT_S)
            await ctx.report_progress(n, message="still waiting")

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def fit(items: list[dict[str, Any]], room: int = MAX_ANSWER) -> list[dict[str, Any]]:
    """The leading items that together fit into one answer; at least one."""
    size = 0
    for n, item in enumerate(items):
        size += len(json.dumps(item, ensure_ascii=False, default=str))
        if n and size > room:
            return items[:n]
    return items


def explain(exc: Exception) -> str | None:
    """An expected failure in words; None for one that is a mistake in this server."""
    if isinstance(exc, (ChatNotFound, Denied, MediaError, TranscribeError, ValueError)):
        return str(exc)
    if isinstance(exc, errors.FloodWaitError):
        return f"Telegram rate limit: retry in {exc.seconds} s"
    if isinstance(exc, errors.RPCError):
        return f"Telegram refused: {type(exc).__name__} ({exc.message})"
    if isinstance(exc, OSError):  # no connection, no disk space, no permission
        return f"{type(exc).__name__}: {exc}"
    return None


def tool_errors(fn: Callable) -> Callable:
    """Turn expected failures into readable tool errors instead of stack traces."""

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except ToolError:
            raise
        except Exception as exc:
            why = explain(exc)
            if why is None:
                raise
            raise ToolError(why) from None

    return wrapper


class PartlyDone(ValueError):
    """A change of several requests that stopped in the middle."""


@contextlib.contextmanager
def steps() -> Iterator[list[str]]:
    """For a change that takes several requests: the body appends the name of each one done. When a
    later one fails, the error names them, and so does the journal."""
    done: list[str] = []
    try:
        yield done
    except asyncio.CancelledError as exc:
        exc.already_changed = done  # for the journal
        raise
    except Exception as exc:
        if not done:
            raise
        why = explain(exc)
        if why is None:
            log.exception("a change stopped in the middle")
        partly = PartlyDone(f"{why or type(exc).__name__}; already changed: {', '.join(done)}")
        partly.journaled = getattr(exc, "journaled", False)
        raise partly from exc


def agreed(answer: Any) -> Any:
    """The answer to a change. A bare "false" says that nothing changed, and not why."""
    if answer is False:
        raise ValueError("Telegram answered no: it is so already, or it refused without giving a reason")
    return answer


class TooClose(ValueError):
    """The end of a ban is so near that Telegram would take it for "never"."""


class TimedRights(types.ChatBannedRights):
    """Restrictions that are not sent with an end Telegram takes for forever: less than 30 seconds
    or more than 366 days ahead. Looked at whenever a request becomes bytes, because Telethon
    waits out a rate limit and sends the same request again."""

    def _bytes(self) -> bytes:
        until = self.until_date
        if until and until.year > 1970 and until < FOREVER:
            left = until - datetime.now(UTC)
            if left > FARTHEST:
                raise ValueError("the end is more than 366 days ahead: Telegram would take it for forever")
            if left < CLOSEST:
                raise TooClose("the end is too close by now: Telegram would take it for forever")
        return super()._bytes()


def end_of(rights: types.ChatBannedRights) -> datetime | None:
    """When restrictions end; None for never: 1970, 2038 or anything more than 366 days ahead."""
    until = rights.until_date
    return until if until and until.year > 1970 and until - datetime.now(UTC) <= FARTHEST else None


def timed(request: Any) -> Any:
    """The same request; an end of restrictions in it is checked when it goes out."""
    rights = getattr(request, "banned_rights", None)
    if isinstance(rights, types.ChatBannedRights):
        request.banned_rights = TimedRights(**vars(rights))
    return request


def unscheduled(answer: Any, chat_id: int) -> tuple[set[int], dict[int, int]]:
    """What became of scheduled messages of a chat that were to be deleted: the ones taken back,
    and the ones that had just gone out with the ids they have now."""
    gone: set[int] = set()
    went: dict[int, int] = {}
    for update in updates_in(answer):
        if isinstance(update, types.UpdateDeleteScheduledMessages) and utils.get_peer_id(update.peer) == chat_id:
            if update.sent_messages:
                went.update(zip(update.messages, update.sent_messages, strict=False))
            else:
                gone.update(update.messages)
    return gone, went


def updates_in(answer: Any) -> list[Any]:
    """The updates in the answer to a change, in whichever of its shapes Telegram sent them."""
    if isinstance(answer, types.UpdateShort):
        return [answer.update]
    return list(getattr(answer, "updates", None) or [])


def new_id(answer: Any, kind: type, request: Any) -> int | None:
    """The id Telegram gave to what a request created. Updates about other things may come along."""
    mine = (u.id for u in updates_in(answer) if isinstance(u, kind) and u.random_id == request.random_id)
    return next(mine, None)


def parse_when(value: str, name: str, *, need_zone: bool = False) -> datetime:
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            f"{name} must be an ISO date or datetime, e.g. 2026-12-01 or 2026-12-01T18:30:00+03:00"
        ) from None
    if need_zone and dt.tzinfo is None:
        raise ValueError(f"{name} needs a time zone, e.g. 2026-12-01T18:30:00+03:00; ask the owner if unsure")
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


@dataclass(frozen=True)
class Named:
    """A tool of this server as the catalog sees it. ``tool`` is None when the settings keep it off."""

    name: str
    about: str
    level: Access
    annotations: ToolAnnotations
    listed: bool
    tool: Tool | None
    off: str | None = None
    module: str = ""


class Kit:
    def __init__(self, app: App, server: MCPServer):
        self.app, self.server = app, server
        self.cfg, self.tg, self.store = app.cfg, app.tg, app.store
        self.named: dict[str, Named] = {}

    @property
    def client(self) -> Any:
        return self.tg.client

    @property
    def me_id(self) -> int:
        return self.tg.me.id

    # -- registration ---------------------------------------------------------

    def add(
        self,
        annotations: ToolAnnotations,
        level: Access = Access.READ,
        *,
        enabled: bool = True,
        off: str = "",
        listed: bool = True,
        journal: bool = True,
    ) -> Callable:
        """Register a tool if the settings allow it. One that is not ``listed`` is left out of the
        list clients get at the start and is found through find_action; ``off`` says which setting
        a tool that is not ``enabled`` waits for; ``journal`` is off for a tool that only calls
        others, which keep their own lines."""

        def decorator(fn: Callable) -> Callable:
            allowed = enabled and self.cfg.access >= level
            shown = listed or self.cfg.show_all
            tool = None
            if allowed:
                quiet = level == Access.READ or not journal
                body = tool_errors(fn if quiet else self.journal_refusals(fn))
                tool = Tool.from_function(body, annotations=annotations)
                if shown:
                    self.server.add_tool(body, annotations=annotations)
            about = " ".join((fn.__doc__ or "").split())
            self.named[fn.__name__] = Named(
                fn.__name__, about, level, annotations, shown, tool, off or None, fn.__module__
            )
            return fn

        return decorator

    def journal_refusals(self, fn: Callable) -> Callable:
        """A write tool call that failed before it reached Telegram leaves a line in the journal too."""

        @functools.wraps(fn)
        async def wrapper(**kwargs):
            try:
                return await fn(**kwargs)
            except Exception as exc:
                if not getattr(exc, "journaled", False):
                    fields = {k: v for k, v in kwargs.items() if not isinstance(v, Context)}
                    self.app.audit.refused(fn.__name__, exc, **fields)
                raise

        return wrapper

    # -- reading --------------------------------------------------------------

    def brief(self, entity: Any) -> dict[str, Any]:
        return chat_brief(entity, self.me_id)

    def dialog_brief(self, d: Any) -> dict[str, Any]:
        return {
            **self.brief(d.entity),
            "unread": d.unread_count,
            "last_message_at": iso(d.date),
            "archived": bool(d.archived),
        }

    def as_dict(self, m: Any, forum: bool, chat: dict[str, Any] | None = None) -> dict[str, Any]:
        """message_dict plus tags_owner, decided by the same rule as the mention queue."""
        item = message_dict(m, is_forum=forum, chat=chat)
        if tag_reason(m, self.tg.owner, getattr(m, "sender", None)):
            item["tags_owner"] = True
        return item

    async def message_of(self, chat: Any, message_id: int) -> tuple[Any, Any]:
        """The chat and one message in it; never a message that can hold a login code."""
        entity = await self.tg.resolve(chat)
        msg = await self.client.get_messages(entity, ids=message_id)
        if msg is None:
            raise ValueError("message not found")
        if has_login_codes(msg):
            raise Denied("messages from Telegram itself can contain a login code and are not shown")
        return entity, msg

    async def listing(self, request: Any) -> Any | None:
        """The answer to a request for a whole list, with hash=0; None if the list is empty. The hash
        of an empty list is 0 too, so for one Telegram may answer that nothing has changed."""
        answer = await self.client(request)
        return None if type(answer).__name__.endswith("NotModified") else answer

    async def full_chat(self, entity: Any) -> Any:
        """What only the full info of a group or channel says: ``full_chat`` with the description,
        limits and video chat, and in ``chats`` the chat itself as it is now."""
        if isinstance(entity, types.Channel):
            request = functions.channels.GetFullChannelRequest(entity)
        elif isinstance(entity, types.Chat):
            request = functions.messages.GetFullChatRequest(entity.id)
        else:
            raise ValueError(f"{display_name(entity)!r} is not a group or channel")
        return await self.client(request)

    async def person(self, ref: str | int) -> types.User:
        entity = await self.tg.resolve(ref)
        if not isinstance(entity, types.User):
            raise ValueError(f"{ref!r} is not a person")
        return entity

    async def people(self, members: list[str | int]) -> list[types.User]:
        """Resolve every member up front, so a typo stops the call before anything changes."""
        found = {user.id: user for user in [await self.person(ref) for ref in members]}
        return list(found.values())

    # -- writing --------------------------------------------------------------

    async def change(self, request: Any) -> Any:
        """Send a request that changes something, and take no for no."""
        return agreed(await self.client(timed(request)))

    async def check_target(self, tool: str, entity: Any, details: dict[str, Any], *, created_groups=False) -> int:
        """The chat id, if this server may write there."""
        chat_id = utils.get_peer_id(entity)
        allowed = created_groups and self.cfg.groups and self.store.is_created_group(chat_id)
        if not allowed and not await self.app.send_list.allows(chat_id, self.tg.resolve_id):
            denied = Denied(f"chat {chat_id} is not in access.send_to; writing there is not allowed")
            self.app.audit.refused(tool, denied, **{**details, "chat_id": chat_id})
            raise denied
        return chat_id

    @contextlib.contextmanager
    def attempt(self, tool: str, chats: Collection[int], /, **fields: Any) -> Iterator[Any]:
        """One write into ``chats`` between two journal lines, and never into Saved Messages while
        the owner is being asked something there."""
        with contextlib.ExitStack() as stack:
            if self.me_id in chats:
                try:
                    stack.enter_context(self.app.question.writing())
                except Denied as exc:
                    self.app.audit.refused(tool, exc, **fields)
                    raise
            yield stack.enter_context(self.app.audit.attempt(tool, **fields))

    async def guarded(
        self,
        tool: str,
        chat: Any,
        details: dict[str, Any],
        action: Callable,
        *,
        before: Callable | None = None,
        created_groups: bool = False,
        secret: tuple[str, ...] = (),
        unseen: bool | Callable = False,
    ) -> dict[str, Any]:
        """Resolve the chat, enforce the send list, run the action between two journal lines.

        ``before`` checks the target and returns what the first journal line should keep of it;
        ``created_groups`` also admits groups this server created, as long as access.groups is on;
        ``secret`` names result fields that must not reach the journal; ``unseen`` is for what only the owner can see,
        like a muted chat: the send list is about what other people see.
        """
        entity = await self.tg.resolve(chat)
        if unseen(entity) if callable(unseen) else unseen:
            chat_id = utils.get_peer_id(entity)
        else:
            chat_id = await self.check_target(tool, entity, details, created_groups=created_groups)
        if before is not None:
            details = {**details, **await before(entity)}
        with self.attempt(tool, {chat_id}, chat_id=chat_id, **details) as attempt:
            result = await action(entity)
            attempt.done(result={k: v for k, v in result.items() if k not in secret})
        return {"chat_id": chat_id, **result}

    async def reply_target(self, entity: Any, reply_to: int | None, topic_id: int | None) -> int | None:
        """The message to reply to. In a forum a reply lands in the topic of the message it answers,
        and a message to a topic is a reply to the topic's first one."""
        if topic_id is None:
            return reply_to
        if not is_forum(entity):
            raise ValueError("this chat has no topics; omit topic_id")
        if reply_to is None:
            return topic_id if topic_id != 1 else None  # General: where messages go by default
        msg = await self.client.get_messages(entity, ids=reply_to)
        if msg is None:
            raise ValueError(f"message {reply_to} not found")
        if topic_of(msg, True) != topic_id:
            raise ValueError(f"message {reply_to} is in topic {topic_of(msg, True)}, not in {topic_id}")
        return reply_to

    async def reply_header(self, entity: Any, reply_to: int | None, topic_id: int | None) -> Any:
        """``reply_target`` as the object plain Telegram requests take."""
        target = await self.reply_target(entity, reply_to, topic_id)
        return types.InputReplyToMessage(reply_to_msg_id=target, top_msg_id=topic_id) if target else None

    async def send_media(
        self, entity: Any, media: Any, reply_to: int | None = None, topic_id: int | None = None, silent: bool = False
    ) -> dict[str, Any]:
        """Send something that is neither text nor a file: a poll, a place, a sticker."""
        header = await self.reply_header(entity, reply_to, topic_id)
        request = functions.messages.SendMediaRequest(
            peer=entity, media=media, message="", reply_to=header, silent=silent or None
        )
        return sent(self.client._get_response_message(request, await self.change(request), entity))

    def local_file(self, path: str) -> Path:
        """A file the owner allows to be sent."""
        resolved = not_secret(inside(Path(path), self.cfg.send_roots), self.cfg.home)
        if not resolved.is_file():
            raise ValueError(f"{path} is not a file")
        return resolved

    async def own_messages(self, entity: Any, ids: list[int]) -> list[Any]:
        msgs = await self.client.get_messages(entity, ids=ids)
        missing = [i for i, m in zip(ids, msgs, strict=True) if m is None]
        if missing:
            raise ValueError(f"messages not found: {missing}")
        foreign = [m.id for m in msgs if not m.out]
        if foreign:
            raise Denied(f"only the owner's own messages can be changed; not theirs: {foreign}")
        return msgs


def is_forum(entity: Any) -> bool:
    return bool(getattr(entity, "forum", False))


def sent(message: Any) -> dict[str, Any]:
    if message is None:  # sent, but Telethon could not tell which message in the answer it is
        return {"message_id": None, "note": "Telegram took it without saying its id; do not send it again"}
    return {"message_id": message.id, "date": iso(message.date)}


def check_text(text: str, limit: int = MAX_TEXT) -> None:
    if not text.strip():
        raise ValueError("text is empty")
    if len(text) > limit:
        raise ValueError(f"text is {len(text)} characters; Telegram's limit is {limit}. Split it into parts.")


def only_group(entity: Any) -> None:
    if not (isinstance(entity, types.Chat) or (isinstance(entity, types.Channel) and entity.megagroup)):
        raise ValueError(f"{display_name(entity)!r} is not a group")
