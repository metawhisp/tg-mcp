"""Turn Telethon objects into small JSON-ready dicts.

All chat ids are Telethon "marked" ids: users are positive, basic groups are
negative, channels and supergroups are -100... . The same id works as the
``chat`` argument of every tool.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from telethon import helpers, utils
from telethon.tl import types

# Telegram's own accounts. They send login codes, and whoever reads one can take the account over.
SERVICE_ACCOUNTS = frozenset({777000, 42777})
HIDDEN = "[hidden: messages from Telegram itself can contain a login code; read them in a Telegram app]"


def has_login_codes(message: Any) -> bool:
    """Whether the message comes from the chat where Telegram sends login codes."""
    return getattr(message.peer_id, "user_id", None) in SERVICE_ACCOUNTS


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def entity_text(text: str, entity: types.TypeMessageEntity) -> str:
    """Slice of ``text`` an entity covers. Telegram offsets count UTF-16 code units."""
    wide = helpers.add_surrogate(text)
    return helpers.del_surrogate(wide[entity.offset : entity.offset + entity.length])


def display_name(entity: Any) -> str | None:
    if entity is None:
        return None
    if isinstance(entity, types.User):
        if entity.deleted:
            return "Deleted Account"
        name = " ".join(p for p in (entity.first_name, entity.last_name) if p)
        return name or entity.username or str(entity.id)
    return getattr(entity, "title", None)


def chat_type(entity: Any, me_id: int | None = None) -> str:
    if isinstance(entity, types.User):
        if me_id is not None and entity.id == me_id:
            return "saved"
        return "bot" if entity.bot else "user"
    if isinstance(entity, types.Chat):
        return "group"
    if isinstance(entity, types.Channel):
        if entity.megagroup:
            return "forum" if entity.forum else "supergroup"
        return "channel"
    if isinstance(entity, types.ChatForbidden | types.ChannelForbidden):
        return "unavailable"
    return "unknown"


def usernames(entity: Any) -> list[str]:
    names: list[str] = []
    if getattr(entity, "username", None):
        names.append(entity.username)
    for u in getattr(entity, "usernames", None) or []:
        if getattr(u, "active", True) and u.username not in names:
            names.append(u.username)
    return names


def chat_brief(entity: Any, me_id: int | None = None) -> dict[str, Any]:
    names = usernames(entity)
    return {
        "id": utils.get_peer_id(entity),
        "type": chat_type(entity, me_id),
        "title": "Saved Messages" if chat_type(entity, me_id) == "saved" else display_name(entity),
        "username": names[0] if names else None,
    }


def sender_brief(message: types.Message) -> dict[str, Any] | None:
    sender = getattr(message, "sender", None)
    sender_id = message.sender_id
    if sender is None and sender_id is None:
        return None
    out: dict[str, Any] = {"id": sender_id, "name": display_name(sender)}
    names = usernames(sender) if sender is not None else []
    if names:
        out["username"] = names[0]
    if isinstance(sender, types.User) and sender.bot:
        out["bot"] = True
    return out


def topic_id(message: types.Message, is_forum: bool) -> int | None:
    """Forum topic a message belongs to; None outside forums. 1 is the General topic."""
    if not is_forum:
        return None
    reply = message.reply_to
    if isinstance(reply, types.MessageReplyHeader) and reply.forum_topic:
        return reply.reply_to_top_id or reply.reply_to_msg_id
    return 1


def reply_to_id(message: types.Message) -> int | None:
    reply = message.reply_to
    if not isinstance(reply, types.MessageReplyHeader):
        return None
    # In forums a message that only lives in a topic carries the topic root as
    # reply_to_msg_id; that is not a reply to a specific message.
    if reply.forum_topic and not reply.reply_to_top_id:
        return None
    return reply.reply_to_msg_id


def links_and_mentions(message: types.Message) -> tuple[list[str], list[dict[str, Any]]]:
    text = message.message or ""
    links: list[str] = []
    mentions: list[dict[str, Any]] = []
    for ent in message.entities or []:
        if isinstance(ent, types.MessageEntityUrl):
            links.append(entity_text(text, ent))
        elif isinstance(ent, types.MessageEntityTextUrl):
            links.append(ent.url)
        elif isinstance(ent, types.MessageEntityMention):
            mentions.append({"username": entity_text(text, ent).lstrip("@")})
        elif isinstance(ent, types.MessageEntityMentionName):
            mentions.append({"user_id": ent.user_id, "text": entity_text(text, ent)})
    return links, mentions


def media_brief(message: types.Message) -> dict[str, Any] | None:
    media = message.media
    if media is None:
        return None
    if isinstance(media, types.MessageMediaWebPage):
        page = media.webpage
        return {"type": "webpage", "url": getattr(page, "url", None), "title": getattr(page, "title", None)}
    if message.photo:
        return {"type": "photo"}
    kind = None
    if message.voice:
        kind = "voice"
    elif message.video_note:
        kind = "video_note"
    elif message.sticker:
        kind = "sticker"
    elif message.gif:
        kind = "gif"
    elif message.video:
        kind = "video"
    elif message.audio:
        kind = "audio"
    elif message.document:
        kind = "document"
    if kind is not None:
        f = message.file
        out: dict[str, Any] = {"type": kind}
        if f is not None:
            if f.name:
                out["file_name"] = f.name
            if f.mime_type:
                out["mime"] = f.mime_type
            if f.size:
                out["size"] = f.size
            if f.duration:
                out["duration"] = f.duration
        return out
    name = type(media).__name__.removeprefix("MessageMedia").lower()
    return {"type": name}


def forward_brief(message: types.Message) -> dict[str, Any] | None:
    fwd = message.fwd_from
    if fwd is None:
        return None
    out: dict[str, Any] = {"date": iso(fwd.date)}
    if fwd.from_id is not None:
        out["from_id"] = utils.get_peer_id(fwd.from_id)
    if fwd.from_name:
        out["from_name"] = fwd.from_name
    return out


def message_dict(message: Any, *, is_forum: bool = False, chat: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"id": message.id, "date": iso(message.date)}
    if chat is not None:
        out["chat"] = chat
    if isinstance(message, types.MessageService):
        out["service"] = type(message.action).__name__.removeprefix("MessageAction")
        out["sender"] = sender_brief(message)
        return out
    out["sender"] = sender_brief(message)
    out["out"] = bool(message.out)
    if has_login_codes(message):
        out["text"] = HIDDEN
        return out
    out["text"] = message.message or ""
    out["reply_to"] = reply_to_id(message)
    tid = topic_id(message, is_forum)
    if tid is not None:
        out["topic_id"] = tid
    links, mentions = links_and_mentions(message)
    if links:
        out["links"] = links
    if mentions:
        out["mentions"] = mentions
    media = media_brief(message)
    if media:
        out["media"] = media
    fwd = forward_brief(message)
    if fwd:
        out["forwarded"] = fwd
    if message.edit_date and not message.edit_hide:
        out["edited"] = iso(message.edit_date)
    return out
