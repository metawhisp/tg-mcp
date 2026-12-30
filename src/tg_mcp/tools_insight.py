"""Tools that tell something no single Telegram screen shows: the same story across many channels."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.types import CallToolResult
from pydantic import Field
from telethon import errors, utils

from . import radar
from .kit import MAX_ANSWER, READ, Kit, fit, heartbeat, reply
from .serialize import display_name, iso, message_link, usernames

AT_ONCE = 4  # channels asked at the same time
PAGE = 100
MAX_POSTS = 500  # of one channel
KEEP_S = 600  # a second look within ten minutes asks Telegram nothing
TOOK_OFF = 1.5
BEATS = 0.95
SHOWN_POSTS = 12  # of one story


def register(kit: Kit) -> None:
    add, client, tg = kit.add, kit.client, kit.tg
    kept: dict[int, tuple[float, datetime, list[radar.Post]]] = {}  # chat -> when, how far back, posts

    async def recent(entity: Any, since: datetime, names: dict[str, int]) -> list[radar.Post]:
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
        posts = radar.to_posts(chat_id, messages, names)
        kept[chat_id] = time.monotonic(), since, posts
        return posts

    async def collect(entities: list[Any], since: datetime) -> tuple[list[radar.Post], list[dict[str, Any]]]:
        """Posts of all the channels, and the channels that could not be read."""
        for chat_id in [c for c, (at, _, _) in kept.items() if time.monotonic() - at >= KEEP_S]:
            del kept[chat_id]
        names = {name.lower(): utils.get_peer_id(e) for e in entities for name in usernames(e)}
        gate, posts, missed = asyncio.Semaphore(AT_ONCE), [], []
        limited: list[int] = []

        async def one(entity: Any) -> None:
            async with gate:
                why = None
                if limited:
                    why = f"Telegram rate limit: retry in {limited[0]} s"
                else:
                    try:
                        posts.extend(await recent(entity, since, names))
                    except errors.FloodWaitError as exc:
                        limited.append(exc.seconds)
                        why = f"Telegram rate limit: retry in {exc.seconds} s"
                    except errors.RPCError as exc:
                        why = type(exc).__name__.removesuffix("Error")
                if why:
                    missed.append({"channel": display_name(entity), "why": why})

        await asyncio.gather(*(one(e) for e in entities))
        return posts, missed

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
            posts, missed = await collect(entities, since)
            fresh = [p for p in posts if p.date >= since]
            found = await asyncio.to_thread(radar.stories, fresh, posts)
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
        return reply(out)
