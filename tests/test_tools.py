"""Behaviour of single tools, called the way an MCP client calls them."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import OTHER_ID, OWNER_ID, make_message, make_user
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from telethon import errors, functions, utils
from telethon.tl import types
from test_server import journal, make_app, payload

from tg_mcp import kit as kit_module
from tg_mcp import server as server_module
from tg_mcp.config import Access
from tg_mcp.server import build_server
from tg_mcp.telegram import FLOOD_SLEEP_S

TEAM = -1000000000077
FORUM = -1000000000078


def supergroup(channel_id=77, **kw):
    return types.Channel(
        id=channel_id, title="Team", photo=types.ChatPhotoEmpty(), date=None, megagroup=True, access_hash=1, **kw
    )


def in_topic(message, topic):
    message.reply_to = types.MessageReplyHeader(reply_to_msg_id=topic, forum_topic=True)
    return message


@pytest.fixture
def app_with(tmp_path):
    def make(level=Access.READ, send_to=("*",), **kw):
        app, tg, store = make_app(tmp_path, level, send_to=send_to, **kw)
        tg.by_ref[TEAM] = supergroup()
        tg.by_ref[FORUM] = supergroup(78, forum=True)
        return app, tg, store

    return make


async def call(app, tool, **args):
    return payload(await build_server(app).call_tool(tool, args))


# ---------------------------------------------------------------- login codes


def service_message(mid=1):
    user = make_user(777000)
    message = make_message("Login code: 12345", id=mid, peer=types.PeerUser(777000), sender=777000)
    return user, message


async def test_login_codes_never_reach_the_client(app_with):
    app, tg, _ = app_with()
    user, message = service_message()
    message.entities = [types.MessageEntityTextUrl(offset=0, length=5, url="https://t.me/login/12345")]
    tg.by_ref[777000] = user
    tg.client.messages[1] = message

    async def history(entity, ids=None, **kw):
        return message if ids else [message]

    tg.client.get_messages = history
    out = await call(app, "read_messages", chat=777000)
    assert out["messages"][0]["id"] == 1 and "12345" not in str(out) and "hidden" in out["messages"][0]["text"]
    # Finding or not finding the message by a guessed code would give the code away as well.
    assert (await call(app, "search", query="12345", chat=777000))["messages"] == []
    assert "12345" not in str(await call(app, "wait_for_reply", chat=777000, after_id=0, settle=1))
    with pytest.raises(ToolError, match="login code"):
        await call(app, "view_media", chat=777000, message_id=1)


# ---------------------------------------------------------------- waiting for a reply


async def test_replies_are_read_forwards_so_none_is_skipped(app_with):
    app, tg, _ = app_with()
    for i in range(101, 302):
        tg.client.messages[i] = make_message("noise", id=i, sender=3000)
    tg.client.messages[101] = make_message("first", id=101)
    tg.client.messages[301] = make_message("second", id=301)
    out = await call(app, "wait_for_reply", chat=TEAM, after_id=100, from_user="@friend", settle=1)
    assert [m["id"] for m in out["messages"]] == [101, 301] and out["next_after_id"] == 301


async def test_a_long_backlog_comes_in_parts(app_with, monkeypatch):
    monkeypatch.setattr(server_module, "MAX_SCAN", 50)
    app, tg, _ = app_with()
    for i in range(101, 200):
        tg.client.messages[i] = make_message("noise", id=i, sender=3000)
    tg.client.messages[160] = make_message("answer", id=160)
    first = await call(app, "wait_for_reply", chat=TEAM, after_id=100, from_user="@friend", timeout=60, settle=1)
    assert first["messages"] == [] and first["more"] is True and first["next_after_id"] == 150
    second = await call(app, "wait_for_reply", chat=TEAM, after_id=150, from_user="@friend", settle=1)
    assert [m["id"] for m in second["messages"]] == [160]


async def test_joining_a_group_is_not_a_reply(app_with):
    app, tg, _ = app_with()
    tg.client.messages[101] = types.MessageService(
        id=101,
        peer_id=types.PeerChannel(77),
        date=datetime(2026, 12, 1, tzinfo=UTC),
        action=types.MessageActionChatJoinedByLink(inviter_id=1),
        from_id=types.PeerUser(OTHER_ID),
    )
    out = await call(app, "wait_for_reply", chat=TEAM, after_id=100, from_user="@friend", timeout=1, settle=1)
    assert out["messages"] == [] and out["timed_out"] is True


async def test_replies_can_be_limited_to_a_forum_topic(app_with):
    app, tg, _ = app_with()
    tg.client.messages[101] = in_topic(make_message("elsewhere", id=101, peer=types.PeerChannel(78)), 7)
    tg.client.messages[102] = in_topic(make_message("here", id=102, peer=types.PeerChannel(78)), 9)
    out = await call(app, "wait_for_reply", chat=FORUM, after_id=100, topic_id=9, settle=1)
    assert [m["text"] for m in out["messages"]] == ["here"] and tg.client.iterated["reply_to"] == 9


# ---------------------------------------------------------------- answers a client can hold


async def test_a_huge_answer_is_cut_and_says_how_to_go_on(app_with):
    app, tg, _ = app_with()
    many = [make_message("я" * 4000, id=i) for i in range(100, 0, -1)]

    async def history(entity, ids=None, **kw):
        return many

    tg.client.get_messages = history
    out = await call(app, "read_messages", chat=TEAM, limit=100)
    assert len(str(out)) < 50_000
    ids = [m["id"] for m in out["messages"]]
    assert ids[-1] == 100 and ids == sorted(ids)  # the newest stay
    assert out["left_out"] == 100 - len(ids) and str(ids[0]) in out["continue_with"]
    after = await call(app, "read_messages", chat=TEAM, limit=100, mode="after", message_id=0)
    assert after["messages"][0]["id"] == 1 and str(after["messages"][-1]["id"]) in after["continue_with"]


async def test_a_long_tag_queue_is_cut_at_the_cursor(app_with):
    app, _, store = app_with()
    for i in range(1, 60):
        store.add_mention({"chat_id": -1, "message_id": i, "date": "2026-12-01T00:00:00Z", "text": "я" * 4000})
    out = await call(app, "wait_for_mentions", timeout=0, limit=200)
    assert len(str(out)) < 50_000 and out["pending_total"] == 59
    assert out["last_queue_id"] == out["mentions"][-1]["queue_id"] < 59


# ---------------------------------------------------------------- chats


async def test_list_chats_filters_by_type_and_date(app_with):
    app, tg, _ = app_with()

    def dialog(entity, day, unread=0):
        return SimpleNamespace(
            entity=entity,
            name="x",
            date=datetime(2026, 12, day, tzinfo=UTC),
            unread_count=unread,
            archived=False,
            dialog=SimpleNamespace(notify_settings=None),
        )

    news = types.Channel(id=9, title="News", photo=types.ChatPhotoEmpty(), date=None, broadcast=True, username="news")
    old = types.Channel(id=8, title="Old", photo=types.ChatPhotoEmpty(), date=None, broadcast=True)
    tg.dialog_list = [dialog(old, 1), dialog(news, 20, unread=3), dialog(supergroup(), 21)]
    out = await call(app, "list_chats", types=["channel"], active_since="2026-12-10")
    assert [(c["title"], c["unread"]) for c in out["chats"]] == [("News", 3)] and out["total"] == 1
    everything = await call(app, "list_chats", limit=2)
    assert [c["title"] for c in everything["chats"]] == ["Team", "News"]  # the most recent first
    assert everything["total"] == 3 and everything["next_offset"] == 2
    assert [c["title"] for c in (await call(app, "list_chats", limit=2, offset=2))["chats"]] == ["Old"]


# ---------------------------------------------------------------- writing


async def test_a_topic_and_a_reply_to_another_topic_do_not_mix(app_with):
    app, tg, _ = app_with(Access.SEND)
    tg.client.messages[50] = in_topic(make_message("q", id=50, peer=types.PeerChannel(78)), 7)
    with pytest.raises(ToolError, match="topic 7"):
        await call(app, "send_message", chat=FORUM, text="hi", reply_to=50, topic_id=9)
    assert tg.client.sent == []
    await call(app, "send_message", chat=FORUM, text="hi", reply_to=50, topic_id=7)
    assert tg.client.sent[0][2]["reply_to"] == 50


async def test_a_schedule_needs_a_time_zone(app_with):
    app, tg, _ = app_with(Access.SEND)
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    with pytest.raises(ToolError, match="time zone"):
        await call(app, "schedule_message", chat="me", text="hi", send_at=tomorrow.replace(tzinfo=None).isoformat())
    await call(app, "schedule_message", chat="me", text="hi", send_at=tomorrow.isoformat())
    assert len(tg.client.sent) == 1


async def test_a_supergroup_message_cannot_be_deleted_only_for_oneself(app_with):
    app, tg, _ = app_with(Access.MANAGE)
    tg.client.messages[8] = make_message("mine", id=8, out=True, sender=OWNER_ID)
    with pytest.raises(ToolError, match="for everyone"):
        await call(app, "delete_message", chat=TEAM, message_ids=[8], for_everyone=False)
    assert tg.client.sent == []
    out = await call(app, "delete_message", chat=TEAM, message_ids=[8])
    assert out["deleted"] == [8] and "mine" not in str(out)
    assert journal(app)[-1]["texts"] == ["mine"]  # kept where the owner can find it


async def test_a_refused_draft_is_not_reported_as_saved(app_with):
    app, tg, _ = app_with(Access.DRAFT)
    tg.client.answers[functions.messages.SaveDraftRequest] = False
    with pytest.raises(ToolError, match="Telegram changed nothing"):
        await call(app, "save_draft", chat="@friend", text="hi")
    assert journal(app)[-1]["ok"] is False


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("send_file", {"chat": "me", "path": "/etc/hosts"}),
        ("send_message", {"chat": "me", "text": " "}),
        ("send_message", {"chat": "@nobody", "text": "hi"}),
    ],
)
async def test_calls_refused_before_telegram_are_journaled_too(app_with, tool, args):
    app, _, _ = app_with(Access.SEND)
    with pytest.raises(ToolError):
        await call(app, tool, **args)
    (entry,) = journal(app)
    assert entry["tool"] == tool and entry["ok"] is False and entry["refused"]


async def test_a_rate_limit_while_checking_send_to_says_to_wait(app_with):
    app, tg, _ = app_with(Access.SEND, send_to=("@busy",))
    real = tg.resolve_id

    async def resolve_id(ref):
        if ref == "@busy":
            raise errors.FloodWaitError(request=None, capture=30)
        return await real(ref)

    tg.resolve_id = resolve_id
    with pytest.raises(ToolError, match="retry in 30 s"):
        await call(app, "send_message", chat="@friend", text="hi")


# ---------------------------------------------------------------- hints for clients


async def test_annotations_tell_the_truth(app_with):
    app, _, _ = app_with(Access.MANAGE, groups=True)
    hints = {t.name: t.annotations for t in await build_server(app).list_tools()}
    for name in ("download_file", "export_messages"):
        assert not hints[name].read_only_hint and not hints[name].idempotent_hint, name
    for name in ("save_draft", "react", "edit_message", "delete_message", "set_admin"):
        assert hints[name].destructive_hint and hints[name].open_world_hint, name
    assert hints["read_messages"].read_only_hint


# ---------------------------------------------------------------- export


class Exporting:
    """iter_messages that hangs until released."""

    def __init__(self):
        self.release = asyncio.Event()

    async def iter_messages(self, entity, **kw):
        await self.release.wait()
        yield make_message("mine", id=1, out=True, sender=OWNER_ID)


async def test_exporting_no_chats_does_not_export_all_of_them(app_with):
    app, _, _ = app_with()
    with pytest.raises(ToolError, match="empty"):
        await call(app, "export_messages", since="2026-01-01", chats=[])


async def test_one_export_at_a_time_and_no_leftovers_after_a_stop(app_with):
    app, tg, _ = app_with()
    tg.client.iter_messages = Exporting().iter_messages
    job = (await call(app, "export_messages", since="2026-01-01", chats=["@friend"]))["job"]
    await asyncio.sleep(0.05)
    with pytest.raises(ToolError, match="already running"):
        await call(app, "export_messages", since="2026-01-01", chats=["@friend"])
    await app.close()
    assert app.exports[job["id"]].status == "cancelled"
    assert list(app.cfg.export_dir.iterdir()) == []


async def test_a_chat_named_twice_is_exported_once(app_with):
    app, tg, _ = app_with()
    source = Exporting()
    source.release.set()
    tg.client.iter_messages = source.iter_messages
    job = (await call(app, "export_messages", since="2026-01-01", chats=["@friend", OTHER_ID]))["job"]
    await asyncio.gather(*app.export_tasks)
    assert app.exports[job["id"]].chats_total == 1 and app.exports[job["id"]].messages == 1
    assert utils.get_peer_id(tg.by_ref["@friend"]) == OTHER_ID


async def exported(app, **args):
    job = (await call(app, "export_messages", since="2026-01-01", **args))["job"]
    await asyncio.gather(*app.export_tasks)
    done = app.exports[job["id"]]
    assert done.status == "done", done.error
    return done.path, [json.loads(line) for line in Path(done.path).read_text().splitlines()]


async def test_a_whole_chat_can_be_exported_with_who_said_what(app_with):
    app, tg, _ = app_with()

    async def history(entity, *, from_user=None, offset_date=None):
        assert from_user is None, "everybody, not one sender"
        yield make_message("yours", id=2, out=False, sender=OTHER_ID)
        yield make_message("mine", id=1, out=True, sender=OWNER_ID)

    tg.client.iter_messages = history
    path, lines = await exported(app, chats=["@friend"], everybody=True)
    assert [(x["id"], x["out"], x["sender"]["id"], x["text"]) for x in lines] == [
        (2, False, OTHER_ID, "yours"),
        (1, True, OWNER_ID, "mine"),
    ]
    assert Path(path).name.startswith("messages_") and Path(path).stat().st_mode & 0o777 == 0o600
    path, lines = await exported(app, chats=["@friend"])
    assert [x["text"] for x in lines] == ["mine"] and Path(path).name.startswith("my_messages_")


async def test_everybody_needs_named_chats_and_never_the_chat_with_the_login_codes(app_with):
    app, tg, _ = app_with()
    with pytest.raises(ToolError, match="name the chats"):
        await call(app, "export_messages", since="2026-01-01", everybody=True)

    async def codes(entity, **kw):
        yield make_message("Login code: 12345", id=1, out=False, peer=types.PeerUser(777000), sender=777000)

    tg.client.iter_messages = codes
    _, lines = await exported(app, chats=["@friend"], everybody=True)
    assert lines == [], "a login code must not reach a file either"


# ---------------------------------------------------------------- long waits


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("wait_for_mentions", {"timeout": 0.3}),
        ("wait_for_reply", {"chat": "@friend", "after_id": 0, "timeout": 1}),
        ("transcribe_voice", {"chat": "@friend", "message_id": 1}),
    ],
)
async def test_a_waiting_call_keeps_telling_the_client_it_is_alive(app_with, monkeypatch, tool, args):
    """Claude Code drops an HTTP call after five minutes without an answer or progress."""
    monkeypatch.setattr(kit_module, "HEARTBEAT_S", 0.05)
    app, tg, _ = app_with()
    tg.client.messages[1] = make_message("voice", id=1, out=True)

    async def slow(client, chat_id, message):
        await asyncio.sleep(0.3)
        return {}

    app.transcriber.transcribe = slow
    seen = []

    async def progress(done, total, message):
        seen.append(done)

    async with Client(build_server(app)) as client:
        await client.call_tool(tool, args, progress_callback=progress)
    assert len(seen) >= 3 and seen == sorted(set(seen))


# ---------------------------------------------------------------- second review


async def test_a_history_of_exactly_one_part_has_no_more(app_with, monkeypatch):
    monkeypatch.setattr(server_module, "MAX_SCAN", 3)
    app, tg, _ = app_with()
    for i in (101, 102, 103):
        tg.client.messages[i] = make_message("hi", id=i)
    out = await call(app, "wait_for_reply", chat=TEAM, after_id=100, from_user="@friend", settle=1)
    assert out["more"] is False and out["next_after_id"] == 103


async def test_a_sent_message_without_an_id_is_not_called_a_failure(app_with):
    app, tg, _ = app_with(Access.SEND)

    async def unmapped(*args, **kw):
        return None  # Telethon could not match Telegram's answer to the request

    tg.client.send_message = unmapped
    out = await call(app, "send_message", chat="me", text="hi")
    assert out["message_id"] is None and "do not send it again" in out["note"]
    assert journal(app)[-1]["ok"] is True


async def test_a_schedule_leaves_room_for_telegrams_rate_limit(app_with):
    """Telethon may sit out a short rate limit first; a time less than 10 s away is sent at once."""
    app, tg, _ = app_with(Access.SEND)
    soon = datetime.now(UTC) + timedelta(seconds=FLOOD_SLEEP_S + 5)
    with pytest.raises(ToolError, match="in the future"):
        await call(app, "schedule_message", chat="me", text="hi", send_at=soon.isoformat())
    assert tg.client.sent == []


@pytest.mark.parametrize(
    ("tool", "args"), [("delete_message", {"message_ids": [8]}), ("edit_message", {"message_id": 8, "text": "b"})]
)
async def test_the_old_text_is_in_the_journal_before_it_is_gone(app_with, tool, args):
    app, tg, _ = app_with(Access.MANAGE)
    tg.client.messages[8] = make_message("mine", id=8, out=True, sender=OWNER_ID)
    at_that_moment = []

    async def act(*a, **kw):
        at_that_moment.append(app.cfg.audit_path.read_text())

    tg.client.delete_messages = tg.client.edit_message = act
    await call(app, tool, chat=TEAM, **args)
    assert "mine" in at_that_moment[0]


async def test_a_schedule_that_telegram_sent_at_once_says_so(app_with):
    app, tg, _ = app_with(Access.SEND)

    async def at_once(*args, **kw):
        return SimpleNamespace(id=7, date=datetime.now(UTC))

    tg.client.send_message = at_once
    later = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    out = await call(app, "schedule_message", chat="me", text="hi", send_at=later)
    assert "scheduled_message_id" not in out and out["message_id"] == 7 and "at once" in out["note"]


async def test_searching_all_chats_does_not_tell_that_a_guessed_login_code_exists(tmp_path):
    """A hidden match used to shorten the page, and that answered "is this the code?"."""
    app, tg, _ = make_app(tmp_path, Access.READ)
    code = make_message("Login code: 12345", id=3, peer=types.PeerUser(777000), sender=777000)
    plain = [make_message("12345", id=i, peer=types.PeerUser(OTHER_ID)) for i in (2, 1)]

    async def iter_messages(entity, *, search, limit=None, **kw):
        assert entity is None and search == "12345"
        for m in [code, *plain][:limit]:
            m._chat = None
            yield m

    tg.client.iter_messages = iter_messages
    found = (await call(app, "search", query="12345", limit=2))["messages"]
    assert [m["id"] for m in found] == [2, 1]
