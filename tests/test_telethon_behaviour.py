"""Against the real Telethon client with only the network replaced: these tests are about what the
library does with a request, which a fake client would hide."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from conftest import OTHER_ID, OWNER_ID, make_message, make_user
from telethon import TelegramClient, errors, functions
from telethon.sessions import SQLiteSession
from telethon.tl import types
from test_server import make_app, payload

from tg_mcp import cli, kit
from tg_mcp.config import Access, load_config
from tg_mcp.export import new_job, run_export
from tg_mcp.server import build_server
from tg_mcp.store import Store
from tg_mcp.telegram import ChatNotFound, Telegram

FRIEND = types.PeerUser(OTHER_ID)
START = datetime(2026, 12, 1, tzinfo=UTC)


class Offline(TelegramClient):
    """Answers history and search requests from a list of messages, the way Telegram does."""

    def __init__(self, messages=()):
        super().__init__(None, 1, "x")
        self._mb_entity_cache.set_self_user(OWNER_ID, False, 1)
        self.history = sorted(messages, key=lambda m: -m.id)
        self.requests = []
        self.users = []

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        self.requests.append(request)
        if isinstance(request, functions.users.GetUsersRequest):
            return self.users
        if isinstance(request, functions.channels.GetMessagesRequest):
            wanted = {getattr(i, "id", i) for i in request.id}
            found = [m for m in self.history if m.id in wanted]
        else:
            found = [m for m in self.history if not request.offset_id or m.id < request.offset_id]
            if isinstance(request, functions.messages.SearchRequest):
                found = [m for m in found if request.q in m.message]  # from_id is ignored in private chats
            found = found[: request.limit]
        return types.messages.MessagesSlice(count=len(self.history), messages=found, topics=[], chats=[], users=[])


def private_chat(own_ids, last):
    """A chat with a friend: the given messages are the owner's, all the others the friend's."""
    return [
        make_message(
            f"word {i}",
            id=i,
            peer=FRIEND,
            sender=OWNER_ID if i in own_ids else OTHER_ID,
            out=i in own_ids,
            date=START + timedelta(minutes=i),
        )
        for i in range(1, last + 1)
    ]


@pytest.fixture
def app(tmp_path):
    def make(messages, **by_ref):
        app, tg, _ = make_app(tmp_path, Access.READ)
        tg.client = Offline(messages)
        return app, tg

    return make


async def call(app, tool, **args):
    return payload(await build_server(app).call_tool(tool, args))


async def test_the_owners_messages_are_found_behind_a_page_of_the_other_persons(app):
    """Telegram does not filter a private chat by sender, and Telethon stops at a page without a match."""
    app, tg = app(private_chat({5, 6, 7}, last=250))
    profile = await call(app, "style_profile", chat="@friend")
    assert profile["used"] == 3
    found = await call(app, "search", query="word", chat="@friend", from_me=True, limit=2)
    assert [m["id"] for m in found["messages"]] == [7, 6]
    job = new_job(app.cfg.export_dir, START, None)
    await run_export(tg, job, START, None, ["@friend"], False)
    assert (job.status, job.messages) == ("done", 3)


async def test_an_export_reads_no_further_back_than_asked(app):
    """Also where the owner wrote nothing that could show the date has been passed."""
    app, tg = app(private_chat(set(), last=1000))
    since = START + timedelta(minutes=990)
    job = new_job(app.cfg.export_dir, since, None)
    await run_export(tg, job, since, None, ["@friend"], False)
    assert (job.status, job.messages, len(tg.client.requests)) == ("done", 0, 1)


async def test_a_search_inside_a_topic_searches(app):
    app, tg = app([make_message("lunch at noon", id=1), make_message("release plan", id=2)])
    team = types.Channel(id=77, title="T", photo=types.ChatPhotoEmpty(), date=None, megagroup=True, access_hash=1)
    team.forum = True
    tg.by_ref[-1000000000077] = team
    out = await call(app, "search", query="lunch", chat=-1000000000077, topic_id=9, from_me=True)
    assert [m["id"] for m in out["messages"]] == [1]
    request = next(r for r in tg.client.requests if isinstance(r, functions.messages.SearchRequest))
    assert request.top_msg_id == 9 and isinstance(request.from_id, types.InputPeerSelf)


async def test_an_id_never_means_another_chat_with_the_same_number(tmp_path):
    """Telethon remembers people and channels by bare number, and the numbers overlap."""
    client = Offline()
    client.users = [make_user(12345)]
    client._mb_entity_cache.extend(client.users, [])
    tg = Telegram(load_config(tmp_path), Store(tmp_path / "s.db"), client=client)

    async def no_dialogs(*, force=False):
        return []

    tg.dialogs = no_dialogs
    assert (await tg.resolve(12345)).id == 12345
    with pytest.raises(ChatNotFound):
        await tg.resolve(-1000000012345)


async def test_checking_a_login_leaves_missed_updates_to_the_server(tmp_path, monkeypatch, capsys):
    """Telethon saves its place in the updates on disconnect; with nobody listening they would be lost."""
    cfg = load_config(tmp_path)
    before = types.updates.State(pts=100, qts=1, date=START, seq=1, unread_count=0)
    session = SQLiteSession(str(cfg.session_path.with_suffix("")))
    session.set_update_state(0, before)
    session.close()

    class Client:
        def __init__(self):
            self.session = SQLiteSession(str(cfg.session_path.with_suffix("")))

        async def connect(self):
            pass

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return make_user(OWNER_ID)

        async def disconnect(self):
            after = types.updates.State(pts=900, qts=1, date=START, seq=9, unread_count=0)
            self.session.set_update_state(0, after)
            self.session.set_update_state(77, after)  # a channel it had no place in before
            self.session.close()

    monkeypatch.setattr(cli, "make_client", lambda cfg: Client())
    assert await cli.login(cfg) == 0 and "Already logged in" in capsys.readouterr().out
    states = dict(SQLiteSession(str(cfg.session_path.with_suffix(""))).get_update_states())
    assert list(states) == [0] and states[0].pts == 100


async def test_a_ban_is_not_repeated_once_its_end_is_too_close(monkeypatch):
    """Telethon waits out a rate limit and sends the same request again, by then with an end that
    Telegram takes for "forever"."""
    until = datetime.now(UTC) + timedelta(seconds=65)
    waited = timedelta()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + waited

    async def sleep(seconds):
        nonlocal waited
        waited += timedelta(seconds=seconds)

    sent = []

    class Sender:
        def send(self, request, ordered=False):
            sent.append(bytes(request))
            answer = asyncio.get_running_loop().create_future()
            answer.set_exception(errors.FloodWaitError(request, capture=45))
            return answer

    monkeypatch.setattr(kit, "datetime", Clock)
    monkeypatch.setattr("telethon.client.users.asyncio.sleep", sleep)
    where, who = types.InputPeerChannel(1, 1), types.InputPeerUser(OTHER_ID, 1)
    ban = functions.channels.EditBannedRequest(where, who, types.ChatBannedRights(until, view_messages=True))
    with pytest.raises(kit.TooClose):
        await TelegramClient(None, 1, "x")._call(Sender(), kit.timed(ban))
    assert len(sent) == 1 and waited == timedelta(seconds=45)
