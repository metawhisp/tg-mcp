from __future__ import annotations

import os
import stat

from tg_mcp.store import Store


def record(mid: int, chat: int = -100777, **kw):
    base = {
        "chat_id": chat,
        "message_id": mid,
        "topic_id": None,
        "chat_title": "Team",
        "chat_type": "supergroup",
        "sender_id": 2000,
        "sender_name": "Someone",
        "sender_username": "someone",
        "date": "2026-12-01T12:00:00Z",
        "text": "@owner_name ping",
        "reply_to": None,
        "forwarded": False,
    }
    base.update(kw)
    return base


def test_queue_dedupes_and_keeps_order(tmp_path):
    store = Store(tmp_path / "state.db")
    a = store.add_mention(record(10))
    b = store.add_mention(record(11))
    assert store.add_mention(record(10)) is None  # same chat + message again (edit, catch-up replay)
    assert (a, b) == (1, 2)
    rows = store.mentions()
    assert [r["message_id"] for r in rows] == [10, 11]
    assert rows[0]["queue_id"] == 1 and rows[0]["forwarded"] is False


def test_ack_by_ids_and_up_to(tmp_path):
    store = Store(tmp_path / "state.db")
    for mid in (1, 2, 3, 4):
        store.add_mention(record(mid))
    assert store.ack(ids=[2]) == 1
    assert [r["queue_id"] for r in store.mentions()] == [1, 3, 4]
    assert store.ack(up_to=3) == 2
    assert [r["queue_id"] for r in store.mentions()] == [4]
    assert store.pending_count() == 1
    assert len(store.mentions(include_acked=True)) == 4
    assert [r["queue_id"] for r in store.mentions(after_id=3, include_acked=True)] == [4]


def test_queue_survives_reopen_and_file_is_private(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    store.add_mention(record(5))
    store.close()
    again = Store(path)
    assert [r["message_id"] for r in again.mentions()] == [5]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_transcript_cache(tmp_path):
    store = Store(tmp_path / "state.db")
    assert store.get_transcript(1, 2, "m") is None
    store.put_transcript(1, 2, "m", "hello", "en", 3.0)
    got = store.get_transcript(1, 2, "m")
    assert got["text"] == "hello" and got["language"] == "en"
    assert store.get_transcript(1, 2, "other-model") is None


def test_a_folder_belongs_to_the_first_account_that_uses_it(tmp_path):
    store = Store(tmp_path / "state.db")
    assert store.claim(1000) == 1000
    store.close()
    again = Store(tmp_path / "state.db")
    assert again.claim(1000) == 1000
    assert again.claim(2000) == 1000  # the caller compares and refuses
    assert again.owner() == 1000


def test_an_edited_tag_is_updated_until_it_is_handled(tmp_path):
    store = Store(tmp_path / "state.db")
    store.add_mention(record(10))
    assert store.update_mention(-100777, 10, "@owner_name never mind")
    assert store.mentions()[0]["text"] == "@owner_name never mind"
    assert not store.update_mention(-100777, 99, "x")
    store.ack(up_to=100)
    assert not store.update_mention(-100777, 10, "later")


def test_a_removed_tag_leaves_the_queue_unless_handled(tmp_path):
    store = Store(tmp_path / "state.db")
    store.add_mention(record(10))
    store.add_mention(record(11))
    store.ack(ids=[2])
    assert store.withdraw_mention(-100777, 10) and not store.withdraw_mention(-100777, 11)
    assert [r["message_id"] for r in store.mentions(include_acked=True)] == [11]
