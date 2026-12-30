"""channel_radar: what is one story and what is not, who was first, and what took off.
All posts here are made up."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import make_message
from mcp.server.mcpserver.exceptions import ToolError
from telethon import errors, utils
from telethon.tl import types
from test_server import FakeClient, make_app, payload

from tg_mcp import radar
from tg_mcp.config import Access
from tg_mcp.server import build_server

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
THINGS = ["погода", "рынок", "город", "поезд", "книга", "школа", "театр", "музыка", "река", "завод", "мост", "музей"]


def filler(n):
    return f"Заметка номер {n}: {' '.join(random.Random(n).choices(THINGS, k=9))} и ещё подробности {n * 37}"


FILLER = [filler(n) for n in range(150)]


def post(chat, mid, text, *, hours=1.0, **kw):
    kw["links"] = frozenset(kw.get("links", ()))
    return radar.Post(chat, mid, NOW - timedelta(hours=hours), text, **kw)


def said(text, mid, chat_id=-1000000000077, **kw):
    return make_message(text, id=mid, peer=utils.get_peer(chat_id), sender=None, post=True, **kw)


@pytest.fixture
def background():
    """Unrelated posts of many channels: they make common words common."""
    return [post(500 + n % 10, 1000 + n, text, hours=30 + n) for n, text in enumerate(FILLER)]


def group(posts, background=()):
    """Message ids of each story, single posts left out."""
    found = radar.stories(posts, [*background, *posts])
    return sorted(sorted(p.message_id for p in s.posts) for s in found if len(s.posts) > 1)


OWL = [
    "В Рейкьявике сова поселилась в здании мэрии и отказывается улетать: сотрудники носят ей рыбу",
    "Сова заняла здание мэрии Рейкьявика и не хочет улетать. Птица живёт там вторую неделю, сотрудники кормят её рыбой",
    "⚡️ Мэрия Рейкьявика официально приняла на работу сову — она поселилась в здании и не хочет улетать",
]
REYKJAVIK_OTHER = "В Рейкьявике открыли новый бассейн с горячей водой, вход для жителей города бесплатный до весны"


def test_retellings_are_one_story_and_another_story_from_the_same_town_is_not(background):
    posts = [post(n, n, text) for n, text in enumerate([*OWL, REYKJAVIK_OTHER], 1)]
    assert group(posts, background) == [[1, 2, 3]]


def test_stories_are_not_chained_through_a_post_about_both(background):
    first = "Компания Квантория выпустила робота Борис, который чистит бассейны под управлением голоса"
    second = "Стартап Лунапарк закрывается: основатель Зябликов уволил сотрудников и продаёт офис в Твери"
    both = f"{first[:75]}. А тем временем {second[:75]}"
    copies = [post(1, 1, first), post(2, 2, first), post(3, 3, second), post(4, 4, second), post(5, 5, both)]
    found = group(copies, background)
    assert not any({1, 3} <= set(ids) for ids in found)
    assert any({1, 2} <= set(ids) for ids in found) and any({3, 4} <= set(ids) for ids in found)


def test_what_stands_under_every_post_of_a_channel_does_not_count(background):
    footer = "\nПодписывайтесь на Вестник Синей Горы, самый подробный листок окрестностей Зеленограда"
    link = "blue-hill.test/subscribe"
    posts = [post(n % 3, n, FILLER[n * 7] + footer, links=[link], hours=n / 2) for n in range(1, 19)]
    assert group(posts, background) == []


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("https://www.site.test/news/1?utm_source=tg&id=5", "http://site.test/news/1/?id=5"),
        ("https://youtu.be/abc", "https://m.youtube.com/watch?v=abc&t=10"),
        ("https://twitter.com/a/status/1?s=20", "https://x.com/a/status/1"),
        ("site.test/page#part", "https://site.test/page"),
    ],
)
def test_addresses_of_one_page(one, other):
    assert radar.canonical(one) == radar.canonical(other) is not None


def test_the_same_link_makes_one_story_whatever_the_words(background):
    posts = [
        post(1, 1, "Почитайте на выходных, отличный разбор", links=["site.test/a"]),
        post(2, 2, "Great long read about owls and their habits", links=["site.test/a"]),
        post(3, 3, "Другой разбор, тоже хороший", links=["site.test/b"]),
    ]
    assert group(posts, background) == [[1, 2]]
    story = next(s for s in radar.stories(posts, posts) if s.channels == 2)
    assert set(story.why.values()) == {"link"}


def test_reposts_of_one_post_belong_together_even_without_words():
    posts = [
        post(1, 10, "", hours=5),
        post(2, 1, "", hours=4, origin="1/10"),
        post(3, 1, "", hours=3, origin="9/9"),
        post(4, 1, "", hours=2, origin="9/9"),
        post(5, 1, "смотрите сами", hours=1, links=["1/10"]),
    ]
    found = [s for s in radar.stories(posts, posts) if s.channels > 1]
    assert sorted([p.chat_id for p in s.posts] for s in found) == [[1, 2, 5], [3, 4]]
    assert next(s for s in found if s.channels == 3).why == {(2, 1): "repost", (5, 1): "link"}


def test_a_roundup_does_not_glue_the_stories_it_lists():
    pages = [f"site.test/{n}" for n in range(6)]
    posts = [post(n + 1, n + 1, FILLER[n], links=[pages[n]]) for n in range(6)]
    posts += [post(n + 11, n + 11, FILLER[n + 20], links=[pages[n]]) for n in range(2)]
    posts.append(post(50, 50, "Итоги недели", links=pages))
    assert group(posts) == [[1, 11], [2, 12]]
    found = {s.posts[0].message_id: [p.message_id for p in s.roundups] for s in radar.stories(posts, posts)}
    assert found[1] == found[2] == [50]


def test_the_first_is_the_earliest(background):
    posts = [post(n, n, text, hours=hours) for n, (text, hours) in enumerate(zip(OWL, (1, 5, 3), strict=True), 1)]
    story = next(s for s in radar.stories(posts, [*background, *posts]) if s.channels == 3)
    assert [p.message_id for p in story.posts] == [2, 3, 1]


# -- from messages -------------------------------------------------------------


def test_an_album_is_one_post_and_links_are_read_from_the_markup():
    text = "🦉 разбор тут, а ещё site.test/x и канал"
    shift = len(text.encode("utf-16-le")) // 2 - len(text)  # the owl takes two units

    def span(word):
        return {"offset": text.index(word) + shift, "length": len(word)}

    marks = [
        types.MessageEntityTextUrl(**span("разбор"), url="https://www.site.test/long?utm_medium=x"),
        types.MessageEntityUrl(**span("site.test/x")),
        types.MessageEntityTextUrl(**span("канал"), url="https://t.me/some_channel"),
        types.MessageEntityTextUrl(**span("тут"), url="https://t.me/news/15"),
    ]
    parts = [
        make_message("", id=2, sender=None, post=True),
        make_message(text, id=1, sender=None, post=True, entities=marks),
    ]
    for m in parts:
        m.grouped_id, m.views = 7, 100
    (found,) = radar.to_posts(-10077, parts)
    assert (found.message_id, found.ids, found.views) == (1, (1, 2), 100)
    assert found.links == {"site.test/long", "site.test/x", "@news/15"}
    assert radar.named(found, {"news": -10088}).links == {"site.test/long", "site.test/x", "-10088/15"}
    assert radar.named(found, {}).links == found.links, "a channel that is not among these"


def test_marked_advertising_is_seen():
    label = make_message("Лучший банк\n\nРеклама. ООО Банк", id=1, sender=None, post=True)
    hidden = make_message(
        "сюда", id=2, sender=None, post=True, entities=[types.MessageEntityTextUrl(0, 4, "https://bank.test/?erid=2Vt")]
    )
    news = make_message("Рынок рекламы вырос на треть, говорят в отрасли", id=3, sender=None, post=True)
    assert [p.advert for p in radar.to_posts(1, [label, hidden, news])] == [True, True, False]


# -- what took off -------------------------------------------------------------


def grown(size, hours):
    """Views of an ordinary post: most of them come in the first day."""
    return round(size * hours / (hours + 6))


def channel(chat, size, count=40, seed=0):
    noise = random.Random(chat * 100 + seed)
    return [
        post(chat, n, "", hours=n * 3 + 0.5, views=max(1, round(grown(size, n * 3 + 0.5) * noise.uniform(0.9, 1.1))))
        for n in range(1, count + 1)
    ]


def test_lift_is_measured_against_the_same_channel_at_the_same_age():
    posts = [p for chat in range(1, 26) for p in channel(chat, 500 * chat**2)]
    young, old = posts[40], posts[40 + 30]  # channel 2: three hours old, and four days old
    young.views *= 3
    old.views = round(old.views * 1.02)
    rise = radar.rises(posts, NOW)
    assert 2.4 < rise[young.key].lift < 3.6 and rise[young.key].beats == 1.0
    assert 0.8 < rise[old.key].lift < 1.25
    ordinary = [r.lift for key, r in rise.items() if key != young.key]
    assert max(ordinary) < 1.5 and len(ordinary) == 25 * 40 - 1


def test_no_guess_about_a_channel_with_too_few_posts():
    posts = [*channel(1, 1000), *channel(2, 5000), *channel(3, 900), *channel(9, 100, count=4)]
    assert not any(chat == 9 for chat, _ in radar.rises(posts, NOW))
    assert radar.rises([], NOW) == {} and radar.rises([post(1, 1, "", views=5)], NOW) == {}


# -- the tool ------------------------------------------------------------------


class Channels(FakeClient):
    def __init__(self, history):
        super().__init__()
        self.history, self.asked = history, []
        self.failing = {}

    async def get_messages(self, entity, *, ids=None, limit=None, max_id=0):
        chat_id = utils.get_peer_id(entity)
        self.asked.append(chat_id)
        if chat_id in self.failing:
            raise self.failing[chat_id]
        found = sorted(self.history.get(chat_id, []), key=lambda m: -m.id)
        return [m for m in found if not max_id or m.id < max_id][:limit]


@pytest.fixture
def followed(tmp_path):
    """Four channels: three tell the story of the owl, one of them by a repost."""
    app, tg, _ = make_app(tmp_path, Access.READ)
    now = datetime.now(UTC)
    entities, history = {}, {}
    for n in range(1, 5):
        entity = types.Channel(id=n, title=f"Channel {n}", photo=None, date=None, access_hash=1, broadcast=True)
        entity.username = f"channel_{n}"
        chat_id = utils.get_peer_id(entity)
        entities[chat_id] = tg.by_ref[chat_id] = entity
        old = [(100 + k, FILLER[n * 30 + k], 30 + k) for k in range(25)]
        history[chat_id] = [
            make_message(
                text, id=200 - mid, peer=types.PeerChannel(n), sender=None, post=True, date=now - timedelta(hours=h)
            )
            for mid, text, h in old
        ]
    first, second, third, fourth = entities

    def say(chat_id, mid, text, hours, **kw):
        m = make_message(
            text, id=mid, peer=utils.get_peer(chat_id), sender=None, post=True, date=now - timedelta(hours=hours)
        )
        m.views = kw.pop("views", None)
        m.fwd_from = kw.pop("fwd", None)
        history[chat_id].append(m)

    say(first, 300, OWL[0], 5)
    say(second, 300, OWL[1], 3)
    say(
        third,
        300,
        OWL[0],
        2,
        fwd=types.MessageFwdHeader(now - timedelta(hours=5), from_id=types.PeerChannel(1), channel_post=300),
    )
    say(fourth, 300, REYKJAVIK_OTHER, 1)
    paid = "Лучший банк для котов и их хозяев в Рейкьявике\nРеклама. ООО Кот"
    say(first, 301, paid, 1)
    say(second, 301, paid, 1)
    tg.client = Channels(history)
    date = now - timedelta(minutes=1)
    tg.dialog_list = [SimpleNamespace(id=c, entity=e, date=date, name=e.title) for c, e in entities.items()]
    return app, tg


async def look(app, **args):
    return payload(await build_server(app).call_tool("channel_radar", args))


async def test_the_radar_names_the_first_channel_and_all_links(followed):
    app, tg = followed
    out = await look(app)
    (story,) = out["stories"]
    assert story["channels"] == 3 and story["text"] == OWL[0] and story["spread_minutes"] == 180
    assert story["first"]["channel"] == "Channel 1" and story["first"]["link"] == "https://t.me/channel_1/300"
    assert [(p["link"], p["why"]) for p in story["then"]] == [
        ("https://t.me/channel_2/300", "text"),
        ("https://t.me/channel_3/300", "repost"),
    ]
    assert (out["channels_read"], out["posts"], out["adverts_left_out"]) == (4, 6, 1)
    assert tg.client.requests == [], "nothing but reading: no read marks, no counted views"
    assert (await look(app, adverts=True))["stories_total"] == 2


async def test_a_second_look_asks_telegram_nothing(followed):
    app, tg = followed
    server = build_server(app)
    await server.call_tool("channel_radar", {})
    asked = len(tg.client.asked)
    await server.call_tool("channel_radar", {"hours": 12, "min_channels": 3})
    assert len(tg.client.asked) == asked == 4
    await server.call_tool("channel_radar", {"hours": 48})
    assert len(tg.client.asked) > asked, "further back than before has to be fetched"


async def test_only_the_named_channels(followed):
    app, tg = followed
    out = await look(app, channels=[*tg.by_ref][-2:])
    assert out["channels_read"] == 2
    with pytest.raises(ToolError, match="not channels"):
        await look(app, channels=["@friend"])


async def test_a_rate_limit_does_not_lose_what_was_read(followed):
    app, tg = followed
    last = tg.dialog_list[-1].id
    limit = errors.FloodWaitError(None)
    limit.seconds = 90
    tg.client.failing[last] = limit
    out = await look(app)
    assert out["channels_read"] == 3 and out["stories_total"] == 1
    assert out["not_read"] == [{"chat": "Channel 4", "why": "Telegram rate limit: retry in 90 s"}]


def test_a_channel_left_with_one_comparable_post_has_no_usual_views():
    """Eight posts of one channel, but only one of an age at which there is enough to compare with."""
    crowd = [post(1 + n % 5, n, "", hours=30, views=1000) for n in range(40)]
    lonely = [post(9, 100 + n, "", hours=1.5, views=50) for n in range(7)] + [post(9, 200, "", hours=30, views=50)]
    found = radar.rises([*crowd, *lonely], NOW)
    assert (9, 200) not in found and len(found) == 40


async def test_a_link_to_a_post_is_known_even_if_its_channel_was_not_asked_about_before(tmp_path):
    app, tg, _ = make_app(tmp_path, Access.READ)
    chats = {}
    for n, name in ((77, "first"), (78, "second")):
        chats[name] = types.Channel(n, name, None, None, access_hash=1, broadcast=True, username=name)
        tg.by_ref[f"@{name}"] = chats[name]
    original = said("Сова поселилась в мэрии", 5, utils.get_peer_id(chats["first"]))
    link = said("Вот это новость, смотрите https://t.me/first/5", 9, utils.get_peer_id(chats["second"]))
    link.entities = [types.MessageEntityUrl(offset=26, length=20)]
    for m in (original, link):
        m.date = datetime.now(UTC) - timedelta(hours=1)

    class Client(FakeClient):
        async def get_messages(self, entity, **kw):
            return [original] if entity.username == "first" else [link]

    tg.client = Client()
    server = build_server(app)
    await server.call_tool("channel_radar", {"channels": ["@second"]})
    out = payload(await server.call_tool("channel_radar", {"channels": ["@first", "@second"]}))
    (story,) = out["stories"]
    assert story["first"]["message_id"] == 5 and story["then"][0]["why"] == "link"


def test_what_many_posts_share_is_left_out_first_when_there_is_too_much_to_compare(background, monkeypatch):
    owls = [post(n, 1, text) for n, text in enumerate(OWL, 1)]
    crowd = [post(20 + n, 1, FILLER[n], links={"example.com/everywhere"}) for n in range(40)]
    notes = []
    found = radar.stories([*owls, *crowd], [*background, *owls, *crowd], notes)
    assert notes == [] and max(len(s.posts) for s in found) == 40
    monkeypatch.setattr(radar, "MAX_PAIRS", 400)
    found = radar.stories([*owls, *crowd], [*background, *owls, *crowd], notes)
    assert max(len(s.posts) for s in found) == 3, "the owl, told in rare words, is still one story"
    assert len(notes) == 1 and "too many posts" in notes[0]


async def test_a_channel_named_twice_is_read_once(followed):
    app, tg = followed
    first = [*tg.by_ref][-1]
    tg.by_ref["@same"] = tg.by_ref[first]
    out = await look(app, channels=[first, "@same"])
    assert out["channels_read"] == 1 and len(tg.client.asked) == 1


def test_the_budget_counts_pairs_and_not_their_double(monkeypatch):
    monkeypatch.setattr(radar, "MAX_PAIRS", 100)
    many, notes = list(range(14)), []  # 91 pairs
    assert len(radar.pairs_of([(many, many)], notes)) == 91 and notes == []
