"""The convenience tools: each does its one Telegram action, and every one that changes something
keeps to the access level, the send list and the journal."""

from __future__ import annotations

import asyncio
import copy
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import OTHER_ID, OWNER_ID, make_message, make_user
from mcp.server.mcpserver.exceptions import ToolError
from telethon import errors, functions, utils
from telethon.tl import types
from test_server import FakeClient, journal, make_app, payload

from tg_mcp import catalog, kit, video
from tg_mcp.config import Access
from tg_mcp.server import build_server

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
FORUM = types.Channel(
    id=78, title="Forum", photo=None, date=None, access_hash=6, megagroup=True, forum=True, default_banned_rights=None
)
NEWS = types.Channel(id=77, title="News", photo=None, date=None, access_hash=5, broadcast=True, username="news")
BASIC = types.Chat(id=55, title="Old group", photo=None, participants_count=3, date=None, version=1)
FORUM_ID, NEWS_ID, BASIC_ID = (utils.get_peer_id(e) for e in (FORUM, NEWS, BASIC))
FRIEND = make_user(OTHER_ID, username="friend")
STICKER = types.Document(
    id=9,
    access_hash=1,
    file_reference=b"r",
    date=NOW,
    mime_type="image/webp",
    size=1,
    dc_id=1,
    attributes=[types.DocumentAttributeSticker("🔥", types.InputStickerSetID(3, 4))],
)
SET = types.messages.StickerSet(
    set=types.StickerSet(id=3, access_hash=4, title="Fire", short_name="fire", count=1, hash=0),
    packs=[],
    keywords=[],
    documents=[STICKER],
)


def text(value):
    return types.TextWithEntities(value, [])


def poll_message(mid=7, **kw):
    poll = types.Poll(
        id=1,
        question=text("Tea?"),
        answers=[types.PollAnswer(text("yes"), b"a"), types.PollAnswer(text("no"), b"b")],
        hash=0,
        **kw,
    )
    votes = [types.PollAnswerVoters(b"a", chosen=True, voters=3), types.PollAnswerVoters(b"b", voters=1)]
    message = make_message("", id=mid, peer=types.PeerUser(OTHER_ID))
    message.media = types.MessageMediaPoll(poll, types.PollResults(results=votes, total_voters=4))
    return message


def button_message(*buttons, mid=8):
    message = make_message("menu", id=mid, peer=types.PeerUser(OTHER_ID))
    message.reply_markup = SimpleNamespace(rows=[SimpleNamespace(buttons=list(buttons))])
    return message


def updates(*found):
    return types.Updates(list(found), [], [], NOW, 0)


def inline(label, kind):
    return types.KeyboardInlineButton(label, kind)


class Client(FakeClient):
    """Answers of the kind Telegram gives, for the calls these tools make."""

    def __init__(self):
        super().__init__()
        self.uploaded = []
        self.drafts = []
        self.history = []
        self.read = []
        scheduled = make_message("later", id=3, peer=types.PeerUser(OTHER_ID), date=NOW)
        folder = types.DialogFilter(2, text("Work"), [], [utils.get_input_peer(FRIEND)], [], groups=True)
        self.answers = {
            functions.messages.GetScheduledHistoryRequest: types.messages.Messages([scheduled], [], [], []),
            functions.messages.GetDialogFiltersRequest: types.messages.DialogFilters(
                [types.DialogFilterDefault(), folder]
            ),
            functions.messages.GetStickerSetRequest: SET,
            functions.messages.GetBotCallbackAnswerRequest: types.messages.BotCallbackAnswer(0, message="done"),
            functions.stories.SendStoryRequest: lambda r: updates(types.UpdateStoryID(id=4, random_id=r.random_id)),
            functions.channels.JoinChannelRequest: joined(NEWS),
            functions.channels.GetParticipantRequest: standing(),
            functions.stories.DeleteStoriesRequest: [4],
            functions.messages.CreateForumTopicRequest: lambda r: updates(
                types.UpdateMessageID(id=12, random_id=r.random_id)
            ),
            functions.messages.EditExportedChatInviteRequest: SimpleNamespace(new_invite=None),
            functions.channels.GetFullChannelRequest: lambda r: SimpleNamespace(
                full_chat=SimpleNamespace(about="old", participants_count=40, linked_chat_id=None), chats=[r.channel]
            ),
            functions.messages.GetFullChatRequest: SimpleNamespace(
                full_chat=SimpleNamespace(about="old"), chats=[BASIC], users=[]
            ),
            functions.users.GetUsersRequest: [FRIEND],
            functions.messages.DeleteScheduledMessagesRequest: lambda r: updates(
                types.UpdateDeleteScheduledMessages(types.PeerUser(OTHER_ID), r.id)
            ),
            functions.account.SetGlobalPrivacySettingsRequest: lambda r: r.settings,
            functions.account.GetPrivacyRequest: types.account.PrivacyRules(
                [types.PrivacyValueAllowContacts(), types.PrivacyValueDisallowUsers([OTHER_ID])], [], [FRIEND]
            ),
            functions.account.SetPrivacyRequest: types.account.PrivacyRules([types.PrivacyValueDisallowAll()], [], []),
            functions.account.GetGlobalPrivacySettingsRequest: lambda _: types.GlobalPrivacySettings(
                keep_archived_folders=True, noncontact_peers_paid_stars=50
            ),
            functions.users.GetFullUserRequest: SimpleNamespace(
                users=[make_user(OWNER_ID)], full_user=SimpleNamespace(about="old bio")
            ),
        }

    async def upload_file(self, path):
        self.uploaded.append(path)
        return types.InputFile(id=1, parts=1, name="f", md5_checksum="")

    def _get_response_message(self, request, result, entity):
        ids = getattr(request, "id", None)
        if isinstance(ids, list):
            return [SimpleNamespace(id=900 + i, date=NOW) for i in ids]
        return SimpleNamespace(id=900, date=NOW)

    async def send_file(self, entity, path, **kw):
        await super().send_file(entity, path, **kw)
        one = SimpleNamespace(id=901, date=NOW)
        return [one, SimpleNamespace(id=902, date=NOW)] if isinstance(path, list) else one

    async def send_read_acknowledge(self, entity, **kw):
        self.read.append((utils.get_peer_id(entity), kw))
        return self.answers.get(functions.channels.ReadHistoryRequest, True)

    async def iter_drafts(self):
        for d in self.drafts:
            yield d

    async def iter_messages(self, entity, *, limit=None, reverse=False, **kw):
        for m in self.history[:limit]:
            yield m

    async def get_entity(self, ref):
        return FRIEND

    async def get_stats(self, entity):
        raise errors.ChatAdminRequiredError(None)


@pytest.fixture
def with_tools(tmp_path):
    def make(level=Access.FULL, send_to=("*",), **settings):
        app, tg, _ = make_app(tmp_path, level, send_to=send_to, **settings)
        tg.client = Client()
        for entity in (FORUM, NEWS, BASIC):
            tg.by_ref[utils.get_peer_id(entity)] = entity
        tg.by_ref["@news"] = NEWS
        folder = app.cfg.download_dir
        folder.mkdir(exist_ok=True)
        for name in ("a.jpg", "b.jpg"):
            (folder / name).write_bytes(b"x")
        tg.client.messages = {
            5: make_message("hello", id=5, peer=types.PeerUser(OTHER_ID)),
            7: poll_message(),
            8: button_message(inline("Go", types.InlineButtonTypeCallback(b"go"))),
        }
        return app, tg

    return make


async def call(app, tool, **args):
    """Through find_action's way of calling, which is how clients reach the unlisted ones."""
    if not hasattr(app, "test_server"):
        app.test_server = build_server(app)
    server = app.test_server
    if tool in {t.name for t in await server.list_tools()}:
        return payload(await server.call_tool(tool, args))
    runner = "read_action" if tool in READS else "run_action"
    return payload(await server.call_tool(runner, {"name": tool, "params": args}))


READS = {
    "list_drafts",
    "list_scheduled",
    "translate",
    "summarize",
    "video_frames",
    "find_stickers",
    "saved_gifs",
    "get_stories",
    "view_story",
    "story_viewers",
    "list_folders",
    "list_contacts",
    "list_blocked",
    "list_join_requests",
    "list_invite_links",
    "admin_log",
    "get_privacy",
    "list_devices",
}
# Every tool that changes something in a chat others see, called on a chat outside the send list.
VISIBLE = {
    "forward_messages": {"chat": "me", "message_ids": [5], "to": "@friend"},
    "mark_read": {"chat": "@friend"},
    "pin_message": {"chat": "@friend", "message_id": 5},
    "send_poll": {"chat": "@friend", "question": "Tea?", "options": ["yes", "no"]},
    "vote": {"chat": "@friend", "message_id": 7, "options": [2]},
    "cancel_scheduled": {"chat": "@friend", "scheduled_message_ids": [3]},
    "press_button": {"chat": "@friend", "message_id": 8, "button": 1},
    "send_album": {"chat": "@friend", "paths": ["a.jpg", "b.jpg"], "caption": "two"},
    "send_location": {"chat": "@friend", "latitude": 1.5, "longitude": 2.5, "title": "Cafe"},
    "send_sticker": {"chat": "@friend", "sticker": "3:4:9"},
    "post_story": {"chat": "@news", "path": "a.jpg", "audience": "everyone"},
    "delete_story": {"chat": "@news", "story_ids": [4]},
    "block_user": {"user": "@friend"},
    "add_contact": {"user": "@friend", "first_name": "Ann"},
    "delete_contact": {"user": "@friend"},
    "join_chat": {"chat": "@news"},
    "leave_chat": {"chat": "@news"},
    "answer_join_request": {"chat": FORUM_ID, "user": "@friend", "approve": True},
    "revoke_invite_link": {"chat": FORUM_ID, "link": "https://t.me/+abc"},
    "restrict_member": {"chat": FORUM_ID, "user": "@friend", "action": "ban"},
    "create_topic": {"chat": FORUM_ID, "title": "Plans"},
    "edit_topic": {"chat": FORUM_ID, "topic_id": 12, "closed": True},
    "edit_chat": {"chat": FORUM_ID, "title": "New name"},
}
# What only the owner sees, or what has no chat: the level alone decides.
OWN = {
    "set_chat_state": {"chat": "@friend", "muted": True},
    "save_folder": {"name": "Family", "add_chats": ["@friend"]},
    "delete_folder": {"folder_id": 2},
    "set_privacy": {"topic": "bio", "who": "nobody"},
    "edit_profile": {"bio": "new"},
}
NEEDS_FFMPEG = {"send_voice"}
SENDS = {"send_poll", "send_album", "send_location", "send_sticker", "send_voice", "forward_messages"}
MESSAGE_LEVEL = SENDS | {"mark_read", "pin_message", "vote", "cancel_scheduled", "press_button"}


def local(app, args):
    folder = app.cfg.download_dir
    args = dict(args)
    if "path" in args:
        args["path"] = str(folder / args["path"])
    if "paths" in args:
        args["paths"] = [str(folder / p) for p in args["paths"]]
    return args


def changing(client):
    """Requests that change something, by the catalog's own classification."""
    rules = {m.cls: m.rule for m in catalog.methods().values()}
    return [r for r in client.requests if rules[type(r)] != "read"]


async def test_every_convenience_tool_that_changes_something_is_in_these_tests(with_tools, monkeypatch):
    kits = []
    original = kit.Kit.__init__

    def remember(self, *args):
        original(self, *args)
        kits.append(self)

    monkeypatch.setattr(kit.Kit, "__init__", remember)
    app, _ = with_tools()
    build_server(app)
    modules = ("tools_messages", "tools_media", "tools_chats", "tools_account")
    writing = {n.name for n in kits[-1].named.values() if n.level > Access.READ and n.module.endswith(modules)}
    assert writing == set(VISIBLE) | set(OWN) | NEEDS_FFMPEG
    assert {n.name for n in kits[-1].named.values() if n.name in READS} == READS


@pytest.mark.parametrize("tool", VISIBLE)
async def test_a_chat_outside_the_send_list_is_refused(with_tools, tool):
    app, tg = with_tools(send_to=("me",))
    with pytest.raises(ToolError, match=r"not in access\.send_to"):
        await call(app, tool, **local(app, VISIBLE[tool]))
    assert tg.client.sent == [] and tg.client.read == [] and changing(tg.client) == []
    line = journal(app)[-1]
    assert line["tool"] == tool and line["ok"] is False and "send_to" in line["refused"]


@pytest.mark.parametrize("tool", [*VISIBLE, *OWN])
async def test_a_change_is_journaled_before_and_after(with_tools, tool):
    app, tg = with_tools(send_to=("*",) if tool in VISIBLE else ("me",))
    await call(app, tool, **local(app, (VISIBLE | OWN)[tool]))
    assert tg.client.sent or tg.client.read or changing(tg.client)
    lines = [json.loads(line) for line in app.cfg.audit_path.read_text().splitlines()]
    assert [(x["tool"], x["ok"]) for x in lines] == [(tool, None), (tool, True)]


@pytest.mark.parametrize("tool", [*VISIBLE, *OWN])
async def test_a_lower_level_does_not_have_it(with_tools, tool):
    below = Access.DRAFT if tool in MESSAGE_LEVEL else Access.MANAGE
    app, tg = with_tools(level=below)
    with pytest.raises(ToolError, match=r"needs access\.level|Unknown tool"):
        await build_server(app).call_tool("run_action", {"name": tool, "params": local(app, (VISIBLE | OWN)[tool])})
    assert changing(tg.client) == [] and tg.client.sent == []


async def test_a_topic_of_a_group_this_server_created_needs_no_send_list(with_tools):
    app, _ = with_tools(send_to=("me",), groups=True)
    app.store.add_created_group(FORUM_ID, "Forum")
    assert (await call(app, "create_topic", chat=FORUM_ID, title="Plans"))["topic_id"] == 12


# -- messages -----------------------------------------------------------------


async def test_forwarding_takes_messages_only_from_the_named_chat(with_tools):
    app, tg = with_tools()
    out = await call(app, "forward_messages", chat="@friend", message_ids=[5, 5], to="me", hide_author=True)
    request = tg.client.requests[-1]
    assert (request.id, request.drop_author) == ([5], True) and out["message_ids"] == [905]
    with pytest.raises(ToolError, match=r"no such messages in this chat: \[99\]"):
        await call(app, "forward_messages", chat="@friend", message_ids=[5, 99], to="me")


async def test_login_codes_cannot_be_forwarded(with_tools):
    app, tg = with_tools()
    tg.client.messages[6] = make_message("Login code: 1", id=6, peer=types.PeerUser(777000), sender=777000)
    with pytest.raises(ToolError, match="login code"):
        await call(app, "forward_messages", chat="@friend", message_ids=[6], to="me")
    assert tg.client.requests == []


async def test_reading_a_channel_needs_no_send_list_because_nobody_sees_it(with_tools):
    app, tg = with_tools(send_to=())
    await call(app, "mark_read", chat="@news", up_to=10)
    assert tg.client.read == [(NEWS_ID, {"max_id": 10, "clear_mentions": False})]


async def test_message_details(with_tools):
    app, tg = with_tools()
    message = make_message("post", id=20, peer=types.PeerChannel(77), sender=None, post=True)
    message.views, message.forwards = 100, 7
    message.reactions = types.MessageReactions([types.ReactionCount(types.ReactionEmoji("👍"), 3, chosen_order=0)])
    tg.client.messages[20] = message
    out = await call(app, "message_details", chat="@news", message_id=20)
    assert (out["link"], out["views"], out["forwards"]) == ("https://t.me/news/20", 100, 7)
    assert out["reactions"] == [{"emoji": "👍", "count": 3, "mine": True}]

    out = await call(app, "message_details", chat="@friend", message_id=7)
    assert out["link"] is None and out["poll"]["voters"] == 4
    assert out["poll"]["options"][0] == {"n": 1, "text": "yes", "voters": 3, "chosen": True}


async def test_who_read_a_message(with_tools):
    app, tg = with_tools()
    tg.client.messages[21] = make_message("mine", id=21, peer=types.PeerChannel(78), sender=OWNER_ID, out=True)
    seen = [types.ReadParticipantDate(OTHER_ID, NOW)]
    tg.client.answers[functions.messages.GetMessageReadParticipantsRequest] = seen
    out = await call(app, "message_details", chat=FORUM_ID, message_id=21)
    assert out["read_by"] == [{"user_id": OTHER_ID, "name": "u2000", "at": "2026-12-01T12:00:00Z"}]

    def refuse(_):
        raise errors.ChatAdminRequiredError(None)

    tg.client.answers[functions.messages.GetMessageReadParticipantsRequest] = refuse
    assert (await call(app, "message_details", chat=FORUM_ID, message_id=21))["read_by_unknown"] == "ChatAdminRequired"


async def test_a_quiz(with_tools):
    app, tg = with_tools()
    out = await call(
        app, "send_poll", chat="me", question="2+2?", options=["3", "4"], correct=2, explanation="math", close_after=60
    )
    media = tg.client.requests[-1].media
    assert out["message_id"] == 900 and media.poll.quiz and media.correct_answers == [1] and media.solution == "math"
    assert [a.text.text for a in media.poll.answers] == ["3", "4"] and media.poll.close_period == 60
    # Telegram numbers the options itself; with ids of ours it refused every quiz.
    assert all(isinstance(a, types.InputPollAnswer) for a in media.poll.answers)
    with pytest.raises(ToolError, match="one right option"):
        await call(app, "send_poll", chat="me", question="?", options=["3", "4"], correct=3)


async def test_voting_by_number(with_tools):
    app, tg = with_tools()
    await call(app, "vote", chat="@friend", message_id=7, options=[2])
    assert tg.client.requests[-1].options == [b"b"] and journal(app)[-1]["votes"] == ["no"]
    with pytest.raises(ToolError, match="options 1-2"):
        await call(app, "vote", chat="@friend", message_id=7, options=[3])
    with pytest.raises(ToolError, match="not a poll"):
        await call(app, "vote", chat="@friend", message_id=5, options=[1])


async def test_a_bot_button(with_tools):
    app, tg = with_tools()
    assert (await call(app, "press_button", chat="@friend", message_id=8, button="Go"))["answer"] == "done"
    assert tg.client.requests[-1].data == b"go"
    with pytest.raises(ToolError, match="1: Go"):
        await call(app, "press_button", chat="@friend", message_id=8, button="Stop")


@pytest.mark.parametrize(
    ("button", "why"),
    [
        (inline("Pay", types.InlineButtonTypeBuy()), "it pays"),
        (inline("Sign in", types.InlineButtonTypeUrlAuth("https://x.test", 1)), "signs in"),
        (inline("Open", types.InlineButtonTypeWebView("https://x.test")), "opens an app"),
        (inline("Delete", types.InlineButtonTypeCallback(b"x", requires_password=True)), "password"),
        (types.KeyboardButton("Phone", types.ButtonTypeRequestPhone()), "phone number"),
        (types.KeyboardButton("Where", types.ButtonTypeRequestGeoLocation()), "where the owner is"),
    ],
)
async def test_dangerous_buttons_are_not_pressed(with_tools, button, why):
    app, tg = with_tools()
    tg.client.messages[8] = button_message(button)
    with pytest.raises(ToolError, match=why):
        await call(app, "press_button", chat="@friend", message_id=8, button=1)
    assert tg.client.requests == [] and tg.client.sent == []


def test_every_kind_of_button_is_thought_of():
    """A kind Telegram adds must not slip through as one that is simply shown or typed."""
    from tg_mcp.serialize import button_brief
    from tg_mcp.tools_messages import BUTTONS_NOT_PRESSED

    safe = {"text", "callback", "url", "userprofile", "copy"}
    for union in (types.TypeButtonType, types.TypeInlineButtonType):
        for cls in union.__args__:
            button = SimpleNamespace(text="x", type=cls.__new__(cls))
            button.type.__dict__.update(url=None, user_id=None, copy_text=None)
            if not cls.__name__.startswith("Input"):  # those are only sent, by bots
                assert button_brief(1, button)["kind"] in safe | set(BUTTONS_NOT_PRESSED), cls


async def test_a_link_button_is_shown_and_a_keyboard_button_typed(with_tools):
    app, tg = with_tools()
    tg.client.messages[8] = button_message(
        inline("Site", types.InlineButtonTypeUrl("https://x.test")),
        types.KeyboardButton("Menu", types.ButtonTypeDefault()),
    )
    out = await call(app, "press_button", chat="@friend", message_id=8, button=1)
    assert out["button"]["url"] == "https://x.test" and tg.client.sent == []
    await call(app, "press_button", chat="@friend", message_id=8, button=2)
    assert tg.client.sent[-1][:2] == (OTHER_ID, "Menu")


async def test_drafts_and_scheduled(with_tools):
    app, tg = with_tools()

    async def entity():
        return FRIEND

    draft = SimpleNamespace(is_empty=False, raw_text="not sent", date=NOW, reply_to_msg_id=None, get_entity=entity)
    tg.client.drafts = [draft, SimpleNamespace(is_empty=True)]
    out = await call(app, "list_drafts")
    assert out["total"] == 1 and out["drafts"][0]["chat"]["id"] == OTHER_ID and out["drafts"][0]["text"] == "not sent"
    out = await call(app, "list_scheduled", chat="@friend")
    assert out["scheduled"] == [{"scheduled_message_id": 3, "send_at": "2026-12-01T12:00:00Z", "text": "later"}]
    await call(app, "cancel_scheduled", chat="@friend", scheduled_message_ids=[3])
    assert journal(app)[-1]["texts"] == ["later"]
    with pytest.raises(ToolError, match="not scheduled"):
        await call(app, "cancel_scheduled", chat="@friend", scheduled_message_ids=[4])


async def test_posts_other_admins_scheduled_need_the_highest_level(with_tools):
    app, _ = with_tools(level=Access.SEND)
    with pytest.raises(ToolError, match="other admins"):
        await call(app, "cancel_scheduled", chat="@news", scheduled_message_ids=[3])


async def test_translation(with_tools):
    app, tg = with_tools(level=Access.READ)
    result = types.messages.TranslateResult([text("hello")])
    tg.client.answers[functions.messages.TranslateTextRequest] = result
    assert (await call(app, "translate", text="привет", to="en"))["text"] == "hello"
    out = await call(app, "translate", chat="@friend", message_ids=[5], to="en")
    assert out["messages"] == [{"id": 5, "text": "hello"}]
    tg.client.messages[6] = make_message("Login code: 1", id=6, peer=types.PeerUser(777000), sender=777000)
    for tool, args in (("translate", {"message_ids": [6], "to": "en"}), ("summarize", {"message_id": 6})):
        with pytest.raises(ToolError, match="login code"):
            await call(app, tool, chat="@friend", **args)
    with pytest.raises(ToolError, match="either text"):
        await call(app, "translate", to="en")


# -- media --------------------------------------------------------------------


async def test_stickers_are_found_and_sent_by_one_value(with_tools):
    app, tg = with_tools()
    tg.client.answers[functions.messages.GetStickersRequest] = types.messages.Stickers(0, [STICKER])
    (found,) = (await call(app, "find_stickers", query="🔥"))["stickers"]
    assert found == {"sticker": "3:4:9", "emoji": "🔥"}
    assert (await call(app, "find_stickers", sticker_set="https://t.me/addstickers/fire"))["set"] == "Fire"
    await call(app, "send_sticker", chat="me", sticker=found["sticker"])
    assert tg.client.requests[-1].media.id.id == 9
    gif = types.Document(5, 1, b"r", NOW, "video/mp4", 1, 1, [types.DocumentAttributeVideo(2, 10, 20)])
    tg.client.answers[functions.messages.GetSavedGifsRequest] = types.messages.SavedGifs(0, [gif])
    (saved,) = (await call(app, "saved_gifs"))["gifs"]
    assert saved["sticker"] == "gif:5" and saved["size"] == "10x20"
    await call(app, "send_sticker", chat="me", sticker="gif:5")
    assert tg.client.requests[-1].media.id.id == 5
    with pytest.raises(ToolError, match="find_stickers"):
        await call(app, "send_sticker", chat="me", sticker="fire")


async def test_an_album_only_from_allowed_folders(with_tools, tmp_path):
    app, tg = with_tools()
    files = [str(app.cfg.download_dir / n) for n in ("a.jpg", "b.jpg")]
    assert (await call(app, "send_album", chat="me", paths=files))["message_ids"] == [901, 902]
    with pytest.raises(ToolError, match=r"outside the allowed folders|may hold secrets"):
        await call(app, "send_album", chat="me", paths=[files[0], str(tmp_path / "config.toml")])
    assert len(tg.client.sent) == 1


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_a_voice_message_and_frames_of_a_video(with_tools):
    app, tg = with_tools()
    folder = app.cfg.download_dir
    made = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i"]
    for what, name in (
        ("sine=frequency=440:duration=2", "s.wav"),
        ("testsrc=duration=2:size=320x240", "v.mp4"),
    ):
        await asyncio.to_thread(subprocess.run, [*made, what, str(folder / name)], check=True)
    out = await call(app, "send_voice", chat="me", path=str(folder / "s.wav"))
    _, sent_path, options = tg.client.sent[-1]
    assert out["seconds"] == 2 and options["voice_note"] and options["attributes"][0].waveform
    assert not sent_path.startswith(str(folder / "s.")), "the converted copy is what goes out"
    assert [p.name for p in folder.iterdir() if p.is_dir()] == [], "nothing is left behind"

    found = video.frames(folder / "v.mp4", 3, 160)
    assert [at for at, _ in found] == [0.3, 1.0, 1.7] and all(jpeg[:2] == b"\xff\xd8" for _, jpeg in found)
    attributes, mime = video.attributes_of(folder / "v.mp4")
    shape = next(a for a in attributes if isinstance(a, types.DocumentAttributeVideo))
    assert (shape.w, shape.h, round(shape.duration), mime) == (320, 240, 2, "video/mp4")


async def test_a_playlist_is_not_a_recording(tmp_path):
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed")
    trap = tmp_path / "list.m3u8"
    trap.write_text("#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n")
    with pytest.raises(video.MediaError):
        video.to_voice(trap, tmp_path / "out.ogg")


async def test_stories(with_tools):
    app, tg = with_tools()
    story = types.StoryItem(4, NOW, NOW, types.MessageMediaPhoto(), caption="sea", views=types.StoryViews(12))
    answer = SimpleNamespace(stories=SimpleNamespace(stories=[story]))
    tg.client.answers[functions.stories.GetPeerStoriesRequest] = answer
    (found,) = (await call(app, "get_stories", chat="@friend"))["stories"]
    assert (found["story_id"], found["caption"], found["views"], found["kind"]) == (4, "sea", 12, "photo")
    assert changing(tg.client) == [], "looking is not reported to the author"
    picture = str(app.cfg.download_dir / "a.jpg")
    out = await call(app, "post_story", path=picture, audience="only", only_for=["@friend"], hours=6)
    request = tg.client.requests[-1]
    assert out["story_id"] == 4 and request.period == 21600
    assert request.privacy_rules[0].users[0].user_id == OTHER_ID
    with pytest.raises(ToolError, match="only_for"):
        await call(app, "post_story", path=picture, audience="only")


# -- chats --------------------------------------------------------------------


async def test_chat_state_changes_only_what_is_given(with_tools):
    app, tg = with_tools()
    await call(app, "set_chat_state", chat="@friend", archived=True, muted=False)
    kinds = [type(r).__name__ for r in tg.client.requests]
    assert kinds == ["UpdateNotifySettingsRequest", "EditPeerFoldersRequest"]
    assert tg.client.requests[0].settings.mute_until.timestamp() == 0
    with pytest.raises(ToolError, match="nothing to change"):
        await call(app, "set_chat_state", chat="@friend")


async def test_folders(with_tools):
    app, tg = with_tools()
    (work,) = (await call(app, "list_folders"))["folders"]
    assert work["name"] == "Work" and work["chats"][0]["id"] == OTHER_ID and work["all_of"] == ["groups"]
    out = await call(app, "save_folder", name="Read", add_chats=["@news"], all_of=["channels"], without=["muted"])
    made = tg.client.requests[-1].filter
    assert out == {"folder_id": 3, "name": "Read", "created": True}
    assert made.broadcasts and made.exclude_muted and not made.groups and made.include_peers[0].channel_id == 77
    await call(app, "save_folder", folder_id=2, add_chats=["@news", "@friend"], remove_chats=["@friend"])
    changed = tg.client.requests[-1].filter
    assert changed.title.text == "Work" and changed.groups, "what was not named stays"
    assert [utils.get_peer_id(p) for p in changed.include_peers] == [NEWS_ID, OTHER_ID]
    await call(app, "delete_folder", folder_id=2)
    assert tg.client.requests[-1].filter is None and journal(app)[-1]["folder"]["name"] == "Work"


async def test_contacts(with_tools):
    app, tg = with_tools()
    contacts = types.contacts.Contacts([types.Contact(OTHER_ID, True)], 0, [FRIEND])
    tg.client.answers[functions.contacts.GetContactsRequest] = contacts
    assert (await call(app, "list_contacts", query="@fri"))["contacts"][0]["mutual"] is True
    assert (await call(app, "list_contacts", query="zzz"))["contacts"] == []
    await call(app, "add_contact", user="@friend", first_name="Ann")
    assert not tg.client.requests[-1].add_phone_privacy_exception
    await call(app, "block_user", user="@friend", blocked=False)
    assert isinstance(tg.client.requests[-1], functions.contacts.UnblockRequest)
    blocked = types.contacts.Blocked([types.PeerBlocked(types.PeerUser(OTHER_ID), NOW)], [], [FRIEND])
    tg.client.answers[functions.contacts.GetBlockedRequest] = blocked
    assert (await call(app, "list_blocked"))["blocked"][0]["name"] == "u2000"


async def test_joining_by_invitation(with_tools):
    app, tg = with_tools(send_to=("me",))
    with pytest.raises(ToolError, match="invite link needs"):
        await call(app, "join_chat", chat="https://t.me/+abcdef")
    app, tg = with_tools()
    invite = SimpleNamespace(title=FORUM.title, subscription_pricing=None)
    tg.client.answers[functions.messages.CheckChatInviteRequest] = invite
    tg.client.answers[functions.messages.ImportChatInviteRequest] = joined(NEWS, FORUM)  # with its linked channel
    assert (await call(app, "join_chat", chat="https://t.me/+abcdef"))["id"] == FORUM_ID
    invite.subscription_pricing = types.StarsSubscriptionPricing(period=1, amount=5)
    with pytest.raises(ToolError, match="never pays"):
        await call(app, "join_chat", chat="https://t.me/+abcdef")

    def ask(_):
        raise errors.InviteRequestSentError(None)

    invite.subscription_pricing = None
    tg.client.answers[functions.messages.ImportChatInviteRequest] = ask
    assert (await call(app, "join_chat", chat="https://t.me/+abcdef"))["requested"] is True


async def test_the_link_of_an_invitation_is_not_in_the_journal(with_tools):
    app, tg = with_tools()
    replaced = SimpleNamespace(new_invite=SimpleNamespace(link="https://t.me/+new"))
    tg.client.answers[functions.messages.EditExportedChatInviteRequest] = replaced
    out = await call(app, "revoke_invite_link", chat=FORUM_ID, link="https://t.me/+old")
    assert out["new_link"] == "https://t.me/+new" and "t.me/+new" not in app.cfg.audit_path.read_text()


async def test_members_and_their_roles(with_tools):
    app, tg = with_tools()
    muted = types.ChatBannedRights(until_date=NOW, send_messages=True)
    found = types.channels.ChannelParticipants(
        count=3,
        participants=[
            types.ChannelParticipantCreator(OWNER_ID, types.ChatAdminRights()),
            types.ChannelParticipant(OTHER_ID, NOW),
            types.ChannelParticipantBanned(types.PeerUser(3000), 1, NOW, muted),
        ],
        chats=[],
        users=[FRIEND, make_user(OWNER_ID), make_user(3000)],
    )
    tg.client.answers[functions.channels.GetParticipantsRequest] = found
    out = await call(app, "list_members", chat=FORUM_ID)
    assert [m["role"] for m in out["members"]] == ["owner", "member", "restricted"] and out["total"] == 3
    people = types.ChatParticipants(
        55, [types.ChatParticipantCreator(OWNER_ID), types.ChatParticipant(OTHER_ID, 1, NOW)], 1
    )
    full = SimpleNamespace(full_chat=SimpleNamespace(participants=people), users=[FRIEND, make_user(OWNER_ID)])
    tg.client.answers[functions.messages.GetFullChatRequest] = full
    out = await call(app, "list_members", chat=BASIC_ID, role="admins")
    assert [m["id"] for m in out["members"]] == [OWNER_ID]


async def test_kicking_is_a_ban_taken_back(with_tools):
    app, tg = with_tools()
    await call(app, "restrict_member", chat=FORUM_ID, user="@friend", action="kick")
    first, second = changing(tg.client)
    assert first.banned_rights.view_messages and not second.banned_rights.view_messages
    await call(app, "restrict_member", chat=BASIC_ID, user="@friend", action="kick")
    assert isinstance(tg.client.requests[-1], functions.messages.DeleteChatUserRequest)
    with pytest.raises(ToolError, match="only kick"):
        await call(app, "restrict_member", chat=BASIC_ID, user="@friend", action="ban")


async def test_the_admin_log(with_tools):
    app, tg = with_tools()
    event = types.ChannelAdminLogEvent(1, NOW, OTHER_ID, types.ChannelAdminLogEventActionChangeTitle("a", "b"))
    tg.client.answers[functions.channels.GetAdminLogRequest] = types.channels.AdminLogResults([event], [], [FRIEND])
    (entry,) = (await call(app, "admin_log", chat=FORUM_ID))["events"]
    assert entry["did"] == "ChangeTitle" and entry["admin"] == "u2000"
    assert entry["details"] == {"prev_value": "a", "new_value": "b"}


async def test_editing_a_group_keeps_the_old_words_in_the_journal(with_tools):
    app, tg = with_tools()
    await call(app, "edit_chat", chat=FORUM_ID, about="", slow_mode=30, members_can_write=False)
    kinds = [type(r).__name__ for r in changing(tg.client)]
    assert kinds == ["EditChatAboutRequest", "ToggleSlowModeRequest", "EditChatDefaultBannedRightsRequest"]
    assert journal(app)[-1]["was"] == {"title": "Forum", "about": "old", "members_could_not": None}
    with pytest.raises(ToolError, match="is not a group"):
        await call(app, "edit_chat", chat="@news", slow_mode=30)


async def test_statistics_measured_from_posts(with_tools):
    app, tg = with_tools()
    posts = []
    for n, views in enumerate((100, 300, 200, 200)):
        post = make_message(f"p{n}", id=n + 1, peer=types.PeerChannel(77), sender=None, post=True)
        post.date = datetime(2026, 12, 1 + n, tzinfo=UTC)
        post.views, post.forwards = views, n
        posts.append(post)
    posts[3].grouped_id = posts[2].grouped_id = 9  # one album
    tg.client.history = posts

    out = await call(app, "chat_stats", chat="@news")
    assert out["members"] == 40 and out["official"] is None and out["why_no_official"] == "ChatAdminRequired"
    assert out["measured"]["posts"] == 3 and out["measured"]["median_views"] == 200
    assert out["measured"]["best"][0]["link"] == "https://t.me/news/2"

    now = types.StatsAbsValueAndPrev(120, 100)
    official = SimpleNamespace(period=types.StatsDateRangeDays(NOW, NOW), followers=now, growth_graph=None)
    official.enabled_notifications = types.StatsPercentValue(1, 4)

    async def numbers(entity):
        return official

    tg.client.get_stats = numbers
    out = await call(app, "chat_stats", chat="@news")
    assert out["official"]["followers"] == {"now": 120, "before": 100}
    assert out["official"]["enabled_notifications_pct"] == 25.0


# -- account ------------------------------------------------------------------


async def test_privacy_is_shown_and_changed_without_touching_the_rest(with_tools):
    app, tg = with_tools()
    shown = await call(app, "get_privacy")
    assert shown["rules"]["bio"] == {"who": "contacts", "never": [{"user_id": OTHER_ID, "name": "u2000"}]}
    assert shown["switches"]["keep_archived_folders"] is True and "phone" not in json.dumps(shown)
    out = await call(app, "set_privacy", topic="bio", who="contacts", never=["@friend"], hide_read_time=True)
    rules, switches = changing(tg.client)
    assert [type(r).__name__.removeprefix("InputPrivacyValue") for r in rules.rules] == [
        "DisallowUsers",
        "AllowContacts",
        "DisallowAll",
    ]
    assert switches.settings.hide_read_marks and switches.settings.keep_archived_folders
    assert switches.settings.noncontact_peers_paid_stars == 50, "the price of messages stays what it was"
    assert out["rule"]["was"]["who"] == "contacts"
    with pytest.raises(ToolError, match="both topic and who"):
        await call(app, "set_privacy", topic="bio")


async def test_the_profile_keeps_what_it_was(with_tools):
    app, tg = with_tools()
    out = await call(app, "edit_profile", bio="new", photo=str(app.cfg.download_dir / "a.jpg"))
    assert out["changed"] == ["bio", "photo"] and out["was"]["bio"] == "old bio"
    kinds = [type(r).__name__ for r in changing(tg.client)]
    assert kinds == ["UpdateProfileRequest", "UploadProfilePhotoRequest"]


async def test_devices_without_keys(with_tools):
    app, tg = with_tools()
    session = types.Authorization(
        hash=0x123456,
        device_model="Phone",
        platform="iOS",
        system_version="26",
        api_id=1,
        app_name="Telegram",
        app_version="12",
        date_created=NOW,
        date_active=NOW,
        ip="192.0.2.1",
        country="RS",
        region="",
        current=True,
    )
    tg.client.answers[functions.account.GetAuthorizationsRequest] = types.account.Authorizations(1, [session])
    out = await call(app, "list_devices")
    assert out["devices"][0]["this_server"] is True and out["devices"][0]["device"] == "Phone"
    assert "192.0.2.1" not in json.dumps(out) and str(0x123456) not in json.dumps(out)


async def test_a_story_is_seen_by_its_audience_so_the_send_list_must_cover_it(with_tools):
    app, tg = with_tools(send_to=("me", str(OTHER_ID)))
    picture = str(app.cfg.download_dir / "a.jpg")
    for audience in ("everyone", "contacts", "close_friends"):
        with pytest.raises(ToolError, match=r"send_to = \[\"\*\"\]"):
            await call(app, "post_story", path=picture, audience=audience)
    tg.by_ref["@stranger"] = make_user(4000)
    with pytest.raises(ToolError, match="4000 is not in"):
        await call(app, "post_story", path=picture, audience="only", only_for=["@friend", "@stranger"])
    assert changing(tg.client) == []
    assert (await call(app, "post_story", path=picture, audience="only", only_for=["@friend"]))["story_id"] == 4


async def test_an_end_telegram_would_take_for_forever_is_refused(with_tools):
    app, tg = with_tools()
    for until in ("2020-01-01T00:00:00+00:00", "2030-01-01T00:00:00+00:00"):
        with pytest.raises(ToolError, match="forever"):
            await call(app, "restrict_member", chat=FORUM_ID, user="@friend", action="mute", until=until)
    with pytest.raises(ToolError, match="past"):
        await call(app, "set_chat_state", chat="@friend", muted=True, mute_until="2020-01-01T00:00:00+00:00")
    with pytest.raises(ToolError, match="muted=true"):
        await call(app, "set_chat_state", chat="@friend", archived=True, mute_until="2099-01-01T00:00:00+00:00")
    assert changing(tg.client) == []


async def test_a_basic_group_says_that_there_are_more_members(with_tools):
    app, tg = with_tools()
    crowd = [types.ChatParticipant(3000 + n, 1, NOW) for n in range(5)]
    full = SimpleNamespace(
        full_chat=SimpleNamespace(participants=types.ChatParticipants(55, crowd, 1)),
        users=[make_user(3000 + n) for n in range(5)],
    )
    tg.client.answers[functions.messages.GetFullChatRequest] = full
    out = await call(app, "list_members", chat=BASIC_ID, limit=2, offset=2)
    assert [m["id"] for m in out["members"]] == [3002, 3003] and (out["total"], out["next_offset"]) == (5, 4)
    assert "next_offset" not in await call(app, "list_members", chat=BASIC_ID, limit=2, offset=4)


async def test_the_journal_keeps_what_members_could_do_before(with_tools, monkeypatch):
    app, _ = with_tools()
    monkeypatch.setattr(FORUM, "default_banned_rights", types.ChatBannedRights(until_date=None, send_polls=True))
    await call(app, "edit_chat", chat=FORUM_ID, members_can_write=False)
    assert journal(app)[-1]["was"]["members_could_not"]["send_polls"] is True


# -- what a review found --------------------------------------------------------


def standing(rights=None):
    """What Telegram says of a member."""
    if rights is None:
        participant = types.ChannelParticipant(OTHER_ID, NOW)
    else:
        participant = types.ChannelParticipantBanned(types.PeerUser(OTHER_ID), 1, NOW, rights)
    return types.channels.ChannelParticipant(participant, [], [FRIEND])


@pytest.mark.parametrize("action", ["mute", "unmute", "kick"])
async def test_only_unban_lets_a_banned_person_back(with_tools, action):
    """Without a ban flag in the new rights Telegram takes the ban off."""
    app, tg = with_tools()
    banned = standing(types.ChatBannedRights(None, view_messages=True))
    tg.client.answers[functions.channels.GetParticipantRequest] = banned
    with pytest.raises(ToolError, match="is banned here"):
        await call(app, "restrict_member", chat=FORUM_ID, user="@friend", action=action)
    assert changing(tg.client) == []
    await call(app, "restrict_member", chat=FORUM_ID, user="@friend", action="unban")
    assert not changing(tg.client)[-1].banned_rights.view_messages


async def test_unmute_gives_back_writing_and_nothing_else(with_tools):
    app, tg = with_tools()
    now = types.ChatBannedRights(None, send_messages=True, send_photos=True, send_polls=True, invite_users=True)
    tg.client.answers[functions.channels.GetParticipantRequest] = standing(now)
    await call(app, "restrict_member", chat=FORUM_ID, user="@friend", action="unmute")
    rights = changing(tg.client)[-1].banned_rights
    assert not (rights.send_messages or rights.send_photos or rights.send_polls) and rights.invite_users
    assert journal(app)[-1]["was"]["send_photos"] is True


async def test_mute_closes_every_kind_of_message(with_tools):
    app, tg = with_tools()
    tg.client.answers[functions.channels.GetParticipantRequest] = standing()
    await call(app, "restrict_member", chat=FORUM_ID, user="@friend", action="mute")
    rights = changing(tg.client)[-1].banned_rights
    assert rights.send_plain and rights.send_photos and rights.send_stickers and rights.send_voices
    assert not rights.view_messages


async def test_who_is_not_a_member_can_still_be_banned(with_tools):
    app, tg = with_tools()

    def nobody(_):
        raise errors.UserNotParticipantError(None)

    tg.client.answers[functions.channels.GetParticipantRequest] = nobody
    await call(app, "restrict_member", chat=FORUM_ID, user="@friend", action="ban")
    assert changing(tg.client)[-1].banned_rights.view_messages
    with pytest.raises(ToolError, match="is not in this chat"):
        await call(app, "restrict_member", chat=FORUM_ID, user="@friend", action="kick")


async def test_created_groups_open_up_only_with_the_groups_setting(with_tools):
    app, tg = with_tools(send_to=())
    app.store.add_created_group(FORUM_ID, "Forum")
    for name, args in (
        ("pin_message", {"message_id": 5}),
        ("restrict_member", {"user": "@friend", "action": "ban"}),
        ("edit_chat", {"title": "x"}),
    ):
        with pytest.raises(ToolError, match=r"not in access\.send_to"):
            await call(app, name, chat=FORUM_ID, **args)
    assert changing(tg.client) == []


def slowly(answer):
    """An answer that lets other calls run first, as the network does."""

    async def wait(request):
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return answer(request)

    return wait


class Remembers:
    """The folders and switches of an account, changed by requests."""

    def __init__(self, client):
        self.folders: dict[int, types.DialogFilter] = {}
        self.switches: set[str] = set()
        client.answers |= {
            functions.messages.GetDialogFiltersRequest: slowly(
                lambda _: types.messages.DialogFilters([types.DialogFilterDefault(), *self.folders.values()])
            ),
            functions.messages.UpdateDialogFilterRequest: slowly(self.keep_folder),
            functions.account.GetGlobalPrivacySettingsRequest: slowly(lambda _: self.settings()),
            functions.account.SetGlobalPrivacySettingsRequest: slowly(self.keep_switches),
        }

    def keep_folder(self, request):
        self.folders[request.id] = request.filter
        return True

    def settings(self):
        return types.GlobalPrivacySettings(**dict.fromkeys(self.switches, True))

    def keep_switches(self, request):
        self.switches = {k for k, on in vars(request.settings).items() if on is True}
        return self.settings()


async def test_two_changes_at_once_do_not_undo_each_other(with_tools):
    app, tg = with_tools()
    account = Remembers(tg.client)
    await asyncio.gather(
        call(app, "set_privacy", hide_read_time=True), call(app, "set_privacy", keep_archived_folders=True)
    )
    assert account.switches == {"hide_read_marks", "keep_archived_folders"}
    made = await asyncio.gather(
        call(app, "save_folder", name="Work", add_chats=["@news"]),
        call(app, "save_folder", name="News", add_chats=["@news"]),
    )
    assert {f["folder_id"] for f in made} == {2, 3} and len(account.folders) == 2


async def test_switches_are_reported_as_telegram_set_them(with_tools):
    app, tg = with_tools()
    tg.client.answers[functions.account.SetGlobalPrivacySettingsRequest] = types.GlobalPrivacySettings()
    assert (await call(app, "set_privacy", hide_read_time=True))["switches"] == {"hide_read_time": False}


async def test_new_rules_for_members_start_from_the_ones_in_force(with_tools):
    app, tg = with_tools()
    old = FORUM.default_banned_rights
    fresh = types.Channel(
        id=78,
        title="Forum",
        photo=None,
        date=None,
        megagroup=True,
        default_banned_rights=types.ChatBannedRights(None, pin_messages=True, send_polls=True),
    )
    tg.client.answers[functions.channels.GetFullChannelRequest] = SimpleNamespace(
        full_chat=SimpleNamespace(about=""), chats=[fresh]
    )
    await call(app, "edit_chat", chat=FORUM_ID, members_can_write=False)
    rights = changing(tg.client)[-1].banned_rights
    assert rights.pin_messages and rights.send_plain and rights.send_photos
    assert FORUM.default_banned_rights is old and not fresh.default_banned_rights.send_plain, "the known ones are kept"
    await call(app, "edit_chat", chat=FORUM_ID, title="New", members_can_write=True)
    assert [type(r).__name__ for r in changing(tg.client)[1:]] == ["EditTitleRequest"], "they already can"


async def test_a_message_that_went_out_meanwhile_is_not_called_cancelled(with_tools):
    app, tg = with_tools()
    peer = types.PeerUser(OTHER_ID)
    waiting = [make_message("later", id=n, peer=peer, date=NOW) for n in (3, 4, 5)]
    tg.client.answers[functions.messages.GetScheduledHistoryRequest] = types.messages.Messages(waiting, [], [], [])
    updates = [
        types.UpdateDeleteScheduledMessages(peer, [3], [234]),
        types.UpdateDeleteScheduledMessages(peer, [4]),
    ]
    answer = types.Updates(updates, [], [], NOW, 0)
    tg.client.answers[functions.messages.DeleteScheduledMessagesRequest] = answer
    out = await call(app, "cancel_scheduled", chat="@friend", scheduled_message_ids=[3, 4, 5])
    assert (out["cancelled"], out["already_sent"], out["unknown"]) == ([4], [3], [5])


async def test_a_message_without_a_date_among_the_scheduled(with_tools):
    app, tg = with_tools()
    mixed = [types.MessageEmpty(9, None), make_message("later", id=3, peer=types.PeerUser(OTHER_ID), date=NOW)]
    tg.client.answers[functions.messages.GetScheduledHistoryRequest] = types.messages.Messages(mixed, [], [], [])
    out = await call(app, "list_scheduled", chat="@friend")
    assert [m["scheduled_message_id"] for m in out["scheduled"]] == [3]


def joined(*chats):
    return types.messages.ChatInviteJoinResultOk(types.Updates([], [], list(chats), NOW, 0))


async def test_joining_says_what_happened(with_tools):
    app, tg = with_tools()
    tg.client.answers[functions.channels.JoinChannelRequest] = joined(FORUM, NEWS)
    out = await call(app, "join_chat", chat="@news")
    assert out["joined"] is True and out["title"] == NEWS.title and out.get("id", NEWS_ID) == NEWS_ID
    check = types.messages.ChatInviteJoinResultWebView(7, 1, [make_user(7, username="guard_bot", bot=True)])
    tg.client.answers[functions.channels.JoinChannelRequest] = check
    tg.client.answers[functions.messages.CheckChatInviteRequest] = SimpleNamespace(title="Club")
    tg.client.answers[functions.messages.ImportChatInviteRequest] = check
    for chat in ("@news", "https://t.me/+abcdef"):
        out = await call(app, "join_chat", chat=chat)
        assert out["joined"] is False and "@guard_bot" in out["note"]


@pytest.mark.parametrize(
    ("request_type", "name", "args"),
    [
        (functions.messages.ToggleDialogPinRequest, "set_chat_state", {"chat": "@friend", "pinned": True}),
        (functions.messages.UpdateDialogFilterRequest, "delete_folder", {"folder_id": 2}),
        (functions.contacts.BlockRequest, "block_user", {"user": "@friend"}),
        (functions.messages.EditChatAboutRequest, "edit_chat", {"chat": FORUM_ID, "about": "x"}),
    ],
)
async def test_no_from_telegram_is_not_a_success(with_tools, request_type, name, args):
    app, tg = with_tools()
    tg.client.answers[request_type] = False
    with pytest.raises(ToolError, match="Telegram answered no"):
        await call(app, name, **args)
    assert journal(app)[-1]["ok"] is False


@pytest.mark.parametrize(
    ("request_type", "name", "args", "told"),
    [
        (
            functions.messages.ReadDiscussionRequest,
            "mark_read",
            {"chat": FORUM_ID, "topic_id": 4, "up_to": 9},
            {"read": True},
        ),
        (functions.channels.ReadHistoryRequest, "mark_read", {"chat": "@news"}, {"read": True}),
        (
            functions.contacts.UnblockRequest,
            "block_user",
            {"user": "@friend", "blocked": False},
            {"blocked": False, "changed": False},
        ),
    ],
)
async def test_what_is_so_already_is_no_failure(with_tools, request_type, name, args, told):
    """Seen live: Telegram says false to a read mark on a read chat and to unblocking somebody not blocked."""
    app, tg = with_tools()
    tg.client.answers[request_type] = False
    assert told.items() <= (await call(app, name, **args)).items()
    assert journal(app)[-1]["ok"] is True
    del tg.client.answers[request_type]
    assert "changed" not in await call(app, name, **args)


async def test_what_was_done_before_a_failure_is_named(with_tools):
    app, tg = with_tools()
    tg.client.answers[functions.messages.EditChatAboutRequest] = False
    with pytest.raises(ToolError, match="already changed: title"):
        await call(app, "edit_chat", chat=FORUM_ID, title="New", about="x")
    assert "already changed: title" in journal(app)[-1]["error"]

    def refuse(_):
        raise errors.PhotoCropSizeSmallError(None)

    tg.client.answers[functions.photos.UploadProfilePhotoRequest] = refuse
    with pytest.raises(ToolError, match="already changed: name and bio"):
        await call(app, "edit_profile", bio="x", photo=str(app.cfg.download_dir / "a.jpg"))


async def test_short_answers_of_telegram_are_understood(with_tools):
    app, tg = with_tools()

    def story(request):
        return types.UpdateShort(types.UpdateStoryID(id=41, random_id=request.random_id), NOW)

    def topic(request):
        return types.UpdateShort(types.UpdateMessageID(id=42, random_id=request.random_id), NOW)

    tg.client.answers[functions.stories.SendStoryRequest] = story
    tg.client.answers[functions.messages.CreateForumTopicRequest] = topic
    picture = str(app.cfg.download_dir / "a.jpg")
    assert (await call(app, "post_story", path=picture, audience="contacts"))["story_id"] == 41
    assert (await call(app, "create_topic", chat=FORUM_ID, title="Tea"))["topic_id"] == 42


async def test_an_empty_list_that_has_not_changed_is_empty(with_tools):
    """The hash of an empty list is 0, the same that asks for the whole list."""
    app, tg = with_tools()
    tg.client.answers |= {
        functions.contacts.GetContactsRequest: types.contacts.ContactsNotModified(),
        functions.messages.GetSavedGifsRequest: types.messages.SavedGifsNotModified(),
        functions.messages.GetAllStickersRequest: types.messages.AllStickersNotModified(),
        functions.messages.GetStickersRequest: types.messages.StickersNotModified(),
        functions.messages.GetScheduledHistoryRequest: types.messages.MessagesNotModified(0),
    }
    assert (await call(app, "list_contacts"))["contacts"] == []
    assert (await call(app, "saved_gifs"))["gifs"] == []
    assert (await call(app, "find_stickers"))["sets"] == []
    assert (await call(app, "find_stickers", query="🔥"))["stickers"] == []
    assert (await call(app, "list_scheduled", chat="@friend"))["scheduled"] == []


async def test_hidden_members_are_not_an_empty_group(with_tools):
    app, tg = with_tools()
    full = SimpleNamespace(full_chat=SimpleNamespace(participants=types.ChatParticipantsForbidden(55)), users=[])
    tg.client.answers[functions.messages.GetFullChatRequest] = full
    with pytest.raises(ToolError, match="does not show"):
        await call(app, "list_members", chat=BASIC_ID)


def channel_post(mid, *, day=0.0, views=100, album=None):
    m = make_message(f"p{mid}", id=mid, peer=types.PeerChannel(77), sender=None, post=True)
    m.date = NOW - timedelta(days=day)
    m.views, m.grouped_id = views, album
    return m


async def test_statistics_count_a_hundred_posts_whatever_the_albums(with_tools):
    app, tg = with_tools()
    album = [channel_post(500 - n, album=1) for n in range(10)]
    tg.client.history = [*album, *(channel_post(400 - n, day=n + 1) for n in range(150))]
    out = await call(app, "chat_stats", chat="@news")
    assert out["measured"]["posts"] == 100
    assert out["measured"]["posts_per_day"] == 1.0, "99 days between the first and the last"


async def test_a_post_nobody_has_seen_counts_too(with_tools):
    app, tg = with_tools()
    tg.client.history = [channel_post(2, views=100), channel_post(1, day=1, views=0)]
    measured = (await call(app, "chat_stats", chat="@news"))["measured"]
    assert (measured["median_views"], measured["posts_per_day"]) == (50, 1.0)


async def test_folders_ask_only_for_the_chats_they_name(with_tools, monkeypatch):
    """The whole chat list of a big account takes half a minute."""
    app, tg = with_tools()
    monkeypatch.setattr(tg, "dialogs", None)
    folder = types.DialogFilter(
        2,
        text("Work"),
        [types.InputPeerSelf()],
        [utils.get_input_peer(e) for e in (FRIEND, NEWS, BASIC)],
        [types.InputPeerChannel(4040, 1)],
    )
    tg.client.answers |= {
        functions.messages.GetDialogFiltersRequest: types.messages.DialogFilters([folder]),
        functions.users.GetUsersRequest: [FRIEND],
        functions.channels.GetChannelsRequest: types.messages.Chats([NEWS]),
        functions.messages.GetChatsRequest: types.messages.Chats([BASIC]),
    }
    (work,) = (await call(app, "list_folders"))["folders"]
    assert [c["title"] for c in work["chats"]] == ["Saved Messages", "u2000", "News", "Old group"]
    assert work["excluded_chats"] == [{"id": utils.get_peer_id(types.PeerChannel(4040)), "title": None}]


async def test_the_journal_keeps_the_whole_poll(with_tools):
    app, _ = with_tools()
    quiz = {"question": "2+2?", "options": ["4", "5"], "correct": 1, "explanation": "count", "close_after": 60}
    await call(app, "send_poll", chat="@friend", **quiz)
    line = next(x for x in reversed(journal_all(app)) if x["ok"] is None)
    assert {k: line[k] for k in quiz} == quiz and line["anonymous"] is True and line["multiple"] is False


def journal_all(app):
    return [json.loads(line) for line in app.cfg.audit_path.read_text().splitlines()]


async def test_a_tool_that_is_switched_off_leaves_a_line_when_called(with_tools):
    app, _ = with_tools(level=Access.SEND)
    with pytest.raises(ToolError, match="full"):
        await call(app, "edit_profile", bio="x")
    assert (journal(app)[-1]["tool"], journal(app)[-1]["ok"]) == ("edit_profile", False)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
async def test_the_waveform_is_read_piece_by_piece_and_a_long_recording_refused(tmp_path, monkeypatch):
    sound = tmp_path / "s.wav"
    make = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=6", str(sound)]
    subprocess.run(make, check=True)  # noqa: ASYNC221
    seconds, wave = video.to_voice(sound, tmp_path / "v.ogg")
    assert seconds == 6 and len(wave) == 100 and max(wave) == 31
    monkeypatch.setattr(video, "MAX_VOICE_S", 3)
    with pytest.raises(video.MediaError, match="longer than"):
        video.to_voice(sound, tmp_path / "v.ogg")


# -- what the second review found


async def test_a_ban_that_waited_too_long_does_not_become_forever(with_tools, monkeypatch):
    """Telegram takes less than 30 seconds for "forever"."""
    app, tg = with_tools()
    soon = (datetime.now(UTC) + timedelta(minutes=6)).isoformat()

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=5)

    def slow(_):
        monkeypatch.setattr(kit, "datetime", Later)
        return standing()

    tg.client.answers[functions.channels.GetParticipantRequest] = slow
    with pytest.raises(ToolError, match="too close"):
        await call(app, "restrict_member", chat=FORUM_ID, user="@friend", action="ban", until=soon)
    assert changing(tg.client) == []


async def test_a_mute_does_not_change_the_end_of_other_restrictions(with_tools, monkeypatch):
    """A member has one end for all restrictions."""
    app, tg = with_tools()
    forever = datetime.fromtimestamp(2**31 - 1, UTC)
    until = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)
    mute = {"chat": FORUM_ID, "user": "@friend", "action": "mute"}
    tg.client.answers[functions.channels.GetParticipantRequest] = standing(
        types.ChatBannedRights(forever, invite_users=True)
    )
    with pytest.raises(ToolError, match=r"invite_users.*one end"):
        await call(app, "restrict_member", **mute, until=until.isoformat())
    await call(app, "restrict_member", **mute)
    assert changing(tg.client)[-1].banned_rights.invite_users
    tg.client.answers[functions.channels.GetParticipantRequest] = standing(
        types.ChatBannedRights(until, invite_users=True, send_messages=True)
    )
    with pytest.raises(ToolError, match="one end"):
        await call(app, "restrict_member", **mute)
    await call(app, "restrict_member", **mute, until=until.isoformat())
    # What nobody may do anyway does not matter: apps copy it into every restriction.
    tg.client.answers[functions.channels.GetParticipantRequest] = standing(
        types.ChatBannedRights(forever, pin_messages=True, send_messages=True)
    )
    remembered = types.ChatBannedRights(None, invite_users=True, pin_messages=True)
    monkeypatch.setattr(FORUM, "default_banned_rights", remembered)
    fresh = copy.copy(FORUM)
    fresh.default_banned_rights = types.ChatBannedRights(None, pin_messages=True)
    full = SimpleNamespace(full_chat=SimpleNamespace(about=""), chats=[fresh])
    tg.client.answers[functions.channels.GetFullChannelRequest] = full
    await call(app, "restrict_member", **mute, until=until.isoformat())
    # What everybody may do again by now does matter.
    tg.client.answers[functions.channels.GetParticipantRequest] = standing(
        types.ChatBannedRights(forever, invite_users=True, send_messages=True)
    )
    with pytest.raises(ToolError, match=r"invite_users.*one end"):
        await call(app, "restrict_member", **mute, until=until.isoformat())


@pytest.mark.parametrize("action", ["unmute", "kick"])
async def test_an_end_beyond_a_year_is_forever(with_tools, action):
    app, tg = with_tools()
    now = types.ChatBannedRights(datetime.now(UTC) + timedelta(days=400), invite_users=True)
    tg.client.answers[functions.channels.GetParticipantRequest] = standing(now)
    await call(app, "restrict_member", chat=FORUM_ID, user="@friend", action=action)
    last = changing(tg.client)[-1].banned_rights
    assert last.invite_users and last.until_date is None


async def test_a_new_contact_needs_the_send_list_and_a_new_name_does_not(with_tools):
    """They can see that the owner has them in the contacts, and privacy rules may open up to them."""
    app, tg = with_tools(send_to=("me",))
    for name, args in (("add_contact", {"first_name": "Ann"}), ("delete_contact", {})):
        with pytest.raises(ToolError, match=r"not in access\.send_to"):
            await call(app, name, user="@friend", **args)
    assert changing(tg.client) == []
    known = make_user(OTHER_ID, username="friend")
    known.contact = True
    tg.by_ref["@friend"] = tg.by_ref[OTHER_ID] = known
    tg.client.answers[functions.users.GetUsersRequest] = [known]
    await call(app, "add_contact", user="@friend", first_name="Ann")
    assert len(changing(tg.client)) == 1


async def test_a_cancelled_scheduled_message_of_another_chat_confirms_nothing(with_tools):
    app, tg = with_tools()
    other = types.UpdateDeleteScheduledMessages(types.PeerUser(9), [3])
    tg.client.answers[functions.messages.DeleteScheduledMessagesRequest] = types.Updates([other], [], [], NOW, 0)
    out = await call(app, "cancel_scheduled", chat="@friend", scheduled_message_ids=[3])
    assert out["cancelled"] == [] and out["unknown"] == [3]


async def test_a_kick_given_up_halfway_leaves_the_ban_in_the_journal(with_tools):
    app, tg = with_tools()
    seen = []

    def once(request):
        seen.append(request)
        if len(seen) > 1:
            raise asyncio.CancelledError
        return updates()

    tg.client.answers[functions.channels.EditBannedRequest] = once
    with pytest.raises(asyncio.CancelledError):
        await call(app, "restrict_member", chat=FORUM_ID, user="@friend", action="kick")
    assert "already changed: banned" in journal(app)[-1]["error"]


@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("channels.editBanned", {"channel": FORUM_ID, "participant": "@friend"}),
        ("messages.editChatDefaultBannedRights", {"peer": FORUM_ID}),
    ],
)
@pytest.mark.parametrize("ahead", [timedelta(seconds=90), timedelta(days=400)])
async def test_a_plain_call_with_an_end_that_means_forever_is_refused(with_tools, name, params, ahead):
    app, tg = with_tools()
    rights = {"_": "ChatBannedRights", "until_date": (datetime.now(UTC) + ahead).isoformat(), "send_messages": True}
    with pytest.raises(ToolError, match="take it for forever"):
        await call(app, "run_action", name=name, params={**params, "banned_rights": rights})
    assert changing(tg.client) == []


@pytest.mark.parametrize("action", ["unmute", "kick"])
async def test_restrictions_about_to_end_are_not_given_back(with_tools, action):
    app, tg = with_tools()
    soon = datetime.now(UTC) + timedelta(seconds=10)
    now = types.ChatBannedRights(soon, invite_users=True, send_messages=True)
    tg.client.answers[functions.channels.GetParticipantRequest] = standing(now)
    await call(app, "restrict_member", chat=FORUM_ID, user="@friend", action=action)
    last = changing(tg.client)[-1].banned_rights
    assert not last.invite_users and not last.send_messages and last.until_date is None


async def test_a_short_mute_does_not_open_what_was_closed_forever(with_tools):
    app, tg = with_tools()
    now = types.ChatBannedRights(datetime.fromtimestamp(2**31 - 1, UTC), send_photos=True)
    tg.client.answers[functions.channels.GetParticipantRequest] = standing(now)
    until = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    mute = {"chat": FORUM_ID, "user": "@friend", "action": "mute"}
    with pytest.raises(ToolError, match=r"send_photos.*one end"):
        await call(app, "restrict_member", **mute, until=until)
    await call(app, "restrict_member", **mute)
    assert changing(tg.client)[-1].banned_rights.send_plain


async def test_whether_somebody_is_a_contact_is_asked_afresh(with_tools):
    app, tg = with_tools(send_to=("me",))
    remembered = make_user(OTHER_ID, username="friend")
    remembered.contact = True
    tg.by_ref["@friend"] = tg.by_ref[OTHER_ID] = remembered
    tg.client.answers[functions.users.GetUsersRequest] = [make_user(OTHER_ID, username="friend")]
    with pytest.raises(ToolError, match=r"not in access\.send_to"):
        await call(app, "add_contact", user="@friend", first_name="Ann")
