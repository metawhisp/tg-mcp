from __future__ import annotations

import asyncio
import inspect
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from conftest import OTHER_ID, OWNER_ID, OWNER_NAME, make_message, make_user
from mcp.server.mcpserver.exceptions import ToolError
from telethon import functions, utils
from telethon.tl import types

from tg_mcp.config import Access, load_config
from tg_mcp.mentions import Owner
from tg_mcp.serialize import chat_type
from tg_mcp.server import App, build_server
from tg_mcp.store import Store
from tg_mcp.telegram import ChatNotFound

READ_TOOLS = {
    "channel_radar",
    "check_draft",
    "open_loops",
    "close_loop",
    "dossier",
    "message_details",
    "list_members",
    "chat_stats",
    "get_me",
    "find_chat",
    "list_chats",
    "get_chat",
    "read_messages",
    "search",
    "list_topics",
    "download_file",
    "wait_for_mentions",
    "ack_mentions",
    "wait_for_reply",
    "unread_digest",
    "transcribe_voice",
    "view_media",
    "style_profile",
    "export_messages",
    "status",
    "find_action",
    "describe_action",
    "read_action",
}
DRAFT_TOOLS = {"save_draft", "run_action"}
SEND_TOOLS = {
    "send_message",
    "send_after_yes",
    "send_file",
    "react",
    "schedule_message",
    "forward_messages",
    "mark_read",
}
MANAGE_TOOLS = {"edit_message", "delete_message"}
FULL_TOOLS = {"set_chat_state"}


class FakeClient:
    def __init__(self):
        self.sent = []
        self.messages: dict[int, types.Message] = {}
        self.requests = []
        self.answers: dict[type, object] = {}  # request class -> result, or a callable(request)

    async def send_message(self, entity, text, **kw):
        self.sent.append((utils.get_peer_id(entity), text, kw))
        return SimpleNamespace(id=500 + len(self.sent), date=None)

    async def send_file(self, entity, path, **kw):
        self.sent.append((utils.get_peer_id(entity), path, kw))
        return SimpleNamespace(id=500 + len(self.sent), date=None)

    async def get_messages(self, entity, ids=None, **kw):
        if isinstance(ids, list):
            return [self.messages.get(i) for i in ids]
        return self.messages.get(ids)

    async def iter_messages(self, entity, *, limit=None, min_id=0, reverse=False, **kw):
        assert reverse, "history after a cursor is read forwards"
        self.iterated = {"limit": limit, "min_id": min_id, **kw}
        found = sorted(i for i in self.messages if i > min_id)
        for i in found[:limit]:
            yield self.messages[i]

    async def delete_messages(self, entity, ids, revoke=True):
        self.sent.append(("delete", ids, revoke))

    async def edit_message(self, entity, msg, text, **kw):
        self.sent.append(("edit", msg, text))

    async def __call__(self, request):
        if rights := getattr(request, "banned_rights", None):
            bytes(rights)  # as Telethon does before it sends
        self.requests.append(request)
        answer = self.answers.get(type(request), True)
        answer = answer(request) if callable(answer) else answer
        return await answer if inspect.isawaitable(answer) else answer


class FakeTG:
    def __init__(self, store):
        self.me = make_user(OWNER_ID, username=OWNER_NAME)
        self.owner = Owner.from_user(self.me)
        self.store = store
        self.client = FakeClient()
        self.mentions_changed = asyncio.Condition()
        friend = make_user(OTHER_ID, username="friend")
        self.queues = []
        self.dialog_list = []
        self.by_ref = {"me": self.me, OWNER_ID: self.me, "@friend": friend, OTHER_ID: friend}

    async def resolve(self, ref):
        key = int(ref) if isinstance(ref, str) and ref.lstrip("-").isdigit() else ref
        if key not in self.by_ref:
            raise ChatNotFound(f"no chat {ref!r}")
        return self.by_ref[key]

    async def dialogs(self, *, force=False):
        return self.dialog_list

    def subscribe(self, chat_id):
        self.queues.append(asyncio.Queue())
        return self.queues[-1]

    def unsubscribe(self, chat_id, queue):
        self.queues.remove(queue)

    def typing_recent(self, chat_id, user_id):
        return False

    async def resolve_id(self, ref):
        return utils.get_peer_id(await self.resolve(ref))

    def chat_type(self, entity):
        return chat_type(entity, self.me.id)

    def status(self):
        return {"connected": True}


def make_app(tmp_path, level: Access, send_to=("me",), **settings):
    cfg = replace(load_config(tmp_path), access=level, send_to=send_to, **settings)
    store = Store(cfg.state_db)
    tg = FakeTG(store)
    return App(cfg, store, tg, "test"), tg, store


def payload(result):
    return json.loads(result.content[0].text)


def journal(app):
    """The journal as one entry per operation: the outcome merged over the attempt."""
    entries: dict[str, dict] = {}
    for n, line in enumerate(app.cfg.audit_path.read_text().splitlines()):
        record = json.loads(line)
        entries.setdefault(record.get("op", n), {}).update(record)
    return list(entries.values())


@pytest.mark.parametrize(
    ("level", "expected"),
    [
        (Access.READ, READ_TOOLS),
        (Access.DRAFT, READ_TOOLS | DRAFT_TOOLS),
        (Access.SEND, READ_TOOLS | DRAFT_TOOLS | SEND_TOOLS),
        (Access.MANAGE, READ_TOOLS | DRAFT_TOOLS | SEND_TOOLS | MANAGE_TOOLS),
        (Access.FULL, READ_TOOLS | DRAFT_TOOLS | SEND_TOOLS | MANAGE_TOOLS | FULL_TOOLS),
    ],
)
async def test_tools_registered_by_access_level(tmp_path, level, expected):
    app, _, _ = make_app(tmp_path, level)
    names = {t.name for t in await build_server(app).list_tools()}
    assert names == expected


async def test_send_outside_send_list_is_refused_and_journaled(tmp_path):
    app, tg, _ = make_app(tmp_path, Access.SEND, send_to=("me",))
    server = build_server(app)
    with pytest.raises(ToolError, match=r"not in access\.send_to"):
        await server.call_tool("send_message", {"chat": "@friend", "text": "hi"})
    assert tg.client.sent == []
    line = journal(app)[-1]
    assert line["ok"] is False and line["chat_id"] == OTHER_ID and "send_to" in line["refused"]


async def test_send_to_saved_messages_returns_message_id(tmp_path):
    app, tg, _ = make_app(tmp_path, Access.SEND, send_to=("me",))
    server = build_server(app)
    out = payload(await server.call_tool("send_message", {"chat": "me", "text": "test", "silent": True}))
    assert out == {"chat_id": OWNER_ID, "message_id": 501, "date": None}
    chat_id, text, kw = tg.client.sent[0]
    assert (chat_id, text, kw["parse_mode"], kw["silent"]) == (OWNER_ID, "test", None, True)
    line = journal(app)[-1]
    assert line["ok"] is True and line["text"] == "test" and line["result"]["message_id"] == 501


async def test_send_rejects_overlong_text(tmp_path):
    app, tg, _ = make_app(tmp_path, Access.SEND)
    with pytest.raises(ToolError, match="Split it"):
        await build_server(app).call_tool("send_message", {"chat": "me", "text": "x" * 5000})
    assert tg.client.sent == []


async def test_edit_refuses_someone_elses_message(tmp_path):
    app, tg, _ = make_app(tmp_path, Access.MANAGE, send_to=("*",))
    tg.client.messages[7] = make_message("theirs", id=7, out=False)
    with pytest.raises(ToolError, match="own messages"):
        await build_server(app).call_tool("edit_message", {"chat": "@friend", "message_id": 7, "text": "x"})
    tg.client.messages[8] = make_message("mine", id=8, out=True, sender=OWNER_ID)
    out = payload(await build_server(app).call_tool("edit_message", {"chat": "@friend", "message_id": 8, "text": "y"}))
    assert out["old_text"] == "mine" and tg.client.sent[-1] == ("edit", 8, "y")


async def test_save_draft_needs_no_send_list_and_sends_nothing(tmp_path):
    app, tg, _ = make_app(tmp_path, Access.DRAFT, send_to=())
    out = payload(await build_server(app).call_tool("save_draft", {"chat": "@friend", "text": "draft", "reply_to": 5}))
    assert out["saved"] is True and tg.client.sent == []
    req = tg.client.requests[-1]
    assert isinstance(req, functions.messages.SaveDraftRequest)
    assert req.message == "draft" and req.reply_to.reply_to_msg_id == 5


async def test_wait_for_mentions_returns_pending_then_waits_for_new(tmp_path):
    app, tg, store = make_app(tmp_path, Access.READ)
    server = build_server(app)
    store.add_mention({"chat_id": -1001, "message_id": 1, "date": "2026-12-01T00:00:00Z", "text": "@owner_name"})
    first = payload(await server.call_tool("wait_for_mentions", {"timeout": 0}))
    assert [m["message_id"] for m in first["mentions"]] == [1] and first["pending_total"] == 1

    # Pending entries come back until acknowledged.
    again = payload(await server.call_tool("wait_for_mentions", {"timeout": 0}))
    assert [m["queue_id"] for m in again["mentions"]] == [1]
    assert payload(await server.call_tool("ack_mentions", {"up_to": first["last_queue_id"]}))["acknowledged"] == 1

    async def add_later():
        await asyncio.sleep(0.2)
        store.add_mention({"chat_id": -1001, "message_id": 2, "date": "2026-12-01T00:00:00Z", "text": "@owner_name"})
        async with tg.mentions_changed:
            tg.mentions_changed.notify_all()

    task = asyncio.create_task(add_later())
    woke = payload(await server.call_tool("wait_for_mentions", {"timeout": 5}))
    await task
    assert [m["message_id"] for m in woke["mentions"]] == [2] and not woke["timed_out"]


async def test_wait_for_mentions_times_out_empty(tmp_path):
    app, _, _ = make_app(tmp_path, Access.READ)
    out = payload(await build_server(app).call_tool("wait_for_mentions", {"timeout": 0.2}))
    assert out["mentions"] == [] and out["timed_out"] is True


async def test_unknown_chat_is_a_readable_error(tmp_path):
    app, _, _ = make_app(tmp_path, Access.READ)
    with pytest.raises(ToolError, match="no chat"):
        await build_server(app).call_tool("get_chat", {"chat": "@nobody"})


async def test_a_call_the_client_gave_up_on_is_journaled(tmp_path):
    """The request may have reached Telegram, so the journal must not stay silent."""
    app, tg, _ = make_app(tmp_path, Access.SEND)
    started = asyncio.Event()

    async def never(*args, **kw):
        started.set()
        await asyncio.sleep(60)

    tg.client.send_message = never
    call = asyncio.create_task(build_server(app).call_tool("send_message", {"chat": "me", "text": "hi"}))
    await started.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    line = journal(app)[-1]
    assert line["ok"] is False and "outcome unknown" in line["error"] and line["text"] == "hi"
