from __future__ import annotations

from conftest import (
    GROUP,
    OTHER_ID,
    OWNER_ID,
    OWNER_NAME,
    make_message,
    make_user,
    mention_entity,
    utf16_len,
)
from telethon.tl import types

from tg_mcp.mentions import Owner, tag_reason


def tagged(text: str, word: str = "@" + OWNER_NAME, **kw) -> types.Message:
    return make_message(text, entities=[mention_entity(text, word)], **kw)


def test_username_mention_in_supergroup_is_a_tag(owner):
    assert tag_reason(tagged("hi @owner_name look"), owner, make_user(OTHER_ID)) == "username"


def test_username_match_ignores_case(owner):
    msg = tagged("hi @Owner_NAME", word="@Owner_NAME")
    assert tag_reason(msg, owner, make_user(OTHER_ID)) == "username"


def test_basic_group_mention_is_a_tag(owner):
    assert tag_reason(tagged("@owner_name ?", peer=GROUP), owner, make_user(OTHER_ID)) == "username"


def test_text_mention_by_user_id_is_a_tag(owner):
    text = "Andrey, look"
    ent = types.MessageEntityMentionName(offset=0, length=6, user_id=OWNER_ID)
    msg = make_message(text, entities=[ent])
    assert tag_reason(msg, owner, make_user(OTHER_ID)) == "text_mention"


def test_offsets_are_utf16(owner):
    text = "🔥🔥 @owner_name"
    msg = tagged(text)
    assert msg.entities[0].offset == utf16_len("🔥🔥 ")
    assert tag_reason(msg, owner, make_user(OTHER_ID)) == "username"


def test_reply_without_at_is_not_a_tag(owner):
    msg = make_message("ok, agreed", reply_to=10)
    msg.mentioned = True  # Telegram flags replies to the owner as "mentioned"
    assert tag_reason(msg, owner, make_user(OTHER_ID)) is None


def test_reply_with_at_is_a_tag(owner):
    assert tag_reason(tagged("@owner_name and this?", reply_to=10), owner, make_user(OTHER_ID)) == "username"


def test_someone_else_mentioned_is_not_a_tag(owner):
    assert tag_reason(tagged("@owner_name_2 hi", word="@owner_name_2"), owner, make_user(OTHER_ID)) is None


def test_plain_text_without_entity_is_not_a_tag(owner):
    assert tag_reason(make_message("@owner_name"), owner, make_user(OTHER_ID)) is None


def test_private_chat_is_not_a_tag(owner):
    msg = tagged("@owner_name", peer=types.PeerUser(OTHER_ID))
    assert tag_reason(msg, owner, make_user(OTHER_ID)) is None


def test_broadcast_channel_post_is_not_a_tag(owner):
    assert tag_reason(tagged("@owner_name", post=True, sender=None), owner, None) is None


def test_own_message_is_not_a_tag(owner):
    assert tag_reason(tagged("@owner_name", out=True, sender=OWNER_ID), owner, make_user(OWNER_ID)) is None
    assert tag_reason(tagged("@owner_name", sender=OWNER_ID), owner, make_user(OWNER_ID)) is None


def test_bot_is_not_a_tag(owner):
    assert tag_reason(tagged("@owner_name"), owner, make_user(OTHER_ID, bot=True)) is None


def test_service_message_is_not_a_tag(owner):
    msg = types.MessageService(id=1, peer_id=GROUP, date=None, action=types.MessageActionChatAddUser(users=[OWNER_ID]))
    assert tag_reason(msg, owner, make_user(OTHER_ID)) is None


def test_any_active_username_counts():
    me = types.User(
        id=OWNER_ID,
        username="main_name",
        usernames=[types.Username(username="collectible", active=True), types.Username(username="old", active=False)],
    )
    owner = Owner.from_user(me)
    assert owner.usernames == {"main_name", "collectible"}
    assert tag_reason(tagged("@collectible hi", word="@collectible"), owner, make_user(OTHER_ID)) == "username"
    assert tag_reason(tagged("@old hi", word="@old"), owner, make_user(OTHER_ID)) is None


def test_forwarded_tag_still_counts(owner):
    assert tag_reason(tagged("@owner_name", fwd=True), owner, make_user(OTHER_ID)) == "username"
