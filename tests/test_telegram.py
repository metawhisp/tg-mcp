"""The connection owner: tags, edits, name changes and which account a folder belongs to."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from conftest import OWNER_ID, OWNER_NAME, make_message, make_user, mention_entity
from telethon.tl import types

from tg_mcp.config import ConfigError, load_config
from tg_mcp.store import Store
from tg_mcp.telegram import ChatNotFound, Telegram

TAG = f"@{OWNER_NAME} look"


class Client:
    def __init__(self):
        self.handlers = []
        self.me = make_user(OWNER_ID, username=OWNER_NAME)
        self.connected = False
        self.dialogs = []
        self.entities = {}

    def add_event_handler(self, handler, event):
        self.handlers.append(handler)

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    def is_connected(self):
        return self.connected

    async def is_user_authorized(self):
        return True

    async def get_me(self):
        return self.me

    async def get_dialogs(self, limit=None):
        return self.dialogs

    async def get_entity(self, ref):
        if ref not in self.entities:
            raise ValueError(f"unknown {ref}")
        return self.entities[ref]


@pytest.fixture
async def tg(tmp_path):
    cfg = replace(load_config(tmp_path), api_id=1, api_hash="x")
    tg = Telegram(cfg, Store(cfg.state_db), client=Client())
    await tg.start()
    return tg


def tagged(text=TAG, *, sender=None, **kw):
    entities = [mention_entity(text, f"@{OWNER_NAME}")] if f"@{OWNER_NAME}" in text else None
    message = make_message(text, id=10, entities=entities, **kw)

    async def get_sender():
        if isinstance(sender, Exception):
            raise sender
        return sender or make_user(2000, username="friend")

    async def get_chat():
        return types.Channel(id=77, title="Team", photo=types.ChatPhotoEmpty(), date=None, megagroup=True)

    message.get_sender, message.get_chat = get_sender, get_chat
    return SimpleNamespace(message=message, chat_id=-1000000000077)


async def test_a_folder_refuses_another_account(tg, tmp_path):
    other = Client()
    other.me = make_user(4242, username="other")
    second = Telegram(tg.cfg, Store(tg.cfg.state_db), client=other)
    with pytest.raises(ConfigError, match="--home"):
        await second.start()
    assert not other.connected


async def test_a_tag_survives_a_failed_sender_lookup(tg):
    await tg._on_new_message(tagged(sender=ConnectionError("lost")))
    (row,) = tg.store.mentions()
    assert row["text"] == TAG and row["sender_name"] is None


async def test_editing_a_tagged_message_updates_the_queue(tg):
    await tg._on_new_message(tagged())
    await tg._on_edited_message(tagged(f"@{OWNER_NAME} never mind"))
    assert [r["text"] for r in tg.store.mentions()] == [f"@{OWNER_NAME} never mind"]
    await tg._on_edited_message(tagged("nothing here"))
    assert tg.store.mentions() == []


async def test_a_tag_added_by_an_edit_is_queued(tg):
    await tg._on_edited_message(tagged())
    assert [r["message_id"] for r in tg.store.mentions()] == [10]


async def test_people_waiting_for_a_reply_see_edits(tg):
    queue = tg.subscribe(-1000000000077)
    await tg._on_edited_message(tagged("fixed"))
    assert queue.get_nowait().message == "fixed"


async def test_a_new_username_of_the_owner_counts_at_once(tg):
    tg.client.me = make_user(OWNER_ID, username="brand_new")
    await tg._on_user_name(types.UpdateUserName(user_id=2000, first_name="", last_name="", usernames=[]))
    assert tg.owner.usernames == {OWNER_NAME}  # somebody else's change
    await tg._on_user_name(types.UpdateUserName(user_id=OWNER_ID, first_name="", last_name="", usernames=[]))
    assert tg.owner.usernames == {"brand_new"}


async def test_a_chat_the_account_left_is_not_served_from_memory(tg, monkeypatch):
    left = types.Channel(id=77, title="Team", photo=types.ChatPhotoEmpty(), date=None, megagroup=True)
    tg._entities[-1000000000077] = (-10_000.0, left)  # expired long ago
    with pytest.raises(ChatNotFound):
        await tg.resolve(-1000000000077)


@pytest.mark.parametrize("link", ["https://t.me/c/900/9", "t.me/c/900", "https://t.me/c/900/9?thread=4"])
async def test_private_links_work_for_ids_of_any_length(tg, link):
    group = types.Channel(id=900, title="G", photo=types.ChatPhotoEmpty(), date=None, megagroup=True)
    tg.client.entities[-1000000000900] = group
    assert await tg.resolve(link) is group


async def test_typing_notes_do_not_pile_up(tg):
    for user in range(5000):
        await tg._on_user_update(SimpleNamespace(typing=True, chat_id=1, user_id=user))
    assert len(tg._typing) <= 1000


async def test_an_edit_that_overtakes_its_message_still_withdraws_the_tag(tg):
    """Telethon runs handlers side by side, and the first one waits for the sender's name."""
    asked, answer = asyncio.Event(), asyncio.Event()
    original, edited = tagged(), tagged("never mind")

    async def slow_sender():
        asked.set()
        await answer.wait()
        return make_user(2000)

    original.message.get_sender = slow_sender
    first = asyncio.create_task(tg._on_new_message(original))
    await asked.wait()
    second = asyncio.create_task(tg._on_edited_message(edited))
    await asyncio.sleep(0.05)
    answer.set()
    await asyncio.gather(first, second)
    assert tg.store.mentions() == []
