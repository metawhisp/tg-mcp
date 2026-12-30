"""open_loops and dossier: what hangs between the owner and one person, and how the two of them talk.

Everything is read from the chat itself each time, so whatever has been answered since is simply
no longer there. Questions, requests and promises are found by their words: a guess, and each
item says which words it rests on. All lists of messages are oldest first.
"""

from __future__ import annotations

import re
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from telethon.tl import types

from .style import URL, WORD

Kind = Literal["you_owe", "you_promised", "they_owe", "they_promised"]
KINDS: tuple[Kind, ...] = ("you_owe", "you_promised", "they_owe", "they_promised")
MAX_PROMISES = 3  # of one side in one chat: the latest say more than the old ones
NEXT_TALK = timedelta(minutes=5)  # sooner than this it is still the same breath
NEW_TALK = timedelta(hours=8)  # a pause after which the next message starts a new conversation


def _any(*words: str) -> re.Pattern:
    return re.compile(rf"(?<!\w)(?:{'|'.join(words)})(?!\w)", re.IGNORECASE)


REQUEST = _any(
    r"плиз|плз|пжл?|пжлст|пожалуйста|будь(?:те)? добры?",
    r"подскажи(?:те)?|скинь(?:те)?|кинь(?:те)?|пришлите|пришли (?:мне|сюда|плиз|пож\w*|файл|фот\w+|ссыл\w+)",
    r"отправь(?:те)?|посмотри(?:те)?|глянь(?:те)?|проверь(?:те)?|чекни(?:те)?|напиши(?:те)?|отпиши(?:те)?(?:сь)?",
    r"позвони(?:те)?|набери(?:те)?|сделай(?:те)?|ответь(?:те)?|напомни(?:те)?|дай(?:те)? знать|жду",
    r"please|pls|plz|let me know|send me|get back to me|waiting for|could you|can you|would you",
)
_DO = (
    r"сделаю|пришлю|вышлю|отправлю|скину|кину|закину|напишу|отпишу(?:сь)?|посмотрю|гляну|проверю|чекну|позвоню|наберу|"
    r"отвечу|подготовлю|узнаю|уточню|спрошу|передам|оплачу|переведу|верну|принесу|привезу|доделаю|допишу|соберу|"
    r"оформлю|забронирую|закажу|куплю|найду|поищу|пофикшу|исправлю|дам знать|вернусь с"
)
_WILL = (
    r"(?:i(?:'|’)ll|i will|we(?:'|’)ll|we will|i(?:'|’)m going to|let me) (?:\w+ )?(?:send|check|do|write|call|"
    r"get back|let you know|look|finish|fix|share|forward|ask|find out|pay|bring|book|prepare|update)"
)
PROMISE = _any(_DO, _WILL)
# "не пришлю", "когда пришлю", "если успею, пришлю"; but "когда приеду, пришлю" is a promise.
NOT_PROMISED = re.compile(
    rf"(?<!\w)(?:(?:не|когда|when)\s+|(?:если|if)\s+(?:[\w'’]+,?\s+){{0,3}})(?:{_DO}|{_WILL})", re.IGNORECASE
)
# Kept by writing again: "ща гляну", "напишу", "I'll let you know".
SOON = _any(
    r"ща|щас|сейчас|сек|секунду|минут\w+|right now|one sec|just a (?:sec|minute|moment)",
    r"напишу|отпишу(?:сь)?|отвечу|дам знать|скажу|let you know|get back|write|call you",
)
DONE = _any(
    r"готово|сделала?|прислала?|выслала?|отправила?|скинула?|кинула?|закинула?|написала?|посмотрела?|глянула?|проверила?",
    r"позвонила?|узнала?|уточнила?|спросила?|передала?|оплатила?|перев[её]ла?|вернула?|доделала?|дописала?|купила?",
    r"заказала?|наш[её]л|нашла|исправила?|done|sent|fixed|finished|paid|checked|called|here it is|here you go",
)
RECEIVED = _any(r"получила?|приш[её]л|пришло|пришла|дош[её]л|дошло|received|got it")
SETTLED = _any(
    r"разобрал(?:ся|ась)|наш[её]л|нашла|вижу уже|уже не (?:надо|нужно)|не ?актуально|вопрос снят|отбой|вс[её] ок",
    r"never ?mind|nvm|found it|figured it out|no longer needed|sorted",
)


@dataclass
class Loop:
    kind: Kind
    message: Any
    why: str  # question | request | voice | promise


def ask_of(message: Any) -> str | None:
    """Why a message wants an answer, if it does."""
    text = URL.sub(" ", message.message or "")
    if "?" in text:
        return "question"
    if REQUEST.search(text):
        return "request"
    return "voice" if getattr(message, "voice", None) else None


def reacted(message: Any, *, by_owner: bool) -> bool:
    """In a private chat a reaction is the owner's or the other person's, and it is an answer."""
    results = getattr(getattr(message, "reactions", None), "results", None) or []
    return any((r.chosen_order is not None) == by_owner or r.count > 1 for r in results)


def last_run(messages: Sequence[Any]) -> list[Any]:
    """The messages after the last change of speaker."""
    run: list[Any] = []
    for m in reversed(messages):
        if run and bool(m.out) != bool(run[0].out):
            break
        run.insert(0, m)
    return run


def unanswered(messages: Sequence[Any]) -> Loop | None:
    """The last question or request nobody has answered."""
    run = last_run(messages)
    if not run:
        return None
    mine = bool(run[0].out)
    nudge = None
    for m in reversed(run):
        if reacted(m, by_owner=not mine) or SETTLED.search(m.message or ""):
            return None
        why = ask_of(m)
        if why and not (mine and why == "voice"):
            loop = Loop("they_owe" if mine else "you_owe", m, why)
            if why == "voice" or WORD.search(m.message or ""):
                return loop
            nudge = nudge or loop  # a bare "??" is about something said before it
    return nudge


def promises(messages: Sequence[Any]) -> list[Loop]:
    """Promises of either side with no sign since that they were kept."""
    found: list[Loop] = []
    for n, m in enumerate(messages):
        text = m.message or ""
        if "?" in text or getattr(m, "fwd_from", None) or not PROMISE.search(text) or NOT_PROMISED.search(text):
            continue
        if not any(kept(m, later) for later in messages[n + 1 :]):
            found.append(Loop("you_promised" if m.out else "they_promised", m, "promise"))
    out = []
    for kind in ("you_promised", "they_promised"):
        out += [loop for loop in found if loop.kind == kind][-MAX_PROMISES:]
    return out


def kept(promise: Any, later: Any) -> bool:
    text = later.message or ""
    if bool(later.out) != bool(promise.out):
        return bool(RECEIVED.search(text)) and "?" not in text
    media = getattr(later, "media", None)
    if SOON.search(promise.message) and later.date - promise.date >= NEXT_TALK:
        return True  # they said they would look or write, and later they wrote
    if media is not None and not getattr(later, "voice", None) and not getattr(later, "sticker", None):
        return True  # a file, a photo, a link with a preview
    return bool(URL.search(text) or (DONE.search(text) and "?" not in text and not re.search(r"(?<!\w)не ", text)))


def loops_of(messages: Sequence[Any]) -> list[Loop]:
    waiting = unanswered(messages)
    return [*([waiting] if waiting else []), *promises(messages)]


# -- how the two of them talk ----------------------------------------------------


def openings(messages: Sequence[Any]) -> list[bool]:
    """For each message, whether it starts a new conversation: it comes after a long pause and
    answers nothing, neither a question or request of the other side nor a message it quotes."""
    out: list[bool] = []
    run: list[Any] = []  # what one side has said without a word from the other
    for m in messages:
        late = bool(run) and m.date - run[-1].date > NEW_TALK
        turn = bool(run) and bool(m.out) != bool(run[-1].out)
        quoted = getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None)
        answers = turn and any(ask_of(said) or said.id == quoted for said in run)
        out.append(late and not answers)
        run = [m] if turn or out[-1] else [*run, m]
    return out


def reply_minutes(messages: Sequence[Any]) -> dict[str, float | None]:
    """How long each side usually takes to answer, from the first message left without an answer.
    What starts a new conversation is not a slow answer."""
    waits: dict[bool, list[float]] = {True: [], False: []}
    since: datetime | None = None
    speaker: bool | None = None
    for m, opening in zip(messages, openings(messages), strict=True):
        out = bool(m.out)
        if speaker is not None and out != speaker and not opening:
            waits[out].append((m.date - since).total_seconds() / 60)
        if out != speaker or opening:
            speaker, since = out, m.date
    return {
        side: round(statistics.median(found), 1) if found else None
        for side, found in (("owner", waits[True]), ("them", waits[False]))
    }


def started_by(messages: Sequence[Any]) -> dict[str, int]:
    """Who starts the conversations."""
    count = {"owner": 0, "them": 0}
    for m, opening in zip(messages, openings(messages), strict=True):
        count["owner" if m.out else "them"] += opening
    return count


def shared_links(messages: Sequence[Any], limit: int) -> list[dict[str, Any]]:
    """The latest links of both sides, each once."""
    found: dict[str, dict[str, Any]] = {}
    for m in reversed(messages):
        urls = URL.findall(m.message or "")
        urls += [e.url for e in getattr(m, "entities", None) or [] if isinstance(e, types.MessageEntityTextUrl)]
        for url in urls:
            url = url.rstrip(").,!?;:»\"'")
            if len(found) < limit and url not in found:
                found[url] = {"url": url, "by_owner": bool(m.out), "message_id": m.id}
    return list(found.values())
