"""unread_digest: who wrote, where, and whether something waits on the owner.

``addressed_to_owner`` and ``question_to_owner`` are heuristics; the signals
behind them are returned too, so the client can judge:

* ``private`` - unread messages in a one-to-one chat;
* ``tag`` - a group message tags the owner (same rule as the mention queue);
* ``reply_to_you`` - a group message replies to one of the owner's messages;
* ``question_mark`` - one of the addressed messages contains "?"
  (this is what sets ``question_to_owner``);
* ``unread_mentions`` - Telegram counts unread mentions/replies older than the preview.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from telethon import utils
from telethon.tl import types

from .mentions import Owner, tag_reason
from .serialize import chat_brief, iso, message_dict


def is_muted(dialog: Any) -> bool:
    settings = getattr(dialog.dialog, "notify_settings", None)
    until = getattr(settings, "mute_until", None)
    if until is None:
        return False
    if isinstance(until, datetime):
        return until > datetime.now(UTC)
    return int(until) > int(datetime.now(UTC).timestamp())


def signals_for(
    kind: str, messages: list[Any], owner: Owner, replied_own: set[int], unread_mentions: int
) -> tuple[bool, bool, list[str]]:
    """Return (addressed_to_owner, question_to_owner, signals)."""
    signals: list[str] = []
    addressed: list[Any] = []
    if kind == "user":
        addressed = [m for m in messages if not m.out]
        if addressed:
            signals.append("private")
    elif kind in ("group", "supergroup", "forum"):
        for m in messages:
            if getattr(m, "out", False):
                continue
            if tag_reason(m, owner, getattr(m, "sender", None)):
                signals.append("tag")
                addressed.append(m)
            elif isinstance(m.reply_to, types.MessageReplyHeader) and m.reply_to.reply_to_msg_id in replied_own:
                signals.append("reply_to_you")
                addressed.append(m)
    question = any("?" in (m.message or "") for m in addressed)
    if question:
        signals.append("question_mark")
    is_addressed = bool(addressed)
    if unread_mentions and not addressed and kind in ("group", "supergroup", "forum"):
        signals.append("unread_mentions")
        is_addressed = True
    return is_addressed, question, list(dict.fromkeys(signals))


async def unread_digest(
    tg: Any,
    *,
    max_chats: int = 30,
    per_chat: int = 5,
    include_muted: bool = False,
    include_channels: bool = False,
    include_bots: bool = False,
) -> dict[str, Any]:
    client = tg.client
    owner: Owner = tg.owner
    me_id = tg.me.id
    dialogs = await tg.dialogs(force=True)
    candidates = []
    for d in dialogs:
        unread = d.unread_count or 0
        mentions = d.unread_mentions_count or 0
        marked = bool(getattr(d.dialog, "unread_mark", False))
        if not (unread or mentions or marked):
            continue
        kind = tg.chat_type(d.entity)
        if kind == "saved":
            continue
        if kind == "channel" and not include_channels:
            continue
        if kind == "bot" and not include_bots:
            continue
        muted = is_muted(d) or d.archived
        if muted and not include_muted and not mentions:
            continue
        candidates.append((d, kind, unread, mentions, marked, muted))

    out = []
    for d, kind, unread, mentions, marked, muted in candidates[:max_chats]:
        take = max(1, min(unread or 1, per_chat))
        messages = await client.get_messages(d.entity, limit=take)
        messages = [m for m in messages if isinstance(m, types.Message)]
        reply_ids = sorted(
            {
                m.reply_to.reply_to_msg_id
                for m in messages
                if not m.out and isinstance(m.reply_to, types.MessageReplyHeader) and m.reply_to.reply_to_msg_id
            }
        )
        replied_own: set[int] = set()
        if reply_ids and kind in ("group", "supergroup", "forum"):
            originals = await client.get_messages(d.entity, ids=reply_ids)
            replied_own = {o.id for o in originals if o is not None and getattr(o, "out", False)}
        addressed, asked, signals = signals_for(kind, messages, owner, replied_own, mentions)
        forum = bool(getattr(d.entity, "forum", False))
        preview = []
        for m in sorted(messages, key=lambda x: x.id):
            item = message_dict(m, is_forum=forum)
            if len(item.get("text", "")) > 300:
                item["text"] = item["text"][:300] + "…"
            preview.append(item)
        out.append(
            {
                **chat_brief(d.entity, me_id),
                "id": utils.get_peer_id(d.entity),
                "unread": unread,
                "unread_mentions": mentions,
                "marked_unread": marked,
                "muted": muted,
                "last_date": iso(d.date),
                "addressed_to_owner": addressed,
                "question_to_owner": asked,
                "signals": signals,
                "preview": preview,
            }
        )
    out.sort(
        key=lambda c: (
            not c["question_to_owner"],
            not c["addressed_to_owner"],
            c["type"] != "user",
            -_ts(c["last_date"]),
        )
    )
    return {"chats": out, "unread_chats_total": len(candidates), "shown": len(out)}


def _ts(value: str | None) -> float:
    if not value:
        return 0.0
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
