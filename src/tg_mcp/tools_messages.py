"""Tools around messages: forwarding, reading marks, pins, polls, details, drafts, scheduled
messages, bot buttons, translation."""

from __future__ import annotations

import contextlib
from typing import Annotated, Any

from mcp.types import CallToolResult
from pydantic import Field
from telethon import errors, functions, utils
from telethon.tl import types

from .config import Access
from .guard import Denied
from .kit import (
    DESTRUCTIVE,
    READ,
    WRITE,
    Chat,
    Kit,
    MessageId,
    TopicId,
    check_text,
    ensured,
    fit,
    is_forum,
    reply,
    sent,
    updates_in,
)
from .serialize import (
    button_brief,
    buttons_of,
    display_name,
    has_login_codes,
    iso,
    message_link,
    poll_brief,
    reaction_text,
)
from .serialize import topic_id as topic_of

MessageIds = Annotated[list[int], Field(min_length=1, max_length=100, description="Message ids inside the chat")]
Language = Annotated[str, Field(pattern="^[A-Za-z]{2,3}(-[A-Za-z]+)?$", description='Language code, e.g. "en", "ru"')]
ReplyTo = Annotated[int | None, Field(description="Message id to reply to")]
MAX_POLL_OPTIONS = 12
MAX_POLL_SECONDS = 2_628_000  # Telegram's poll_close_period_max
MAX_NAMES = 100  # people named in one answer
BUTTONS_NOT_PRESSED = {
    "buy": "it pays",
    "urlauth": "it signs in to a website with the owner's account",
    "webview": "it opens an app of the bot that would see who the owner is",
    "simplewebview": "it opens an app of the bot that would see who the owner is",
    "game": "it opens a game",
    "requestphone": "it gives away the owner's phone number",
    "requestgeolocation": "it gives away where the owner is",
    "requestpeer": "it shares one of the owner's chats",
    "requestpoll": "it asks for a new poll; use send_poll",
    "switchinline": "it opens the bot in another chat",
    "disabled": "it is switched off",
}


def register(kit: Kit) -> None:
    add, client = kit.add, kit.client

    # -- forwarding and marks -------------------------------------------------

    @add(WRITE, Access.SEND)
    async def forward_messages(
        chat: Annotated[str | int, Field(description="Where the messages are")],
        message_ids: MessageIds,
        to: Annotated[str | int, Field(description="The chat to forward to")],
        hide_author: Annotated[bool, Field(description="Send as a copy, without the original author")] = False,
        silent: bool = False,
        topic_id: Annotated[int | None, Field(description="Topic of the receiving forum")] = None,
    ) -> CallToolResult:
        """Forward messages from any chat to an allowed one. Returns the new message ids."""
        source = await kit.tg.resolve(chat)
        ids = sorted(set(message_ids))
        # Asked for in their chat first: Telegram itself takes ids of private chats without it.
        found = await client.get_messages(source, ids=ids)
        missing = [i for i, m in zip(ids, found, strict=True) if m is None or isinstance(m, types.MessageService)]
        if missing:
            raise ValueError(f"no such messages in this chat: {missing}")
        if any(has_login_codes(m) for m in found):
            raise Denied("messages from Telegram itself can contain a login code and are never forwarded")

        async def action(entity: Any) -> dict[str, Any]:
            if topic_id is not None and not is_forum(entity):
                raise ValueError("the receiving chat has no topics; omit topic_id")
            request = functions.messages.ForwardMessagesRequest(
                from_peer=source,
                id=ids,
                to_peer=entity,
                drop_author=hide_author or None,
                silent=silent or None,
                top_msg_id=topic_id if topic_id != 1 else None,
            )
            new = client._get_response_message(request, await kit.change(request), entity) or []
            return {"message_ids": [m.id if m else None for m in new], "from_chat_id": utils.get_peer_id(source)}

        details = {"from_chat_id": utils.get_peer_id(source), "message_ids": ids, "hide_author": hide_author}
        return reply(await kit.guarded("forward_messages", to, details, action))

    @add(WRITE, Access.SEND)
    async def mark_read(
        chat: Chat,
        up_to: Annotated[int | None, Field(description="Read up to this message id; default everything")] = None,
        topic_id: TopicId = None,
    ) -> CallToolResult:
        """Mark a chat as read. In private chats and small groups the others see that their
        messages were read, so such a chat has to be in access.send_to; a channel does not."""

        async def action(entity: Any) -> dict[str, Any]:
            if topic_id is not None:
                if not is_forum(entity):
                    raise ValueError("this chat has no topics; omit topic_id")
                last = up_to
                if last is None:
                    newest = await client.get_messages(entity, limit=1, reply_to=topic_id)
                    last = newest[0].id if newest else topic_id
                reading = client(functions.messages.ReadDiscussionRequest(entity, topic_id, last))
            else:
                reading = client.send_read_acknowledge(entity, max_id=up_to or 0, clear_mentions=up_to is None)
            return await ensured(reading, {"read": True})

        def broadcast(entity: Any) -> bool:
            return bool(getattr(entity, "broadcast", False))

        details = {"up_to": up_to, "topic_id": topic_id}
        return reply(await kit.guarded("mark_read", chat, details, action, unseen=broadcast))

    @add(DESTRUCTIVE, Access.SEND, listed=False)
    async def pin_message(
        chat: Chat,
        message_id: MessageId,
        pinned: Annotated[bool, Field(description="false unpins the message")] = True,
        notify: Annotated[bool, Field(description="Tell all members with a notification")] = False,
    ) -> CallToolResult:
        """Pin or unpin a message for everybody in a chat."""

        async def action(entity: Any) -> dict[str, Any]:
            request = functions.messages.UpdatePinnedMessageRequest(
                entity, message_id, silent=not notify, unpin=not pinned
            )
            await kit.change(request)
            return {"message_id": message_id, "pinned": pinned}

        details = {"message_id": message_id, "pinned": pinned, "notify": notify}
        return reply(await kit.guarded("pin_message", chat, details, action, created_groups=True))

    # -- one message in full --------------------------------------------------

    async def readers(entity: Any, msg: Any) -> dict[str, Any]:
        """Who has read a message, as far as Telegram tells."""
        try:
            if isinstance(entity, types.User):
                if not msg.out or entity.id == kit.me_id:
                    return {}
                date = (await client(functions.messages.GetOutboxReadDateRequest(entity, msg.id))).date
                return {"read_at": iso(date)}
            if getattr(entity, "broadcast", False) or not msg.out:
                return {}
            seen = await client(functions.messages.GetMessageReadParticipantsRequest(entity, msg.id))
        except errors.RPCError as exc:
            # Unread, too old, the group too large, or their privacy settings.
            return {"read_by_unknown": type(exc).__name__.removesuffix("Error")}
        names = await names_of(entity, [r.user_id for r in seen])
        return {"read_by": [{"user_id": r.user_id, "name": names.get(r.user_id), "at": iso(r.date)} for r in seen]}

    async def names_of(entity: Any, ids: list[int]) -> dict[int, str | None]:
        names = {}
        for user_id in ids[:MAX_NAMES]:
            with contextlib.suppress(ValueError, errors.RPCError):
                names[user_id] = display_name(await client.get_entity(user_id))
        return names

    async def reactions(entity: Any, msg: Any) -> dict[str, Any]:
        if msg.reactions is None or not msg.reactions.results:
            return {}
        counts = [
            {
                "emoji": reaction_text(r.reaction),
                "count": r.count,
                **({"mine": True} if r.chosen_order is not None else {}),
            }
            for r in msg.reactions.results
        ]
        out: dict[str, Any] = {"reactions": counts}
        if msg.reactions.can_see_list:
            with contextlib.suppress(errors.RPCError):
                request = functions.messages.GetMessageReactionsListRequest(entity, msg.id, limit=MAX_NAMES)
                found = await client(request)
                people = {utils.get_peer_id(e): display_name(e) for e in (*found.users, *found.chats)}
                out["reacted"] = [
                    {
                        "id": (who := utils.get_peer_id(r.peer_id)),
                        "name": people.get(who),
                        "emoji": reaction_text(r.reaction),
                    }
                    for r in found.reactions
                ]
        return out

    @add(READ)
    async def message_details(chat: Chat, message_id: MessageId) -> CallToolResult:
        """Everything about one message: link, views, forwards, comments, reactions and who left
        them, who has read it, the results of a poll, the buttons of a bot."""
        entity, msg = await kit.message_of(chat, message_id)
        out: dict[str, Any] = {"chat": kit.brief(entity), "message": kit.as_dict(msg, is_forum(entity))}
        topic = topic_of(msg, is_forum(entity))
        out["link"] = message_link(entity, msg.id, topic if topic != 1 else None)
        for field in ("views", "forwards", "post_author"):
            if getattr(msg, field, None) is not None:
                out[field] = getattr(msg, field)
        if getattr(msg, "replies", None):
            out["replies"] = msg.replies.replies
        if getattr(msg, "pinned", None):
            out["pinned"] = True
        if isinstance(msg, types.Message):
            out.update(await reactions(entity, msg))
            out.update(await readers(entity, msg))
        if isinstance(getattr(msg, "media", None), types.MessageMediaPoll):
            out["poll"] = poll_brief(msg.media)
        found = buttons_of(msg)
        if found:
            out["buttons"] = [button_brief(n, b) for n, b in enumerate(found, 1)]
        return reply(out)

    # -- polls ----------------------------------------------------------------

    @add(WRITE, Access.SEND, listed=False)
    async def send_poll(
        chat: Chat,
        question: Annotated[str, Field(min_length=1, max_length=255)],
        options: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=100)]],
            Field(min_length=2, max_length=MAX_POLL_OPTIONS),
        ],
        multiple: Annotated[bool, Field(description="Several answers allowed")] = False,
        anonymous: Annotated[bool, Field(description="Hide who voted for what; channels allow only this")] = True,
        correct: Annotated[int | None, Field(ge=1, description="Makes it a quiz: number of the right option")] = None,
        explanation: Annotated[str | None, Field(max_length=200, description="Shown after a wrong answer")] = None,
        close_after: Annotated[int | None, Field(ge=5, le=MAX_POLL_SECONDS, description="Close after seconds")] = None,
        reply_to: ReplyTo = None,
        topic_id: TopicId = None,
        silent: bool = False,
    ) -> CallToolResult:
        """Send a poll or a quiz."""
        if correct is not None and (multiple or correct > len(options)):
            raise ValueError("a quiz has one right option, and it must be one of the options")
        if explanation and correct is None:
            raise ValueError("only a quiz has an explanation; set correct")

        def plain(text: str) -> types.TextWithEntities:
            return types.TextWithEntities(text, [])

        poll = types.Poll(
            id=0,
            question=plain(question),
            answers=[types.InputPollAnswer(plain(text)) for text in options],
            hash=0,
            multiple_choice=multiple or None,
            public_voters=not anonymous or None,
            quiz=correct is not None or None,
            close_period=close_after,
        )
        media = types.InputMediaPoll(
            poll,
            correct_answers=[correct - 1] if correct is not None else None,
            solution=explanation,
            solution_entities=[] if explanation else None,
        )

        async def action(entity: Any) -> dict[str, Any]:
            return await kit.send_media(entity, media, reply_to, topic_id, silent)

        details = {"question": question, "options": options, "multiple": multiple, "anonymous": anonymous}
        details |= {"correct": correct, "explanation": explanation, "close_after": close_after}
        details |= {"reply_to": reply_to, "topic_id": topic_id}
        return reply(await kit.guarded("send_poll", chat, details, action))

    @add(DESTRUCTIVE, Access.SEND, listed=False)
    async def vote(
        chat: Chat,
        message_id: MessageId,
        options: Annotated[
            list[int], Field(description="Option numbers from message_details; empty takes the vote back")
        ],
    ) -> CallToolResult:
        """Vote in a poll as the owner."""
        chosen: list[bytes] = []

        async def before(entity: Any) -> dict[str, Any]:
            msg = await client.get_messages(entity, ids=message_id)
            if not isinstance(getattr(msg, "media", None), types.MessageMediaPoll):
                raise ValueError("this message is not a poll")
            answers = msg.media.poll.answers
            wrong = [n for n in options if not 1 <= n <= len(answers)]
            if wrong:
                raise ValueError(f"this poll has options 1-{len(answers)}, not {wrong}")
            chosen.extend(answers[n - 1].option for n in options)
            return {"votes": [answers[n - 1].text.text for n in options]}

        async def action(entity: Any) -> dict[str, Any]:
            await kit.change(functions.messages.SendVoteRequest(entity, message_id, chosen))
            return {"message_id": message_id, "options": options}

        return reply(await kit.guarded("vote", chat, {"message_id": message_id}, action, before=before))

    # -- drafts and scheduled messages ----------------------------------------

    @add(READ, listed=False)
    async def list_drafts() -> CallToolResult:
        """Unsent drafts of all chats: which chat, the text, since when."""
        drafts = []
        async for d in client.iter_drafts():
            if d.is_empty:
                continue
            entity = await d.get_entity()
            chat = kit.brief(entity) if entity is not None else None
            drafts.append({"chat": chat, "text": d.raw_text, "saved_at": iso(d.date), "reply_to": d.reply_to_msg_id})
        drafts.sort(key=lambda d: d["saved_at"] or "", reverse=True)
        shown = fit(drafts)
        return reply({"drafts": shown, "total": len(drafts)})

    async def scheduled_in(entity: Any) -> list[Any]:
        found = await kit.listing(functions.messages.GetScheduledHistoryRequest(entity, hash=0))
        return [m for m in found.messages if not isinstance(m, types.MessageEmpty)] if found else []

    @add(READ, listed=False)
    async def list_scheduled(chat: Chat) -> CallToolResult:
        """Messages waiting to be sent to a chat at a set time, the next one first."""
        entity = await kit.tg.resolve(chat)
        items = [
            {"scheduled_message_id": m.id, "send_at": iso(m.date), "text": getattr(m, "message", None) or ""}
            for m in sorted(await scheduled_in(entity), key=lambda m: (m.date, m.id))
        ]
        return reply({"chat": kit.brief(entity), "scheduled": fit(items), "total": len(items)})

    @add(DESTRUCTIVE, Access.SEND, listed=False)
    async def cancel_scheduled(chat: Chat, scheduled_message_ids: MessageIds) -> CallToolResult:
        """Take back messages that have not been sent yet. Ids as in list_scheduled. Their texts
        stay in this server's journal. ``already_sent`` went out before they could be taken back."""

        async def before(entity: Any) -> dict[str, Any]:
            waiting = {m.id: m for m in await scheduled_in(entity)}
            missing = [i for i in scheduled_message_ids if i not in waiting]
            if missing:
                raise ValueError(f"not scheduled in this chat: {missing}")
            if getattr(entity, "broadcast", False) and kit.cfg.access < Access.FULL:
                raise Denied(
                    'other admins schedule posts here too; cancelling in a channel needs access.level = "full"'
                )
            return {"texts": [getattr(waiting[i], "message", None) for i in scheduled_message_ids]}

        async def action(entity: Any) -> dict[str, Any]:
            answer = await kit.change(functions.messages.DeleteScheduledMessagesRequest(entity, scheduled_message_ids))
            gone, went = set(), set()
            for update in updates_in(answer):
                if isinstance(update, types.UpdateDeleteScheduledMessages):
                    (went if update.sent_messages else gone).update(update.messages)
            out = {"cancelled": [i for i in scheduled_message_ids if i in gone]}
            if already := [i for i in scheduled_message_ids if i in went]:
                out["already_sent"] = already
            if unknown := [i for i in scheduled_message_ids if i not in gone | went]:
                out |= {"unknown": unknown, "note": "Telegram did not confirm some of them; see list_scheduled"}
            return out

        details = {"scheduled_message_ids": scheduled_message_ids}
        return reply(await kit.guarded("cancel_scheduled", chat, details, action, before=before))

    # -- bots -----------------------------------------------------------------

    @add(DESTRUCTIVE, Access.SEND, listed=False)
    async def press_button(
        chat: Chat,
        message_id: MessageId,
        button: Annotated[int | str, Field(description="Number or exact text of the button, see message_details")],
    ) -> CallToolResult:
        """Press a button under a bot's message and return what the bot answers. Buttons that pay,
        sign in, or give away the phone number or location are never pressed; a link is returned,
        not opened."""
        chosen: list[Any] = []

        async def before(entity: Any) -> dict[str, Any]:
            msg = await client.get_messages(entity, ids=message_id)
            found = buttons_of(msg)
            if not found:
                raise ValueError("this message has no buttons")
            matching = [
                (n, b) for n, b in enumerate(found, 1) if (n == button if isinstance(button, int) else b.text == button)
            ]
            if len(matching) != 1:
                known = "; ".join(f"{n}: {b.text}" for n, b in enumerate(found, 1))
                raise ValueError(f"no single button {button!r}; there are: {known}")
            ((n, wanted),) = matching
            card = button_brief(n, wanted)
            why = BUTTONS_NOT_PRESSED.get(card["kind"])
            if card["kind"] == "callback" and wanted.type.requires_password:
                why = "it asks for the owner's password"
            if why:
                raise Denied(f"the button {wanted.text!r} is not pressed: {why}")
            chosen.append((wanted, card))
            return {"button": wanted.text}

        async def action(entity: Any) -> dict[str, Any]:
            ((wanted, card),) = chosen
            if card["kind"] == "text":  # a keyboard button only types its text for you
                in_group = not isinstance(entity, types.User)
                message = await client.send_message(
                    entity, wanted.text, reply_to=message_id if in_group else None, parse_mode=None, link_preview=False
                )
                return {"pressed": wanted.text, **sent(message)}
            if card["kind"] != "callback":
                return {"button": card, "note": "nothing was sent; this button only shows something"}
            request = functions.messages.GetBotCallbackAnswerRequest(entity, message_id, data=wanted.type.data)
            try:
                answer = await client(request)
            except errors.BotResponseTimeoutError:
                return {
                    "pressed": wanted.text,
                    "note": "the bot gave no direct answer; read the chat for a new message",
                }
            result = {"pressed": wanted.text, "answer": answer.message, "url": answer.url}
            return {k: v for k, v in result.items() if v}

        return reply(await kit.guarded("press_button", chat, {"message_id": message_id}, action, before=before))

    # -- translation ----------------------------------------------------------

    @add(READ, listed=False)
    async def translate(
        to: Language,
        text: Annotated[str | None, Field(description="Text to translate, or give chat and message_ids")] = None,
        chat: Annotated[str | int | None, Field(description="Chat of the messages")] = None,
        message_ids: Annotated[list[int] | None, Field(max_length=20)] = None,
    ) -> CallToolResult:
        """Translate a text or messages with Telegram's own translator."""
        if (text is None) == (chat is None) or (chat is None) != (not message_ids):
            raise ValueError("give either text, or chat and message_ids")
        if text is not None:
            check_text(text)
            request = functions.messages.TranslateTextRequest(to_lang=to, text=[types.TextWithEntities(text, [])])
        else:
            entity = None
            for message_id in message_ids:
                entity, _ = await kit.message_of(chat, message_id)
            request = functions.messages.TranslateTextRequest(to_lang=to, peer=entity, id=message_ids)
        texts = [t.text for t in (await client(request)).result]
        if text is not None:
            return reply({"to": to, "text": "\n".join(texts)})
        return reply({"to": to, "messages": [{"id": i, "text": t} for i, t in zip(message_ids, texts, strict=True)]})

    @add(READ, listed=False)
    async def summarize(chat: Chat, message_id: MessageId, to: Language | None = None) -> CallToolResult:
        """Telegram's own AI summary of one long message."""
        entity, _ = await kit.message_of(chat, message_id)
        result = await client(functions.messages.SummarizeTextRequest(entity, message_id, to_lang=to))
        return reply({"message_id": message_id, "summary": result.text})
