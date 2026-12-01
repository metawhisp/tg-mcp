from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from telethon import helpers
from telethon.tl import types

OWNER_ID = 1000
OWNER_NAME = "owner_name"
OTHER_ID = 2000
GROUP = types.PeerChat(chat_id=55)
SUPERGROUP = types.PeerChannel(channel_id=77)


def utf16_len(text: str) -> int:
    return len(helpers.add_surrogate(text))


def mention_entity(text: str, word: str) -> types.MessageEntityMention:
    start = text.index(word)
    return types.MessageEntityMention(offset=utf16_len(text[:start]), length=utf16_len(word))


def make_message(
    text: str = "",
    *,
    id: int = 1,
    peer: Any = SUPERGROUP,
    sender: int | None = OTHER_ID,
    out: bool = False,
    post: bool = False,
    entities: list | None = None,
    reply_to: int | None = None,
    date: datetime | None = None,
    fwd: bool = False,
) -> types.Message:
    return types.Message(
        id=id,
        peer_id=peer,
        date=date or datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        message=text,
        out=out,
        post=post,
        from_id=types.PeerUser(sender) if sender is not None else None,
        entities=entities,
        reply_to=types.MessageReplyHeader(reply_to_msg_id=reply_to) if reply_to else None,
        fwd_from=types.MessageFwdHeader(date=datetime(2026, 1, 1, tzinfo=UTC), from_name="x") if fwd else None,
    )


def make_user(uid: int, *, bot: bool = False, username: str | None = None) -> types.User:
    return types.User(id=uid, bot=bot, username=username, first_name=f"u{uid}", access_hash=1)


@pytest.fixture
def owner():
    from tg_mcp.mentions import Owner

    return Owner(id=OWNER_ID, usernames=frozenset({OWNER_NAME}))
