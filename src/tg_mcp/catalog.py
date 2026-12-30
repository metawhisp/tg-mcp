"""The catalog: every action of the Telegram API as data.

``methods.txt`` says by hand what each method does and which rule it falls under; the fields come
from Telethon's own classes. Nothing here talks to Telegram; ``rawcall`` does.
"""

from __future__ import annotations

import datetime as dt
import difflib
import functools
import importlib
import inspect
import math
import pkgutil
import re
import typing
from collections import Counter
from dataclasses import dataclass
from importlib import resources
from typing import Any

import telethon.tl.functions
import telethon.tl.types
from telethon.tl.alltlobjects import LAYER
from telethon.tl.tlobject import TLObject, TLRequest

from .config import Access

CHECKED_LAYER = 233  # of the Telegram API: methods.txt and the closed fields were checked against it
LEVELS = {
    "read": Access.READ,
    "draft": Access.DRAFT,
    "send": Access.SEND,
    "own": Access.FULL,
    "full": Access.FULL,
    "blind": Access.FULL,
}
UNSEEN = frozenset({"read", "draft", "own"})  # nobody but the owner sees it, so no send list applies
CLOSED = {
    "money": "it is about money, and this server never touches money",
    "login": "it could give the account away or lock its owner out",
    "calls": "it needs the sound and encryption of a real Telegram app",
    "secret": "secret chats live only on the device that opened them",
    "bots": "only bots may call it",
    "apps": "it is bookkeeping of the Telegram apps",
    "tool": "a tool of this server does it with checks this method cannot have",
    "new": "it is newer than this server, and nobody has checked yet what it can do",
}

# Fields and values no call may carry, whatever the method.
CLOSED_FIELDS = {
    "allow_paid_stars": "money",
    "allow_paid_floodskip": "money",
    "suggested_post": "money",
    "send_paid_messages_stars": "money",
    "subscription_pricing": "money",
    "paid_enabled": "money",
    "with_wallet": "money",
    "password": "login",
    "add_phone_privacy_exception": "login",
}
CLOSED_TYPES = {
    **dict.fromkeys(("Invoice", "LabeledPrice", "StarsAmount", "StarsSubscriptionPricing", "SuggestedPost"), "money"),
    **dict.fromkeys(("StarGift", "UserWallet", "InputInvoice", "InputPaymentCredentials"), "money"),
    "InputStorePaymentPurpose": "money",
    **dict.fromkeys(("InputCheckPasswordSRP", "InputPasskeyCredential", "InputSecureValue"), "login"),
    **dict.fromkeys(("InputEncryptedChat", "InputEncryptedFile"), "secret"),
    **dict.fromkeys(("ReplyMarkup", "InputBotInlineResult", "InputBotInlineMessageID"), "bots"),
    # What Telegram answers with, not what it takes.
    **dict.fromkeys(("MessageMedia", "WebPage", "Page", "PageBlock", "RichText", "RichMessage"), "apps"),
    **dict.fromkeys(("Chat", "User", "Document", "Photo", "Peer", "StoryItem", "WallPaper"), "apps"),
}
CLOSED_CONSTRUCTORS = {
    **dict.fromkeys(("InputMediaInvoice", "InputMediaPaidMedia", "InputMediaStakeDice", "ReactionPaid"), "money"),
    **dict.fromkeys(("WidgetQueryTypeSignData", "WidgetQueryTypeSentTransaction"), "money"),
    "InputPrivacyKeyNoPaidMessages": "money",
    **dict.fromkeys(("InputPrivacyKeyPhoneNumber", "InputPrivacyKeyAddedByPhone"), "login"),
    # They name people and channels by a bare number; the Input… ones beside them take a reference.
    **dict.fromkeys(("MessageEntityMentionName", "MediaAreaChannelPost"), "apps"),
}
# Values that reach something without naming a chat, or make Telegram open an address.
BLIND_CONSTRUCTORS = frozenset(
    {
        "InputMediaPhotoExternal",
        "InputMediaDocumentExternal",
        "InputMediaWebPage",
        "InputMediaWidget",
        "InputMediaWidgetId",
        "InputRichMessage",
        "InputRichMessageHTML",
        "InputRichMessageMarkdown",
        "InputWebDocument",
        "InputGroupCall",
        "InputGroupCallSlug",
        "InputGroupCallInviteMessage",
    }
)
# Fine to read about, but a call named this way is not a chat the send list could check.
GROUP_CALLS = frozenset({"InputGroupCall", "InputGroupCallSlug", "InputGroupCallInviteMessage"})

CHAT_KINDS = frozenset({"InputPeer", "InputUser", "InputChannel"})
CHAT_OR_OBJECT_KINDS = frozenset({"InputDialogPeer", "InputNotifyPeer", "InputGroupCall"})
# Plain numbers that stand for a chat: field -> who it may be.
NUMBERED_CHATS = {
    ("contacts.editCloseFriends", "id"): "person",
    ("messages.getChats", "id"): "basic group",
    ("InputPrivacyValueAllowChatParticipants", "chats"): "group",
    ("InputPrivacyValueDisallowChatParticipants", "chats"): "group",
}

_CAMEL = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")


@dataclass(frozen=True)
class FieldSpec:
    """One field of a method or of a nested object."""

    name: str
    kind: str  # int, str, bool, bytes, float, date, or the name of a Telegram type
    many: bool
    optional: bool
    chat: str | None = None  # what a chat reference here may be

    @property
    def label(self) -> str:
        if self.chat:
            text = self.chat
        elif self.kind in CHAT_KINDS:
            text = {"InputPeer": "chat", "InputUser": "person", "InputChannel": "channel or supergroup"}[self.kind]
        elif self.kind == "InputFile":
            text = "path of a local file"
        elif self.kind == "date":
            text = "ISO datetime with offset"
        elif self.kind == "bytes":
            text = "base64"
        else:
            text = self.kind
        return f"[{text}]" if self.many else text


@dataclass(frozen=True)
class Method:
    name: str
    rule: str
    about: str
    cls: type[TLRequest]

    @property
    def level(self) -> Access:
        return LEVELS.get(self.rule, Access.FULL)

    @property
    def closed(self) -> str | None:
        return CLOSED.get(self.rule)

    @property
    def fields(self) -> tuple[FieldSpec, ...]:
        return fields_of(self.cls, self.name)

    def signature(self) -> str:
        return _signature(self.name, self.fields)


def _signature(name: str, fields: tuple[FieldSpec, ...]) -> str:
    return f"{name}({', '.join(f.name + ('?' if f.optional else '') + ': ' + f.label for f in fields)})"


@functools.cache
def fields_of(cls: type, owner: str) -> tuple[FieldSpec, ...]:
    """The fields a caller may fill in. Closed ones and random ids are left out."""
    out = []
    for p in inspect.signature(cls.__init__).parameters.values():
        if p.name in ("self", "args", "kwargs"):
            continue
        kind, many, optional = _parse(p.annotation)
        if p.name == "random_id" or p.name in CLOSED_FIELDS or kind in CLOSED_TYPES:
            continue
        chat = NUMBERED_CHATS.get((owner, p.name))
        if kind == "int" and p.name == "chat_id":
            chat = "basic group"
        out.append(FieldSpec(p.name, kind, many, optional or p.default is None, chat))
    return tuple(out)


_PLAIN = {int: "int", str: "str", bool: "bool", bytes: "bytes", float: "float", dt.datetime: "date"}


def _parse(annotation: Any) -> tuple[str, bool, bool]:
    """(kind, is a list, may be left out) of a Telethon annotation."""
    if isinstance(annotation, typing.ForwardRef):
        annotation = annotation.__forward_arg__
    if isinstance(annotation, str):
        return annotation.rpartition(".")[2].removeprefix("Type"), False, False
    origin = typing.get_origin(annotation)
    if origin is typing.Union:
        (inner,) = [a for a in typing.get_args(annotation) if a is not type(None)]
        kind, many, _ = _parse(inner)
        return kind, many, True
    if origin is list:
        return _parse(typing.get_args(annotation)[0])[0], True, False
    return _PLAIN[annotation], False, False


def _modules(package: Any) -> list[Any]:
    return [importlib.import_module(f"{package.__name__}.{m.name}") for m in pkgutil.iter_modules(package.__path__)]


@functools.lru_cache(maxsize=1)
def installed() -> dict[str, type[TLRequest]]:
    """Every method the installed Telethon knows, by its name in Telegram's documentation. The
    wrappers at the root (invokeWithLayer and the like) are Telethon's own business."""
    found = {}
    for module in _modules(telethon.tl.functions):
        section = module.__name__.rpartition(".")[2]
        for name, cls in vars(module).items():
            if inspect.isclass(cls) and issubclass(cls, TLRequest) and cls.__module__ == module.__name__:
                short = name.removesuffix("Request")
                found[f"{section}.{short[0].lower()}{short[1:]}"] = cls
    return found


def read_table() -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    """methods.txt as {method: (rule, about)} and {section closed as a whole: rule}."""
    methods: dict[str, tuple[str, str]] = {}
    sections: dict[str, str] = {}
    section = ""
    for raw in resources.files(__package__).joinpath("methods.txt").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            section, _, rule = line[1:].partition("]")
            if rule.strip():
                sections[section] = rule.strip()
            continue
        rule, name, about = line.split(None, 2)
        if f"{section}.{name}" in methods:
            raise ValueError(f"methods.txt lists {section}.{name} twice")
        methods[f"{section}.{name}"] = (rule, about)
    return methods, sections


@functools.lru_cache(maxsize=1)
def methods() -> dict[str, Method]:
    listed, sections = read_table()
    checked = LAYER == CHECKED_LAYER
    out = {}
    for name, cls in installed().items():
        section = name.partition(".")[0]
        rule, about = listed.get(name) or (sections.get(section, "new"), "")
        if section in sections:
            rule = sections[section]
        if not checked and rule in LEVELS and rule != "read":
            rule = "new"  # it may have fields nobody has looked at, such as one that pays
        out[name] = Method(name, rule, about, cls)
    return out


def method(name: str) -> Method:
    """A method by name, however the caller writes its capitals."""
    known = methods()
    by_lower = {n.lower(): n for n in known}
    # Telethon's class names end in Request; so do some of Telegram's own names.
    for wanted in (name.strip().lower(), name.strip().lower().removesuffix("request")):
        if wanted in by_lower:
            return known[by_lower[wanted]]
    close = difflib.get_close_matches(name.strip().lower(), by_lower, n=3, cutoff=0.6)
    hint = f"; did you mean {', '.join(by_lower[c] for c in close)}?" if close else "; look it up with find_action"
    raise ValueError(f"there is no action {name!r}{hint}")


# -- nested objects -----------------------------------------------------------


@functools.lru_cache(maxsize=1)
def _type_modules() -> list[Any]:
    return [telethon.tl.types, *_modules(telethon.tl.types)]


@functools.cache
def constructors(kind: str) -> tuple[type[TLObject], ...]:
    """The objects a Telegram type can be, without the closed ones."""
    if kind in CLOSED_TYPES:
        return ()
    for module in _type_modules():
        union = getattr(module, f"Type{kind}", None)
        if union is not None:
            found = typing.get_args(union) or (union,)
            return tuple(c for c in found if inspect.isclass(c) and c.__name__ not in CLOSED_CONSTRUCTORS)
    return ()


def describe_type(kind: str) -> list[str]:
    return [_signature(c.__name__, fields_of(c, c.__name__)) for c in constructors(kind)]


SHORTHANDS = {
    "InputMessage": "a message id",
    "Reaction": "an emoji",
    "TextWithEntities": "plain text",
    "InputStickerSet": "the short name of a set",
    "InputDialogPeer": "a chat",
    "InputNotifyPeer": "a chat",
    "InputGroupCall": "the chat with the video chat",
}


def nested_types(fields: tuple[FieldSpec, ...]) -> list[str]:
    plain = {*_PLAIN.values(), *CHAT_KINDS, "InputFile"}
    return sorted({f.kind for f in fields if f.kind not in plain and not f.chat})


# -- search -------------------------------------------------------------------

_ENDINGS = ("ations", "ation", "ings", "ing", "ies", "ers", "ed", "er", "es", "s", "e", "y")
SMALL_WORDS = frozenset(
    ("a", "an", "the", "of", "to", "in", "my", "for", "and", "or", "on", "with", "from", "all", "i")
)


def _stem(word: str) -> str:
    for ending in _ENDINGS:
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            word = word[: -len(ending)]
            break
    return word[:-1] if len(word) > 3 and word[-1] == word[-2] else word  # banned, ban


def _words(text: str) -> list[str]:
    return [w.lower() for part in re.split(r"[^\w]|_", text) for w in _CAMEL.findall(part)]


class Index:
    """Search over (name, description) pairs. A rare word says more than a common one, the name
    more than the description, a whole word more than its beginning."""

    def __init__(self, entries: dict[str, str]):
        self._entries = {
            name: ({_stem(w) for w in _words(name)}, {_stem(w) for w in _words(about)})
            for name, about in entries.items()
        }
        self._seen = Counter(stem for in_name, in_about in self._entries.values() for stem in in_name | in_about)

    def rank(self, query: str) -> list[tuple[float, str]]:
        """Entries that fit, the best first; 1.0 is every word of the query in the name. Of equals,
        the name with fewer other words: "delete account" is deleteAccount, not deleteBusinessChatLink."""
        words = _words(query)
        stems = list(dict.fromkeys(_stem(w) for w in words if w not in SMALL_WORDS)) or [_stem(w) for w in words]
        weights = {s: math.log(1 + len(self._entries) / (1 + self._seen[s])) for s in stems}
        total = sum(weights.values())
        if not total:
            return []
        found = []
        for name, (in_name, in_about) in self._entries.items():
            points = sum(weights[s] * self._match(s, in_name, in_about) for s in stems) / total
            if points > 0.2:
                found.append((points, name))
        return sorted(found, key=lambda f: (-f[0], len(self._entries[f[1]][0]), f[1]))

    @staticmethod
    def _match(stem: str, in_name: set[str], in_about: set[str]) -> float:
        if stem in in_name:
            return 1.0
        if stem in in_about:
            return 0.8
        return 0.4 if len(stem) > 3 and any(w.startswith(stem) for w in in_name | in_about) else 0.0
