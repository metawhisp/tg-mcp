"""Tools for chats as a whole: their state and folders, contacts, members and rights, joining,
invitations, topics, statistics."""

from __future__ import annotations

import statistics
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from mcp.types import CallToolResult
from pydantic import Field
from telethon import errors, functions, utils
from telethon.tl import types

from .config import Access
from .guard import Denied
from .kit import DESTRUCTIVE, LOCAL, READ, WRITE, Chat, Kit, fit, only_group, parse_when, reply
from .rawcall import to_json
from .serialize import display_name, iso, message_link, person_brief
from .telegram import INVITE_LINK

User = Annotated[str | int, Field(description='"@username" or numeric user id')]
FolderKind = Literal["contacts", "non_contacts", "groups", "channels", "bots"]
FolderSkip = Literal["muted", "read", "archived"]
# A ban or mute Telegram ends by itself lasts 30 seconds to 366 days; both sides with a margin.
SHORTEST, LONGEST = timedelta(minutes=1), timedelta(days=365)
FOREVER = datetime(2038, 1, 1, tzinfo=UTC)  # what the apps set for "forever"
MAX_FOLDER_NAME = 12
STATS_POSTS = 100
NOBODY = types.ChatBannedRights(until_date=None)


def register(kit: Kit) -> None:
    add, client, tg = kit.add, kit.client, kit.tg

    # -- what only the owner sees: state, folders, contacts --------------------

    @add(DESTRUCTIVE, Access.FULL)
    async def set_chat_state(
        chat: Chat,
        muted: Annotated[bool | None, Field(description="Notifications off or on")] = None,
        mute_until: Annotated[str | None, Field(description="With muted=true: ISO datetime; default forever")] = None,
        archived: Annotated[bool | None, Field(description="In the archive or back")] = None,
        pinned: Annotated[bool | None, Field(description="At the top of the chat list")] = None,
        marked_unread: Annotated[bool | None, Field(description="The unread dot on a chat")] = None,
    ) -> CallToolResult:
        """Mute, archive, pin or mark a chat as unread in the owner's own chat list. Nobody else
        sees it. Only what is given changes."""
        wanted = {"muted": muted, "archived": archived, "pinned": pinned, "marked_unread": marked_unread}
        wanted = {k: v for k, v in wanted.items() if v is not None}
        if not wanted:
            raise ValueError("nothing to change; give muted, archived, pinned or marked_unread")
        if mute_until and not muted:
            raise ValueError("mute_until goes with muted=true")
        until = parse_when(mute_until, "mute_until", need_zone=True) if mute_until else FOREVER
        if until <= datetime.now(UTC):
            raise ValueError("mute_until is in the past")

        async def action(entity: Any) -> dict[str, Any]:
            peer = types.InputDialogPeer(utils.get_input_peer(entity))
            if muted is not None:
                settings = types.InputPeerNotifySettings(mute_until=until if muted else datetime.fromtimestamp(0, UTC))
                await client(functions.account.UpdateNotifySettingsRequest(types.InputNotifyPeer(peer.peer), settings))
            if archived is not None:
                move = types.InputFolderPeer(peer.peer, folder_id=int(archived))
                await client(functions.folders.EditPeerFoldersRequest([move]))
            if pinned is not None:
                await client(functions.messages.ToggleDialogPinRequest(peer, pinned=pinned or None))
            if marked_unread is not None:
                await client(functions.messages.MarkDialogUnreadRequest(peer, unread=marked_unread or None))
            return wanted

        details = {**wanted, "mute_until": mute_until}
        return reply(await kit.guarded("set_chat_state", chat, details, action, unseen=True))

    async def own_folders() -> list[Any]:
        return list((await client(functions.messages.GetDialogFiltersRequest())).filters)

    def folder_brief(f: Any, titles: dict[int, str | None]) -> dict[str, Any]:
        def chats(peers: list[Any]) -> list[dict[str, Any]]:
            ids = [kit.me_id if isinstance(p, types.InputPeerSelf) else utils.get_peer_id(p) for p in peers]
            return [{"id": i, "title": titles.get(i)} for i in ids]

        out: dict[str, Any] = {"folder_id": f.id, "name": f.title.text}
        out["chats"] = chats([*f.pinned_peers, *f.include_peers])
        if isinstance(f, types.DialogFilterChatlist):
            return {**out, "shared": True}
        kinds = {"contacts": f.contacts, "non_contacts": f.non_contacts, "groups": f.groups}
        kinds |= {"channels": f.broadcasts, "bots": f.bots}
        skips = {"muted": f.exclude_muted, "read": f.exclude_read, "archived": f.exclude_archived}
        out["all_of"] = [k for k, on in kinds.items() if on]
        out["without"] = [k for k, on in skips.items() if on]
        out["excluded_chats"] = chats(f.exclude_peers)
        return out

    @add(READ, listed=False)
    async def list_folders() -> CallToolResult:
        """The owner's chat folders: the chats in each, and the kinds of chats it collects."""
        titles = {d.id: d.name for d in await tg.dialogs()}
        folders = [folder_brief(f, titles) for f in await own_folders() if not isinstance(f, types.DialogFilterDefault)]
        return reply({"folders": fit(folders), "total": len(folders)})

    @add(DESTRUCTIVE, Access.FULL, listed=False)
    async def save_folder(
        name: Annotated[str | None, Field(max_length=MAX_FOLDER_NAME, description="Needed for a new folder")] = None,
        folder_id: Annotated[int | None, Field(description="Change this folder; omit to create one")] = None,
        add_chats: Annotated[list[str | int], Field(max_length=100)] = (),
        remove_chats: Annotated[list[str | int], Field(max_length=100)] = (),
        all_of: Annotated[list[FolderKind] | None, Field(description="Every chat of these kinds")] = None,
        without: Annotated[list[FolderSkip] | None, Field(description="Leave these chats out")] = None,
    ) -> CallToolResult:
        """Create a chat folder, or change one: its name, chats, or the kinds of chats it collects.
        What is not given stays as it is."""
        folders = {f.id: f for f in await own_folders() if not isinstance(f, types.DialogFilterDefault)}
        if folder_id is None:
            if not name:
                raise ValueError("a new folder needs a name")
            new_id = next(n for n in range(2, 256) if n not in folders)
            folder = types.DialogFilter(new_id, types.TextWithEntities(name, []), [], [], [])
        elif folder_id not in folders:
            raise ValueError(f"no folder {folder_id}; see list_folders")
        else:
            folder = folders[folder_id]
            if name:
                folder.title = types.TextWithEntities(name, [])
        if isinstance(folder, types.DialogFilterChatlist) and (all_of is not None or without is not None):
            raise ValueError("a shared folder holds only single chats")
        removed = {utils.get_peer_id(await tg.resolve(ref)) for ref in remove_chats}

        def chat_id(peer: Any) -> int:
            return kit.me_id if isinstance(peer, types.InputPeerSelf) else utils.get_peer_id(peer)

        for field in ("pinned_peers", "include_peers"):
            setattr(folder, field, [p for p in getattr(folder, field) if chat_id(p) not in removed])
        present = {chat_id(p) for p in (*folder.pinned_peers, *folder.include_peers)}
        for ref in add_chats:
            entity = await tg.resolve(ref)
            if utils.get_peer_id(entity) not in present:
                folder.include_peers.append(utils.get_input_peer(entity))
        if all_of is not None:
            folder.contacts, folder.non_contacts = "contacts" in all_of or None, "non_contacts" in all_of or None
            folder.groups, folder.broadcasts = "groups" in all_of or None, "channels" in all_of or None
            folder.bots = "bots" in all_of or None
        if without is not None:
            folder.exclude_muted, folder.exclude_read = "muted" in without or None, "read" in without or None
            folder.exclude_archived = "archived" in without or None
        details = {
            "folder_id": folder.id,
            "name": folder.title.text,
            "add": list(add_chats),
            "remove": list(remove_chats),
        }
        with kit.app.audit.attempt("save_folder", **details, all_of=all_of, without=without) as attempt:
            await client(functions.messages.UpdateDialogFilterRequest(folder.id, folder))
            attempt.done()
        return reply({"folder_id": folder.id, "name": folder.title.text, "created": folder_id is None})

    @add(DESTRUCTIVE, Access.FULL, listed=False)
    async def delete_folder(folder_id: int) -> CallToolResult:
        """Delete a chat folder. The chats in it stay."""
        folder = next((f for f in await own_folders() if getattr(f, "id", None) == folder_id), None)
        if folder is None:
            raise ValueError(f"no folder {folder_id}; see list_folders")
        # The journal keeps enough to build it again.
        with kit.app.audit.attempt("delete_folder", folder_id=folder_id, folder=folder_brief(folder, {})) as attempt:
            await client(functions.messages.UpdateDialogFilterRequest(folder_id))
            attempt.done()
        return reply({"deleted": folder_id, "name": folder.title.text})

    @add(READ, listed=False)
    async def list_contacts(
        query: Annotated[str | None, Field(description="Part of a name or username")] = None,
        limit: Annotated[int, Field(ge=1, le=500)] = 100,
    ) -> CallToolResult:
        """The owner's contacts by name."""
        found = await client(functions.contacts.GetContactsRequest(hash=0))
        mutual = {c.user_id for c in found.contacts if c.mutual}
        people = [{**person_brief(u), "mutual": u.id in mutual} for u in found.users]
        if query:
            q = query.casefold().lstrip("@")
            people = [p for p in people if q in (p["name"] or "").casefold() or q in (p["username"] or "").casefold()]
        people.sort(key=lambda p: (p["name"] or "").casefold())
        return reply({"contacts": fit(people[:limit]), "total": len(people)})

    @add(LOCAL, Access.FULL, listed=False)
    async def add_contact(
        user: User, first_name: Annotated[str, Field(min_length=1, max_length=64)], last_name: str = ""
    ) -> CallToolResult:
        """Save a person as a contact under a name, or rename a contact. The owner's phone number
        is not shared with them."""
        person = await kit.person(user)

        async def action(_: Any) -> dict[str, Any]:
            request = functions.contacts.AddContactRequest(
                utils.get_input_user(person), first_name=first_name, last_name=last_name, phone=person.phone or ""
            )
            await client(request)
            return {"name": f"{first_name} {last_name}".strip()}

        details = {"first_name": first_name, "last_name": last_name, "was": display_name(person)}
        return reply(await kit.guarded("add_contact", person.id, details, action, unseen=True))

    @add(DESTRUCTIVE, Access.FULL, listed=False)
    async def delete_contact(user: User) -> CallToolResult:
        """Remove a person from the contacts. The chat with them stays."""
        person = await kit.person(user)

        async def action(_: Any) -> dict[str, Any]:
            await client(functions.contacts.DeleteContactsRequest([utils.get_input_user(person)]))
            return {"deleted": display_name(person)}

        details = {"name": display_name(person)}
        return reply(await kit.guarded("delete_contact", person.id, details, action, unseen=True))

    @add(DESTRUCTIVE, Access.FULL, listed=False)
    async def block_user(
        user: User, blocked: Annotated[bool, Field(description="false unblocks")] = True
    ) -> CallToolResult:
        """Block a person or bot, or unblock them. They can notice it, so they have to be in
        access.send_to."""
        person = await kit.person(user)

        async def action(entity: Any) -> dict[str, Any]:
            call = functions.contacts.BlockRequest if blocked else functions.contacts.UnblockRequest
            await client(call(utils.get_input_peer(entity)))
            return {"name": display_name(entity), "blocked": blocked}

        return reply(await kit.guarded("block_user", person.id, {"blocked": blocked}, action))

    @add(READ, listed=False)
    async def list_blocked(limit: Annotated[int, Field(ge=1, le=100)] = 100) -> CallToolResult:
        """People and bots the owner has blocked."""
        found = await client(functions.contacts.GetBlockedRequest(offset=0, limit=limit))
        known = {utils.get_peer_id(e): e for e in (*found.users, *found.chats)}
        blocked = []
        for b in found.blocked:
            chat_id = utils.get_peer_id(b.peer_id)
            entity = known.get(chat_id)
            blocked.append({**(person_brief(entity) if entity else {"id": chat_id}), "since": iso(b.date)})
        return reply({"blocked": blocked, "total": getattr(found, "count", len(blocked))})

    # -- joining and leaving --------------------------------------------------

    @add(WRITE, Access.FULL, listed=False)
    async def join_chat(
        chat: Annotated[str, Field(description="@username or t.me link of a public chat, or an invite link")],
    ) -> CallToolResult:
        """Join a group or subscribe to a channel. Members can see it, so a public chat has to be
        in access.send_to, and an invite link needs send_to = ["*"]."""
        invite = INVITE_LINK.match(chat.strip())
        if not invite:

            async def action(entity: Any) -> dict[str, Any]:
                if not isinstance(entity, types.Channel):
                    raise ValueError("this is not a public group or channel")
                await client(functions.channels.JoinChannelRequest(entity))
                return {"joined": display_name(entity)}

            return reply(await kit.guarded("join_chat", chat, {}, action))
        if not kit.app.send_list.any:
            raise Denied('joining by an invite link needs access.send_to = ["*"]')
        about = await client(functions.messages.CheckChatInviteRequest(invite.group(1)))
        if isinstance(about, types.ChatInviteAlready):
            return reply({**kit.brief(about.chat), "note": "already a member"})
        if getattr(about, "subscription_pricing", None):
            raise Denied("this link is a paid subscription, and this server never pays")
        title = getattr(about, "title", None) or display_name(getattr(about, "chat", None))
        with kit.app.audit.attempt("join_chat", title=title) as attempt:
            try:
                result = await client(functions.messages.ImportChatInviteRequest(invite.group(1)))
            except errors.InviteRequestSentError:
                attempt.done(result={"requested": True})
                return reply({"title": title, "requested": True, "note": "an admin has to let the owner in"})
            joined = kit.brief(result.chats[0]) if getattr(result, "chats", None) else {"title": title}
            attempt.done(result=joined)
        return reply({**joined, "joined": title})

    @add(DESTRUCTIVE, Access.FULL, listed=False)
    async def leave_chat(chat: Chat) -> CallToolResult:
        """Leave a group or unsubscribe from a channel. Its history stays with the others; coming
        back to a private one takes a new invitation."""

        async def action(entity: Any) -> dict[str, Any]:
            if isinstance(entity, types.Channel):
                await client(functions.channels.LeaveChannelRequest(entity))
            elif isinstance(entity, types.Chat):
                await client(functions.messages.DeleteChatUserRequest(entity.id, types.InputUserSelf()))
            else:
                raise ValueError("this is a private chat, not a group or channel")
            return {"left": display_name(entity)}

        return reply(await kit.guarded("leave_chat", chat, {}, action, created_groups=True))

    # -- invitations and requests ---------------------------------------------

    @add(READ, listed=False)
    async def list_join_requests(chat: Chat, limit: Annotated[int, Field(ge=1, le=100)] = 50) -> CallToolResult:
        """People asking to be let into a group or channel the owner runs."""
        entity = await tg.resolve(chat)
        request = functions.messages.GetChatInviteImportersRequest(
            entity, offset_date=None, offset_user=types.InputUserEmpty(), limit=limit, requested=True
        )
        found = await client(request)
        people = {u.id: u for u in found.users}
        waiting = [
            {**(person_brief(people[i.user_id]) if i.user_id in people else {"id": i.user_id}), "at": iso(i.date)}
            | ({"about": i.about} if i.about else {})
            for i in found.importers
        ]
        return reply({"chat": kit.brief(entity), "requests": waiting, "total": found.count})

    @add(DESTRUCTIVE, Access.FULL, listed=False)
    async def answer_join_request(chat: Chat, user: User, approve: bool) -> CallToolResult:
        """Let a person who asked into a group or channel, or turn them down."""
        person = await kit.person(user)

        async def action(entity: Any) -> dict[str, Any]:
            target = utils.get_input_user(person)
            await client(functions.messages.HideChatJoinRequestRequest(entity, target, approved=approve or None))
            return {"user_id": person.id, "name": display_name(person), "approved": approve}

        details = {"user": person.id, "approve": approve}
        return reply(await kit.guarded("answer_join_request", chat, details, action, created_groups=True))

    @add(READ, listed=False)
    async def list_invite_links(chat: Chat) -> CallToolResult:
        """Working invite links the owner made for a chat, and how many people used each."""
        entity = await tg.resolve(chat)
        request = functions.messages.GetExportedChatInvitesRequest(entity, types.InputUserSelf(), limit=100)
        links = [
            {
                "link": i.link,
                "title": i.title,
                "used": i.usage or 0,
                "limit": i.usage_limit,
                "expires": iso(i.expire_date),
            }
            for i in (await client(request)).invites
            if isinstance(i, types.ChatInviteExported)
        ]
        return reply(
            {"chat": kit.brief(entity), "links": [{k: v for k, v in i.items() if v is not None} for i in links]}
        )

    @add(DESTRUCTIVE, Access.FULL, listed=False)
    async def revoke_invite_link(chat: Chat, link: str) -> CallToolResult:
        """Make an invite link stop working. Those who joined with it stay."""

        async def action(entity: Any) -> dict[str, Any]:
            result = await client(functions.messages.EditExportedChatInviteRequest(entity, link, revoked=True))
            out: dict[str, Any] = {"revoked": True}
            new = getattr(result, "new_invite", None)  # the main link of a chat is replaced at once
            return {**out, "new_link": new.link} if new else out

        done = await kit.guarded("revoke_invite_link", chat, {}, action, created_groups=True, secret=("new_link",))
        return reply(done)

    # -- members --------------------------------------------------------------

    @add(READ)
    async def list_members(
        chat: Chat,
        query: Annotated[str, Field(description="Part of a name or username")] = "",
        role: Literal["all", "admins", "bots", "banned", "restricted"] = "all",
        limit: Annotated[int, Field(ge=1, le=200)] = 100,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> CallToolResult:
        """Members of a group, or its admins, bots, banned or restricted ones, with their roles.
        In a channel Telegram shows them only to admins."""
        entity = await tg.resolve(chat)
        if isinstance(entity, types.Chat):
            everybody = await basic_members(entity, query, role)
            return members_page(entity, everybody[offset : offset + limit], len(everybody), offset)
        if not isinstance(entity, types.Channel):
            raise ValueError("a private chat has no member list")
        wanted = {
            "all": types.ChannelParticipantsSearch(query) if query else types.ChannelParticipantsRecent(),
            "admins": types.ChannelParticipantsAdmins(),
            "bots": types.ChannelParticipantsBots(),
            "banned": types.ChannelParticipantsKicked(query),
            "restricted": types.ChannelParticipantsBanned(query),
        }[role]
        request = functions.channels.GetParticipantsRequest(entity, wanted, offset=offset, limit=limit, hash=0)
        try:
            found = await client(request)
        except errors.ChatAdminRequiredError:
            raise ValueError("only admins of this chat can see its members") from None
        known = {utils.get_peer_id(e): e for e in (*found.users, *found.chats)}
        return members_page(entity, [member_brief(p, known) for p in found.participants], found.count, offset)

    def members_page(entity: Any, members: list[dict[str, Any]], total: int, offset: int) -> CallToolResult:
        shown = fit(members)
        out = {"chat": kit.brief(entity), "members": shown, "total": total}
        if shown and offset + len(shown) < total:
            out["next_offset"] = offset + len(shown)
        return reply(out)

    async def basic_members(entity: Any, query: str, role: str) -> list[dict[str, Any]]:
        full = await client(functions.messages.GetFullChatRequest(entity.id))
        known = {u.id: u for u in full.users}
        listed = getattr(full.full_chat.participants, "participants", [])
        members = [member_brief(p, known) for p in listed]
        if role in ("banned", "restricted"):
            members = []
        elif role == "admins":
            members = [m for m in members if m["role"] != "member"]
        elif role == "bots":
            members = [m for m in members if getattr(known.get(m["id"]), "bot", False)]
        q = query.casefold().lstrip("@")
        return [m for m in members if q in f"{m.get('name')} {m.get('username')}".casefold()]

    def member_brief(p: Any, known: dict[int, Any]) -> dict[str, Any]:
        peer = getattr(p, "peer", None)
        member_id = utils.get_peer_id(peer) if peer else p.user_id
        entity = known.get(member_id)
        kind = type(p).__name__
        role = "owner" if "Creator" in kind else "admin" if "Admin" in kind else "member"
        if isinstance(p, types.ChannelParticipantBanned):
            role = "banned" if p.banned_rights.view_messages else "restricted"
        out = {**(person_brief(entity) if entity else {"id": member_id}), "role": role}
        if getattr(p, "rank", None):
            out["title"] = p.rank
        if getattr(p, "date", None):
            out["since"] = iso(p.date)
        if role == "restricted" and p.banned_rights.until_date:
            out["until"] = iso(p.banned_rights.until_date)
        return out

    @add(DESTRUCTIVE, Access.FULL, listed=False)
    async def restrict_member(
        chat: Chat,
        user: User,
        action: Annotated[
            Literal["mute", "unmute", "kick", "ban", "unban"],
            Field(description="mute: can read but not write; kick: out, may come back; ban: out for good"),
        ],
        until: Annotated[str | None, Field(description="End of a mute or ban, ISO datetime; default forever")] = None,
    ) -> CallToolResult:
        """Mute, kick or ban a member of a group or channel the owner runs, or take that back."""
        person = await kit.person(user)
        if until and action not in ("mute", "ban"):
            raise ValueError("until goes only with mute and ban")
        end = parse_when(until, "until", need_zone=True) if until else None
        if end and not SHORTEST <= end - datetime.now(UTC) <= LONGEST:
            raise ValueError("until must be 1 minute to 365 days ahead: Telegram takes anything else for forever")
        gone = types.ChatBannedRights(until_date=end, view_messages=True)
        silent = types.ChatBannedRights(until_date=end, send_messages=True, send_media=True, send_plain=True)
        steps = {"mute": [silent], "unmute": [NOBODY], "ban": [gone], "unban": [NOBODY], "kick": [gone, NOBODY]}[action]

        async def run(entity: Any) -> dict[str, Any]:
            target = utils.get_input_peer(person)
            if isinstance(entity, types.Chat):
                if action != "kick":
                    raise ValueError("in a basic group only kick is possible")
                await client(functions.messages.DeleteChatUserRequest(entity.id, utils.get_input_user(person)))
            elif isinstance(entity, types.Channel):
                for rights in steps:
                    await client(functions.channels.EditBannedRequest(entity, target, rights))
            else:
                raise ValueError("a private chat has no members; see block_user")
            return {"user_id": person.id, "name": display_name(person), "done": action}

        details = {"user": person.id, "action": action, "until": until}
        return reply(await kit.guarded("restrict_member", chat, details, run, created_groups=True))

    @add(READ, listed=False)
    async def admin_log(chat: Chat, query: str = "", limit: Annotated[int, Field(ge=1, le=100)] = 30) -> CallToolResult:
        """What admins did in a group or channel during the last 48 hours: deleted messages, bans,
        changed settings. Only for its admins."""
        entity = await tg.resolve(chat)
        if not isinstance(entity, types.Channel):
            raise ValueError("only supergroups and channels keep such a log")
        found = await client(functions.channels.GetAdminLogRequest(entity, q=query, max_id=0, min_id=0, limit=limit))
        names = {u.id: display_name(u) for u in found.users}
        events = []
        for e in found.events:
            action = to_json(e.action, kit.me_id)
            kind = action.pop("_").removeprefix("ChannelAdminLogEventAction")
            events.append({"at": iso(e.date), "admin": names.get(e.user_id), "did": kind, "details": action})
        return reply({"chat": kit.brief(entity), "events": fit(events), "total": len(events)})

    # -- topics and settings --------------------------------------------------

    @add(WRITE, Access.FULL, listed=False)
    async def create_topic(chat: Chat, title: Annotated[str, Field(min_length=1, max_length=128)]) -> CallToolResult:
        """Create a topic in a forum."""

        async def action(entity: Any) -> dict[str, Any]:
            result = await client(functions.messages.CreateForumTopicRequest(entity, title))
            ids = [u.id for u in result.updates if isinstance(u, types.UpdateMessageID)]
            return {"topic_id": ids[0] if ids else None, "title": title}

        return reply(await kit.guarded("create_topic", chat, {"title": title}, action, created_groups=True))

    @add(DESTRUCTIVE, Access.FULL, listed=False)
    async def edit_topic(
        chat: Chat,
        topic_id: int,
        title: Annotated[str | None, Field(min_length=1, max_length=128)] = None,
        closed: Annotated[bool | None, Field(description="Only admins can write in a closed topic")] = None,
    ) -> CallToolResult:
        """Rename, close or reopen a topic of a forum."""
        if title is None and closed is None:
            raise ValueError("nothing to change; give title or closed")

        async def action(entity: Any) -> dict[str, Any]:
            await client(functions.messages.EditForumTopicRequest(entity, topic_id, title=title, closed=closed))
            return {"topic_id": topic_id, "title": title, "closed": closed}

        details = {"topic_id": topic_id, "title": title, "closed": closed}
        return reply(await kit.guarded("edit_topic", chat, details, action, created_groups=True))

    @add(DESTRUCTIVE, Access.FULL, listed=False)
    async def edit_chat(
        chat: Chat,
        title: Annotated[str | None, Field(min_length=1, max_length=128)] = None,
        about: Annotated[str | None, Field(max_length=255, description="Description; empty string clears it")] = None,
        photo: Annotated[str | None, Field(description="Local picture inside an allowed folder")] = None,
        slow_mode: Annotated[
            Literal[0, 10, 30, 60, 300, 900, 3600] | None, Field(description="Seconds between messages of a member")
        ] = None,
        members_can_write: bool | None = None,
    ) -> CallToolResult:
        """Change the name, description, picture or rules of a group or channel the owner runs."""
        changes = {"title": title, "about": about, "photo": photo, "slow_mode": slow_mode}
        changes["members_can_write"] = members_can_write
        changes = {k: v for k, v in changes.items() if v is not None}
        if not changes:
            raise ValueError("nothing to change")
        picture = kit.local_file(photo) if photo else None

        async def before(entity: Any) -> dict[str, Any]:
            full = await kit.full_chat(entity)
            if slow_mode is not None or members_can_write is not None:
                only_group(entity)
            if slow_mode is not None and isinstance(entity, types.Chat):
                raise ValueError("a basic group has no slow mode")
            was: dict[str, Any] = {"title": entity.title, "about": full.about}
            if members_can_write is not None:
                was["members_could_not"] = to_json(entity.default_banned_rights, kit.me_id)
            return {"was": was}

        async def action(entity: Any) -> dict[str, Any]:
            basic = isinstance(entity, types.Chat)
            if title is not None:
                rename = functions.messages.EditChatTitleRequest(entity.id, title)
                await client(rename if basic else functions.channels.EditTitleRequest(entity, title))
            if about is not None:
                await client(functions.messages.EditChatAboutRequest(entity, about))
            if picture is not None:
                new = types.InputChatUploadedPhoto(file=await client.upload_file(str(picture)))
                replace = functions.messages.EditChatPhotoRequest(entity.id, new)
                await client(replace if basic else functions.channels.EditPhotoRequest(entity, new))
            if slow_mode is not None:
                await client(functions.channels.ToggleSlowModeRequest(entity, slow_mode))
            if members_can_write is not None:
                rights = entity.default_banned_rights or types.ChatBannedRights(until_date=None)
                rights.send_messages = rights.send_plain = rights.send_media = not members_can_write
                await client(functions.messages.EditChatDefaultBannedRightsRequest(entity, rights))
            return {"changed": sorted(changes)}

        return reply(await kit.guarded("edit_chat", chat, changes, action, before=before, created_groups=True))

    # -- statistics -----------------------------------------------------------

    @add(READ)
    async def chat_stats(chat: Chat) -> CallToolResult:
        """How a channel or group is doing: Telegram's own statistics where the owner may see
        them, and always numbers measured over its last 100 posts: views, forwards, reactions,
        posts per day, the best posts."""
        entity = await tg.resolve(chat)
        if isinstance(entity, types.User):
            raise ValueError("statistics are for channels and groups")
        out: dict[str, Any] = {"chat": kit.brief(entity), "members": (await members_of(entity))}
        posts = [m async for m in client.iter_messages(entity, limit=STATS_POSTS) if isinstance(m, types.Message)]
        out["measured"] = measure(entity, posts)
        try:
            official = await client.get_stats(entity) if isinstance(entity, types.Channel) else None
        except (errors.RPCError, TypeError, ValueError) as exc:
            out["official"] = None
            out["why_no_official"] = type(exc).__name__.removesuffix("Error")
        else:
            out["official"] = official_numbers(official) if official is not None else None
        return reply(out)

    async def members_of(entity: Any) -> int | None:
        if isinstance(entity, types.Chat):
            return entity.participants_count
        return (await kit.full_chat(entity)).participants_count


def official_numbers(stats: Any) -> dict[str, Any]:
    """The plain numbers of Telegram's statistics; its graphs need more calls and are left out."""
    out: dict[str, Any] = {"from": iso(stats.period.min_date), "to": iso(stats.period.max_date)}
    for name, value in vars(stats).items():
        if isinstance(value, types.StatsAbsValueAndPrev):
            out[name] = {"now": value.current, "before": value.previous}
        elif isinstance(value, types.StatsPercentValue) and value.total:
            out[f"{name}_pct"] = round(100 * value.part / value.total, 1)
    return out


def measure(entity: Any, messages: list[Any]) -> dict[str, Any]:
    """Numbers over the latest posts. An album counts once, by its first part's caption or views."""
    posts: dict[int, Any] = {}
    for m in messages:
        key = m.grouped_id or -m.id
        kept = posts.get(key)
        if kept is None or (m.message and not kept.message):
            posts[key] = m
    found = list(posts.values())
    if not found:
        return {"posts": 0}
    first, last = min(m.date for m in found), max(m.date for m in found)
    days = max((last - first).total_seconds() / 86400, 1 / 24)
    out: dict[str, Any] = {"posts": len(found), "from": iso(first), "to": iso(last)}
    out["posts_per_day"] = round(len(found) / days, 2) if len(found) > 1 else None

    def reactions(m: Any) -> int:
        return sum(r.count for r in m.reactions.results) if m.reactions else 0

    seen = [m for m in found if m.views]
    if seen:
        out["median_views"] = round(statistics.median(m.views for m in seen))
        out["median_forwards"] = statistics.median(m.forwards or 0 for m in seen)
        out["median_reactions"] = statistics.median(reactions(m) for m in seen)
        best = sorted(seen, key=lambda m: m.views, reverse=True)[:5]
    else:
        best = sorted((m for m in found if reactions(m)), key=reactions, reverse=True)[:5]
        out["writers"] = len({m.sender_id for m in found})
    out["best"] = [
        {
            "message_id": m.id,
            "link": message_link(entity, m.id),
            "date": iso(m.date),
            "views": m.views,
            "forwards": m.forwards,
            "reactions": reactions(m),
            "text": (m.message or "")[:200],
        }
        for m in best
    ]
    return out
