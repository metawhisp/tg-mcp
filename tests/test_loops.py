"""open_loops, close_loop, dossier: who waits for whom. All conversations here are made up."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import OTHER_ID, OWNER_ID, make_message, make_user
from mcp.server.mcpserver.exceptions import ToolError
from telethon import errors, functions, utils
from telethon.tl import types
from test_server import FakeClient, make_app, payload

from tg_mcp import loops
from tg_mcp.config import Access
from tg_mcp.server import build_server

NOW = datetime.now(UTC)
FRIEND = types.PeerUser(OTHER_ID)


def talk(*lines, peer=FRIEND, gap=10.0, first_id=1):
    """Messages from ("me" | "they", text) pairs, ten minutes apart, the last one a moment ago."""
    out = []
    for n, (who, text, *extra) in enumerate(lines):
        mine = who == "me"
        date = NOW - timedelta(minutes=gap * (len(lines) - n))
        m = make_message(
            text, id=first_id + n, peer=peer, sender=OWNER_ID if mine else peer.user_id, out=mine, date=date
        )
        for key, value in (extra[0] if extra else {}).items():
            setattr(m, key, value)
        out.append(m)
    return out


def found(*lines):
    return [(loop.kind, loop.message.id, loop.why) for loop in loops.loops_of(talk(*lines))]


def reaction(*, by_owner):
    count = types.ReactionCount(types.ReactionEmoji("👍"), count=1, chosen_order=0 if by_owner else None)
    return {"reactions": types.MessageReactions(results=[count])}


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        ([("me", "привет"), ("they", "во сколько завтра встреча?")], [("you_owe", 2, "question")]),
        ([("they", "скинь плиз адрес"), ("they", "спасибо")], [("you_owe", 1, "request")]),
        ([("they", "could you check the invoice")], [("you_owe", 1, "request")]),
        ([("me", "когда пришлёшь договор?"), ("me", "ау")], [("they_owe", 1, "question")]),
        ([("they", "во сколько?"), ("me", "в пять")], []),
        ([("me", "во сколько?"), ("they", "в пять"), ("they", "ок")], []),
        ([("they", "ок, спасибо")], []),
        ([("they", "как дела?"), ("they", "а, уже не актуально")], []),
        ([("they", "глянь https://site.test/?a=1")], [("you_owe", 1, "request")]),
        ([("they", "https://site.test/?a=1")], []),
        ([("they", "когда пришлёшь счёт?"), ("they", "без него никак"), ("they", "??")], [("you_owe", 1, "question")]),
        ([("me", "договорились"), ("they", "?")], [("you_owe", 2, "question")]),
    ],
)
def test_who_waits_for_an_answer(lines, expected):
    assert found(*lines) == expected


def test_a_reaction_is_an_answer():
    assert found(("they", "встречаемся в пять?", reaction(by_owner=True))) == []
    assert found(("they", "встречаемся в пять?", reaction(by_owner=False))) == [("you_owe", 1, "question")]
    assert found(("me", "встречаемся в пять?", reaction(by_owner=False))) == []


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        ([("they", "нужен отчёт"), ("me", "ок, вечером пришлю")], [("you_promised", 2, "promise")]),
        ([("they", "завтра скину макет"), ("me", "ок")], [("they_promised", 1, "promise")]),
        ([("me", "I'll send it tomorrow"), ("they", "great")], [("you_promised", 1, "promise")]),
        ([("me", "вечером пришлю"), ("they", "ок"), ("me", "готово")], []),
        ([("me", "вечером пришлю"), ("they", "ок"), ("me", "вот https://site.test/doc")], []),
        ([("me", "вечером пришлю"), ("they", "получил, всё ок")], []),
        ([("me", "вечером пришлю"), ("me", "ещё не отправил, завтра")], [("you_promised", 1, "promise")]),
        ([("me", "если успею, пришлю")], []),
        ([("me", "не пришлю, пока не заплатят")], []),
        ([("they", "когда пришлю? хороший вопрос"), ("me", "ну да")], []),
    ],
)
def test_promises(lines, expected):
    assert found(*lines) == expected


def test_a_promise_to_do_it_right_now_or_to_write_is_kept_by_the_next_talk():
    assert found(("they", "ща гляну"), ("me", "ок")) == [("they_promised", 1, "promise")]
    assert found(("they", "ща гляну"), ("me", "ок"), ("they", "да, всё норм")) == []
    assert found(("they", "напишу как подъеду"), ("me", "ок"), ("they", "я тут")) == []
    assert found(("me", "I'll let you know"), ("they", "ok"), ("me", "we can start on Monday")) == []
    assert found(("they", "завтра скину"), ("me", "ок"), ("they", "как дела вообще")) == [
        ("they_promised", 1, "promise")
    ]
    same_breath = loops.loops_of(talk(("they", "ща гляну"), ("they", "секунду"), gap=0.5))
    assert [loop.message.id for loop in same_breath] == [1]


def test_a_forwarded_promise_is_somebody_elses():
    header = types.MessageFwdHeader(NOW, from_name="Someone")
    assert found(("me", "завтра всё пришлю", {"fwd_from": header})) == []


def test_only_the_latest_promises_of_one_side():
    lines = [("me", f"пришлю документ номер {n}") for n in range(6)]
    assert [loop.message.id for loop in loops.promises(talk(*lines))] == [4, 5, 6]


def test_how_fast_each_side_answers():
    t0 = datetime(2026, 12, 1, 9, tzinfo=UTC)

    def at(minutes, out):
        return make_message("ага", out=out, date=t0 + timedelta(minutes=minutes))

    talked = [at(0, False), at(3, False), at(10, True), at(40, False), at(42, True)]
    assert loops.reply_minutes(talked) == {"owner": 6.0, "them": 30.0}
    later = [*talked, at(42 + 600, True), at(42 + 605, False)]  # the owner writes again ten hours later
    assert loops.reply_minutes(later) == {"owner": 6.0, "them": 17.5}
    assert loops.started_by(later) == {"owner": 1, "them": 0}
    assert loops.reply_minutes([]) == {"owner": None, "them": None}


def test_links_of_both_sides_newest_first_each_once():
    text = "вот тут"
    hidden = [types.MessageEntityTextUrl(4, 3, "https://site.test/hidden")]
    talked = talk(
        ("me", "смотри https://site.test/a."),
        ("they", text, {"entities": hidden}),
        ("they", "(https://site.test/a)"),
    )
    assert loops.shared_links(talked, 5) == [
        {"url": "https://site.test/a", "by_owner": False, "message_id": 3},
        {"url": "https://site.test/hidden", "by_owner": False, "message_id": 2},
    ]


# -- the tools -----------------------------------------------------------------


class Chats(FakeClient):
    def __init__(self, history):
        super().__init__()
        self.history, self.asked, self.failing = history, [], {}

    async def get_messages(self, entity, *, ids=None, limit=None, reverse=False, **kw):
        chat_id = utils.get_peer_id(entity)
        self.asked.append(chat_id)
        if chat_id in self.failing:
            raise self.failing[chat_id]
        ordered = sorted(self.history.get(chat_id, []), key=lambda m: m.id, reverse=not reverse)
        if ids is not None:
            return next((m for m in ordered if m.id == ids), None)
        page = ordered[:limit]
        return type("Found", (list,), {"total": len(ordered)})(page)


@pytest.fixture
def chats(tmp_path):
    app, tg, store = make_app(tmp_path, Access.READ)
    people = {n: make_user(n, username=f"person_{n}") for n in (OTHER_ID, 2001, 2002)}
    bot = make_user(2003, bot=True, username="some_bot")
    telegram = make_user(777000)
    group = types.Chat(id=9, title="g", photo=None, participants_count=3, date=None, version=1)
    history = {
        OTHER_ID: talk(("me", "привет"), ("they", "во сколько завтра?")),
        2001: talk(("they", "нужен счёт"), ("me", "завтра пришлю"), peer=types.PeerUser(2001)),
        2002: talk(("me", "ты где?"), peer=types.PeerUser(2002), gap=60 * 24 * 3),
        2003: talk(("they", "Choose a plan?"), peer=types.PeerUser(2003)),
        777000: talk(("they", "Login code: 12345. Did you ask for it?"), peer=types.PeerUser(777000)),
    }
    everyone = [*people.values(), bot, telegram, tg.me, group]
    tg.dialog_list = [SimpleNamespace(id=utils.get_peer_id(e), entity=e, date=NOW, name="n") for e in everyone]
    tg.by_ref |= {n: e for n, e in people.items()} | {2003: bot, 777000: telegram, -9: group}
    tg.client = Chats(history)
    return app, tg, store


async def look(app, tool="open_loops", **args):
    return payload(await build_server(app).call_tool(tool, args))


def short(out):
    return [(i["kind"], i["chat_id"], i["message_id"]) for i in out["loops"]]


async def test_open_loops_of_all_private_chats(chats):
    app, tg, _ = chats
    out = await look(app)
    assert short(out) == [("you_owe", OTHER_ID, 2), ("you_promised", 2001, 2), ("they_owe", 2002, 1)]
    first = out["loops"][0]
    assert first["text"] == "во сколько завтра?" and first["why"] == "question" and first["person"]["name"] == "u2000"
    assert out["loops"][2]["waiting_hours"] == 72
    assert sorted(tg.client.asked) == [OTHER_ID, 2001, 2002], "no bots, no login codes, no groups, no notes to self"
    assert tg.client.requests == [], "nothing is marked as read"
    assert short(await look(app, kinds=["they_owe"])) == [("they_owe", 2002, 1)]
    assert short(await look(app, days=2)) == [("you_owe", OTHER_ID, 2), ("you_promised", 2001, 2)]


async def test_strangers_come_last_and_their_promises_do_not_count(chats):
    app, tg, _ = chats
    tg.client.history[2001] = talk(("they", "Ищете квартиру? Пришлю варианты"), peer=types.PeerUser(2001))
    tg.client.history[2002] = talk(
        ("they", "напишите плиз, пришлю подарок"), ("they", "завтра пришлю"), peer=types.PeerUser(2002)
    )
    out = await look(app)
    assert short(out) == [("you_owe", OTHER_ID, 2), ("you_owe", 2001, 1), ("you_owe", 2002, 1)]
    assert [i.get("stranger") for i in out["loops"]] == [None, True, True]
    tg.by_ref[2002].contact = True
    assert ("they_promised", 2002, 2) in short(await look(app))


async def test_an_answer_closes_a_loop_by_itself(chats):
    app, tg, _ = chats
    tg.client.history[OTHER_ID].append(make_message("в пять", id=3, peer=FRIEND, sender=OWNER_ID, out=True, date=NOW))
    assert ("you_owe", OTHER_ID, 2) not in short(await look(app))


async def test_a_loop_closed_by_hand_stays_closed(chats):
    app, _, _ = chats
    out = await look(app, "close_loop", chat=OTHER_ID, message_id=2)
    assert out == {"chat_id": OTHER_ID, "message_id": 2, "closed": True}
    assert OTHER_ID not in [chat for _, chat, _ in short(await look(app))]
    assert OTHER_ID not in [chat for _, chat, _ in short(await look(app, chats=["@friend"]))]
    await look(app, "close_loop", chat=OTHER_ID, message_id=2, reopen=True)
    assert OTHER_ID in [chat for _, chat, _ in short(await look(app))]


async def test_closing_needs_a_real_message(chats):
    app, _, store = chats
    with pytest.raises(ToolError, match="message not found"):
        await look(app, "close_loop", chat=OTHER_ID, message_id=99)
    assert store.closed_loops(OTHER_ID) == set()


async def test_open_loops_of_named_people_only(chats):
    app, tg, _ = chats
    assert short(await look(app, chats=[2001])) == [("you_promised", 2001, 2)]
    assert tg.client.asked == [2001]
    with pytest.raises(ToolError, match="private chats"):
        await look(app, chats=[-9])
    with pytest.raises(ToolError, match="login code"):
        await look(app, chats=[777000])


async def test_a_rate_limit_keeps_what_was_read(chats):
    app, tg, _ = chats
    limit = errors.FloodWaitError(None)
    limit.seconds = 30
    tg.client.failing[2002] = limit
    out = await look(app)
    assert len(out["loops"]) == 2 and out["not_read"] == [
        {"chat": "u2002", "why": "Telegram rate limit: retry in 30 s"}
    ]


async def test_dossier(chats):
    app, tg, _ = chats
    friend = tg.by_ref[OTHER_ID]
    full = SimpleNamespace(about="строю мосты", birthday=types.Birthday(day=3, month=5), common_chats_count=1)
    common = types.Channel(id=77, title="Общий чат", photo=None, date=None, access_hash=1, megagroup=True)
    tg.client.answers = {
        functions.users.GetFullUserRequest: SimpleNamespace(full_user=full, users=[friend], chats=[]),
        functions.messages.GetCommonChatsRequest: SimpleNamespace(chats=[common]),
        functions.messages.SearchRequest: SimpleNamespace(messages=[], count=1234),
    }
    out = await look(app, "dossier", person="@friend")
    assert out["person"]["name"] == "u2000" and out["about"] == "строю мосты" and out["birthday"] == "05-03"
    assert out["talk"]["messages_total"] == 1234 and out["talk"]["messages_read"] == 2
    assert (out["talk"]["by_owner"], out["talk"]["by_them"]) == (1, 1)
    assert out["talk"]["first"]["text"] == "привет" and out["talk"]["reply_minutes"] == {"owner": None, "them": 10.0}
    assert [c["title"] for c in out["common_chats"]] == ["Общий чат"]
    assert short({"loops": out["open_loops"]}) == [("you_owe", OTHER_ID, 2)]
    assert [m["text"] for m in out["recent"]] == ["привет", "во сколько завтра?"]
    assert "phone" not in str(out)


async def test_a_dossier_is_about_a_person(chats):
    app, _, _ = chats
    for ref in ("me", -9, 777000):
        with pytest.raises(ToolError):
            await look(app, "dossier", person=ref)


def test_an_answer_after_a_night_is_an_answer_and_a_new_talk_is_not():
    t0 = datetime(2026, 12, 1, 22, tzinfo=UTC)

    def at(hours, out, text, mid=0, answers=None):
        header = types.MessageReplyHeader(reply_to_msg_id=answers) if answers else None
        return (
            make_message(text, id=mid, out=out, date=t0 + timedelta(hours=hours))
            if not header
            else (make_message(text, id=mid, out=out, date=t0 + timedelta(hours=hours), reply_to=answers))
        )

    asked = [at(0, False, "когда встреча?"), at(11, True, "в пять")]
    assert loops.reply_minutes(asked)["owner"] == 660.0 and loops.started_by(asked) == {"owner": 0, "them": 0}
    fresh = [at(0, False, "спасибо, пока"), at(11, True, "привет, есть новости")]
    assert loops.reply_minutes(fresh)["owner"] is None and loops.started_by(fresh) == {"owner": 1, "them": 0}
    quoted = [at(0, False, "спасибо, пока", mid=7), at(11, True, "и тебе", answers=7)]
    assert loops.reply_minutes(quoted)["owner"] == 660.0 and loops.started_by(quoted) == {"owner": 0, "them": 0}
