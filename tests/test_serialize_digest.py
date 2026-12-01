from __future__ import annotations

from conftest import GROUP, OTHER_ID, OWNER_ID, make_message, make_user, mention_entity
from telethon.tl import types

from tg_mcp.digest import signals_for
from tg_mcp.serialize import chat_type, message_dict, reply_to_id, topic_id


def test_message_dict_core_fields():
    text = "see https://example.com and @someone"
    ents = [
        types.MessageEntityUrl(offset=4, length=19),
        mention_entity(text, "@someone"),
        types.MessageEntityTextUrl(offset=0, length=3, url="https://x.test"),
    ]
    m = make_message(text, id=42, entities=ents, reply_to=40)
    d = message_dict(m)
    assert d["id"] == 42 and d["out"] is False and d["text"] == text and d["reply_to"] == 40
    assert d["links"] == ["https://example.com", "https://x.test"]
    assert d["mentions"] == [{"username": "someone"}]
    assert d["sender"]["id"] == OTHER_ID
    assert d["date"] == "2026-12-01T12:00:00Z"
    assert "topic_id" not in d and "media" not in d


def test_forum_topic_and_reply_resolution():
    in_topic = make_message("hi")
    in_topic.reply_to = types.MessageReplyHeader(reply_to_msg_id=5, forum_topic=True)
    assert topic_id(in_topic, True) == 5 and reply_to_id(in_topic) is None

    reply_in_topic = make_message("re")
    reply_in_topic.reply_to = types.MessageReplyHeader(reply_to_msg_id=9, reply_to_top_id=5, forum_topic=True)
    assert topic_id(reply_in_topic, True) == 5 and reply_to_id(reply_in_topic) == 9

    general = make_message("general")
    assert topic_id(general, True) == 1 and topic_id(general, False) is None


def test_forwarded_and_service():
    d = message_dict(make_message("fw", fwd=True))
    assert d["forwarded"]["from_name"] == "x"
    svc = types.MessageService(id=3, peer_id=GROUP, date=None, action=types.MessageActionChatJoinedByLink(inviter_id=1))
    assert message_dict(svc)["service"] == "ChatJoinedByLink"


def test_chat_types():
    assert chat_type(make_user(OWNER_ID), OWNER_ID) == "saved"
    assert chat_type(make_user(OTHER_ID)) == "user"
    assert chat_type(make_user(OTHER_ID, bot=True)) == "bot"
    assert chat_type(types.Chat(id=1, title="g", photo=None, participants_count=2, date=None, version=1)) == "group"
    chan = types.Channel(id=1, title="c", photo=None, date=None, megagroup=True, forum=True)
    assert chat_type(chan) == "forum"
    chan.forum = False
    assert chat_type(chan) == "supergroup"
    chan.megagroup = False
    assert chat_type(chan) == "channel"


def test_digest_signals_private(owner):
    msgs = [make_message("are you there?", peer=types.PeerUser(OTHER_ID))]
    assert signals_for("user", msgs, owner, set(), 0) == (True, True, ["private", "question_mark"])
    msgs = [make_message("call me", peer=types.PeerUser(OTHER_ID))]
    assert signals_for("user", msgs, owner, set(), 0) == (True, False, ["private"])


def test_digest_signals_group(owner):
    tag = make_message(
        "@owner_name can you check?", entities=[mention_entity("@owner_name can you check?", "@owner_name")]
    )
    tag.sender = make_user(OTHER_ID)
    reply = make_message("done", id=2, reply_to=77)
    chatter = make_message("lol", id=3)
    assert signals_for("supergroup", [tag], owner, set(), 0) == (True, True, ["tag", "question_mark"])
    assert signals_for("supergroup", [reply], owner, {77}, 0) == (True, False, ["reply_to_you"])
    assert signals_for("supergroup", [chatter], owner, set(), 0) == (False, False, [])
    assert signals_for("supergroup", [chatter], owner, set(), 2) == (True, False, ["unread_mentions"])
