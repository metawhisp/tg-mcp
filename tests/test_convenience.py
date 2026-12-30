"""The convenience tools: each does its one Telegram action, and every one that changes something
keeps to the access level, the send list and the journal."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from datetime import UTC, datetime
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
            functions.stories.SendStoryRequest: SimpleNamespace(updates=[types.UpdateStoryID(id=4, random_id=1)]),
            functions.stories.DeleteStoriesRequest: [4],
            functions.messages.CreateForumTopicRequest: SimpleNamespace(
                updates=[types.UpdateMessageID(id=12, random_id=1)]
            ),
            functions.messages.EditExportedChatInviteRequest: SimpleNamespace(new_invite=None),
            functions.channels.GetFullChannelRequest: SimpleNamespace(
                full_chat=SimpleNamespace(about="old", participants_count=40, linked_chat_id=None)
            ),
            functions.messages.GetFullChatRequest: SimpleNamespace(full_chat=SimpleNamespace(about="old"), users=[]),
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

    async def iter_drafts(self):
        for d in self.drafts:
            yield d

    async def iter_messages(self, entity, *, limit=None, reverse=False, **kw):
        for m in self.history[:limit]:
            yield m

    async def get_entity(self, ref):
        return FRIEND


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
    named = {t.name for t in await build_server(app).list_tools()}
    if tool in named:
        return payload(await build_server(app).call_tool(tool, args))
    reads = tool in READS
    runner = "read_action" if reads else "run_action"
    return payload(await build_server(app).call_tool(runner, {"name": tool, "params": args}))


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
    "add_contact": {"user": "@friend", "first_name": "Ann"},
    "delete_contact": {"user": "@friend"},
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
    app, _ = with_tools(send_to=("me",))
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
    invite = SimpleNamespace(title="Club", subscription_pricing=None)
    tg.client.answers[functions.messages.CheckChatInviteRequest] = invite
    tg.client.answers[functions.messages.ImportChatInviteRequest] = SimpleNamespace(chats=[FORUM])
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
    first, second = tg.client.requests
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

    async def refuse(entity):
        raise errors.ChatAdminRequiredError(None)

    tg.client.get_stats = refuse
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
