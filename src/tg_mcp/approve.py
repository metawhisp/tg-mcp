"""send_after_yes: the question to the owner in Saved Messages, and what counts as their yes.

The yes must be the owner's own: a new message in Saved Messages that answers the question. What
this server or a scheduler could have put there does not count, see ``is_answer`` and
``guard.Question``. Another program signed in to the same account cannot be told apart from the
owner: Telegram shows both the same way.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from telethon import errors, helpers
from telethon.tl import types

from .serialize import chat_type, display_name, usernames

log = logging.getLogger("tg_mcp.approve")

MAX_SHOWN = 3500  # characters; the rest of Telegram's 4096 is for the question around the text
POLL_S = 20.0  # how often the chat itself is read in case a live update got lost
FETCH_S = 10.0  # one such look may take this long
NO = frozenset({"нет", "не надо", "отмена", "no", "cancel", "-", "👎"})

RU = {
    "yes": "да",
    "ask": "✉️ Отправить это от твоего имени? №{code}",
    "to": "Кому: {who}",
    "stranger": "Этого человека нет в твоих контактах",
    "reply": "В ответ на: «{quote}»",
    "how": "Ответь на это сообщение «{yes}» до {time}, и оно уйдёт. «Нет» отменит. "
    "Любой другой ответ отменит отправку и вернётся ассистенту как замечание.",
    "sent": "✅ Отправлено в {time}",
    "no": "🚫 Не отправлено: отказ",
    "comment": "✍️ Не отправлено: замечание передано ассистенту",
    "timeout": "⌛ Не отправлено: время вышло",
    "changed": "🚫 Не отправлено: этот вопрос был изменён",
    "garbled": "🚫 Не отправлено: здесь показан не тот текст, который был бы отправлен",
    "stopped": "🚫 Не отправлено: ассистент прервал ожидание",
    "failed": "⚠️ Сбой при отправке: проверь чат",
    "bot": "бот",
    "group": "группа",
    "channel": "канал",
}
EN = {
    "yes": "yes",
    "ask": "✉️ Send this in your name? #{code}",
    "to": "To: {who}",
    "stranger": "This person is not in your contacts",
    "reply": "In reply to: “{quote}”",
    "how": "Answer this message with “{yes}” before {time} and it goes out. “No” cancels it. "
    "Any other answer cancels it too and goes back to the assistant as a comment.",
    "sent": "✅ Sent at {time}",
    "no": "🚫 Not sent: refused",
    "comment": "✍️ Not sent: your comment went to the assistant",
    "timeout": "⌛ Not sent: no answer in time",
    "changed": "🚫 Not sent: this question was edited",
    "garbled": "🚫 Not sent: the text shown here is not the one that would be sent",
    "stopped": "🚫 Not sent: the assistant stopped waiting",
    "failed": "⚠️ Sending failed: check the chat",
    "bot": "bot",
    "group": "group",
    "channel": "channel",
}


def as_sent(text: str) -> str:
    """The text the way Telegram keeps it: tabs, control characters and the marks that turn text
    around become spaces. Done before the question, so that the owner sees what will go out."""
    text = re.sub("\r\n?|[\u2028\u2029]", "\n", text)
    return re.sub("[\x00-\x09\x0b-\x1f\x7f\u202a-\u202e]", " ", text).strip()


def tidy(text: str, limit: int) -> str:
    """A name or a quote on one line: no line breaks or invisible characters that could make the
    question read as something else."""
    seen = "".join(" " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else c for c in text)
    seen = " ".join("".join(c for c in seen if unicodedata.category(c) != "Cf").split())
    return seen if len(seen) <= limit else seen[: limit - 1] + "…"


def who(entity: Any, words: dict[str, str]) -> str:
    """Name, username, id and kind: a name alone can be anybody's."""
    names = usernames(entity)
    kind = {"user": None, "bot": "bot", "channel": "channel"}.get(chat_type(entity), "group")
    marks = [f"@{names[0]}" if names else None, f"id {entity.id}", kind and words[kind]]
    return f"{tidy(display_name(entity) or '?', 60)} ({', '.join(filter(None, marks))})"


@dataclass(frozen=True)
class Card:
    """The question as the owner sees it."""

    code: str
    entity: Any
    text: str
    until: datetime  # in the owner's time zone
    quote: str | None = None

    @property
    def words(self) -> dict[str, str]:
        return RU if re.search("[а-яё]", self.text, re.IGNORECASE) else EN

    def show(self, outcome: str | None = None, at: datetime | None = None) -> tuple[str, list[Any]]:
        """Text and markup: first the question or, later, what became of it; then the message."""
        w = self.words
        when = (at or self.until).strftime("%H:%M")
        head = [w[outcome].format(time=when)] if outcome else [w["ask"].format(code=self.code)]
        head.append(w["to"].format(who=who(self.entity, w)))
        if isinstance(self.entity, types.User) and not self.entity.contact and not self.entity.bot:
            head.append(w["stranger"])
        if self.quote is not None:
            head.append(w["reply"].format(quote=tidy(self.quote, 100)))
        before = "\n".join(head) + "\n\n"
        after = "" if outcome else "\n\n" + w["how"].format(time=when, yes=w["yes"])
        length = len(helpers.add_surrogate(self.text))
        frame = types.MessageEntityBlockquote(offset=len(helpers.add_surrogate(before)), length=length)
        return before + self.text + after, [frame]

    def verdict(self, text: str) -> str:
        """yes, no, or comment for anything that is not plainly one of the two. Only the one word
        that the question names is a yes: it promises that any other answer sends nothing."""
        said = " ".join(text.lower().split()).rstrip(".!) ")
        return "yes" if said == self.words["yes"] else "no" if said in NO else "comment"

    def is_asked_in(self, message: Any) -> bool:
        """Whether a message in Saved Messages is this question; its first line has the code."""
        return (message.message or "").split("\n", 1)[0] == self.words["ask"].format(code=self.code)


def is_answer(message: Any, question_id: int, owner_id: int) -> bool:
    """A new message typed by the owner in answer to the question."""
    reply = getattr(message, "reply_to", None)
    return (
        isinstance(message, types.Message)
        and message.peer_id == types.PeerUser(owner_id)
        and message.id > question_id
        and isinstance(reply, types.MessageReplyHeader)
        and reply.reply_to_msg_id == question_id
        and reply.reply_to_peer_id is None
        and message.fwd_from is None
        and message.via_bot_id is None
        and message.via_business_bot_id is None
        and message.edit_date is None
        and not message.from_scheduled
    )


def whole_minute(moment: datetime) -> datetime:
    """The end of the minute: the question shows hours and minutes, and what it shows must hold."""
    cut = moment.replace(second=0, microsecond=0)
    return cut if cut == moment else cut + timedelta(minutes=1)


async def watch(
    queue: asyncio.Queue,
    fetch: Callable[[], Awaitable[list[Any]]],
    fits: Callable[[Any], bool],
    timeout: float,
    poll: float = POLL_S,
) -> Any | None:
    """The first message that fits, from the live feed or, if an update got lost, from the chat."""
    clock = asyncio.get_running_loop().time
    until = clock() + timeout
    while (left := until - clock()) > 0:
        try:
            batch = [await asyncio.wait_for(queue.get(), min(poll, left))]
        except TimeoutError:
            try:
                batch = await asyncio.wait_for(fetch(), FETCH_S)
            except (OSError, errors.RPCError) as exc:  # the next look may work
                log.warning("Saved Messages could not be read: %s", type(exc).__name__)
                batch = []
        for message in batch:
            if fits(message):
                return message
    return None
