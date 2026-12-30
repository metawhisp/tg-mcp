"""The single Telegram connection the server owns.

One process holds one Telethon session; a file lock enforces it, because
Telegram invalidates an authorization key that two clients use at once.

Event handlers run for the whole life of the process, independent of MCP
clients: group messages that tag the owner go into the SQLite queue (an edit
updates or withdraws the entry), every message and edit is fanned out to live
``wait_for_reply`` subscribers, and typing notifications are remembered for the
reply settle logic.
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import time
import weakref
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from telethon import TelegramClient, errors, events, functions, utils
from telethon.tl import types

from . import __version__
from .config import Config, ConfigError
from .mentions import Owner, tag_reason
from .serialize import chat_type, display_name, iso, reply_to_id, topic_id, usernames
from .store import Store, utcnow

log = logging.getLogger("tg_mcp.telegram")

FLOOD_SLEEP_S = 60  # Telethon sits out rate limits up to this long by itself
TYPING_FRESH_S = 6.0
MAX_TYPING_NOTES = 1000
ENTITY_TTL_S = 600.0
DIALOGS_TTL_S = 300.0
SELF_REFS = {"me", "self", "saved", "saved messages"}
_LINK = r"(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/"
_PRIVATE_LINK = re.compile(rf"{_LINK}c/(\d+)(?:[/?#].*)?$", re.IGNORECASE)
INVITE_LINK = re.compile(rf"{_LINK}(?:\+|joinchat/)([\w-]+)/?$", re.IGNORECASE)
_PUBLIC_LINK = re.compile(rf"{_LINK}(?:s/)?(\w+)(?:[/?#].*)?$", re.IGNORECASE)


class SessionBusy(Exception):
    """Another process already holds this session."""


class NotAuthorized(Exception):
    """The session is not logged in."""


class ChatNotFound(Exception):
    pass


class SessionLock:
    def __init__(self, path: os.PathLike[str]):
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> None:
        import fcntl  # Unix only; the command line says so before it gets here

        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise SessionBusy(
                "another tg-mcp process is using this session; stop it first "
                "(two clients on one session get the key revoked by Telegram)"
            ) from None
        self._fd = fd

    def close(self) -> None:
        if self._fd is not None:
            import fcntl

            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


def make_client(cfg: Config, *, retry_forever: bool = False) -> TelegramClient:
    api_id, api_hash = cfg.require_api()
    if not cfg.session_path.exists():
        os.close(os.open(cfg.session_path, os.O_WRONLY | os.O_CREAT, 0o600))
    os.chmod(cfg.session_path, 0o600)
    return TelegramClient(
        str(cfg.session_path.with_suffix("")),
        api_id,
        api_hash,
        catch_up=True,
        device_model="tg-mcp",
        system_version=f"{platform.system()} {platform.release()}",
        app_version=__version__,
        flood_sleep_threshold=FLOOD_SLEEP_S,
        connection_retries=-1 if retry_forever else 5,
        retry_delay=5,
        auto_reconnect=True,
    )


def claim_home(cfg: Config, store: Store, me: types.User) -> None:
    """One settings folder serves one account: its queue, transcripts, pinned recipients and
    created groups would be wrong, and some of them dangerous, under another."""
    if store.claim(me.id) != me.id:
        raise ConfigError(
            f"{cfg.home} belongs to another Telegram account (user id {store.owner()}, this one is {me.id}). "
            "Give each account a folder of its own: tg-mcp --home <folder> ..."
        )


async def messages_since(client: TelegramClient, entity: Any, since: datetime | None, **kwargs: Any) -> AsyncIterator:
    """Messages of a chat, newest first, back to ``since``; the rest as for ``iter_messages``."""
    async for message in client.iter_messages(entity, **kwargs):
        if since is not None and message.date < since:
            return
        yield message


async def messages_by_owner(
    client: TelegramClient, entity: Any, me_id: int, *, since: datetime | None = None, **kwargs: Any
) -> AsyncIterator[Any]:
    """The owner's messages in a chat, newest first, back to ``since``; the rest of the
    arguments as for ``iter_messages``.

    Telegram cannot filter a private chat by sender, and Telethon's own filter gives up at the
    first page without a match, so there everything is read and sorted out here.
    """
    private = isinstance(entity, types.User)
    async for message in messages_since(client, entity, since, from_user=None if private else "me", **kwargs):
        if not private or message.sender_id == me_id:
            yield message


class Telegram:
    def __init__(self, cfg: Config, store: Store, client: TelegramClient | None = None):
        self.cfg = cfg
        self.store = store
        self.client = client or make_client(cfg, retry_forever=True)
        self.me: types.User | None = None
        self.owner: Owner | None = None
        self.started_at = time.time()
        self.last_event_at: float | None = None
        self.mentions_changed = asyncio.Condition()
        self._ready = asyncio.Event()
        self._subscribers: dict[int, set[asyncio.Queue]] = {}
        self._typing: dict[tuple[int, int], float] = {}
        self._queue_locks: weakref.WeakValueDictionary[tuple[int, int], asyncio.Lock] = weakref.WeakValueDictionary()
        self._entities: dict[int, tuple[float, Any]] = {}
        self._dialogs: list[Any] = []
        self._dialogs_at = 0.0
        self._dialogs_lock = asyncio.Lock()

    # -- lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        # Handlers go in before connect: catch-up of missed updates starts as
        # soon as the connection is up, and must reach them.
        self.client.add_event_handler(self._on_new_message, events.NewMessage())
        self.client.add_event_handler(self._on_edited_message, events.MessageEdited())
        self.client.add_event_handler(self._on_user_update, events.UserUpdate())
        self.client.add_event_handler(self._on_user_name, events.Raw(types.UpdateUserName))
        await self.client.connect()
        if not await self.client.is_user_authorized():
            await self.client.disconnect()
            raise NotAuthorized("the session is not logged in; run `tg-mcp login` first")
        me = await self.client.get_me()
        try:
            claim_home(self.cfg, self.store, me)
        except ConfigError:
            await self.client.disconnect()
            raise
        self.me, self.owner = me, Owner.from_user(me)
        self._ready.set()
        log.info("connected as user id %s", self.me.id)

    async def stop(self) -> None:
        if self.client.is_connected():
            await self.client.disconnect()

    @property
    def connected(self) -> bool:
        return self.client.is_connected()

    # -- event handlers -------------------------------------------------------

    def _touch(self) -> None:
        self.last_event_at = time.time()

    async def _on_new_message(self, event: events.NewMessage.Event) -> None:
        self._touch()
        await self._ready.wait()
        self._fan_out(event)
        await self._update_queue(event.message)

    async def _on_edited_message(self, event: events.MessageEdited.Event) -> None:
        self._touch()
        await self._ready.wait()
        self._fan_out(event)
        await self._update_queue(event.message, edited=True)

    def _fan_out(self, event: Any) -> None:
        for queue in list(self._subscribers.get(event.chat_id, ())):
            queue.put_nowait(event.message)

    async def _on_user_update(self, event: events.UserUpdate.Event) -> None:
        self._touch()
        if event.typing and event.chat_id is not None and event.user_id is not None:
            key = (event.chat_id, event.user_id)
            self._typing.pop(key, None)  # re-inserted last: the dict stays ordered by time
            self._typing[key] = time.monotonic()
            while len(self._typing) > MAX_TYPING_NOTES:
                del self._typing[next(iter(self._typing))]

    async def _on_user_name(self, update: types.UpdateUserName) -> None:
        """The owner changed a username: tags of the new one must count, of the old one must not."""
        await self._ready.wait()
        if update.user_id == self.me.id:
            self.me = await self.client.get_me()
            self.owner = Owner.from_user(self.me)
            log.info("the owner's usernames changed")

    async def _update_queue(self, message: Any, *, edited: bool = False) -> None:
        # Telethon runs handlers side by side: an edit must not overtake the message it changes.
        key = (utils.get_peer_id(message.peer_id), message.id)
        lock = self._queue_locks.setdefault(key, asyncio.Lock())
        async with lock:
            await self._update_queue_in_order(message, edited)

    async def _update_queue_in_order(self, message: Any, edited: bool) -> None:
        try:
            record = await self._tag_record(message)
            if record is None:
                if edited and self.store.withdraw_mention(utils.get_peer_id(message.peer_id), message.id):
                    log.info("mention withdrawn: msg=%s no longer tags the owner", message.id)
                return
            queue_id = self.store.add_mention(record)
            if queue_id is None:
                if edited:
                    self.store.update_mention(record["chat_id"], message.id, record["text"])
                return
            log.info("mention queued: queue_id=%s chat=%s msg=%s", queue_id, record["chat_id"], message.id)
            async with self.mentions_changed:
                self.mentions_changed.notify_all()
        except Exception:
            # Never let one odd message kill the handler; the id is enough to look into it.
            log.exception("mention check failed for message %s", getattr(message, "id", "?"))

    async def _tag_record(self, message: Any) -> dict[str, Any] | None:
        """The queue entry for a message that tags the owner, None for any other message."""
        if tag_reason(message, self.owner, None) is None:  # cheap, and without the sender
            return None
        # The names are decoration: a tag is not lost because Telegram did not answer in time.
        sender = await self._or_none(message.get_sender)
        if tag_reason(message, self.owner, sender) is None:  # a bot
            return None
        chat = await self._or_none(message.get_chat)
        names = usernames(sender) if sender is not None else []
        return {
            "chat_id": utils.get_peer_id(message.peer_id),
            "message_id": message.id,
            "topic_id": topic_id(message, bool(getattr(chat, "forum", False))),
            "chat_title": display_name(chat),
            "chat_type": chat_type(chat),
            "sender_id": message.sender_id,
            "sender_name": display_name(sender),
            "sender_username": names[0] if names else None,
            "date": iso(message.date),
            "text": (message.message or "")[:4000],
            "reply_to": reply_to_id(message),
            "forwarded": message.fwd_from is not None,
        }

    @staticmethod
    async def _or_none(lookup: Any) -> Any:
        try:
            return await lookup()
        except (OSError, ValueError, errors.RPCError) as exc:
            log.warning("lookup for a tagged message failed: %s", exc)
            return None

    # -- live subscriptions ---------------------------------------------------

    def subscribe(self, chat_id: int) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        self._subscribers.setdefault(chat_id, set()).add(queue)
        return queue

    def unsubscribe(self, chat_id: int, queue: asyncio.Queue) -> None:
        subs = self._subscribers.get(chat_id)
        if subs:
            subs.discard(queue)
            if not subs:
                self._subscribers.pop(chat_id, None)

    def typing_recent(self, chat_id: int, user_id: int | None) -> bool:
        now = time.monotonic()
        return any(
            c == chat_id and (user_id is None or u == user_id) and u != self.me.id and now - at <= TYPING_FRESH_S
            for (c, u), at in self._typing.items()
        )

    # -- chats ----------------------------------------------------------------

    async def dialogs(self, *, force: bool = False) -> list[Any]:
        async with self._dialogs_lock:
            if force or not self._dialogs or time.monotonic() - self._dialogs_at > DIALOGS_TTL_S:
                self._dialogs = await self.client.get_dialogs(limit=None)
                self._dialogs_at = time.monotonic()
                for d in self._dialogs:
                    self._entities[d.id] = (time.monotonic(), d.entity)
            return self._dialogs

    async def resolve(self, ref: Any) -> Any:
        """Chat reference -> Telethon entity.

        Accepts a marked chat id (int or digits), "me", "@username", a bare
        username, or a t.me link: to a chat, to a message in it (public or
        t.me/c/<id>/...), or an invite link of a group the account is in.
        Titles are not accepted here; use find_chat for those.
        """
        if isinstance(ref, str):
            raw = ref.strip()
            if raw.lower() in SELF_REFS:
                return self.me
            m = _PRIVATE_LINK.match(raw)
            if m:
                ref = utils.get_peer_id(types.PeerChannel(int(m.group(1))))
            elif re.fullmatch(r"-?\d+", raw):
                ref = int(raw)
            else:
                entity = await self._by_link_or_username(raw)
                self._entities[utils.get_peer_id(entity)] = (time.monotonic(), entity)
                return entity
        if isinstance(ref, int):
            entity = self._remembered(ref)
            if entity is None:
                entity = await self._by_id(ref)
                self._entities[ref] = (time.monotonic(), entity)
            return entity
        raise ChatNotFound(f"unsupported chat reference: {ref!r}")

    def _remembered(self, chat_id: int) -> Any:
        at, entity = self._entities.get(chat_id, (0.0, None))
        return entity if time.monotonic() - at < ENTITY_TTL_S else None

    async def _by_id(self, chat_id: int) -> Any:
        entity = await self._known_to_telethon(chat_id)
        if entity is None:
            # Not in the session's entity cache yet: a dialog sweep fills it.
            await self.dialogs(force=True)
            entity = self._remembered(chat_id) or await self._known_to_telethon(chat_id)
        if entity is None:
            raise ChatNotFound(f"no chat with id {chat_id} among this account's dialogs")
        return entity

    async def _known_to_telethon(self, chat_id: int) -> Any:
        """Telethon's cache is keyed by the bare number, which a person and a channel can share,
        so what it finds counts only if it is the chat that was asked for."""
        try:
            entity = await self.client.get_entity(chat_id)
        except ValueError:
            return None
        return entity if utils.get_peer_id(entity) == chat_id else None

    async def _by_link_or_username(self, raw: str) -> Any:
        invite = INVITE_LINK.match(raw)
        if invite:
            answer = await self.client(functions.messages.CheckChatInviteRequest(hash=invite.group(1)))
            if isinstance(answer, types.ChatInviteAlready):
                return answer.chat
            raise ChatNotFound("the account is not a member of the group behind this invite link")
        link = _PUBLIC_LINK.match(raw)
        username, _ = utils.parse_username(link.group(1) if link else raw)
        if not username:
            raise ChatNotFound(f"{raw!r} is not an id, @username or t.me link; use find_chat to look up a title")
        # The session cache comes first: ResolveUsername is strictly rate-limited. But when Telethon
        # knows no such username it falls back to display names, which anybody can set to anything,
        # so an entity counts only if it really has this username.
        try:
            entity = await self.client.get_entity(await self.client.get_input_entity(username))
        except (ValueError, TypeError):
            entity = None
        if entity is not None and username in (u.lower() for u in usernames(entity)):
            return entity
        try:
            found = await self.client(functions.contacts.ResolveUsernameRequest(username))
        except errors.UsernameNotOccupiedError:
            raise ChatNotFound(f"nobody uses the username @{username}") from None
        peer_id = utils.get_peer_id(found.peer)
        for entity in (*found.users, *found.chats):
            if utils.get_peer_id(entity) == peer_id:
                return entity
        raise ChatNotFound(f"no chat for @{username}")

    async def resolve_id(self, ref: Any) -> int:
        return utils.get_peer_id(await self.resolve(ref))

    def chat_type(self, entity: Any) -> str:
        return chat_type(entity, self.me.id if self.me else None)

    def status(self) -> dict[str, Any]:
        now = time.time()
        return {
            "connected": self.connected,
            "me": {"id": self.me.id, "usernames": sorted(self.owner.usernames)} if self.me else None,
            "started_at": iso_ts(self.started_at),
            "uptime_s": int(now - self.started_at),
            "last_event_at": iso_ts(self.last_event_at) if self.last_event_at else None,
            "last_event_age_s": int(now - self.last_event_at) if self.last_event_at else None,
            "mentions_pending": self.store.pending_count(),
            "mentions_total": self.store.total_count(),
            "checked_at": utcnow(),
        }


def iso_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")
