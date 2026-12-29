from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest
from conftest import OTHER_ID, make_user
from mcp.server.mcpserver.exceptions import ToolError
from telethon import errors, functions
from telethon.tl import types
from test_server import journal, make_app, payload

from tg_mcp.config import Access, ConfigError, load_config
from tg_mcp.server import build_server

GROUP_TOOLS = {"create_group", "add_members", "create_invite_link", "set_admin"}
NEW_ID, NEW_CHAT = 900, -1000000000900
SHY_ID, LATE_ID = 2001, 2002

Create = functions.channels.CreateChannelRequest
Invite = functions.channels.InviteToChannelRequest
InviteBasic = functions.messages.AddChatUserRequest
ExportLink = functions.messages.ExportChatInviteRequest


def supergroup(channel_id=NEW_ID, title="Test"):
    return types.Channel(
        id=channel_id, title=title, photo=types.ChatPhotoEmpty(), date=None, megagroup=True, creator=True, access_hash=1
    )


def invited(*missing: int):
    return SimpleNamespace(missing_invitees=[types.MissingInvitee(user_id=u) for u in missing])


def group_app(tmp_path, send_to=("me",), groups=True, level=Access.SEND):
    app, tg, store = make_app(tmp_path, level, send_to=send_to, groups=groups)
    tg.by_ref["@shy"] = tg.by_ref[SHY_ID] = make_user(SHY_ID, username="shy")
    tg.by_ref["@late"] = make_user(LATE_ID, username="late")

    def create(request):
        group = supergroup(title=request.title)
        tg.by_ref[NEW_CHAT] = group
        return SimpleNamespace(chats=[group])

    tg.client.answers.update({Create: create, Invite: invited()})
    return app, tg, store


def requests(tg, kind):
    return [r for r in tg.client.requests if isinstance(r, kind)]


def test_groups_are_off_by_default_and_read_from_config(tmp_path):
    assert load_config(tmp_path).groups is False
    (tmp_path / "config.toml").write_text("[access]\ngroups = true\n")
    assert load_config(tmp_path).groups is True
    (tmp_path / "config.toml").write_text('[access]\ngroups = "false"\n')
    with pytest.raises(ConfigError, match=r"access\.groups"):
        load_config(tmp_path)


@pytest.mark.parametrize(
    ("level", "groups", "present"),
    [(Access.SEND, True, True), (Access.SEND, False, False), (Access.DRAFT, True, False)],
)
async def test_group_tools_need_both_the_switch_and_send_level(tmp_path, level, groups, present):
    app, _, _ = group_app(tmp_path, groups=groups, level=level)
    names = {t.name for t in await build_server(app).list_tools()}
    assert names & GROUP_TOOLS == (GROUP_TOOLS if present else set())


async def test_create_group_makes_a_private_supergroup(tmp_path):
    app, tg, _ = group_app(tmp_path)
    out = payload(await build_server(app).call_tool("create_group", {"title": " Trip ", "about": "plans"}))
    assert out["chat_id"] == NEW_CHAT and out["title"] == "Trip"
    assert out["added"] == [] and out["not_added"] == []
    (req,) = requests(tg, Create)
    assert (req.title, req.about, req.megagroup, req.broadcast) == ("Trip", "plans", True, None)
    assert journal(app)[-1]["tool"] == "create_group" and journal(app)[-1]["ok"] is True


async def test_create_group_adds_the_members(tmp_path):
    app, tg, _ = group_app(tmp_path)
    out = payload(await build_server(app).call_tool("create_group", {"title": "Trip", "members": ["@friend"]}))
    assert [m["user_id"] for m in out["added"]] == [OTHER_ID]
    (req,) = requests(tg, Invite)
    assert req.channel.channel_id == NEW_ID and [u.user_id for u in req.users] == [OTHER_ID]


@pytest.mark.parametrize("title", ["  ", "x" * 129])
async def test_create_group_refuses_a_bad_title(tmp_path, title):
    app, tg, _ = group_app(tmp_path)
    with pytest.raises(ToolError, match="title"):
        await build_server(app).call_tool("create_group", {"title": title})
    assert tg.client.requests == []


async def test_a_mistyped_member_leaves_no_half_made_group(tmp_path):
    app, tg, _ = group_app(tmp_path)
    with pytest.raises(ToolError, match="no chat"):
        await build_server(app).call_tool("create_group", {"title": "Trip", "members": ["@friend", "@nobody"]})
    assert tg.client.requests == []


async def test_only_people_can_be_members(tmp_path):
    app, tg, _ = group_app(tmp_path)
    tg.by_ref["@somegroup"] = supergroup(5)
    with pytest.raises(ToolError, match="not a person"):
        await build_server(app).call_tool("create_group", {"title": "Trip", "members": ["@somegroup"]})
    assert tg.client.requests == []


async def test_a_created_group_accepts_members_later_without_the_send_list(tmp_path):
    app, tg, _ = group_app(tmp_path)
    await build_server(app).call_tool("create_group", {"title": "Trip"})
    restarted = build_server(app)
    out = payload(await restarted.call_tool("add_members", {"chat": NEW_CHAT, "members": ["@friend", OTHER_ID]}))
    assert [m["user_id"] for m in out["added"]] == [OTHER_ID]
    assert len(requests(tg, Invite)) == 1  # the same person twice is one invitation


async def test_a_created_group_does_not_widen_the_send_list(tmp_path):
    app, tg, _ = group_app(tmp_path)
    server = build_server(app)
    await server.call_tool("create_group", {"title": "Trip"})
    with pytest.raises(ToolError, match=r"not in access\.send_to"):
        await server.call_tool("send_message", {"chat": NEW_CHAT, "text": "hi"})
    assert tg.client.sent == []


async def test_add_members_refuses_other_groups(tmp_path):
    app, tg, _ = group_app(tmp_path)
    tg.by_ref["@foreign"] = supergroup(5)
    with pytest.raises(ToolError, match=r"not in access\.send_to"):
        await build_server(app).call_tool("add_members", {"chat": "@foreign", "members": ["@friend"]})
    assert tg.client.requests == [] and journal(app)[-1]["refused"]


async def test_add_members_refuses_a_private_chat(tmp_path):
    app, tg, _ = group_app(tmp_path, send_to=("*",))
    with pytest.raises(ToolError, match="not a group"):
        await build_server(app).call_tool("add_members", {"chat": "@friend", "members": ["@shy"]})
    assert tg.client.requests == []


async def test_add_members_to_a_basic_group(tmp_path):
    app, tg, _ = group_app(tmp_path, send_to=("*",))
    tg.by_ref[-55] = types.Chat(
        id=55, title="old", photo=types.ChatPhotoEmpty(), participants_count=2, date=None, version=1
    )
    tg.client.answers[InviteBasic] = invited()
    out = payload(await build_server(app).call_tool("add_members", {"chat": -55, "members": ["@friend"]}))
    (req,) = requests(tg, InviteBasic)
    assert (req.chat_id, req.user_id.user_id) == (55, OTHER_ID) and len(out["added"]) == 1


async def test_people_telegram_would_not_add_are_reported(tmp_path):
    """Telegram reports a privacy refusal in two ways: an error, or a silent 'missing' entry."""
    app, tg, _ = group_app(tmp_path, send_to=("*",))
    tg.by_ref[NEW_CHAT] = supergroup()

    def answer(request):
        (user,) = request.users
        if user.user_id == SHY_ID:
            return invited(SHY_ID)
        if user.user_id == LATE_ID:
            raise errors.UserPrivacyRestrictedError(request)
        return invited()

    tg.client.answers[Invite] = answer
    args = {"chat": NEW_CHAT, "members": ["@shy", "@late", "@friend"]}
    out = payload(await build_server(app).call_tool("add_members", args))
    assert [m["user_id"] for m in out["added"]] == [OTHER_ID]
    assert [m["user_id"] for m in out["not_added"]] == [SHY_ID, LATE_ID]
    assert all("invite link" in m["reason"] for m in out["not_added"])
    assert journal(app)[-1]["result"]["not_added"] == out["not_added"]


async def test_a_telegram_limit_stops_further_invitations(tmp_path):
    app, tg, _ = group_app(tmp_path, send_to=("*",))
    tg.by_ref[NEW_CHAT] = supergroup()

    def answer(request):
        raise errors.PeerFloodError(request)

    tg.client.answers[Invite] = answer
    args = {"chat": NEW_CHAT, "members": ["@friend", "@shy", "@late"]}
    out = payload(await build_server(app).call_tool("add_members", args))
    assert len(requests(tg, Invite)) == 1
    assert out["added"] == [] and [m["user_id"] for m in out["not_added"]] == [OTHER_ID, SHY_ID, LATE_ID]


async def test_too_many_members_at_once_is_refused(tmp_path):
    app, tg, _ = group_app(tmp_path, send_to=("*",))
    tg.by_ref[NEW_CHAT] = supergroup()
    with pytest.raises(ToolError, match="at most 20"):
        await build_server(app).call_tool("add_members", {"chat": NEW_CHAT, "members": ["@friend"] * 21})
    assert tg.client.requests == []


async def test_create_invite_link(tmp_path):
    app, tg, _ = group_app(tmp_path)
    tg.client.answers[ExportLink] = types.ChatInviteExported(link="https://t.me/+abc", admin_id=1, date=None)
    server = build_server(app)
    await server.call_tool("create_group", {"title": "Trip"})
    out = payload(await server.call_tool("create_invite_link", {"chat": NEW_CHAT}))
    assert out == {"chat_id": NEW_CHAT, "link": "https://t.me/+abc"}
    assert "t.me/+abc" not in app.cfg.audit_path.read_text()  # whoever has the link can join


async def test_a_lost_connection_while_inviting_still_reports_the_new_group(tmp_path):
    app, tg, store = group_app(tmp_path)

    def broken(request):
        raise ConnectionError("connection lost")

    tg.client.answers[Invite] = broken
    out = payload(await build_server(app).call_tool("create_group", {"title": "Trip", "members": ["@friend"]}))
    assert out["chat_id"] == NEW_CHAT and out["added"] == []
    assert "unknown" in out["not_added"][0]["reason"]
    assert store.is_created_group(NEW_CHAT)
    assert [e["tool"] for e in journal(app)] == ["create_group", "add_members"]


def channel(channel_id=901):
    return types.Channel(
        id=channel_id, title="News", photo=types.ChatPhotoEmpty(), date=None, broadcast=True, access_hash=1
    )


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("add_members", {"members": ["@friend"]}),
        ("create_invite_link", {}),
        ("set_admin", {"user": "@friend", "rights": ["pin_messages"]}),
    ],
)
async def test_group_tools_leave_broadcast_channels_alone(tmp_path, tool, args):
    app, tg, _ = group_app(tmp_path, send_to=("me", "-1000000000901"))
    tg.by_ref[-1000000000901] = channel()
    with pytest.raises(ToolError, match="not a group"):
        await build_server(app).call_tool(tool, {"chat": -1000000000901, **args})
    assert tg.client.requests == []


EditAdmin = functions.channels.EditAdminRequest


async def make_group(app):
    return payload(await build_server(app).call_tool("create_group", {"title": "Trip"}))["chat_id"]


async def test_set_admin_gives_exactly_the_named_rights(tmp_path):
    app, tg, _ = group_app(tmp_path)
    chat = await make_group(app)
    args = {"chat": chat, "user": "@friend", "rights": ["pin_messages", "delete_messages"], "title": "helper"}
    out = payload(await build_server(app).call_tool("set_admin", args))
    assert out["user_id"] == OTHER_ID and out["rights"] == ["delete_messages", "pin_messages"]
    (req,) = requests(tg, EditAdmin)
    given = {k for k, v in req.admin_rights.to_dict().items() if v is True}
    assert given == {"pin_messages", "delete_messages"} and req.rank == "helper"


async def test_set_admin_with_no_rights_makes_an_ordinary_member(tmp_path):
    app, tg, _ = group_app(tmp_path)
    chat = await make_group(app)
    await build_server(app).call_tool("set_admin", {"chat": chat, "user": "@friend", "rights": []})
    (req,) = requests(tg, EditAdmin)
    assert not any(v is True for v in req.admin_rights.to_dict().values())


@pytest.mark.parametrize("right", ["add_admins", "anonymous", "everything"])
async def test_set_admin_cannot_hand_over_control(tmp_path, right):
    app, tg, _ = group_app(tmp_path)
    chat = await make_group(app)
    with pytest.raises(ToolError):
        await build_server(app).call_tool("set_admin", {"chat": chat, "user": "@friend", "rights": [right]})
    assert requests(tg, EditAdmin) == []


async def test_set_admin_needs_a_group_the_owner_allowed(tmp_path):
    app, tg, _ = group_app(tmp_path)
    tg.by_ref[-1000000000902] = supergroup(channel_id=902)
    with pytest.raises(ToolError, match="send_to"):
        await build_server(app).call_tool(
            "set_admin", {"chat": -1000000000902, "user": "@friend", "rights": ["pin_messages"]}
        )
    assert tg.client.requests == []


@pytest.mark.parametrize(
    ("flags", "words"),
    [
        ({}, "invite link"),
        ({"premium_would_allow_invite": True}, "Telegram Premium"),
        ({"premium_required_for_pm": True}, "cannot be sent to them"),
    ],
)
async def test_the_reason_for_a_missing_person_is_the_real_one(tmp_path, flags, words):
    app, tg, _ = group_app(tmp_path)
    missing = types.MissingInvitee(user_id=OTHER_ID, **flags)
    tg.client.answers[functions.channels.InviteToChannelRequest] = SimpleNamespace(missing_invitees=[missing])
    out = payload(await build_server(app).call_tool("create_group", {"title": "T", "members": ["@friend"]}))
    assert words in out["not_added"][0]["reason"]


async def test_a_created_group_is_reported_even_if_it_cannot_be_recorded(tmp_path):
    app, _, _ = group_app(tmp_path)

    def broken(*args):
        raise sqlite3.OperationalError("disk is full")

    app.store.add_created_group = broken
    out = payload(await build_server(app).call_tool("create_group", {"title": "T", "members": ["@friend"]}))
    assert out["chat_id"] == NEW_CHAT and "disk is full" in out["problem"] and out["added"] == []
    assert journal(app)[0]["ok"] is True


async def test_a_group_is_reported_when_telethon_gives_up_on_an_invitation(tmp_path):
    app, tg, _ = group_app(tmp_path)

    def gives_up(request):
        raise ValueError("Request was unsuccessful 6 time(s)")

    tg.client.answers[Invite] = gives_up
    out = payload(await build_server(app).call_tool("create_group", {"title": "T", "members": ["@friend"]}))
    assert out["chat_id"] == NEW_CHAT and "unknown" in out["not_added"][0]["reason"]
