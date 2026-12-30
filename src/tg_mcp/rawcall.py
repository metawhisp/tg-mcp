"""Calling a Telegram method the catalog allows: JSON in, checks, JSON out."""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from telethon import errors, functions, utils
from telethon.tl import types
from telethon.tl.tlobject import TLObject, TLRequest

from .catalog import (
    BLIND_CONSTRUCTORS,
    CHAT_KINDS,
    CLOSED,
    CLOSED_CONSTRUCTORS,
    CLOSED_FIELDS,
    CLOSED_TYPES,
    GROUP_CALLS,
    SHORTHANDS,
    UNSEEN,
    FieldSpec,
    Method,
    constructors,
    fields_of,
)
from .config import Access
from .guard import Denied, inside, not_secret
from .kit import MAX_ANSWER, Kit, agreed, parse_when, timed
from .serialize import HIDDEN, SERVICE_ACCOUNTS, has_login_codes, iso

_REQUIRED = object()
# Calls that change or delete messages by their ids, and the field with the chat, if there is one.
CHANGES_TEXT = {
    "messages.editMessage": "peer",
    "messages.deleteMessages": None,
    "messages.deleteScheduledMessages": "peer",
    "messages.deleteQuickReplyMessages": None,
    "messages.deleteQuickReplyShortcut": None,
    "channels.deleteMessages": "channel",
}
# What a reading method means when these are left out: from the start, no filter.
_READ_DEFAULTS: dict[tuple[str, str], Any] = {
    **{(name, "int"): 0 for name in ("offset", "offset_id", "offset_rate", "offset_topic", "add_offset")},
    **{(name, "int"): 0 for name in ("max_id", "min_id")},
    ("limit", "int"): 50,
    ("offset", "str"): "",
    ("q", "str"): "",
    ("increment", "bool"): False,
    ("offset_peer", "InputPeer"): types.InputPeerEmpty(),
    ("offset_user", "InputUser"): types.InputUserEmpty(),
    ("filter", "MessagesFilter"): types.InputMessagesFilterEmpty(),
    ("filter", "ChannelParticipantsFilter"): types.ChannelParticipantsRecent(),
}
_ALWAYS_DEFAULTS = {("hash", "int"): 0, ("offset", "str"): ""}
_NO_CHAT_CLASSES = re.compile(r"Input(Peer|User|Channel)(Empty|Self|Chat|User|Channel)?(FromMessage)?")


class Builder:
    """Turns the caller's JSON into a request, and notes every chat the request names."""

    def __init__(self, kit: Kit, *, reading: bool):
        self.kit = kit
        self.reading = reading
        self.unrestricted = kit.cfg.access >= Access.FULL and kit.app.send_list.any
        self.chats: dict[int, Any] = {}
        self.uploads: list[tuple[Any, str, Path]] = []

    async def request(self, method: Method, params: dict[str, Any]) -> TLRequest:
        params = dict(params)
        if self.reading and params.get("increment"):
            raise Denied("increment=true counts a view, which others see; leave it out")
        if any(f.name == "no_webpage" for f in method.fields) and "no_webpage" not in params:
            params["no_webpage"] = True
        if params.get("no_webpage") is False:
            self._blind("a link preview makes Telegram open the address")
        return await self._object(method.cls, method.name, params, "")

    async def upload(self) -> None:
        """Send the files to Telegram's servers. Called only once the call itself is allowed."""
        for owner, name, path in self.uploads:
            setattr(owner, name, await self.kit.client.upload_file(str(path)))

    def _blind(self, why: str) -> None:
        if self.reading or not self.unrestricted:
            raise Denied(f'{why}; that needs access.level = "full" and access.send_to = ["*"]')

    async def _object(self, cls: type, owner: str, values: Any, path: str) -> Any:
        if not isinstance(values, dict):
            raise ValueError(f"{path or 'params'} must be an object")
        values = {k: v for k, v in values.items() if k != "_" and v is not None}
        specs = {f.name: f for f in fields_of(cls, owner)}
        kwargs: dict[str, Any] = {}
        for name in values:
            if name in CLOSED_FIELDS and values[name]:
                raise Denied(f"{_join(path, name)} is closed at every level: {CLOSED[CLOSED_FIELDS[name]]}")
            if name not in specs and name not in CLOSED_FIELDS:
                raise ValueError(
                    f"{_join(path, name)}: {owner} has no such field; it takes {', '.join(specs) or 'none'}"
                )
        for name, spec in specs.items():
            if name in values:
                kwargs[name] = await self._value(spec, values[name], _join(path, name))
                continue
            default = self._default(cls, spec, values)
            if default is _REQUIRED:
                raise ValueError(f"{_join(path, name)} is missing: {spec.label}")
            kwargs[name] = default
        try:
            built = cls(**kwargs)
        except TypeError:
            raise Denied(f"{path or owner} cannot be used without fields that are closed") from None
        self.uploads += [(built, name, v) for name, v in kwargs.items() if isinstance(v, Path)]
        return built

    def _default(self, cls: type, spec: FieldSpec, values: dict[str, Any]) -> Any:
        if spec.optional:
            return None
        key = (spec.name, spec.kind)
        if not spec.many and key in _ALWAYS_DEFAULTS:
            return _ALWAYS_DEFAULTS[key]
        if self.reading and not spec.many and key in _READ_DEFAULTS:
            return _READ_DEFAULTS[key]
        if cls is types.InputMediaUploadedDocument and spec.name in ("attributes", "mime_type") and values.get("file"):
            attributes, mime = utils.get_attributes(str(values["file"]))
            return attributes if spec.name == "attributes" else mime
        if cls is types.TextWithEntities and spec.name == "entities":
            return []
        if cls is types.Poll and spec.name in ("id", "hash"):
            return 0
        return _REQUIRED

    async def _value(self, spec: FieldSpec, value: Any, path: str) -> Any:
        if spec.many:
            if not isinstance(value, list):
                raise ValueError(f"{path} must be a list of {spec.label}")
            return [await self._one(spec, v, f"{path}[{n}]") for n, v in enumerate(value)]
        return await self._one(spec, value, path)

    async def _one(self, spec: FieldSpec, value: Any, path: str) -> Any:
        if spec.chat:
            return await self._numbered(spec.chat, value, path)
        if spec.kind in _PLAIN_VALUES:
            try:
                return _PLAIN_VALUES[spec.kind](value)
            except (TypeError, ValueError, binascii.Error):
                raise ValueError(f"{path} must be {spec.label}; got {str(value)[:80]!r}") from None
        if spec.kind == "date":
            return parse_when(str(value), path, need_zone=True)
        if spec.kind == "InputFile":
            return self._file(value, path)
        if spec.kind in CHAT_KINDS:
            return await self._chat(spec.kind, value, path)
        return await self._nested(spec.kind, value, path)

    # -- chats ----------------------------------------------------------------

    async def _entity(self, ref: Any, path: str) -> Any:
        if not isinstance(ref, str | int) or isinstance(ref, bool):
            raise ValueError(f"{path} must be a chat: a numeric id, @username, t.me link or me")
        entity = await self.kit.tg.resolve(ref)
        chat_id = utils.get_peer_id(entity)
        if chat_id in SERVICE_ACCOUNTS:
            raise Denied("the chat where Telegram sends login codes is closed to this tool")
        self.chats[chat_id] = entity
        return entity

    async def _chat(self, kind: str, value: Any, path: str) -> Any:
        entity = await self._entity(value, path)
        try:
            return _TO_INPUT[kind](entity)
        except TypeError:
            wanted = "a person" if kind == "InputUser" else "a channel or supergroup"
            raise ValueError(f"{path} must be {wanted}") from None

    async def _numbered(self, wanted: str, value: Any, path: str) -> int:
        entity = await self._entity(value, path)
        fits = {
            "person": isinstance(entity, types.User),
            "basic group": isinstance(entity, types.Chat),
            "group": isinstance(entity, types.Chat) or getattr(entity, "megagroup", False),
        }[wanted]
        if not fits:
            hint = "; for supergroups and channels there is a channels.… method" if wanted == "basic group" else ""
            raise ValueError(f"{path} must be a {wanted}{hint}")
        return entity.id

    async def _group_call(self, value: Any, path: str) -> Any:
        entity = await self._entity(value, path)
        call = (await self.kit.full_chat(entity)).full_chat.call
        if call is None:
            raise ValueError(f"{path}: this chat has no video chat now")
        return types.InputGroupCall(id=call.id, access_hash=call.access_hash)

    # -- files and nested objects ---------------------------------------------

    def _file(self, value: Any, path: str) -> Path:
        if not isinstance(value, str):
            raise ValueError(f"{path} must be the path of a local file")
        file = not_secret(inside(Path(value), self.kit.cfg.send_roots), self.kit.cfg.home)
        if not file.is_file():
            raise ValueError(f"{path}: {value} is not a file")
        return file

    async def _nested(self, kind: str, value: Any, path: str) -> Any:
        if kind in CLOSED_TYPES:
            raise Denied(f"{path} is closed at every level: {CLOSED[CLOSED_TYPES[kind]]}")
        if isinstance(value, str | int) and not isinstance(value, bool):
            short = await self._shorthand(kind, value, path)
            if short is not None:
                return short
            value = {"_": value}
        if not isinstance(value, dict):
            raise ValueError(f"{path} must be an object of type {kind}")
        options = {c.__name__.lower(): c for c in constructors(kind)}
        name = str(value.get("_") or "")
        if not name and len(options) == 1:
            (cls,) = options.values()
        else:
            reason = {n.lower(): r for n, r in CLOSED_CONSTRUCTORS.items()}.get(name.lower())
            if reason:
                raise Denied(f"{path}: {name} is closed at every level: {CLOSED[reason]}")
            if name.lower() not in options:
                known = ", ".join(c.__name__ for c in options.values())
                hint = f" or {SHORTHANDS[kind]}" if kind in SHORTHANDS else ""
                raise ValueError(f'{path} needs "_" set to one of: {known}{hint}')
            cls = options[name.lower()]
        if _NO_CHAT_CLASSES.fullmatch(cls.__name__):
            raise ValueError(f"{path}: name the chat itself, not {cls.__name__}")
        if cls.__name__ in BLIND_CONSTRUCTORS and not (self.reading and cls.__name__ in GROUP_CALLS):
            self._blind(f"{path}: {cls.__name__} reaches something this server cannot check")
        return await self._object(cls, cls.__name__, value, path)

    async def _shorthand(self, kind: str, value: str | int, path: str) -> Any:
        if kind == "InputMessage" and str(value).isdigit():
            return types.InputMessageID(int(value))
        if kind == "InputDialogPeer":
            return types.InputDialogPeer(await self._chat("InputPeer", value, path))
        if isinstance(value, str) and value.lower() in {c.__name__.lower() for c in constructors(kind)}:
            return None  # the name of an object without fields
        if kind == "InputNotifyPeer":
            return types.InputNotifyPeer(await self._chat("InputPeer", value, path))
        if kind == "InputGroupCall":
            return await self._group_call(value, path)
        if isinstance(value, str):
            if kind == "Reaction":
                return types.ReactionEmoji(value)
            if kind == "TextWithEntities":
                return types.TextWithEntities(value, [])
            if kind == "InputStickerSet":
                return types.InputStickerSetShortName(value.rpartition("/")[2])
        return None


def _join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _int(value: Any) -> int:
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        raise ValueError
    return int(value)


def _bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError
    return value


def _str(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError
    return value


_PLAIN_VALUES = {
    "int": _int,
    "str": _str,
    "bool": _bool,
    "float": float,
    "bytes": lambda v: base64.b64decode(_str(v), validate=True),
}
_TO_INPUT = {
    "InputPeer": utils.get_input_peer,
    "InputUser": utils.get_input_user,
    "InputChannel": utils.get_input_channel,
}


# -- running ------------------------------------------------------------------


async def read(kit: Kit, method: Method, params: dict[str, Any]) -> dict[str, Any]:
    if method.rule != "read" and not method.closed:
        raise ValueError(
            f"{method.name} changes something or is seen by others: call it with run_action, "
            f'which needs access.level = "{method.level.name.lower()}"'
        )
    _check_open(kit, method)
    request = await Builder(kit, reading=True).request(method, params)
    return answer(method, await _invoke(kit, request), kit.me_id)


async def run(kit: Kit, method: Method, params: dict[str, Any]) -> dict[str, Any]:
    """A call that changes something: allowed by level, every chat in it allowed by the send
    list, and between two lines of the journal."""
    if method.rule == "read":
        return await read(kit, method, params)
    audit = kit.app.audit
    try:
        _check_open(kit, method)
        builder = Builder(kit, reading=False)
        request = await builder.request(method, params)
        chats = list(builder.chats)
        if method.rule not in UNSEEN:
            for entity in builder.chats.values():
                await kit.check_target(method.name, entity, {"params": params, "chats": chats})
        was = await texts_before(kit, method, request)
    except Exception as exc:
        if not getattr(exc, "journaled", False):
            audit.refused(method.name, exc, params=params)
        raise
    fields = {"params": params, "chats": chats, "chat_id": chats[0] if len(chats) == 1 else None}
    if was:
        fields["was"] = was
    # Where a "blind" method writes is not known, so it may be Saved Messages too.
    where = {*chats, kit.me_id} if method.rule == "blind" else chats
    # Not in the middle of a tool that reads a folder or somebody's rights and writes them back.
    async with kit.app.changing if method.level == Access.FULL else contextlib.nullcontext():
        with kit.attempt(method.name, where, **fields) as attempt:
            await builder.upload()
            result = agreed(await _invoke(kit, request))
            attempt.done(result=type(result).__name__)
    return answer(method, result, kit.me_id)


async def texts_before(kit: Kit, method: Method, request: TLRequest) -> list[dict[str, Any]]:
    """The texts a call is about to change or delete, for the journal."""
    if method.name not in CHANGES_TEXT:
        return []
    chat = getattr(request, CHANGES_TEXT[method.name] or "", None)
    ids = getattr(request, "id", None)  # none: everything under a quick reply
    ids = [ids] if isinstance(ids, int) else ids
    # Scheduled messages and quick replies have numbers of their own.
    quick = getattr(request, "quick_reply_shortcut_id", None) or getattr(request, "shortcut_id", None)
    if quick:
        found = (await kit.client(functions.messages.GetQuickReplyMessagesRequest(quick, hash=0, id=ids))).messages
    elif method.name == "messages.deleteScheduledMessages" or getattr(request, "schedule_date", None):
        found = (await kit.client(functions.messages.GetScheduledMessagesRequest(chat, ids))).messages
    else:
        found = await kit.client.get_messages(chat, ids=ids)
    kept = [m for m in found if m is not None and getattr(m, "message", None) and not has_login_codes(m)]
    return [{"message_id": m.id, "text": m.message} for m in kept]


def _check_open(kit: Kit, method: Method) -> None:
    if method.closed:
        raise Denied(f"{method.name} is closed at every level: {method.closed}. {method.about}".strip())
    if kit.cfg.access < method.level:
        raise Denied(
            f'{method.name} needs access.level = "{method.level.name.lower()}"; '
            f'the owner has set "{kit.cfg.access.name.lower()}"'
        )
    if method.rule == "blind" and not kit.app.send_list.any:
        raise Denied(
            f'{method.name} needs access.send_to = ["*"]: it reaches people or chats, or an address, '
            "that this server cannot check against a list"
        )


async def _invoke(kit: Kit, request: TLRequest) -> Any:
    try:
        return await kit.client(timed(request))
    except errors.StatsMigrateError as exc:  # statistics live on another server; Telethon's get_stats does the same
        sender = await kit.client._borrow_exported_sender(exc.dc)
        try:
            return await sender.send(request)
        finally:
            await kit.client._return_exported_sender(sender)


# -- results ------------------------------------------------------------------


def answer(method: Method, result: Any, me_id: int) -> dict[str, Any]:
    out: dict[str, Any] = {"action": method.name, "result": to_json(result, me_id)}
    cut = shrink(out, MAX_ANSWER)
    if cut:
        out["cut"] = {"left_out": cut, "note": "ask for less at once: limit, offset, min_id and the like"}
    return out


_DROP = frozenset({"stripped_thumb", "thumbs", "video_thumbs", "sizes", "video_sizes"})
# A token that opens Telegram's websites as the owner, and the code of a gift they have won.
_SECRET = frozenset({"autologin_token", "gift_code_slug"})
_PEOPLE_AND_CHATS = (types.User, types.Chat, types.Channel, types.ChatForbidden, types.ChannelForbidden)
_PEERS = (types.PeerUser, types.PeerChat, types.PeerChannel)
_CHANNEL_NUMBERS = frozenset({"channel_id", "linked_chat_id", "personal_channel_id", "linked_monoforum_id"})
_GROUP_NUMBERS = frozenset({"chat_id", "migrated_from_chat_id"})
_SAFE_INT = 2**53  # beyond it many JSON readers lose the last digits


def to_json(value: Any, me_id: int) -> Any:
    """Telethon's answer as plain JSON. Chats are marked ids that every tool takes back; empty
    fields, thumbnails, login codes and the owner's phone number are left out."""
    if isinstance(value, bool) or value is None or isinstance(value, str | float):
        return value
    if isinstance(value, int):
        return value if abs(value) < _SAFE_INT else str(value)
    if isinstance(value, datetime):
        return iso(value)
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    if isinstance(value, list | tuple):
        return [to_json(v, me_id) for v in value if not (isinstance(v, types.JsonObjectValue) and v.key in _SECRET)]
    if isinstance(value, dict):
        return {k: to_json(v, me_id) for k, v in value.items()}
    if not isinstance(value, TLObject):
        return str(value)
    if isinstance(value, _PEERS):
        return utils.get_peer_id(value)
    name = type(value).__name__
    if _NO_CHAT_CLASSES.fullmatch(name):
        if name in ("InputPeerSelf", "InputUserSelf"):
            return me_id
        return None if name.endswith("Empty") else utils.get_peer_id(utils.get_input_peer(value))
    return _object_json(value, name, me_id)


def _object_json(value: TLObject, name: str, me_id: int) -> dict[str, Any]:
    if isinstance(value, types.Message | types.MessageService) and has_login_codes(value):
        return {"_": name, "id": value.id, "date": iso(value.date), "message": HIDDEN}
    out: dict[str, Any] = {"_": name}
    chat = isinstance(value, _PEOPLE_AND_CHATS)
    for field in fields_with_everything(type(value)):
        v = getattr(value, field, None)
        if v is None or v is False or v == [] or field in _DROP or field in _SECRET:
            continue
        if chat and field in ("access_hash", "photo"):
            continue
        if field == "phone" and isinstance(value, types.User) and (value.is_self or value.id == me_id):
            continue
        if field == "id" and chat:
            out["id"] = utils.get_peer_id(value)
        elif field == "id" and isinstance(value, types.ChannelFull):
            out["id"] = utils.get_peer_id(types.PeerChannel(v))
        elif field == "id" and isinstance(value, types.ChatFull):
            out["id"] = -v
        elif field in _CHANNEL_NUMBERS and isinstance(v, int):
            out[field] = utils.get_peer_id(types.PeerChannel(v))
        elif field in _GROUP_NUMBERS and isinstance(v, int):
            out[field] = -v
        else:
            out[field] = to_json(v, me_id)
    return out


def fields_with_everything(cls: type) -> tuple[str, ...]:
    found = _FIELD_NAMES.get(cls)
    if found is None:
        import inspect

        params = inspect.signature(cls.__init__).parameters
        found = _FIELD_NAMES[cls] = tuple(n for n in params if n not in ("self", "args", "kwargs"))
    return found


_FIELD_NAMES: dict[type, tuple[str, ...]] = {}


def shrink(data: dict[str, Any], limit: int) -> dict[str, int]:
    """Cut the ends of the longest lists, then of the longest texts, until the answer fits.
    Returns how much is missing from where."""
    cut: dict[str, int] = {}
    while (size := _size(data)) > limit:
        lists = [(path, v) for path, v in _walk(data) if isinstance(v, list) and len(v) > 1]
        if lists:
            path, longest = max(lists, key=lambda pair: _size(pair[1]))
            excess, dropped = size - limit, 0
            while len(longest) > 1 and excess > 0:
                excess -= _size(longest.pop()) + 2
                dropped += 1
            cut[path] = cut.get(path, 0) + dropped
            continue
        holder, key, path = max(_texts(data), key=lambda t: len(t[0][t[1]]))
        text = holder[key]
        keep = max(len(text) - (size - limit) - 100, 200)
        if keep >= len(text):
            break
        holder[key] = text[:keep]
        cut[f"{path} (characters)"] = cut.get(f"{path} (characters)", 0) + len(text) - keep
    return cut


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _walk(value: Any, path: str = "") -> Any:
    yield path, value
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _walk(v, _join(path, k))
    elif isinstance(value, list):
        for v in value:
            yield from _walk(v, f"{path}[]")


def _texts(data: Any) -> list[tuple[Any, Any, str]]:
    found: list[tuple[Any, Any, str]] = []
    for path, v in _walk(data):
        pairs = v.items() if isinstance(v, dict) else enumerate(v) if isinstance(v, list) else ()
        found += [(v, k, _join(path, str(k))) for k, item in pairs if isinstance(item, str)]
    return found or [({"": ""}, "", "")]
