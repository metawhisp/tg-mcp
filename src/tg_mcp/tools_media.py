"""Tools for media: voice messages, albums, places, stickers and GIFs, frames of a video, stories."""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from mcp.types import CallToolResult, TextContent
from pydantic import Field
from telethon import functions, utils
from telethon.tl import types

from . import video
from .config import Access
from .guard import Denied, private_dir
from .kit import (
    DESTRUCTIVE,
    MAX_CAPTION,
    READ,
    WRITE,
    Chat,
    Kit,
    MessageId,
    TopicId,
    check_text,
    fit,
    heartbeat,
    new_id,
    reply,
    sent,
)
from .media import MediaError, download, fetch_view, to_image_content
from .serialize import display_name, iso, reaction_text

ReplyTo = Annotated[int | None, Field(description="Message id to reply to")]
LocalPath = Annotated[str, Field(description="Local file inside an allowed folder (files.send_from)")]
FRAME_SIDE = 640
MAX_STICKERS = 40
PHOTO_ENDINGS = (".jpg", ".jpeg", ".png", ".webp")


def register(kit: Kit) -> None:
    add, client, cfg = kit.add, kit.client, kit.cfg

    # -- files ----------------------------------------------------------------

    @add(WRITE, Access.SEND, listed=False)
    async def send_voice(
        ctx: Context,
        chat: Chat,
        path: LocalPath,
        reply_to: ReplyTo = None,
        topic_id: TopicId = None,
        silent: bool = False,
    ) -> CallToolResult:
        """Send a local sound file as a voice message, converted to Telegram's format on this
        computer. Needs ffmpeg."""
        source = kit.local_file(path)

        async def action(entity: Any) -> dict[str, Any]:
            target = await kit.reply_target(entity, reply_to, topic_id)
            with tempfile.TemporaryDirectory(dir=private_dir(cfg.download_dir)) as folder:
                voice = Path(folder) / "voice.ogg"
                seconds, wave = await asyncio.to_thread(video.to_voice, source, voice)
                about = types.DocumentAttributeAudio(seconds, voice=True, waveform=utils.encode_waveform(wave))
                message = await client.send_file(
                    entity, str(voice), voice_note=True, attributes=[about], reply_to=target, silent=silent
                )
            return {**sent(message), "seconds": seconds}

        details = {"path": str(source), "reply_to": reply_to, "topic_id": topic_id}
        async with heartbeat(ctx):
            return reply(await kit.guarded("send_voice", chat, details, action))

    @add(WRITE, Access.SEND, listed=False)
    async def send_album(
        ctx: Context,
        chat: Chat,
        paths: Annotated[list[str], Field(min_length=2, max_length=10, description="Local files, in order")],
        caption: str | None = None,
        reply_to: ReplyTo = None,
        topic_id: TopicId = None,
        silent: bool = False,
    ) -> CallToolResult:
        """Send 2-10 local photos, videos or files as one album."""
        files = [str(kit.local_file(path)) for path in paths]
        if caption:
            check_text(caption, MAX_CAPTION)

        async def action(entity: Any) -> dict[str, Any]:
            target = await kit.reply_target(entity, reply_to, topic_id)
            messages = await client.send_file(
                entity, files, caption=[caption or ""], reply_to=target, silent=silent, parse_mode=None
            )
            return {"message_ids": [m.id for m in messages if m]}

        details = {"paths": files, "caption": caption, "reply_to": reply_to, "topic_id": topic_id}
        async with heartbeat(ctx):
            return reply(await kit.guarded("send_album", chat, details, action))

    @add(WRITE, Access.SEND, listed=False)
    async def send_location(
        chat: Chat,
        latitude: Annotated[float, Field(ge=-90, le=90)],
        longitude: Annotated[float, Field(ge=-180, le=180)],
        title: Annotated[str | None, Field(max_length=100, description="Name of the place, shown on the map")] = None,
        address: Annotated[str, Field(max_length=200)] = "",
        reply_to: ReplyTo = None,
        topic_id: TopicId = None,
        silent: bool = False,
    ) -> CallToolResult:
        """Send a point on the map, or a named place."""
        point = types.InputGeoPoint(lat=latitude, long=longitude)
        place = types.InputMediaVenue(point, title, address, provider="", venue_id="", venue_type="") if title else None

        async def action(entity: Any) -> dict[str, Any]:
            return await kit.send_media(entity, place or types.InputMediaGeoPoint(point), reply_to, topic_id, silent)

        details = {"latitude": latitude, "longitude": longitude, "title": title, "address": address}
        return reply(await kit.guarded("send_location", chat, details, action))

    @add(READ, listed=False)
    async def video_frames(
        ctx: Context, chat: Chat, message_id: MessageId, count: Annotated[int, Field(ge=1, le=12)] = 6
    ) -> CallToolResult:
        """See a video, round video message or GIF: still frames spread evenly over it. The file
        is deleted afterwards. Needs ffmpeg."""
        _, msg = await kit.message_of(chat, message_id)
        if not (msg.video or msg.gif or msg.video_note):
            raise MediaError("this message has no video")
        async with heartbeat(ctx):
            with tempfile.TemporaryDirectory(dir=private_dir(cfg.download_dir)) as folder:
                path = Path(folder) / "video"
                await download(client, msg, path, cfg.max_download_mb)
                found = await asyncio.to_thread(video.frames, path, count, FRAME_SIDE)
        about = {"message_id": message_id, "seconds": [at for at, _ in found], "duration": msg.file.duration}
        pictures = [to_image_content(jpeg, FRAME_SIDE) for _, jpeg in found]
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(about)), *pictures])

    # -- stickers and GIFs ----------------------------------------------------

    def sticker_card(doc: Any, named_set: Any = None) -> dict[str, Any] | None:
        about = next((a for a in doc.attributes if isinstance(a, types.DocumentAttributeSticker)), None)
        ref = named_set or getattr(about, "stickerset", None)
        if ref is None or getattr(ref, "access_hash", None) is None:
            return None  # belongs to no set, so it could not be found again to send it
        moving = doc.mime_type != "image/webp"
        card = {"sticker": f"{ref.id}:{ref.access_hash}:{doc.id}", "emoji": getattr(about, "alt", None)}
        return {**card, "animated": True} if moving else card

    @add(READ, listed=False)
    async def find_stickers(
        query: Annotated[str | None, Field(description="An emoji or a few words")] = None,
        sticker_set: Annotated[str | None, Field(description="Short name or t.me/addstickers link of a set")] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_STICKERS)] = 20,
    ) -> CallToolResult:
        """Stickers by emoji or words, or all of one set. Without both: the owner's own sets.
        Pass the ``sticker`` value to send_sticker."""
        if sticker_set:
            name = types.InputStickerSetShortName(sticker_set.rstrip("/").rpartition("/")[2])
            found = await client(functions.messages.GetStickerSetRequest(name, hash=0))
            cards = [sticker_card(d, found.set) for d in found.documents]
            return reply({"set": found.set.title, "stickers": [c for c in cards if c][:limit], "total": len(cards)})
        if not query:
            found = await kit.listing(functions.messages.GetAllStickersRequest(hash=0))
            owned = found.sets if found else []
            sets = [{"set": s.short_name, "title": s.title, "stickers": s.count} for s in owned]
            return reply({"sets": fit(sets), "total": len(sets)})
        if any(c.isalnum() for c in query):
            request = functions.messages.SearchStickersRequest(
                q=query, emoticon="", lang_code=["en", "ru"], offset=0, limit=limit, hash=0
            )
        else:
            request = functions.messages.GetStickersRequest(emoticon=query.strip(), hash=0)
        found = await kit.listing(request)
        cards = [sticker_card(d) for d in (found.stickers if found else [])]
        return reply({"stickers": [c for c in cards if c][:limit]})

    @add(READ, listed=False)
    async def saved_gifs(limit: Annotated[int, Field(ge=1, le=200)] = 50) -> CallToolResult:
        """The owner's saved GIFs, the latest first. Pass the ``sticker`` value to send_sticker."""
        gifs = []
        for doc in (await own_gifs())[:limit]:
            shape = next((a for a in doc.attributes if isinstance(a, types.DocumentAttributeVideo)), None)
            name = next((a.file_name for a in doc.attributes if isinstance(a, types.DocumentAttributeFilename)), None)
            gifs.append(
                {"sticker": f"gif:{doc.id}", "file_name": name, "saved_at": iso(doc.date)}
                | ({"seconds": shape.duration, "size": f"{shape.w}x{shape.h}"} if shape else {})
            )
        return reply({"gifs": gifs})

    async def own_gifs() -> list[Any]:
        found = await kit.listing(functions.messages.GetSavedGifsRequest(hash=0))
        return list(found.gifs) if found else []

    async def sticker_document(ref: str) -> Any:
        kind, _, rest = ref.partition(":")
        if kind == "gif" and rest.isdigit():
            wanted, documents = int(rest), await own_gifs()
        else:
            parts = ref.split(":")
            if len(parts) != 3 or not all(p.lstrip("-").isdigit() for p in parts):
                raise ValueError("sticker must be a value from find_stickers or saved_gifs")
            set_id, access_hash, wanted = map(int, parts)
            request = functions.messages.GetStickerSetRequest(types.InputStickerSetID(set_id, access_hash), hash=0)
            documents = (await client(request)).documents
        for doc in documents:
            if doc.id == wanted:
                return doc
        raise ValueError("this sticker or GIF is no longer there; look it up again")

    @add(WRITE, Access.SEND, listed=False)
    async def send_sticker(
        chat: Chat,
        sticker: Annotated[str, Field(description="The sticker value from find_stickers or saved_gifs")],
        reply_to: ReplyTo = None,
        topic_id: TopicId = None,
        silent: bool = False,
    ) -> CallToolResult:
        """Send a sticker or a saved GIF."""
        doc = await sticker_document(sticker)

        async def action(entity: Any) -> dict[str, Any]:
            media = types.InputMediaDocument(utils.get_input_document(doc))
            return await kit.send_media(entity, media, reply_to, topic_id, silent)

        details = {"sticker": sticker, "reply_to": reply_to, "topic_id": topic_id}
        return reply(await kit.guarded("send_sticker", chat, details, action))

    # -- stories --------------------------------------------------------------

    def story_brief(story: Any) -> dict[str, Any]:
        out: dict[str, Any] = {"story_id": story.id, "date": iso(story.date), "expires": iso(story.expire_date)}
        out["kind"] = "photo" if isinstance(story.media, types.MessageMediaPhoto) else "video"
        if story.caption:
            out["caption"] = story.caption
        if story.pinned:
            out["on_profile"] = True
        if story.views:
            out["views"] = story.views.views_count
            out["forwards"] = story.views.forwards_count or 0
            counts = story.views.reactions or []
            out["reactions"] = [{"emoji": reaction_text(r.reaction), "count": r.count} for r in counts]
        return out

    @add(READ, listed=False)
    async def get_stories(
        chat: Chat = "me", on_profile: Annotated[bool, Field(description="Also those kept on the profile")] = False
    ) -> CallToolResult:
        """Current stories of a person or channel. They do not learn that you looked."""
        entity = await kit.tg.resolve(chat)
        current = (await client(functions.stories.GetPeerStoriesRequest(entity))).stories.stories
        found = {s.id: s for s in current if isinstance(s, types.StoryItem)}
        if on_profile:
            kept = await client(functions.stories.GetPinnedStoriesRequest(entity, offset_id=0, limit=50))
            found |= {s.id: s for s in kept.stories if isinstance(s, types.StoryItem)}
        stories = [story_brief(found[i]) for i in sorted(found, reverse=True)]
        return reply({"chat": kit.brief(entity), "stories": fit(stories), "total": len(stories)})

    @add(READ, listed=False)
    async def view_story(chat: Chat, story_id: int) -> CallToolResult:
        """Show the picture of a story, or the preview frame of a video one. Its author does not
        learn that you looked."""
        entity = await kit.tg.resolve(chat)
        found = (await client(functions.stories.GetStoriesByIDRequest(entity, [story_id]))).stories
        if not found or not isinstance(found[0], types.StoryItem):
            raise ValueError("there is no such story now")
        story = found[0]
        as_message = types.Message(id=story.id, peer_id=utils.get_peer(entity), date=story.date, media=story.media)
        _, blocks = await fetch_view(client, as_message, f"tg://story/{utils.get_peer_id(entity)}/{story_id}")
        about = json.dumps({"chat": kit.brief(entity), **story_brief(story)}, ensure_ascii=False)
        return CallToolResult(content=[TextContent(type="text", text=about), *blocks])

    @add(WRITE, Access.FULL, listed=False)
    async def post_story(
        ctx: Context,
        path: Annotated[str, Field(description="Photo or MP4 video in an allowed folder, best 1080x1920")],
        audience: Annotated[
            Literal["everyone", "contacts", "close_friends", "only"],
            Field(description='Who sees it; "only" = the people in only_for'),
        ],
        only_for: Annotated[list[str | int], Field(max_length=100)] = (),
        caption: Annotated[str, Field(max_length=2048)] = "",
        hours: Literal[6, 12, 24, 48] = 24,
        keep_on_profile: bool = False,
        chat: Annotated[str | int, Field(description="me, or a channel the owner may post stories to")] = "me",
    ) -> CallToolResult:
        """Post a story. The owner's own story is seen by many at once, so "everyone", "contacts" and
        "close_friends" need access.send_to = ["*"]; with "only" each person has to be on that list."""
        if (audience == "only") != bool(only_for):
            raise ValueError('only_for goes with audience="only", and that needs it')
        file = kit.local_file(path)
        users = await kit.people(list(only_for))
        people = [utils.get_input_user(user) for user in users]
        rule = {
            "everyone": types.InputPrivacyValueAllowAll(),
            "contacts": types.InputPrivacyValueAllowContacts(),
            "close_friends": types.InputPrivacyValueAllowCloseFriends(),
            "only": types.InputPrivacyValueAllowUsers(people),
        }[audience]

        async def action(entity: Any) -> dict[str, Any]:
            handle = await client.upload_file(str(file))
            if file.suffix.lower() in PHOTO_ENDINGS:
                media = types.InputMediaUploadedPhoto(handle)
            else:
                attributes, mime = await asyncio.to_thread(video.attributes_of, file)
                media = types.InputMediaUploadedDocument(handle, mime_type=mime, attributes=attributes)
            request = functions.stories.SendStoryRequest(
                entity,
                media,
                privacy_rules=[rule],
                caption=caption or None,
                entities=[] if caption else None,
                period=hours * 3600,
                pinned=keep_on_profile or None,
            )
            story_id = new_id(await kit.change(request), types.UpdateStoryID, request)
            return {"story_id": story_id, "audience": audience, "hours": hours}

        details = {"path": str(file), "caption": caption, "audience": audience, "only_for": [p.user_id for p in people]}
        own = utils.get_peer_id(await kit.tg.resolve(chat)) == kit.me_id
        if own and audience != "only" and not kit.app.send_list.any:
            raise Denied(f'a story for {audience} reaches people outside the list; that needs access.send_to = ["*"]')
        if own:
            for user in users:
                await kit.check_target("post_story", user, details)
        async with heartbeat(ctx):  # the owner's own story is checked by its audience, a channel's by the channel
            return reply(await kit.guarded("post_story", chat, details, action, unseen=own))

    @add(DESTRUCTIVE, Access.FULL, listed=False)
    async def delete_story(
        story_ids: Annotated[list[int], Field(min_length=1, max_length=100)], chat: Chat = "me"
    ) -> CallToolResult:
        """Delete the owner's own stories, or those of a channel they run. Cannot be undone."""

        async def action(entity: Any) -> dict[str, Any]:
            gone = await kit.change(functions.stories.DeleteStoriesRequest(entity, story_ids))
            return {"deleted": list(gone)}

        return reply(await kit.guarded("delete_story", chat, {"story_ids": story_ids}, action))

    @add(READ, listed=False)
    async def story_viewers(story_id: int, limit: Annotated[int, Field(ge=1, le=100)] = 50) -> CallToolResult:
        """Who has seen one of the owner's stories, and how they reacted."""
        me = await kit.tg.resolve("me")
        found = await client(functions.stories.GetStoryViewsListRequest(me, story_id, offset="", limit=limit))
        names = {u.id: display_name(u) for u in found.users}
        viewers = [
            {
                "user_id": v.user_id,
                "name": names.get(v.user_id),
                "at": iso(v.date),
                **({"reaction": reaction_text(v.reaction)} if v.reaction else {}),
            }
            for v in found.views
            if isinstance(v, types.StoryView)
        ]
        return reply({"story_id": story_id, "views": found.views_count, "viewers": viewers})
