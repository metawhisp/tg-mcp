from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tg_mcp.style import ending, has_profanity, profile, starts_lowercase


@pytest.mark.parametrize(
    "word",
    [
        "блять",
        "бля",
        "пиздец",
        "распиздяй",
        "нахуй",
        "охуеть",
        "похуй",
        "заебал",
        "ебать",
        "уебан",
        "отъебись",
        "мудак",
        "сука",
        "fuck",
        "shit",
    ],
)
def test_profanity_found(word):
    assert has_profanity(f"ну {word} конечно")


@pytest.mark.parametrize(
    "word",
    [
        "хлеба",
        "ребята",
        "небо",
        "употреблять",
        "оскорблять",
        "вебинар",
        "сукно",
        "мудрый",
        "страхуй",
        "поехали",
        "объект",
        "съесть",
        "себе",
        "учеба",
        "убедить",
        "худой",
        "хуже",
        "bullshitting",
        "блэк",
    ],
)
def test_profanity_false_friends(word):
    assert not has_profanity(f"ну {word} конечно")


def test_endings():
    assert ending("ок)") == ")"
    assert ending("ок)))") == "))"
    assert ending("ок.") == "."
    assert ending("ок") == "none"
    assert ending("ну...") == "..."
    assert ending("класс 🔥") == "emoji"
    assert ending("класс ❤️") == "emoji"


def test_starts_lowercase():
    assert starts_lowercase("ну да") is True
    assert starts_lowercase("Ну да") is False
    assert starts_lowercase("  «ну» да") is True
    assert starts_lowercase("123") is None


def test_profile_numbers():
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    msgs = [
        ("ну да)", t0),
        ("ща гляну", t0 + timedelta(seconds=20)),
        ("Готово.", t0 + timedelta(hours=1)),
        ("блин 🔥", t0 + timedelta(hours=2)),
    ]
    p = profile(msgs)
    assert p["messages"] == 4
    assert p["pct_start_lowercase"] == 75.0
    assert p["pct_end_paren"] == 25.0
    assert p["pct_with_emoji"] == 25.0
    assert p["top_emoji"] == ["🔥"]
    assert p["bursts"]["pct_messages_in_bursts"] == 50.0
    assert p["recent_examples"][0] == "блин 🔥"


def test_profile_empty():
    assert profile([]) == {"messages": 0}
