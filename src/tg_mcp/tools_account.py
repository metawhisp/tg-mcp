"""Tools for the account itself: profile, privacy, devices. Password, phone number, sign-in and
deleting the account are not here on purpose."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.types import CallToolResult
from pydantic import Field
from telethon import functions, utils
from telethon.tl import types

from .config import Access
from .kit import DESTRUCTIVE, READ, Kit, reply, steps
from .serialize import display_name, iso

Topic = Literal[
    "last_seen",
    "photo",
    "bio",
    "birthday",
    "forwards",
    "calls",
    "calls_peer_to_peer",
    "invites",
    "voice_messages",
    "music",
]
KEYS = {
    "last_seen": types.InputPrivacyKeyStatusTimestamp,
    "photo": types.InputPrivacyKeyProfilePhoto,
    "bio": types.InputPrivacyKeyAbout,
    "birthday": types.InputPrivacyKeyBirthday,
    "forwards": types.InputPrivacyKeyForwards,
    "calls": types.InputPrivacyKeyPhoneCall,
    "calls_peer_to_peer": types.InputPrivacyKeyPhoneP2P,
    "invites": types.InputPrivacyKeyChatInvite,
    "voice_messages": types.InputPrivacyKeyVoiceMessages,
    "music": types.InputPrivacyKeySavedMusic,
}
SWITCHES = {
    "archive_strangers": "archive_and_mute_new_noncontact_peers",
    "keep_archived_unmuted": "keep_archived_unmuted",
    "keep_archived_folders": "keep_archived_folders",
    "hide_read_time": "hide_read_marks",
    "strangers_need_premium": "new_noncontact_peers_require_premium",
}
People = Annotated[list[str | int], Field(max_length=100, description='"@username" or numeric user id')]


def register(kit: Kit) -> None:
    add, client = kit.add, kit.client

    def rules_brief(answer: Any) -> dict[str, Any]:
        names = {u.id: display_name(u) for u in answer.users}
        kinds = {type(rule) for rule in answer.rules}
        if types.PrivacyValueAllowAll in kinds:
            who = "everyone"
        elif types.PrivacyValueAllowContacts in kinds:
            who = "contacts"
        elif types.PrivacyValueAllowCloseFriends in kinds:
            who = "close_friends"
        else:
            who = "nobody"
        out: dict[str, Any] = {"who": who}
        for rule in answer.rules:
            side = "never" if "Disallow" in type(rule).__name__ else "always"
            if hasattr(rule, "users"):
                out[side] = [{"user_id": i, "name": names.get(i)} for i in rule.users]
            elif hasattr(rule, "chats"):
                out[f"{side}_groups"] = list(rule.chats)
            elif isinstance(rule, types.PrivacyValueAllowPremium):
                out["and_premium_users"] = True
        return out

    @add(READ, listed=False)
    async def get_privacy() -> CallToolResult:
        """Who can see the owner's last seen, photo, bio and birthday, link to them in forwards,
        call and invite them; and the global switches for strangers and read marks."""
        rules = {}
        for topic, key in KEYS.items():
            rules[topic] = rules_brief(await client(functions.account.GetPrivacyRequest(key())))
        settings = await client(functions.account.GetGlobalPrivacySettingsRequest())
        return reply({"rules": rules, "switches": switches_brief(settings, SWITCHES)})

    def switches_brief(settings: Any, names: Any) -> dict[str, bool]:
        return {name: bool(getattr(settings, SWITCHES[name])) for name in names}

    @add(DESTRUCTIVE, Access.FULL, listed=False)
    async def set_privacy(
        topic: Annotated[Topic | None, Field(description="Which rule to change")] = None,
        who: Annotated[Literal["everyone", "contacts", "nobody"] | None, Field(description="Needed with topic")] = None,
        always: Annotated[People, Field(description="People it is always open to")] = (),
        never: Annotated[People, Field(description="People it is never open to")] = (),
        archive_strangers: Annotated[bool | None, Field(description="Archive and mute new chats of strangers")] = None,
        hide_read_time: Annotated[bool | None, Field(description="Do not tell others when a message was read")] = None,
        keep_archived_unmuted: bool | None = None,
        keep_archived_folders: bool | None = None,
    ) -> CallToolResult:
        """Change one privacy rule, or the global switches. A rule is replaced as a whole, with its
        exceptions; the old one stays in this server's journal. The phone number is not here."""
        given = {
            "archive_strangers": archive_strangers,
            "hide_read_time": hide_read_time,
            "keep_archived_unmuted": keep_archived_unmuted,
            "keep_archived_folders": keep_archived_folders,
        }
        switches = {k: v for k, v in given.items() if v is not None}
        if (topic is None) != (who is None) or (topic is None and (always or never)):
            raise ValueError("a rule needs both topic and who")
        if topic is None and not switches:
            raise ValueError("nothing to change; give topic and who, or a switch")
        out: dict[str, Any] = {}
        open_to, closed_to = await kit.people(list(always)), await kit.people(list(never))
        async with kit.app.changing:
            with steps() as done:
                if topic is not None:
                    out["rule"] = await change_rule(topic, who, open_to, closed_to)
                    done.append(f"the rule for {topic}")
                if switches:
                    out["switches"] = await change_switches(switches)
        return reply(out)

    async def change_switches(switches: dict[str, bool]) -> dict[str, bool]:
        """Telegram replaces all switches at once, so the others are read first and sent back.
        Returns what they are now: one that needs Premium may stay as it was."""
        settings = await client(functions.account.GetGlobalPrivacySettingsRequest())
        was = switches_brief(settings, switches)
        for name, on in switches.items():
            setattr(settings, SWITCHES[name], on or None)
        with kit.app.audit.attempt("set_privacy", switches=switches, was=was) as attempt:
            now = await kit.change(functions.account.SetGlobalPrivacySettingsRequest(settings))
            attempt.done(result=switches_brief(now, switches))
        return switches_brief(now, switches)

    async def change_rule(topic: str, who: str, always: list[Any], never: list[Any]) -> dict[str, Any]:
        key = KEYS[topic]()
        rules: list[Any] = []
        if never:
            rules.append(types.InputPrivacyValueDisallowUsers([utils.get_input_user(u) for u in never]))
        if always:
            rules.append(types.InputPrivacyValueAllowUsers([utils.get_input_user(u) for u in always]))
        rules += {
            "everyone": [types.InputPrivacyValueAllowAll()],
            "contacts": [types.InputPrivacyValueAllowContacts(), types.InputPrivacyValueDisallowAll()],
            "nobody": [types.InputPrivacyValueDisallowAll()],
        }[who]
        was = rules_brief(await client(functions.account.GetPrivacyRequest(key)))
        details = {"always": [u.id for u in always], "never": [u.id for u in never]}
        with kit.app.audit.attempt("set_privacy", topic=topic, who=who, **details, was=was) as attempt:
            now = rules_brief(await kit.change(functions.account.SetPrivacyRequest(key, rules)))
            attempt.done(result=now)
        return {"topic": topic, "was": was, "now": now}

    @add(DESTRUCTIVE, Access.FULL, listed=False)
    async def edit_profile(
        first_name: Annotated[str | None, Field(min_length=1, max_length=64)] = None,
        last_name: Annotated[str | None, Field(max_length=64, description="Empty string removes it")] = None,
        bio: Annotated[str | None, Field(max_length=140, description="Empty string removes it")] = None,
        photo: Annotated[str | None, Field(description="Local picture inside an allowed folder")] = None,
    ) -> CallToolResult:
        """Change the owner's name, bio or profile photo, which everybody sees."""
        texts = {"first_name": first_name, "last_name": last_name, "bio": bio}
        texts = {k: v for k, v in texts.items() if v is not None}
        if not texts and photo is None:
            raise ValueError("nothing to change")
        picture = kit.local_file(photo) if photo else None
        me = await client(functions.users.GetFullUserRequest(types.InputUserSelf()))
        user = next((u for u in me.users if u.id == kit.me_id), kit.tg.me)
        was = {"first_name": user.first_name, "last_name": user.last_name, "bio": me.full_user.about}
        with kit.app.audit.attempt(
            "edit_profile", **texts, photo=str(picture) if picture else None, was=was
        ) as attempt:
            with steps() as done:
                if texts:
                    names = {"first_name": first_name, "last_name": last_name}
                    await kit.change(functions.account.UpdateProfileRequest(**names, about=bio))
                    done.append("name and bio")
                if picture:
                    handle = await client.upload_file(str(picture))
                    await kit.change(functions.photos.UploadProfilePhotoRequest(file=handle))
            attempt.done()
        return reply({"changed": sorted(texts) + (["photo"] if picture else []), "was": was})

    @add(READ, listed=False)
    async def list_devices() -> CallToolResult:
        """Where the account is signed in: device, app, country, last active. Something unknown
        there is a reason to end that session in a Telegram app."""
        found = await client(functions.account.GetAuthorizationsRequest())
        devices = [
            {
                "device": a.device_model,
                "app": f"{a.app_name} {a.app_version}".strip(),
                "system": f"{a.platform} {a.system_version}".strip(),
                "country": a.country,
                "last_active": iso(a.date_active),
                "signed_in": iso(a.date_created),
                **({"this_server": True} if a.current else {}),
                **({"official_app": True} if a.official_app else {}),
                **({"unconfirmed": True} if a.unconfirmed else {}),
            }
            for a in found.authorizations
        ]
        devices.sort(key=lambda d: d["last_active"] or "", reverse=True)
        return reply({"devices": devices})
