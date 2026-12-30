"""Tools that tell something no single Telegram screen shows: the same story across many channels,
who waits for whose answer, and everything about one person."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.types import CallToolResult
from pydantic import Field
from telethon import errors, functions, utils
from telethon.tl import types

from . import loops, radar, style
from .guard import Denied
from .kit import LOCAL, MAX_ANSWER, READ, Kit, fit, heartbeat, reply
from .serialize import SERVICE_ACCOUNTS, display_name, iso, message_link, person_brief, usernames

AT_ONCE = 4  # chats asked at the same time
PAGE = 100
MAX_POSTS = 500  # of one channel
KEEP_S = 600  # a second look within ten minutes asks Telegram nothing
TOOK_OFF = 1.5
BEATS = 0.95
SHOWN_POSTS = 12  # of one story
TALK = 100  # messages of a private chat in which open loops are looked for
MAX_TALKS = 200
MIN_STYLE = 30  # own messages in the chat, below which its style says nothing
LOOP_DAYS = 90  # how far back a dossier looks for open loops
STYLE = ("chars", "pct_start_lowercase", "endings_pct", "pct_profanity", "pct_with_emoji", "top_emoji", "bursts")


async def each_chat(entities: list[Any], read: Callable[[Any], Awaitable[None]]) -> list[dict[str, Any]]:
    """Read several chats at once; what could not be read comes back with the reason. After a rate
    limit the rest is not asked for: what has been read is worth more than a long wait."""
    gate, missed, limited = asyncio.Semaphore(AT_ONCE), [], []

    async def one(entity: Any) -> None:
        async with gate:
            why = limited[0] if limited else None
            if not why:
                try:
                    return await read(entity)
                except errors.FloodWaitError as exc:
                    why = f"Telegram rate limit: retry in {exc.seconds} s"
                    limited.append(why)
                except errors.RPCError as exc:
                    why = type(exc).__name__.removesuffix("Error")
            missed.append({"chat": display_name(entity), "why": why})

    await asyncio.gather(*(one(e) for e in entities))
    return missed


def register(kit: Kit) -> None:
    add, client, tg = kit.add, kit.client, kit.tg
    kept: dict[int, tuple[float, datetime, list[radar.Post]]] = {}  # chat -> when, how far back, posts

    async def recent(entity: Any, since: datetime) -> list[radar.Post]:
        """The channel's last hundred posts, or more when the asked time needs it."""
        chat_id = utils.get_peer_id(entity)
        at, back_to, posts = kept.get(chat_id, (0.0, since, []))
        if posts and time.monotonic() - at < KEEP_S and back_to <= since:
            return posts
        messages: list[Any] = []
        while len(messages) < MAX_POSTS:
            page = await client.get_messages(entity, limit=PAGE, max_id=messages[-1].id if messages else 0)
            messages.extend(page)
            if len(page) < PAGE or page[-1].date < since:
                break
        posts = radar.to_posts(chat_id, messages)
        kept[chat_id] = time.monotonic(), since, posts
        return posts

    async def collect(entities: list[Any], since: datetime) -> tuple[list[radar.Post], list[dict[str, Any]]]:
        """Posts of all the channels, and the channels that could not be read."""
        for chat_id in [c for c, (at, _, _) in kept.items() if time.monotonic() - at >= KEEP_S]:
            del kept[chat_id]
        posts: list[radar.Post] = []

        async def read(entity: Any) -> None:
            posts.extend(await recent(entity, since))

        missed = await each_chat(entities, read)
        names = {name.lower(): utils.get_peer_id(e) for e in entities for name in usernames(e)}
        return [radar.named(p, names) for p in posts], missed

    @add(READ)
    async def channel_radar(
        ctx: Context,
        hours: Annotated[int, Field(ge=1, le=72, description="How far back to look")] = 24,
        channels: Annotated[
            list[str | int] | None, Field(max_length=200, description="Only these; default every channel followed")
        ] = None,
        min_channels: Annotated[int, Field(ge=2, le=20, description="In how many channels a story must be")] = 2,
        adverts: Annotated[bool, Field(description="Also stories that are marked advertising")] = False,
        limit: Annotated[int, Field(ge=1, le=100, description="Stories, and posts that took off")] = 25,
    ) -> CallToolResult:
        """What the owner's channels are talking about. The same news in different channels becomes
        one story: who had it first, how many picked it up and how fast, links to every post. Also
        the posts that took off: far more views than that channel usually has at that age (lift 2 =
        twice the usual). Grouping by text is a guess; ``why`` and ``alike`` show what it rests on.
        Nothing is marked as read. Reading 150 channels takes a minute or two."""
        now = datetime.now(UTC)
        since = now - timedelta(hours=hours)
        async with heartbeat(ctx):
            if channels:
                entities = [await tg.resolve(ref) for ref in channels]
                wrong = [display_name(e) for e in entities if not getattr(e, "broadcast", False)]
                if wrong:
                    raise ValueError(f"not channels: {', '.join(map(str, wrong))}")
            else:
                dialogs = await tg.dialogs()
                entities = [
                    d.entity for d in dialogs if getattr(d.entity, "broadcast", False) and d.date and d.date >= since
                ]
            entities = list({utils.get_peer_id(e): e for e in entities}.values())  # one may be named twice
            posts, missed = await collect(entities, since)
            fresh = [p for p in posts if p.date >= since]
            notes: list[str] = []
            found = await asyncio.to_thread(radar.stories, fresh, posts, notes)
            rise = await asyncio.to_thread(radar.rises, posts, now)
        known = {utils.get_peer_id(e): e for e in entities}

        def card(p: radar.Post) -> dict[str, Any]:
            entity = known[p.chat_id]
            out = {"channel": display_name(entity), "chat_id": p.chat_id, "message_id": p.message_id}
            out |= {"link": message_link(entity, p.message_id), "date": iso(p.date), "views": p.views}
            if p.key in rise:
                out["lift"] = round(rise[p.key].lift, 2)
            return out

        def story_card(s: radar.Story) -> dict[str, Any]:
            first, last = s.posts[0], s.posts[-1]
            seen = []
            for p in s.posts[1 : SHOWN_POSTS + 1]:
                seen.append({**card(p), "why": s.why[p.key], "alike": round(s.alike[p.key], 2)})
            out: dict[str, Any] = {"channels": s.channels, "text": first.text[:500], "first": card(first)}
            earlier = min((p.origin_date for p in s.posts if p.origin_date), default=None)
            if earlier and earlier < first.date:  # it began in a channel that is not among these
                original = next(p for p in s.posts if p.origin_date == earlier)
                out["began"] = {"date": iso(earlier), **began_in(original.origin)}
            out["spread_minutes"] = round((last.date - first.date).total_seconds() / 60)
            out["then"] = seen
            if len(s.posts) > SHOWN_POSTS + 1:
                out["more_posts"] = len(s.posts) - SHOWN_POSTS - 1
            if s.roundups:
                out["in_roundups"] = [card(p) for p in s.roundups]
            return out

        def began_in(origin: str) -> dict[str, Any]:
            chat_id, message_id = origin.split("/")
            entity = known.get(int(chat_id))
            return {"chat_id": int(chat_id), "message_id": int(message_id)} | (
                {"channel": display_name(entity), "link": message_link(entity, int(message_id))} if entity else {}
            )

        def best(s: radar.Story) -> float:
            return max((rise[p.key].lift for p in s.posts if p.key in rise), default=0.0)

        shared = [s for s in found if s.channels >= min_channels]
        paid = [s for s in shared if 2 * sum(p.advert for p in s.posts) >= len(s.posts)]
        if not adverts:
            shared = [s for s in shared if s not in paid]
        shared.sort(key=lambda s: (-s.channels, -best(s)))

        def rose(p: radar.Post) -> bool:
            r = rise.get(p.key)
            return bool(r and r.lift >= TOOK_OFF and r.beats >= BEATS and (adverts or not p.advert))

        took_off = [p for p in fresh if rose(p)]
        took_off.sort(key=lambda p: -rise[p.key].lift)
        stories = [story_card(s) for s in shared[:limit]]
        rising = []
        for p in took_off[:limit]:
            r = rise[p.key]
            more = {"usual_views": round(r.usual), "beats": round(r.beats, 2), "text": p.text[:300]}
            rising.append({**card(p), **more})
        out: dict[str, Any] = {
            "since": iso(since),
            "channels_read": len(entities) - len(missed),
            "posts": len(fresh),
            "stories": fit(stories, 3 * MAX_ANSWER // 4),
            "stories_total": len(shared),
            "took_off": fit(rising, MAX_ANSWER // 4),
        }
        if paid and not adverts:
            out["adverts_left_out"] = len(paid)
        if missed:
            out["not_read"] = missed
        if notes:
            out["note"] = notes[0]
        return reply(out)

    # -- people -----------------------------------------------------------------

    def loop_card(loop: loops.Loop, person: types.User, now: datetime) -> dict[str, Any]:
        m = loop.message
        return {
            "kind": loop.kind,
            "chat_id": utils.get_peer_id(person),
            "person": person_brief(person),
            "message_id": m.id,
            "date": iso(m.date),
            "waiting_hours": round((now - m.date).total_seconds() / 3600),
            "text": (m.message or "")[:400],
            "why": loop.why,
        }

    async def someone(ref: str | int) -> types.User:
        """A person the owner talks to: not the owner, not the chat with the login codes."""
        user = await tg.resolve(ref)
        if not isinstance(user, types.User) or user.id == kit.me_id:
            raise ValueError(f"{ref!r} is not a person; this works for private chats only")
        if user.id in SERVICE_ACCOUNTS:
            raise Denied("messages from Telegram itself can contain a login code and are not shown")
        return user

    def open_ones(person: types.User, messages: list[Any]) -> list[dict[str, Any]]:
        """What hangs between the owner and this person; ``messages`` newest first, as Telegram gives them."""
        now, chat_id = datetime.now(UTC), utils.get_peer_id(person)
        closed = kit.store.closed_loops(chat_id)
        said = [m for m in reversed(messages) if isinstance(m, types.Message)]
        found = [loop_card(x, person, now) for x in loops.loops_of(said) if x.message.id not in closed]
        if person.contact or any(m.out for m in said):
            return found
        # Somebody the owner has never written to: often an advert, and nobody's debt.
        return [{**item, "stranger": True} for item in found if item["kind"] == "you_owe"]

    @add(READ)
    async def open_loops(
        ctx: Context,
        days: Annotated[int, Field(ge=1, le=90, description="Chats and messages of the last days")] = 14,
        chats: Annotated[
            list[str | int] | None, Field(max_length=50, description="Only these people; default all private chats")
        ] = None,
        kinds: Annotated[list[loops.Kind] | None, Field(description="Default all four")] = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> CallToolResult:
        """Who owes whom in private chats: questions and requests the owner has not answered
        (you_owe), their promises without a sign of being kept (you_promised), and the same from the
        other side (they_owe, they_promised). Read from the chats each time, so an answer closes a
        loop by itself; close_loop closes the rest. Found by words, so check the text before acting.
        Nothing is marked as read."""
        now = datetime.now(UTC)
        since = now - timedelta(days=days)
        cut = 0
        async with heartbeat(ctx):
            if chats:
                people = list({p.id: p for p in [await someone(ref) for ref in chats]}.values())
            else:
                people = [
                    d.entity
                    for d in await tg.dialogs()
                    if isinstance(d.entity, types.User)
                    and not (d.entity.bot or d.entity.deleted or d.entity.id in {kit.me_id, *SERVICE_ACCOUNTS})
                    and d.date
                    and d.date >= since
                ]
                cut, people = max(0, len(people) - MAX_TALKS), people[:MAX_TALKS]
            found: list[dict[str, Any]] = []

            async def read(person: types.User) -> None:
                messages = [m for m in await client.get_messages(person, limit=TALK) if m.date >= since]
                found.extend(item for item in open_ones(person, messages) if not kinds or item["kind"] in kinds)

            missed = await each_chat(people, read)
        order = {kind: n for n, kind in enumerate(loops.KINDS)}
        found.sort(key=lambda item: (order[item["kind"]], "stranger" in item, item["waiting_hours"]))
        out: dict[str, Any] = {
            "chats_read": len(people) - len(missed),
            "total": dict(Counter(item["kind"] for item in found)),
            "loops": fit(found[:limit]),
        }
        if cut:
            out["chats_not_looked_at"] = cut
        if missed:
            out["not_read"] = missed
        return reply(out)

    @add(LOCAL)
    async def close_loop(
        chat: Annotated[str | int, Field(description="chat_id of the loop")],
        message_id: Annotated[int, Field(description="message_id of the loop")],
        reopen: Annotated[bool, Field(description="Take back an earlier close")] = False,
    ) -> CallToolResult:
        """Settle an item of open_loops that was answered elsewhere or does not matter: it never
        comes back. Kept on this computer; nothing changes in Telegram."""
        person = await someone(chat)
        chat_id = utils.get_peer_id(person)
        if reopen:
            return reply(
                {"chat_id": chat_id, "message_id": message_id, "reopened": kit.store.reopen_loop(chat_id, message_id)}
            )
        await kit.message_of(person.id, message_id)
        kit.store.close_loop(chat_id, message_id)
        return reply({"chat_id": chat_id, "message_id": message_id, "closed": True})

    async def messages_total(user: types.User) -> int:
        """Reading a private chat gives 2147483647 as its size; only a search counts for real."""
        every = types.InputMessagesFilterEmpty()
        zero = {"offset_id": 0, "add_offset": 0, "max_id": 0, "min_id": 0, "hash": 0}
        found = await client(functions.messages.SearchRequest(user, "", every, None, None, limit=1, **zero))
        return getattr(found, "count", len(found.messages))

    @add(READ)
    async def dossier(
        ctx: Context,
        person: Annotated[str | int, Field(description="@username, id or link")],
        messages: Annotated[int, Field(ge=100, le=5000, description="How many latest messages to count over")] = 1000,
        recent: Annotated[int, Field(ge=0, le=50, description="Latest messages to include")] = 10,
    ) -> CallToolResult:
        """A page about one person before writing to them: profile, common chats, first and last
        contact, who writes more and answers faster, open loops, links shared, latest messages, how
        the owner writes to them. Only from the profile and the private chat; nothing is guessed."""
        user = await someone(person)
        async with heartbeat(ctx):
            full = (await client(functions.users.GetFullUserRequest(user))).full_user
            history = await client.get_messages(user, limit=messages)
            first = await client.get_messages(user, limit=1, reverse=True)
            total = await messages_total(user)
            common = []
            if getattr(full, "common_chats_count", 0):
                found = await client(functions.messages.GetCommonChatsRequest(user_id=user, max_id=0, limit=100))
                common = [kit.brief(c) for c in found.chats]
        talk = [m for m in reversed(history) if isinstance(m, types.Message)]
        out: dict[str, Any] = {"person": person_brief(user), "contact": bool(user.contact)}
        out["about"] = getattr(full, "about", None)
        note = getattr(full, "note", None)
        if note:
            out["owner_note"] = note.text
        born = getattr(full, "birthday", None)
        if born:
            out["birthday"] = f"{f'{born.year}-' if born.year else ''}{born.month:02}-{born.day:02}"
        out["common_chats"] = common
        mine = [m for m in talk if m.out]
        out["talk"] = {
            "messages_total": total,
            "messages_read": len(history),
            "by_owner": len(mine),
            "by_them": len(talk) - len(mine),
            "first": kit.as_dict(first[0], False) if first else None,
            "last_at": iso(talk[-1].date) if talk else None,
            "reply_minutes": loops.reply_minutes(talk),
            "starts_talking": loops.started_by(talk),
        }
        since = datetime.now(UTC) - timedelta(days=LOOP_DAYS)
        lately = [m for m in history[:TALK] if m.date >= since]
        out["open_loops"] = open_ones(user, lately)
        written = [(m.message, m.date) for m in mine if m.fwd_from is None and (m.message or "").strip()]
        if len(written) >= MIN_STYLE:
            how = style.profile(written)
            out["owner_writes"] = {"messages": how["messages"], **{key: how[key] for key in STYLE}}
        out["links"] = loops.shared_links(talk, 10)
        out["recent"] = fit(
            [kit.as_dict(m, False) for m in reversed(talk[-recent:] if recent else [])], MAX_ANSWER // 2
        )[::-1]
        return reply(out)
