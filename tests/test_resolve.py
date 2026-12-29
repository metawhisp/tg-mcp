"""Chat references -> chats, against a real Telethon session file (no network)."""

from __future__ import annotations

from dataclasses import replace

import pytest
from conftest import OTHER_ID, OWNER_ID, OWNER_NAME, make_user
from telethon import errors, functions, utils
from telethon.sessions import SQLiteSession
from telethon.tl import types

from tg_mcp.config import load_config
from tg_mcp.mentions import Owner
from tg_mcp.store import Store
from tg_mcp.telegram import ChatNotFound, Telegram

STRANGER_ID = 6666


def person(uid: int, *, first_name: str, username: str | None = None) -> types.User:
    user = make_user(uid, username=username)
    user.first_name = first_name
    return user


class SessionClient:
    """Telethon's own session cache; Telegram's answers come from ``directory``."""

    def __init__(self, path, *, known=(), directory=None, invites=None):
        self.session = SQLiteSession(str(path))
        self.known = {utils.get_peer_id(e): e for e in known}
        self.session.process_entities(list(known))
        self.directory = directory or {}  # username -> entity
        self.invites = invites or {}  # hash -> answer
        self.requests = []

    async def get_input_entity(self, ref):
        try:
            return self.session.get_input_entity(ref)
        except ValueError:
            if isinstance(ref, str) and ref.lstrip("@").lower() in self.directory:
                return utils.get_input_peer(self.directory[ref.lstrip("@").lower()])
            raise

    async def get_entity(self, ref):
        peer_id = ref if isinstance(ref, int) else utils.get_peer_id(ref)
        for entity in (*self.known.values(), *self.directory.values()):
            if utils.get_peer_id(entity) == peer_id:
                return entity
        raise ValueError(f"unknown {ref}")

    async def get_dialogs(self, limit=None):
        return []

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            entity = self.directory.get(request.username)
            if entity is None:
                raise errors.UsernameNotOccupiedError(request)
            users = [entity] if isinstance(entity, types.User) else []
            chats = [] if users else [entity]
            return types.contacts.ResolvedPeer(peer=utils.get_peer(entity), chats=chats, users=users)
        if isinstance(request, functions.messages.CheckChatInviteRequest):
            return self.invites[request.hash]
        raise AssertionError(f"unexpected request {type(request).__name__}")


@pytest.fixture
def telegram(tmp_path):
    def make(**kw):
        cfg = replace(load_config(tmp_path), api_id=1, api_hash="x")
        tg = Telegram(cfg, Store(cfg.state_db), client=SessionClient(tmp_path / "s", **kw))
        tg.me = make_user(OWNER_ID, username=OWNER_NAME)
        tg.owner = Owner.from_user(tg.me)
        return tg

    return make


@pytest.mark.parametrize("ref", ["friend", "@friend", "https://t.me/friend"])
async def test_a_display_name_never_passes_for_a_username(telegram, ref):
    impostor = person(STRANGER_ID, first_name=ref)
    friend = person(OTHER_ID, first_name="Real", username="friend")
    tg = telegram(known=[impostor], directory={"friend": friend})
    assert (await tg.resolve(ref)).id == OTHER_ID


@pytest.mark.parametrize("ref", ["friend", "@friend"])
async def test_an_unused_username_is_not_found_even_if_somebody_is_named_so(telegram, ref):
    tg = telegram(known=[person(STRANGER_ID, first_name=ref)])
    with pytest.raises(ChatNotFound):
        await tg.resolve(ref)


async def test_a_title_is_not_a_chat_reference(telegram):
    tg = telegram(known=[person(STRANGER_ID, first_name="Best Friend")])
    with pytest.raises(ChatNotFound, match="find_chat"):
        await tg.resolve("Best Friend")


async def test_a_known_username_costs_no_lookup(telegram):
    tg = telegram(known=[person(OTHER_ID, first_name="Real", username="friend")])
    assert (await tg.resolve("@Friend")).id == OTHER_ID
    assert tg.client.requests == []


@pytest.mark.parametrize(
    "ref", ["https://t.me/friend/123", "t.me/friend/5/123", "https://t.me/s/friend", "t.me/friend?x=1"]
)
async def test_links_to_public_messages_name_their_chat(telegram, ref):
    tg = telegram(known=[person(OTHER_ID, first_name="Real", username="friend")])
    assert (await tg.resolve(ref)).id == OTHER_ID


async def test_an_invite_link_works_only_for_a_joined_group(telegram):
    group = types.Chat(id=55, title="G", photo=types.ChatPhotoEmpty(), participants_count=1, date=None, version=1)
    peek = types.ChatInvite(title="Other", photo=types.PhotoEmpty(id=0), participants_count=3, color=0)
    tg = telegram(invites={"JOINED": types.ChatInviteAlready(chat=group), "OTHER": peek})
    assert (await tg.resolve("https://t.me/+JOINED")).id == 55
    with pytest.raises(ChatNotFound, match="not a member"):
        await tg.resolve("https://t.me/+OTHER")
