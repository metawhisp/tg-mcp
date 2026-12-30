"""Tools for speaking as the owner: does a draft sound like them, and send it once they say yes."""

from __future__ import annotations

import asyncio
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.types import CallToolResult
from pydantic import Field
from telethon import errors, functions, utils
from telethon.tl import types

from . import approve, style
from .config import Access
from .guard import Denied
from .kit import READ, WRITE, Kit, check_text, heartbeat, reply, sent, unscheduled
from .serialize import SERVICE_ACCOUNTS
from .telegram import messages_by_owner

MAX_SCAN = 10_000  # messages of a chat looked through for the owner's own
KEEP_S = 600  # a draft is usually checked several times in a row
REMINDER_LEAD = timedelta(seconds=15)  # sooner than about ten seconds Telegram sends at once
PAGE = 100  # messages in one request
DELIVERY_S = 75.0  # for the reminder to arrive


def now() -> datetime:
    return datetime.now(UTC)


def register(kit: Kit) -> None:
    add, client, tg, audit = kit.add, kit.client, kit.tg, kit.app.audit
    kept: dict[int, tuple[float, int, list[str]]] = {}  # chat -> when, how many asked for, texts

    async def own_texts(entity: Any, count: int) -> list[str]:
        chat_id = utils.get_peer_id(entity)
        for old in [c for c, (at, _, _) in kept.items() if time.monotonic() - at >= KEEP_S]:
            del kept[old]
        _, asked, texts = kept.get(chat_id, (0.0, 0, []))
        if asked >= count:
            return texts[:count]
        texts = []
        async for m in messages_by_owner(client, entity, kit.me_id, limit=MAX_SCAN):
            typed = isinstance(m, types.Message) and m.fwd_from is None and m.via_bot_id is None
            if typed and (m.message or "").strip():
                texts.append(m.message)
                if len(texts) >= count:
                    break
        kept[chat_id] = time.monotonic(), count, texts
        return texts

    @add(READ)
    async def check_draft(
        ctx: Context,
        chat: Annotated[str | int, Field(description="The chat the draft is for")],
        text: Annotated[str, Field(description="The draft, as one message")],
        messages: Annotated[int, Field(ge=50, le=3000, description="How many of the owner's latest to compare")] = 500,
    ) -> CallToolResult:
        """ "This was not written by you": compares a draft with the owner's own messages in this very
        chat and names each thing they do there in at most 10% of messages (length, capital first
        letter, full stop, "!", emoji, dash, lists, greeting, stock phrases, unknown words), with the
        numbers. Fix what it names and check again. Changes and sends nothing."""
        check_text(text)
        entity = await tg.resolve(chat)
        async with heartbeat(ctx):
            own = await own_texts(entity, messages)
        out: dict[str, Any] = {"chat": kit.brief(entity), "compared_with": len(own)}
        if len(own) < style.MIN_COMPARE:
            out["enough"] = False
            out["note"] = f"the owner has written too little here to compare with; {style.MIN_COMPARE} messages needed"
            return reply(out)
        return reply({**out, "enough": True, **style.compare(text, own)})

    async def set_card(card: approve.Card, message_id: int, outcome: str) -> None:
        """Write under the question what became of it. Never worth failing the call for."""
        shown, marks = card.show(outcome, datetime.now().astimezone())
        try:
            plain = {"formatting_entities": marks, "parse_mode": None, "link_preview": False}
            about = {"question_id": message_id, "card": outcome}
            with audit.attempt("send_after_yes", chat_id=kit.me_id, **about) as attempt:
                await client.edit_message(tg.me, message_id, shown, **plain)
                attempt.done()
        except (OSError, errors.RPCError) as exc:
            approve.log.warning("the question was not updated: %s", type(exc).__name__)

    async def recall(card: approve.Card, scheduled_id: int | None) -> None:
        """Take the reminder back; if it went out after all, it must not look like an open question."""
        if scheduled_id is not None:
            try:
                with audit.attempt("send_after_yes", chat_id=kit.me_id, recalled_reminder=scheduled_id) as attempt:
                    request = functions.messages.DeleteScheduledMessagesRequest(peer=tg.me, id=[scheduled_id])
                    gone, went = unscheduled(await kit.change(request), kit.me_id)
                    message_id = went.get(scheduled_id)
                    attempt.done(
                        result="sent" if message_id else "recalled" if scheduled_id in gone else "not confirmed"
                    )
                if message_id:
                    await set_card(card, message_id, "stopped")
            except (OSError, errors.RPCError) as exc:
                approve.log.warning("the reminder was not recalled: %s", type(exc).__name__)

    @add(WRITE, Access.SEND)
    async def send_after_yes(
        ctx: Context,
        chat: Annotated[str | int, Field(description="Who gets the message; may be outside access.send_to")],
        text: Annotated[str, Field(description="The exact text, plain")],
        reply_to: Annotated[int | None, Field(description="Message id to reply to")] = None,
        timeout: Annotated[int, Field(ge=60, le=3600, description="Seconds to wait for the answer")] = 900,
    ) -> CallToolResult:
        """Ask the owner first, on their phone: puts the recipient and the exact text into Saved
        Messages as a reminder and sends the message only when the owner answers it with the word it
        names, «да» or "yes". «Нет» / no, silence or any other answer, "ok" too, sends nothing;
        another answer comes back as ``comment``: change the text accordingly and ask again. One
        question at a time."""
        text = approve.as_sent(text)
        check_text(text, approve.MAX_SHOWN)
        entity = await tg.resolve(chat)
        chat_id = utils.get_peer_id(entity)
        if chat_id == kit.me_id:
            raise ValueError("this is the owner's own Saved Messages; send_message writes there")
        if chat_id in SERVICE_ACCOUNTS:
            raise Denied("nothing is written to Telegram's own account")
        if not await kit.app.send_list.allows(kit.me_id, tg.resolve_id):
            raise Denied('the owner is asked in Saved Messages: access.send_to needs "me" for that')
        quote = None
        if reply_to is not None:
            quote = (await kit.message_of(chat, reply_to))[1].message or "…"
        until = approve.whole_minute(now().astimezone() + REMINDER_LEAD + timedelta(seconds=timeout))
        card = approve.Card(f"{secrets.randbelow(9000) + 1000}", entity, text, until, quote)

        queue = tg.subscribe(kit.me_id)
        try:
            with kit.app.question.asking():
                async with heartbeat(ctx):
                    answer = await ask(card, chat_id, queue)
                    if answer["outcome"] != "yes":
                        return reply({"chat_id": chat_id, "sent": False, **answer})
                    question = answer["question_id"]
                    try:
                        details = {"text": text, "reply_to": reply_to, "approved_by_message": answer["answer_id"]}
                        with audit.attempt("send_after_yes", chat_id=chat_id, **details) as attempt:
                            m = await client.send_message(
                                entity, text, reply_to=reply_to, parse_mode=None, link_preview=False
                            )
                            attempt.done(result=sent(m))
                    except BaseException:
                        await asyncio.shield(set_card(card, question, "failed"))
                        raise
                    await set_card(card, question, "sent")
                    return reply({"chat_id": chat_id, "sent": True, **sent(m)})
        finally:
            tg.unsubscribe(kit.me_id, queue)

    async def ask(card: approve.Card, chat_id: int, queue: asyncio.Queue) -> dict[str, Any]:
        """Put the question into Saved Messages and wait for what the owner says to it."""

        async def latest(after: int = 0) -> list[Any]:
            """What came after a message, the earliest first: of two answers the first one counts."""
            if not after:
                return await client.get_messages(tg.me, limit=30)
            found: list[Any] = []
            while True:
                page = await client.get_messages(tg.me, limit=PAGE, min_id=after, reverse=True)
                found += page
                if len(page) < PAGE or any(answers(m) for m in page):
                    return found
                after = page[-1].id

        def answers(m: Any) -> bool:
            return approve.is_answer(m, question.id, kit.me_id) and m.date < card.until

        shown, marks = card.show()
        scheduled = question = None
        stopped = "stopped"
        with audit.attempt("send_after_yes", chat_id=kit.me_id, to=chat_id, text=card.text) as attempt:
            try:
                # The owner's own messages make no sound on their phone. A reminder does.
                at = now() + REMINDER_LEAD
                put = await client.send_message(
                    tg.me, shown, formatting_entities=marks, parse_mode=None, link_preview=False, schedule=at
                )
                scheduled = getattr(put, "id", None)
                question = await approve.watch(queue, latest, card.is_asked_in, DELIVERY_S, poll=5)
                if question is None:
                    raise ValueError("Telegram did not deliver the question to Saved Messages; nothing was sent")
                scheduled = None
                if question.message != shown:
                    stopped = "garbled"
                    raise ValueError(
                        "Telegram shows the text differently from what would be sent (unusual characters?); "
                        "nothing was sent. Simplify the text and ask again"
                    )
                answer = await approve.watch(
                    queue,
                    lambda: latest(question.id),
                    answers,
                    (card.until - now()).total_seconds(),
                )
                outcome = "timeout"
                if answer:
                    # An earlier answer may have come without an update, and this one may be gone again.
                    answer = next((m for m in await latest(question.id) if answers(m)), None)
                    outcome = card.verdict(answer.message or "") if answer else "no"
                if outcome == "yes":
                    current = await client.get_messages(tg.me, ids=question.id)
                    if current is None or current.message != shown:
                        outcome = "changed"  # what they said yes to is not what would be sent
            except BaseException:
                if question is not None:
                    await asyncio.shield(set_card(card, question.id, stopped))
                await asyncio.shield(recall(card, scheduled))
                raise
            out = {"outcome": outcome, "question_id": question.id}
            if answer:
                out["answer_id"] = answer.id
            if outcome == "comment":
                out["comment"] = answer.message or "(no text)"
            attempt.done(result=out)
        if outcome != "yes":
            await set_card(card, question.id, outcome)
        return out
