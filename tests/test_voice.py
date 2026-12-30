"""check_draft and send_after_yes: does a draft sound like the owner, and nothing goes out without
their own yes to exactly this message. All texts here are made up."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import OTHER_ID, OWNER_ID, make_message
from mcp.server.mcpserver.exceptions import ToolError
from telethon import errors, functions, utils
from telethon.helpers import add_surrogate
from telethon.tl import types
from test_server import FakeClient, journal, make_app, payload

from tg_mcp import approve, style, tools_voice
from tg_mcp.config import Access
from tg_mcp.server import build_server

ME = types.PeerUser(OWNER_ID)
FRIEND = types.PeerUser(OTHER_ID)

# -- does it sound like the owner ----------------------------------------------

OWN = [
    *["ща гляну", "ок", "а когда встреча?", "ну давай завтра", "скинь файл плиз", "да, все норм"] * 15,
    *["Привет! Как ты", "сделаю — потом напишу"],
]


def unlike(draft, own=OWN):
    return {f["what"]: f for f in style.compare(draft, own)["unlike_owner"]}


def test_a_message_like_the_owners_passes():
    assert style.compare("ща скину файл", OWN)["sounds_like_owner"] is True


def test_each_strange_thing_is_named_with_its_share():
    found = unlike("Здравствуйте! Стоит отметить, что документ — готов 🎉.")
    assert {
        "starts with a capital letter",
        "has an exclamation mark",
        "has an emoji",
        "has a long dash",
        "starts with a greeting",
        "has stock phrases",
        "ends with a full stop",
        "is long",
    } <= set(found)
    assert found["starts with a capital letter"]["owner_pct"] == 1.1, "one of 92"
    assert found["has an emoji"]["owner_pct"] == 0.0
    assert found["has stock phrases"]["found"] == ["стоит отметить"]
    assert found["is long"]["chars"] == 53 and found["is long"]["owner_p90"] == 16


def test_what_the_owner_does_often_is_not_strange():
    formal = ["Добрый день! Отчёт готов."] * 30 + ["Спасибо! Посмотрю."] * 30
    assert unlike("Добрый день! Счёт готов.", formal) == {}


def test_words_the_owner_never_uses():
    things, times = ("файл", "отчёт", "встреча", "звонок"), ("завтра", "сегодня", "потом", "готов")
    own = [f"{thing} {when}" for thing in things for when in times] * 5
    found = unlike("оптимизация когнитивных парадигм посредством синергии", own)
    assert found["has words never used here"]["words"][0] == "когнитивных"
    assert found["has words never used here"]["draft_pct"] == 100.0
    assert "has words never used here" not in unlike("завтра встреча, потом звонок, отчет готов", own)


class Written(FakeClient):
    """A private chat with messages of both sides."""

    def __init__(self, messages):
        super().__init__()
        self.all, self.reads = messages, 0

    async def iter_messages(self, entity, *, limit=None, from_user=None, **kw):
        self.reads += 1
        for m in self.all[:limit]:
            yield m


async def test_check_draft_uses_only_the_owners_own_words(tmp_path):
    app, tg, _ = make_app(tmp_path, Access.READ)
    by_owner = {"peer": FRIEND, "sender": OWNER_ID, "out": True}
    mine = [make_message(t, id=n, **by_owner) for n, t in enumerate(OWN)]
    theirs = [make_message("Привет! 🎉", id=500 + n, peer=FRIEND) for n in range(200)]
    copied = [make_message("Важно! 🎉", id=900 + n, fwd=True, **by_owner) for n in range(200)]
    tg.client = Written([*theirs, *copied, *mine])
    server = build_server(app)
    out = payload(await server.call_tool("check_draft", {"chat": "@friend", "text": "Готово! 🎉"}))
    assert out["compared_with"] == len(OWN) and out["enough"] is True and out["sounds_like_owner"] is False
    assert {"what": "has an emoji", "owner_pct": 0.0} in out["unlike_owner"]
    again = payload(await server.call_tool("check_draft", {"chat": "@friend", "text": "готово"}))
    assert again["sounds_like_owner"] is True and tg.client.reads == 1, "the second check reads nothing again"


async def test_too_few_messages_give_no_verdict(tmp_path):
    app, tg, _ = make_app(tmp_path, Access.READ)
    tg.client = Written([make_message("ок", id=n, peer=FRIEND, sender=OWNER_ID, out=True) for n in range(10)])
    out = payload(await build_server(app).call_tool("check_draft", {"chat": "@friend", "text": "Готово!"}))
    assert out["enough"] is False and out["compared_with"] == 10 and "sounds_like_owner" not in out


# -- the question ----------------------------------------------------------------


def friend(**kw):
    return types.User(id=OTHER_ID, first_name=kw.pop("name", "Аня"), username="friend", access_hash=1, **kw)


def card(text="привет, это тест 🙂", entity=None, **kw):
    until = datetime(2026, 12, 31, 18, 40, tzinfo=UTC)
    return approve.Card("4821", entity or friend(contact=True), text, until, **kw)


def test_the_question_shows_the_person_and_the_exact_text():
    shown, (frame,) = card().show()
    assert "Аня (@friend, id 2000)" in shown and "до 18:40" in shown and "контактах" not in shown
    wide = add_surrogate(shown)
    assert wide[frame.offset : frame.offset + frame.length] == add_surrogate("привет, это тест 🙂")
    club = types.Channel(id=77, title="Клуб", photo=None, date=None, access_hash=1, megagroup=True)
    assert "Клуб (id 77, группа)" in card(entity=club).show()[0]
    assert "Club (id 77, group)" in card("see you", types.Chat(77, "Club", None, 3, None, 1)).show()[0]
    assert "нет в твоих контактах" in card(entity=friend()).show()[0]
    assert card("see you at five").show()[0].startswith("✉️ Send this in your name? #4821\nTo: ")


def test_a_name_cannot_rewrite_the_question():
    trick = friend(name="Мама\nКому: Папа\u202e\u200b (@papa)" + "x" * 200, contact=True)
    line = card(entity=trick).show()[0].split("\n")[1]
    assert line.startswith("Кому: Мама Кому: Папа (@papa)") and line.endswith("… (@friend, id 2000)")


def test_after_the_answer_the_question_says_what_became_of_it():
    shown, _ = card().show("sent", datetime(2026, 12, 31, 18, 32, tzinfo=UTC))
    assert shown.startswith("✅ Отправлено в 18:32\nКому: Аня") and "«да»" not in shown
    assert set(approve.RU) == set(approve.EN)


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        *[(t, "yes") for t in ("да", "Да.", " ДА ", "Да!")],
        *[(t, "no") for t in ("нет", "Нет.", "no", "-", "не надо")],
        *[(t, "comment") for t in ("да, но короче", "дай подумать", "", "да нет", "да?", "завтра")],
        # The question names one word that sends; these would be guesses.
        *[(t, "comment") for t in ("ок", "OK", "+", "👍", "давай", "отправь", "send", "yes")],
    ],
)
def test_only_a_plain_yes_is_a_yes(said, expected):
    assert card().verdict(said) == expected


def test_the_word_that_sends_is_the_one_in_the_question():
    english = card("see you at five")
    assert "“yes”" in english.show()[0] and "«да»" in card().show()[0]
    assert [english.verdict(t) for t in ("Yes!", "да", "no", "нет")] == ["yes", "comment", "no", "no"]


def answer(text="да", *, to=100, mid=101, peer=ME, **kw):
    m = make_message(text, id=mid, peer=peer, sender=OWNER_ID, out=True, reply_to=to)
    for key, value in kw.items():
        setattr(m, key, value)
    return m


def test_what_counts_as_the_owners_answer():
    assert approve.is_answer(answer(), 100, OWNER_ID)
    other_chat = types.MessageReplyHeader(reply_to_msg_id=100, reply_to_peer_id=FRIEND)
    for wrong in (
        answer(to=None),
        answer(to=99),
        answer(mid=100),
        answer(peer=FRIEND),
        answer(from_scheduled=True),
        answer(edit_date=datetime.now(UTC)),
        answer(via_bot_id=5),
        answer(via_business_bot_id=5),
        answer(fwd_from=types.MessageFwdHeader(datetime.now(UTC))),
        answer(reply_to=other_chat),
        types.MessageService(id=101, peer_id=ME, action=types.MessageActionHistoryClear()),
    ):
        assert not approve.is_answer(wrong, 100, OWNER_ID)


# -- waiting ---------------------------------------------------------------------


async def test_a_lost_update_is_found_in_the_chat():
    looks = []

    async def fetch():
        looks.append(1)
        if len(looks) == 1:
            raise ConnectionError
        return ["no", "yes"]

    assert await approve.watch(asyncio.Queue(), fetch, "yes".__eq__, 5, poll=0.01) == "yes"
    assert len(looks) == 2, "a failed look is not the end"


async def test_waiting_ends():
    async def fetch():
        return []

    assert await approve.watch(asyncio.Queue(), fetch, bool, 0.05, poll=0.01) is None


# -- the whole way ---------------------------------------------------------------


class Phone(FakeClient):
    """Saved Messages where a reminder arrives and the owner, or somebody else, does something."""

    def __init__(self, tg, then):
        super().__init__()
        self.tg, self.then = tg, then
        self.saved: dict[int, types.Message] = {}
        self.out: list[tuple[int, str, dict]] = []
        self.edits: list[str] = []
        self.next_id = 100
        self.deliver = True

    def put(self, message, *, live=True):
        self.saved[message.id] = message
        if live:
            for queue in self.tg.queues:
                queue.put_nowait(message)

    async def send_message(self, entity, text, *, schedule=None, **kw):
        if schedule is None:
            self.out.append((utils.get_peer_id(entity), text, kw))
            return SimpleNamespace(id=777, date=None)
        assert utils.get_peer_id(entity) == OWNER_ID and schedule > datetime.now(UTC) + timedelta(seconds=10)
        if self.deliver:
            asyncio.get_running_loop().call_soon(self._arrive, text)
        return SimpleNamespace(id=9, date=schedule)

    def _arrive(self, text):
        question = make_message(text, id=self.next_id, peer=ME, sender=OWNER_ID, out=True)
        question.from_scheduled = True
        self.next_id += 10
        self.put(question)
        asyncio.get_running_loop().call_soon(self.then, self, question)

    async def get_messages(self, entity, *, ids=None, limit=None, min_id=0, max_id=0, reverse=False):
        if ids is not None:
            return self.saved.get(ids) or self.messages.get(ids)
        found = sorted(self.saved.items(), reverse=not reverse)
        return [m for i, m in found if i > min_id and (not max_id or i < max_id)][:limit]

    async def edit_message(self, entity, message_id, text, **kw):
        assert utils.get_peer_id(entity) == OWNER_ID
        self.edits.append(text)


@pytest.fixture
def asks(tmp_path, monkeypatch):
    """Seconds become milliseconds; returns a function that asks and plays the owner's part."""
    real = approve.watch

    async def fast(queue, fetch, fits, timeout, poll=approve.POLL_S):
        return await real(queue, fetch, fits, timeout / 1000, poll / 1000)

    monkeypatch.setattr(approve, "watch", fast)

    def prepare(then=lambda phone, question: None, *, send_to=("me",), level=Access.SEND):
        app, tg, _ = make_app(tmp_path, level, send_to=send_to)
        tg.client = Phone(tg, then)
        return app, tg.client, build_server(app)

    return prepare


def says(text, **kw):
    return lambda phone, question: phone.put(answer(text, to=question.id, mid=question.id + 1, **kw))


async def ask(server, text="привет, встреча в пять", **kw):
    return payload(await server.call_tool("send_after_yes", {"chat": "@friend", "text": text, "timeout": 60, **kw}))


async def test_yes_sends_exactly_what_was_shown_to_whom_it_was_shown(asks):
    app, phone, server = asks(says("Да"))
    out = await ask(server)
    assert out == {"chat_id": OTHER_ID, "sent": True, "message_id": 777, "date": None}
    ((to, text, kw),) = phone.out
    assert (to, text, kw["parse_mode"]) == (OTHER_ID, "привет, встреча в пять", None)
    question = phone.saved[100].message
    assert text in question and "@friend, id 2000" in question
    assert phone.edits[-1].startswith("✅ Отправлено")
    asked, went, card = journal(app)
    assert (card["chat_id"], card["question_id"], card["card"], card["ok"]) == (OWNER_ID, 100, "sent", True)
    assert (asked["chat_id"], asked["to"], asked["result"]["outcome"]) == (OWNER_ID, OTHER_ID, "yes")
    assert (went["chat_id"], went["text"], went["approved_by_message"], went["ok"]) == (OTHER_ID, text, 101, True)
    assert app.tg.queues == []


@pytest.mark.parametrize(
    ("said", "outcome", "status"), [("нет", "no", "🚫"), ("короче напиши", "comment", "✍️"), ("", "comment", "✍️")]
)
async def test_anything_but_yes_sends_nothing(asks, said, outcome, status):
    _, phone, server = asks(says(said))
    out = await ask(server)
    assert out["sent"] is False and out["outcome"] == outcome and phone.out == []
    assert out.get("comment") == ((said or "(no text)") if outcome == "comment" else None)
    assert phone.edits[-1].startswith(status)


async def test_silence_sends_nothing(asks):
    _, phone, server = asks()
    out = await ask(server)
    assert out["outcome"] == "timeout" and phone.out == [] and phone.edits[-1].startswith("⌛")


async def test_a_yes_that_is_not_the_owners_answer_sends_nothing(asks):
    def others(phone, question):
        phone.put(answer("да", to=None, mid=question.id + 1))
        phone.put(answer("да", to=question.id, mid=question.id + 2, from_scheduled=True))

    _, phone, server = asks(others)
    assert (await ask(server))["outcome"] == "timeout" and phone.out == []


async def test_a_lost_yes_still_counts(asks):
    def quietly(phone, question):
        phone.put(answer("да", to=question.id, mid=question.id + 1), live=False)

    _, phone, server = asks(quietly)
    assert (await ask(server))["sent"] is True and len(phone.out) == 1


async def test_a_question_that_was_edited_is_not_agreed_to(asks):
    def edit_then_yes(phone, question):
        phone.saved[question.id] = make_message(question.message.replace("пять", "шесть"), id=question.id, peer=ME)
        says("да")(phone, question)

    _, phone, server = asks(edit_then_yes)
    assert (await ask(server))["outcome"] == "changed" and phone.out == []


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("send_message", {"chat": "me", "text": "да", "reply_to": 100}),
        ("schedule_message", {"chat": "me", "text": "да", "send_at": "2027-01-02T10:00:00+00:00", "reply_to": 100}),
        ("run_action", {"name": "messages.sendMessage", "params": {"peer": "me", "message": "да"}}),
        ("send_after_yes", {"chat": "@friend", "text": "другое"}),
    ],
)
async def test_the_server_cannot_say_yes_itself(asks, tool, args):
    app, phone, server = asks()
    app.cfg.audit_path.touch()
    seen = {}

    async def meanwhile(phone, question):
        with pytest.raises(ToolError) as refused:
            await server.call_tool(tool, args)
        seen["why"] = str(refused.value)

    phone.then = lambda phone, question: seen.setdefault("task", asyncio.ensure_future(meanwhile(phone, question)))
    out = await ask(server)
    await seen["task"]
    assert out["sent"] is False and phone.out == [] and phone.requests == []
    assert "owner's yes" in seen["why"] or "waiting for the owner" in seen["why"]
    assert any("owner" in str(line.get("refused")) for line in journal(app))


async def test_afterwards_saved_messages_is_open_again(asks):
    _, phone, server = asks(says("нет"))
    await ask(server)
    await server.call_tool("send_message", {"chat": "me", "text": "заметка"})
    assert phone.out[-1][:2] == (OWNER_ID, "заметка")


async def test_no_question_while_something_is_being_sent_to_saved_messages(asks):
    app, phone, server = asks(says("да"))
    with app.question.writing(), pytest.raises(ToolError, match="still being sent"):
        await ask(server)
    assert phone.out == [] and phone.saved == {}


async def test_the_owner_must_be_reachable_and_the_level_enough(asks):
    _, phone, server = asks(says("да"), send_to=(str(OTHER_ID),))
    with pytest.raises(ToolError, match='needs "me"'):
        await ask(server)
    with pytest.raises(ToolError, match="own Saved Messages"):
        await server.call_tool("send_after_yes", {"chat": "me", "text": "x"})
    assert phone.out == [] and phone.saved == {}
    _, _, server = asks(level=Access.DRAFT)
    assert "send_after_yes" not in {t.name for t in await server.list_tools()}


async def test_a_question_that_never_arrives_is_recalled(asks):
    app, phone, server = asks()
    phone.deliver = False
    with pytest.raises(ToolError, match="did not deliver"):
        await ask(server)
    (request,) = phone.requests
    assert isinstance(request, functions.messages.DeleteScheduledMessagesRequest) and request.id == [9]
    line = journal(app)[-1]
    assert (line["recalled_reminder"], line["ok"]) == (9, True)


async def test_a_call_that_is_given_up_leaves_no_open_question(asks):
    arrived = asyncio.Event()
    app, phone, server = asks(lambda phone, question: arrived.set())
    call = asyncio.create_task(ask(server, timeout=3600))
    await arrived.wait()
    await asyncio.sleep(0.05)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert phone.edits[-1].startswith("🚫 Не отправлено: ассистент") and app.tg.queues == []
    with app.question.asking():
        pass


async def test_a_failed_send_says_so(asks):
    _, phone, server = asks(says("да"))
    whole = phone.send_message

    async def refuse(entity, text, **kw):
        if kw.get("schedule") is None:
            raise errors.UserIsBlockedError(None)
        return await whole(entity, text, **kw)

    phone.send_message = refuse
    with pytest.raises(ToolError, match="UserIsBlocked"):
        await ask(server)
    assert phone.edits[-1].startswith("⚠️")


async def test_a_reply_shows_what_it_answers(asks):
    _, phone, server = asks(says("да"))
    phone.messages[5] = make_message("во сколько\nвстреча?", id=5, peer=FRIEND)
    await ask(server, reply_to=5)
    assert "В ответ на: «во сколько встреча?»" in phone.saved[100].message and phone.out[0][2]["reply_to"] == 5


async def test_long_and_empty_texts_are_not_asked_about(asks):
    _, phone, server = asks(says("да"))
    for text in ("  ", "x" * 3501):
        with pytest.raises(ToolError):
            await ask(server, text)
    assert phone.saved == {}


def test_the_longest_question_fits_into_one_message():
    longest = friend(name="Ж" * 300)
    longest.username = "u" * 32
    shown, _ = card("ы" * approve.MAX_SHOWN, longest, quote="ы" * 5000).show()
    assert len(add_surrogate(shown)) <= 4096
    assert timedelta(seconds=10) < tools_voice.REMINDER_LEAD


async def test_a_text_telegram_changed_on_the_way_is_not_sent(asks):
    """The owner must see exactly what goes out; if Telegram cleaned the text, they did not."""
    _, phone, server = asks(says("да"))
    whole = phone.send_message

    async def cleaned(entity, text, **kw):
        return await whole(entity, text.replace("ё", "е"), **kw)

    phone.send_message = cleaned
    with pytest.raises(ToolError, match="shows the text differently"):
        await ask(server, "ещё раз привет")
    assert phone.out == [] and phone.edits[-1].startswith("🚫")


async def test_the_text_is_cleaned_the_way_telegram_does_it_before_the_owner_sees_it(asks):
    """Seen live: a tab, a control character or a right-to-left override comes back as a space."""
    _, phone, server = asks(says("да"))
    await ask(server, "раз\tдва\u202eтри\r\nновая\u2028строка\u200b ")
    ((_, text, _),) = phone.out
    assert text == "раз два три\nновая\nстрока\u200b" and text in phone.saved[100].message


async def test_no_yes_counts_after_the_time_the_owner_was_told(asks, monkeypatch):
    start = datetime(2099, 1, 1, 18, 0, 45, tzinfo=UTC)
    monkeypatch.setattr(tools_voice, "now", lambda: start)
    waits = []
    _, _, server = asks()
    fast = approve.watch

    async def noted(queue, fetch, fits, timeout, poll=approve.POLL_S):
        waits.append(timeout)
        if len(waits) == 1:
            monkeypatch.setattr(tools_voice, "now", lambda: start + timedelta(seconds=40))
        return await fast(queue, fetch, fits, timeout, poll)

    monkeypatch.setattr(approve, "watch", noted)
    await ask(server)
    assert waits[1] == 35, "the question came 25 s later than planned; 60 s were promised from the plan"


async def test_the_first_answer_counts_even_if_its_update_was_lost(asks):
    def refuses_then_agrees(*, live):
        def then(phone, question):
            phone.put(answer("нет", to=question.id, mid=question.id + 1), live=False)
            phone.put(answer("да", to=question.id, mid=question.id + 2), live=live)

        return then

    for live in (False, True):
        _, phone, server = asks(refuses_then_agrees(live=live))
        assert (await ask(server))["outcome"] == "no" and phone.out == []


async def test_the_first_answer_counts_among_hundreds_of_notes(asks):
    def busy(phone, question):
        phone.put(answer("нет", to=question.id, mid=question.id + 1), live=False)
        for n in range(2, 300):
            phone.put(make_message("note", id=question.id + n, peer=ME, sender=OWNER_ID, out=True), live=False)
        phone.put(answer("да", to=question.id, mid=question.id + 300))

    _, phone, server = asks(busy)
    assert (await ask(server))["outcome"] == "no" and phone.out == []


async def test_a_yes_after_thousands_of_notes_is_found(asks):
    def busy(phone, question):
        for n in range(1, 1200):
            phone.put(make_message("note", id=question.id + n, peer=ME, sender=OWNER_ID, out=True), live=False)
        phone.put(answer("да", to=question.id, mid=question.id + 1200))

    _, _, server = asks(busy)
    assert (await ask(server))["sent"] is True


async def test_another_reminder_is_not_taken_for_the_question(asks):
    app, phone, server = asks()
    phone.deliver = False
    mine, other = types.UpdateDeleteScheduledMessages(ME, [9]), types.UpdateDeleteScheduledMessages(ME, [10], [141])
    phone.answers[functions.messages.DeleteScheduledMessagesRequest] = types.Updates([mine, other], [], [], None, 0)
    with pytest.raises(ToolError, match="did not deliver"):
        await ask(server)
    assert phone.edits == [] and journal(app)[-1]["result"] == "recalled"


async def test_a_reminder_that_went_out_before_its_recall_is_marked(asks):
    app, phone, server = asks()
    phone.deliver = False
    sent = types.UpdateDeleteScheduledMessages(ME, [9], [140])
    phone.answers[functions.messages.DeleteScheduledMessagesRequest] = types.Updates([sent], [], [], None, 0)
    with pytest.raises(ToolError, match="did not deliver"):
        await ask(server)
    assert phone.edits[-1].startswith("🚫") and journal(app)[-1]["question_id"] == 140


async def test_a_yes_that_was_taken_back_sends_nothing(asks):
    def thinks_again(phone, question):
        says("да")(phone, question)
        del phone.saved[question.id + 1]

    _, phone, server = asks(thinks_again)
    out = await ask(server)
    assert (out["sent"], out["outcome"]) == (False, "no") and phone.out == []


async def test_a_yes_after_the_time_on_the_question_sends_nothing(asks, monkeypatch):
    start = datetime(2099, 1, 1, 18, 0, 25, tzinfo=UTC)
    monkeypatch.setattr(tools_voice, "now", lambda: start)
    late = datetime(2099, 1, 1, 18, 2, 0, tzinfo=UTC)
    _, phone, server = asks(says("да", date=late))
    assert (await ask(server))["outcome"] == "timeout" and phone.out == []
    assert f"до {late.astimezone():%H:%M}," in phone.saved[100].message, "the whole minute shown is the real end"
    _, phone, server = asks(says("да", date=late - timedelta(seconds=1)))
    assert (await ask(server))["sent"] is True
