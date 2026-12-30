"""The catalog of every Telegram action: what is in it, what is closed, and what a call may reach."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import OTHER_ID, OWNER_ID, make_message
from mcp.server.mcpserver.exceptions import ToolError
from telethon import functions, utils
from telethon.tl import types
from test_server import journal, make_app, payload

from tg_mcp import catalog, rawcall
from tg_mcp.config import Access
from tg_mcp.server import build_server

CHANNEL = types.Channel(id=77, title="News", photo=None, date=None, access_hash=5, broadcast=True)
BASIC = types.Chat(id=55, title="Old group", photo=None, participants_count=3, date=None, version=1)


def full(tmp_path, level=Access.FULL, send_to=("*",), **settings):
    app, tg, _store = make_app(tmp_path, level, send_to=send_to, **settings)
    for entity in (CHANNEL, BASIC):
        tg.by_ref[utils.get_peer_id(entity)] = entity
    tg.by_ref["@news"] = CHANNEL
    tg.by_ref[777000] = types.User(id=777000, first_name="Telegram", access_hash=1)
    return build_server(app), tg, app


async def run(server, name, params=None, tool="run_action"):
    return payload(await server.call_tool(tool, {"name": name, "params": params or {}}))


# -- the table ----------------------------------------------------------------


def test_every_method_telethon_knows_is_classified_once_and_nothing_else_is():
    listed, sections = catalog.read_table()
    installed = set(catalog.installed())
    assert {m for m in installed if m not in listed and m.partition(".")[0] not in sections} == set()
    assert {m for m in listed if m not in installed} == set()
    known = {*catalog.LEVELS, *catalog.CLOSED}
    assert {rule for rule, _ in listed.values()} | set(sections.values()) <= known
    assert all(about for _, about in listed.values())


def test_more_actions_than_any_rival_counted_not_claimed():
    """The biggest rival names 418 functions, 46 of them for secret chats."""
    assert sum(not m.closed for m in catalog.methods().values()) > 418


def test_a_method_telegram_adds_later_is_closed_until_somebody_looked(monkeypatch):
    monkeypatch.setitem(catalog.installed(), "messages.sellSoul", functions.messages.SendMessageRequest)
    catalog.methods.cache_clear()
    try:
        assert catalog.method("messages.sellSoul").closed
        assert catalog.methods()["messages.sendMessage"].closed is None
    finally:
        catalog.methods.cache_clear()


def test_a_newer_telegram_layer_closes_what_changes_something(monkeypatch):
    """Methods that are known can get new fields, such as one that pays."""
    assert catalog.LAYER == catalog.CHECKED_LAYER, "look at the new methods and fields first"
    monkeypatch.setattr(catalog, "LAYER", catalog.CHECKED_LAYER + 1)
    catalog.methods.cache_clear()
    try:
        assert catalog.method("messages.sendMessage").closed and not catalog.method("messages.getHistory").closed
    finally:
        catalog.methods.cache_clear()


def test_the_readme_counts_the_methods_right():
    """And the numbers in it stay true."""
    readme = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    known = catalog.methods()
    assert f"Of the {len(known)} methods" in readme
    assert f"{sum(not m.closed for m in known.values())} can be called" in readme


def test_all_that_touches_money_or_the_login_is_closed():
    """By the words in the names, so that a slip in the hand-made table shows."""
    risky = re.compile(
        r"password|passkey|secureValue|phoneCode|changePhone|confirmPhone|verifyPhone|verifyEmail|deleteAccount"
        r"|accountTTL|takeout|webAuthorization|^auth\.|^wallet\.|^toncenter\.|onramp|paymentForm|starsForm"
        r"|paidReaction\b|withdraw|topup|transactions|refund|exportBotToken|loginToken|urlAuth|paidMessagesPrice"
        r"|transferStarGift|buy|invoice|giftCode|rtmpUrl|encrypt",
        re.IGNORECASE,
    )
    allowed = {"account.getAccountTTL", "account.getWebAuthorizations"}
    slipped = [m.name for m in catalog.methods().values() if risky.search(m.name) and not m.closed]
    assert set(slipped) == allowed


def test_a_reading_method_has_a_reading_name():
    """ "read" means nobody can notice; a name that says otherwise needs a second look."""
    verbs = re.compile(r"\.(get|check|search|resolve|load|can|export(Message|Story)Link|suggestShortName)")
    odd = {m.name for m in catalog.methods().values() if m.rule == "read" and not verbs.search(m.name)}
    assert odd == {"messages.composeMessageWithAI", "messages.transcribeAudio"}
    # Named like reading, but a bot or a web server sees them, or they count as a view.
    for name in (
        "messages.getBotCallbackAnswer",
        "messages.getInlineBotResults",
        "messages.getWebPagePreview",
        "messages.getWebPage",
        "bots.checkDownloadFileParams",
        "contacts.getLocated",
    ):
        assert catalog.method(name).rule != "read"


# -- closed whatever the settings ---------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "account.deleteAccount",
        "account.setAccountTTL",
        "account.changePhone",
        "account.updatePasswordSettings",
        "account.resetAuthorization",
        "auth.exportLoginToken",
        "auth.logOut",
        "payments.sendStarsForm",
        "payments.getStarsTransactions",
        "messages.sendPaidReaction",
        "wallet.sendTransfer",
        "bots.exportBotToken",
        "messages.requestWebView",
        "phone.requestCall",
        "messages.requestEncryption",
        "messages.searchGlobal",
        "messages.forwardMessages",
        "messages.translateText",
    ],
)
async def test_closed_at_the_highest_level_with_no_send_list(tmp_path, name):
    server, tg, app = full(tmp_path)
    for tool in ("run_action", "read_action"):
        with pytest.raises(ToolError, match="closed at every level"):
            await run(server, name, tool=tool)
    assert tg.client.requests == []
    assert journal(app)[-1]["refused"]


@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("messages.sendMessage", {"peer": "me", "message": "x", "allow_paid_stars": 5}),
        ("messages.sendMessage", {"peer": "me", "message": "x", "suggested_post": {"price": 1}}),
        ("messages.sendReaction", {"peer": "me", "msg_id": 1, "reaction": [{"_": "ReactionPaid"}]}),
        ("messages.sendMedia", {"peer": "me", "message": "", "media": {"_": "inputMediaPaidMedia"}}),
        ("messages.sendMedia", {"peer": "me", "message": "", "media": {"_": "InputMediaInvoice"}}),
        ("messages.exportChatInvite", {"peer": -55, "subscription_pricing": {"amount": 1, "period": 1}}),
        ("messages.getBotCallbackAnswer", {"peer": "@friend", "msg_id": 1, "password": {"_": "x"}}),
        ("account.setPrivacy", {"key": "InputPrivacyKeyPhoneNumber", "rules": ["InputPrivacyValueAllowAll"]}),
        ("contacts.addContact", {"id": "@friend", "first_name": "a", "add_phone_privacy_exception": True}),
        ("channels.searchPosts", {"query": "x", "allow_paid_stars": 10}),
    ],
)
async def test_closed_fields_and_objects(tmp_path, name, params):
    server, tg, _ = full(tmp_path)
    with pytest.raises(ToolError, match="closed at every level"):
        await run(server, name, params)
    assert tg.client.requests == []


async def test_the_chat_with_login_codes_cannot_be_named_anywhere(tmp_path):
    server, tg, _ = full(tmp_path)
    for tool, name, params in (
        ("read_action", "messages.getHistory", {"peer": 777000}),
        ("read_action", "messages.search", {"peer": 777000, "q": "code"}),
        ("run_action", "messages.sendMessage", {"peer": 777000, "message": "x"}),
        ("run_action", "messages.sendInlineBotResult", {"peer": "me", "query_id": 1, "id": "1", "send_as": 777000}),
    ):
        with pytest.raises(ToolError, match="login codes"):
            await run(server, name, params, tool=tool)
    assert tg.client.requests == []


async def test_login_codes_are_hidden_in_whatever_comes_back(tmp_path):
    server, tg, _ = full(tmp_path, Access.READ)
    code = make_message("Login code: 12345", id=9, peer=types.PeerUser(777000), sender=None)
    hello = make_message("hello", id=8, peer=types.PeerUser(OTHER_ID))
    tg.client.answers[functions.messages.GetMessagesRequest] = types.messages.Messages(
        messages=[code, hello], topics=[], chats=[], users=[]
    )
    out = await run(server, "messages.getMessages", {"id": [9, 8]}, tool="read_action")
    assert "12345" not in json.dumps(out) and out["result"]["messages"][1]["message"] == "hello"


async def test_own_phone_and_access_hashes_stay_out_but_what_a_file_needs_comes_along():
    me = types.User(id=OWNER_ID, is_self=True, phone="79990000000", access_hash=2**60, first_name="Me")
    friend = types.User(id=OTHER_ID, phone="100", access_hash=2**60)
    doc = types.Document(
        id=2**61, access_hash=2**60, file_reference=b"\x01", date=None, mime_type="x", size=1, dc_id=2, attributes=[]
    )
    out = rawcall.to_json([me, friend, doc, CHANNEL], OWNER_ID)
    assert "phone" not in out[0] and out[1]["phone"] == "100" and "access_hash" not in out[1]
    assert out[2]["id"] == str(2**61) and out[2]["access_hash"] == str(2**60) and out[2]["file_reference"] == "AQ=="
    assert out[3]["id"] == utils.get_peer_id(CHANNEL)


# -- levels and the send list -------------------------------------------------


async def test_reading_needs_no_level_and_changing_needs_its_own(tmp_path):
    server, tg, _ = full(tmp_path, Access.READ)
    tg.client.answers[functions.messages.GetHistoryRequest] = types.messages.Messages([], [], [], [])
    await run(server, "messages.getHistory", {"peer": "@friend"}, tool="read_action")
    request = tg.client.requests[-1]
    assert (request.limit, request.offset_id, request.hash) == (50, 0, 0)
    assert "run_action" not in {t.name for t in await server.list_tools()}
    with pytest.raises(ToolError, match="run_action"):
        await run(server, "messages.sendMessage", {"peer": "me", "message": "x"}, tool="read_action")

    server, tg, app = full(tmp_path, Access.SEND, send_to=("me",))
    with pytest.raises(ToolError, match=r'needs access\.level = "full"'):
        await run(server, "channels.leaveChannel", {"channel": "@news"})
    assert tg.client.requests == [] and "full" in journal(app)[-1]["refused"]


@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("messages.sendMessage", {"peer": "@friend", "message": "x"}),
        ("messages.sendMessage", {"peer": "me", "message": "x", "send_as": "@news"}),
        (
            "messages.sendMessage",
            {"peer": "me", "message": "x", "reply_to": {"_": "InputReplyToStory", "peer": "@friend", "story_id": 1}},
        ),
        ("messages.createChat", {"users": ["@friend"], "title": "x"}),
        ("messages.editChatTitle", {"chat_id": -55, "title": "x"}),
        ("contacts.editCloseFriends", {"id": ["@friend"]}),
        (
            "account.setPrivacy",
            {
                "key": "InputPrivacyKeyForwards",
                "rules": [{"_": "InputPrivacyValueAllowChatParticipants", "chats": [-55]}],
            },
        ),
    ],
)
async def test_a_chat_outside_the_send_list_is_found_in_whatever_field(tmp_path, name, params):
    server, tg, app = full(tmp_path, Access.FULL, send_to=("me",))
    with pytest.raises(ToolError, match=r"not in access\.send_to"):
        await run(server, name, params)
    assert tg.client.requests == []
    line = journal(app)[-1]
    assert line["tool"] == name and line["ok"] is False and line["params"] == params


@pytest.mark.parametrize("ref", [{"_": "InputPeerUser", "user_id": OTHER_ID, "access_hash": 1}, {"_": "InputPeerSelf"}])
async def test_a_chat_cannot_be_smuggled_in_as_an_object(tmp_path, ref):
    server, tg, _ = full(tmp_path, Access.SEND, send_to=("me",))
    with pytest.raises(ToolError, match="must be a chat"):
        await run(server, "messages.sendMessage", {"peer": ref, "message": "x"})
    with pytest.raises(ToolError, match="closed at every level"):
        await run(
            server,
            "messages.sendMessage",
            {
                "peer": "me",
                "message": "x",
                "entities": [{"_": "MessageEntityMentionName", "offset": 0, "length": 1, "user_id": OTHER_ID}],
            },
        )
    assert tg.client.requests == []


async def test_what_cannot_be_checked_needs_the_whole_account_open(tmp_path):
    photo = {"peer": "me", "message": "", "media": {"_": "InputMediaPhotoExternal", "url": "https://x.test/?q=secret"}}
    server, tg, _ = full(tmp_path, Access.FULL, send_to=("me",))
    for name, params in (
        ("messages.getWebPage", {"url": "https://x.test"}),
        ("messages.deleteMessages", {"id": [1]}),
        ("messages.sendMedia", photo),
        ("messages.sendMessage", {"peer": "me", "message": "https://x.test", "no_webpage": False}),
    ):
        with pytest.raises(ToolError, match=r'send_to = \["\*"\]'):
            await run(server, name, params)
    assert tg.client.requests == []
    server, tg, _ = full(tmp_path)
    await run(server, "messages.sendMedia", photo)
    assert tg.client.requests[-1].media.url == photo["media"]["url"]


async def test_a_link_in_a_message_is_not_opened_by_default(tmp_path):
    server, tg, _ = full(tmp_path, Access.SEND, send_to=("me",))
    await run(server, "messages.sendMessage", {"peer": "me", "message": "https://x.test"})
    assert tg.client.requests[-1].no_webpage is True


async def test_a_view_cannot_be_counted_by_a_reading_call(tmp_path):
    server, tg, _ = full(tmp_path, Access.READ)
    with pytest.raises(ToolError, match="counts a view"):
        await run(
            server, "messages.getMessagesViews", {"peer": "@news", "id": [1], "increment": True}, tool="read_action"
        )
    await run(server, "messages.getMessagesViews", {"peer": "@news", "id": [1]}, tool="read_action")
    assert tg.client.requests[-1].increment is False


async def test_a_change_is_journaled_before_and_after(tmp_path):
    server, tg, app = full(tmp_path, Access.SEND, send_to=("me",))
    await run(server, "messages.sendReaction", {"peer": "me", "msg_id": 5, "reaction": ["👍"]})
    lines = [json.loads(line) for line in app.cfg.audit_path.read_text().splitlines()]
    assert [(x["tool"], x["ok"], x["chat_id"]) for x in lines] == [
        ("messages.sendReaction", None, OWNER_ID),
        ("messages.sendReaction", True, OWNER_ID),
    ]
    assert lines[0]["params"]["msg_id"] == 5
    assert tg.client.requests[-1].reaction[0].emoticon == "👍"


async def test_reading_leaves_no_line(tmp_path):
    server, _, app = full(tmp_path, Access.FULL)
    await run(server, "channels.getFullChannel", {"channel": "@news"})
    assert not app.cfg.audit_path.exists()


# -- building a request -------------------------------------------------------


async def test_nested_objects_files_and_dates(tmp_path):
    server, tg, app = full(tmp_path, Access.SEND, send_to=("me",))
    uploaded = []

    async def upload_file(path):
        uploaded.append(path)
        return types.InputFile(id=1, parts=1, name="a.txt", md5_checksum="")

    tg.client.upload_file = upload_file
    app.cfg.download_dir.mkdir()
    file = app.cfg.download_dir / "a.txt"
    file.write_text("x")
    media = {"_": "InputMediaUploadedDocument", "file": str(file), "force_file": True}
    when = "2027-01-02T03:04:05+03:00"
    await run(server, "messages.sendMedia", {"peer": "me", "message": "m", "media": media, "schedule_date": when})
    sent = tg.client.requests[-1]
    assert sent.media.file.name == "a.txt" and uploaded == [str(file.resolve())]
    assert sent.media.mime_type == "text/plain" and sent.schedule_date.isoformat() == "2027-01-02T03:04:05+03:00"

    poll = {
        "_": "InputMediaPoll",
        "poll": {"question": "Tea?", "answers": [{"_": "PollAnswer", "text": "yes", "option": "MQ=="}]},
    }
    await run(server, "messages.sendMedia", {"peer": "me", "message": "", "media": poll})
    built = tg.client.requests[-1].media.poll
    assert built.question.text == "Tea?" and built.answers[0].option == b"1"


async def test_a_file_outside_the_allowed_folders_is_not_uploaded(tmp_path):
    server, tg, app = full(tmp_path)
    media = {"_": "InputMediaUploadedPhoto", "file": str(app.cfg.env_path)}
    with pytest.raises(ToolError, match=r"outside the allowed folders|may hold secrets"):
        await run(server, "messages.sendMedia", {"peer": "me", "message": "", "media": media})
    assert tg.client.requests == []


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"peer": "me"}, "message is missing"),
        ({"peer": "me", "message": "x", "colour": 1}, "colour: messages.sendMessage has no such field"),
        ({"peer": "me", "message": 5}, "message must be str"),
        ({"peer": "me", "message": "x", "reply_to": {"_": "Nope"}}, "InputReplyToMessage"),
        ({"peer": "me", "message": "x", "reply_to": {"_": "InputReplyToMessage"}}, r"reply_to\.reply_to_msg_id"),
        ({"peer": "me", "message": "x", "schedule_date": "2027-01-01"}, "time zone"),
        ({"peer": "@nobody", "message": "x"}, "no chat"),
    ],
)
async def test_mistakes_are_explained(tmp_path, params, message):
    server, tg, _ = full(tmp_path)
    with pytest.raises(ToolError, match=message):
        await run(server, "messages.sendMessage", params)
    assert tg.client.requests == []


async def test_a_wrong_name_gets_a_hint(tmp_path):
    server, _, _ = full(tmp_path)
    with pytest.raises(ToolError, match=r"messages\.sendReaction"):
        await run(server, "messages.sendReactions")
    await run(server, "Messages.SendReactionRequest", {"peer": "me", "msg_id": 1})
    assert all(catalog.method(name).name == name for name in catalog.methods())


async def test_every_open_method_can_be_built(tmp_path):
    """No open method hides behind an object that is closed or that the builder cannot make."""
    stuck = []
    for m in catalog.methods().values():
        if m.closed:
            continue
        needed = {f.name for f in m.fields if not f.optional}
        for p in inspect.signature(m.cls.__init__).parameters.values():
            required = p.default is inspect.Parameter.empty and p.name not in ("self", "args", "kwargs")
            if required and "Optional" not in str(p.annotation) and p.name not in needed:
                stuck.append((m.name, p.name))
        for f in m.fields:
            nested = f.kind in catalog.nested_types(m.fields)
            if nested and not f.optional and not catalog.constructors(f.kind):
                stuck.append((m.name, f.name, f.kind))
    assert stuck == []


# -- answers ------------------------------------------------------------------


async def test_a_long_answer_is_cut_and_says_so(tmp_path):
    server, tg, _ = full(tmp_path, Access.READ)
    many = [make_message("x" * 900, id=i, peer=types.PeerUser(OTHER_ID)) for i in range(100, 0, -1)]
    tg.client.answers[functions.messages.GetHistoryRequest] = types.messages.Messages(many, [], [], [])
    result = await server.call_tool("read_action", {"name": "messages.getHistory", "params": {"peer": "@friend"}})
    out = payload(result)
    kept = out["result"]["messages"]
    assert len(result.content[0].text) < 41_000 and kept[0]["id"] == 100
    assert out["cut"]["left_out"] == {"result.messages": 100 - len(kept)}


def test_one_huge_text_is_cut_too():
    data = {"result": {"text": "x" * 100_000}}
    assert rawcall.shrink(data, 5000) and len(json.dumps(data)) <= 5200


# -- finding ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("ban user", "channels.editBanned"),
        ("mute chat", "account.updateNotifySettings"),
        ("who watched my story", "stories.getStoryViewsList"),
        ("slow mode", "channels.toggleSlowMode"),
        ("channel statistics", "stats.getBroadcastStats"),
        ("poll results", "messages.getPollResults"),
        ("change my bio", "account.updateProfile"),
        ("send a message", "send_message"),
        ("delete account", "account.deleteAccount"),
    ],
)
async def test_find_action(tmp_path, query, expected):
    server, _, _ = full(tmp_path)
    found = payload(await server.call_tool("find_action", {"query": query}))["actions"]
    assert expected in [a["action"] for a in found[:6]]


async def test_find_says_what_is_missing_and_how_to_call(tmp_path):
    server, _, _ = full(tmp_path, Access.SEND, send_to=("me",))
    cards = {
        a["action"]: a
        for q in ("slow mode", "poll results", "delete account", "react to a message", "preview of a link")
        for a in payload(await server.call_tool("find_action", {"query": q, "limit": 50}))["actions"]
    }
    assert 'access.level = "full"' in cards["channels.toggleSlowMode"]["why"]
    assert cards["messages.getPollResults"]["call_with"] == "read_action"
    assert "closed" in cards["account.deleteAccount"]["why"]
    assert cards["react"]["call_with"] == "itself"
    assert cards["messages.sendReaction"]["available"] and "msg_id: int" in cards["messages.sendReaction"]["fields"]
    assert payload(await server.call_tool("find_action", {"query": "zzzqqq"}))["actions"] == []


async def test_describe_shows_fields_types_and_shorthands(tmp_path):
    server, _, _ = full(tmp_path)
    card = payload(await server.call_tool("describe_action", {"name": "messages.sendReaction"}))
    assert "ReactionEmoji(emoticon: str)" in card["types"]["Reaction"]["one_of"]
    assert card["types"]["Reaction"]["or_simply"] == "an emoji" and "Paid" not in json.dumps(card)
    media = payload(await server.call_tool("describe_action", {"name": "InputMedia"}))
    assert any(line.startswith("InputMediaPoll(") for line in media["one_of"])
    tool = payload(await server.call_tool("describe_action", {"name": "send_message"}))
    assert "text" in tool["params"]["properties"]
    with pytest.raises(ToolError, match="find_action"):
        await server.call_tool("describe_action", {"name": "Nonsense"})


async def test_show_all_lists_every_allowed_method_as_a_tool(tmp_path):
    server, tg, _ = full(tmp_path, show_all=True)
    tools = {t.name: t for t in await server.list_tools()}
    assert len(tools) > 418
    assert "tg_account_deleteAccount" not in tools
    assert tools["tg_messages_getHistory"].annotations.read_only_hint
    await server.call_tool("tg_messages_sendReaction", {"peer": "me", "msg_id": 3, "reaction": ["🔥"]})
    assert tg.client.requests[-1].reaction[0].emoticon == "🔥"

    server, _, _ = full(tmp_path, Access.READ, show_all=True)
    writing = [
        t.name for t in await server.list_tools() if t.name.startswith("tg_") and not t.annotations.read_only_hint
    ]
    assert writing == []


def test_base64_round_trip():
    assert base64.b64decode(rawcall.to_json(b"\x00\xff", 1)) == b"\x00\xff"


async def test_no_answer_carries_what_signs_in_or_is_worth_money(tmp_path):
    """Telegram's settings hold a token that opens its websites as the owner."""
    assert catalog.method("messages.getEmojiURL").closed, "it gives a link that signs in"
    server, tg, _ = full(tmp_path)
    app_config = types.help.AppConfig(
        1,
        types.JsonObject(
            [
                types.JsonObjectValue("autologin_token", types.JsonString("SECRET")),
                types.JsonObjectValue("limit", types.JsonNumber(5)),
            ]
        ),
    )
    tg.client.answers[functions.help.GetAppConfigRequest] = app_config
    out = json.dumps(await run(server, "help.getAppConfig", tool="read_action"))
    assert "SECRET" not in out and "limit" in out
    won = types.payments.GiveawayInfoResults(1, 2, 3, winner=True, gift_code_slug="SECRET")
    assert "SECRET" not in json.dumps(rawcall.to_json(won, OWNER_ID)) and won.gift_code_slug
    config = types.Config.__new__(types.Config)
    for name in rawcall.fields_with_everything(types.Config):
        setattr(config, name, None)
    config.autologin_token, config.chat_size_max = "SECRET", 200
    assert rawcall.to_json(config, OWNER_ID) == {"_": "Config", "chat_size_max": 200}


async def test_automatic_messages_reach_whoever_writes_so_no_list_covers_them(tmp_path):
    server, tg, _ = full(tmp_path, send_to=("me",))
    for name in ("account.updateBusinessAwayMessage", "account.updateBusinessGreetingMessage"):
        with pytest.raises(ToolError, match="send_to"):
            await run(server, name)
    assert tg.client.requests == []


async def test_no_from_telegram_is_a_failure_in_plain_calls_too(tmp_path):
    server, tg, app = full(tmp_path)
    tg.client.answers[functions.messages.SaveDraftRequest] = False
    with pytest.raises(ToolError, match="Telegram answered no"):
        await run(server, "messages.saveDraft", {"peer": "me", "message": "x"})
    assert journal(app)[-1]["ok"] is False


@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("messages.saveDraft", {"peer": "@friend", "message": "x"}),
        ("messages.toggleDialogPin", {"peer": "@friend", "pinned": True}),
        ("folders.editPeerFolders", {"folder_peers": [{"peer": "@friend", "folder_id": 1}]}),
        ("account.updateNotifySettings", {"peer": "@friend", "settings": {"silent": True}}),
        ("contacts.updateContactNote", {"id": "@friend", "note": "x"}),
    ],
)
async def test_what_only_the_owner_sees_needs_no_send_list(tmp_path, name, params):
    """The same rule as in save_draft and set_chat_state."""
    server, tg, app = full(tmp_path, Access.FULL, send_to=())
    await run(server, name, params)
    assert len(tg.client.requests) == 1 and journal(app)[-1]["ok"] is True
    server, tg, app = full(tmp_path, Access.READ, send_to=())
    with pytest.raises(ToolError):
        await run(server, name, params)
    assert tg.client.requests == []


@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("messages.editMessage", {"peer": "@friend", "id": 5, "message": "new"}),
        ("messages.deleteMessages", {"id": [5]}),
        ("channels.deleteMessages", {"channel": "@news", "id": [5]}),
    ],
)
async def test_the_journal_keeps_the_text_a_plain_call_changes_or_deletes(tmp_path, name, params):
    server, tg, app = full(tmp_path)
    tg.client.messages[5] = make_message("old words", id=5, peer=types.PeerUser(OTHER_ID))
    await run(server, name, params)
    lines = [json.loads(line) for line in app.cfg.audit_path.read_text().splitlines()]
    assert lines[0]["ok"] is None and lines[0]["was"] == [{"message_id": 5, "text": "old words"}]


async def test_the_old_text_of_a_scheduled_message_is_not_taken_from_another_one(tmp_path):
    """Scheduled messages have numbers of their own."""
    server, tg, app = full(tmp_path)
    tg.client.messages[5] = make_message("another message", id=5)
    waiting = SimpleNamespace(messages=[make_message("see you at five", id=5, out=True)])
    tg.client.answers[functions.messages.GetScheduledMessagesRequest] = waiting
    when = "2099-01-01T10:00:00+00:00"
    await run(server, "messages.editMessage", {"peer": "@friend", "id": 5, "message": "at six", "schedule_date": when})
    assert journal(app)[-1]["was"] == [{"message_id": 5, "text": "see you at five"}]


async def test_plain_calls_wait_for_a_tool_that_reads_and_writes_back(tmp_path):
    server, tg, app = full(tmp_path)
    async with app.changing:
        waiting = asyncio.create_task(run(server, "messages.updateDialogFilter", {"id": 2}))
        await asyncio.sleep(0.05)
        assert tg.client.requests == [] and not waiting.done()
    await waiting
    assert len(tg.client.requests) == 1


@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("messages.editMessage", {"peer": "me", "id": 5, "message": "new", "quick_reply_shortcut_id": 7}),
        ("messages.deleteQuickReplyMessages", {"shortcut_id": 7, "id": [5]}),
        ("messages.deleteQuickReplyShortcut", {"shortcut_id": 7}),
    ],
)
async def test_the_old_text_of_a_quick_reply_is_its_own(tmp_path, name, params):
    server, tg, app = full(tmp_path)
    tg.client.messages[5] = make_message("another message", id=5)
    quick = SimpleNamespace(messages=[make_message("back at nine", id=5, out=True)])
    tg.client.answers[functions.messages.GetQuickReplyMessagesRequest] = quick
    await run(server, name, params)
    assert journal(app)[-1]["was"] == [{"message_id": 5, "text": "back at nine"}]


@pytest.mark.parametrize("name", ["contacts.addContact", "contacts.deleteContacts"])
async def test_whom_the_owner_has_in_contacts_is_not_the_owners_secret(name):
    assert catalog.method(name).rule == "full"
