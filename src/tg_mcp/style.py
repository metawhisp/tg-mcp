"""How the owner writes: numbers computed over their own text messages.

Input is a list of ``(text, date)`` pairs, newest first or in any order.
Forwarded messages must be filtered out by the caller.
"""

from __future__ import annotations

import itertools
import re
import statistics
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

EMOJI = re.compile(
    "[\U0001f000-\U0001faff\U00002600-\U000027bf\U00002300-\U000023ff\U00002b00-\U00002bff\U0001f1e6-\U0001f1ff❤‼⁉]"
)
URL = re.compile(r"https?://\S+|t\.me/\S+")
WORD = re.compile(r"[\w'’-]+", re.UNICODE)

# Profanity: the core Russian mat roots plus common English ones. Anchored at
# word starts (with known verb prefixes) so that "хлеба", "ребята", "небо",
# "употреблять", "вебинар", "сукно", "мудрый" do not match. A heuristic, not
# a dictionary.
_W = r"(?<![а-яёa-z])"
PROFANITY = re.compile(
    _W
    + r"(?:"
    + r"(?:на|по|за|от|до|вы|рас|при|об|у|с|ни|о|без)?ху(?:[йяеёию])"
    + r"|[а-яё]{0,6}пизд"
    + r"|(?:вы|за|по|на|от|отъ|до|у|при|раз|разъ|съ|об|объ|недо|пере|про|подъ|въ|изъ)?[её]б(?:[аеёиоуыюлнтшщк])"
    + r"|бл[яэ](?:[дтх]|$|(?![а-яё]))"
    + r"|муд(?:ак|ач|ил|о[зх])"
    + r"|залуп"
    + r"|сук(?:а|и|е|у|ой|ам|ами|ах)?(?![а-яё])"
    + r"|fuck|shit|bitch|motherf"
    + r")",
    re.IGNORECASE | re.UNICODE,
)

BURST_GAP_S = 90


def ending(text: str) -> str:
    t = text.rstrip()
    if not t:
        return "empty"
    if t.endswith("))"):
        return "))"
    if t.endswith(")"):
        return ")"
    if t.endswith("...") or t.endswith("…"):
        return "..."
    last = t[-1]
    if EMOJI.match(last) or (last in "️‍" and EMOJI.search(t[-3:])):
        return "emoji"
    if last in ".!?,:;(":
        return last
    return "none"


def starts_lowercase(text: str) -> bool | None:
    for ch in text.lstrip():
        if ch.isalpha():
            return ch.islower()
        if ch.isdigit() or ch in "@#/":
            return None
    return None


def has_profanity(text: str) -> bool:
    return PROFANITY.search(text.lower()) is not None


def _pct(n: int, d: int) -> float:
    return round(100.0 * n / d, 1) if d else 0.0


def profile(messages: Sequence[tuple[str, datetime]], *, examples: int = 8) -> dict[str, Any]:
    items = [(t, d) for t, d in messages if t and t.strip()]
    n = len(items)
    if n == 0:
        return {"messages": 0}
    texts = [t for t, _ in items]
    lengths = sorted(len(t) for t in texts)
    words = sorted(len(WORD.findall(URL.sub("", t))) for t in texts)

    starts = [starts_lowercase(t) for t in texts]
    lettered = [s for s in starts if s is not None]
    ends = Counter(ending(t) for t in texts)
    paren = ends.get(")", 0) + ends.get("))", 0)

    emoji_counter: Counter[str] = Counter()
    with_emoji = 0
    for t in texts:
        found = EMOJI.findall(t)
        if found:
            with_emoji += 1
            emoji_counter.update(found)

    ordered = sorted(items, key=lambda x: x[1])
    bursts: list[int] = []
    run = 1
    for (_, prev), (_, nxt) in itertools.pairwise(ordered):
        if (nxt - prev).total_seconds() <= BURST_GAP_S:
            run += 1
        else:
            bursts.append(run)
            run = 1
    bursts.append(run)

    def q(vals: list[int], p: float) -> int:
        return vals[min(len(vals) - 1, int(p * len(vals)))]

    recent = sorted(items, key=lambda x: x[1], reverse=True)[:examples]
    return {
        "messages": n,
        "period": {"from": ordered[0][1].isoformat(), "to": ordered[-1][1].isoformat()},
        "chars": {"median": statistics.median(lengths), "p10": q(lengths, 0.1), "p90": q(lengths, 0.9)},
        "words_median": statistics.median(words),
        "pct_start_lowercase": _pct(sum(1 for s in lettered if s), len(lettered)),
        "pct_end_paren": _pct(paren, n),
        "endings_pct": {k: _pct(v, n) for k, v in ends.most_common()},
        "pct_profanity": _pct(sum(1 for t in texts if has_profanity(t)), n),
        "pct_with_emoji": _pct(with_emoji, n),
        "top_emoji": [e for e, _ in emoji_counter.most_common(10)],
        "pct_question": _pct(sum(1 for t in texts if "?" in t), n),
        "pct_multiline": _pct(sum(1 for t in texts if "\n" in t.strip()), n),
        "pct_with_link": _pct(sum(1 for t in texts if URL.search(t)), n),
        "bursts": {
            "pct_messages_in_bursts": _pct(sum(b for b in bursts if b > 1), n),
            "median_burst_size": statistics.median([b for b in bursts if b > 1] or [1]),
            "gap_seconds": BURST_GAP_S,
        },
        "recent_examples": [t[:300] for t, _ in recent],
    }


# -- does a draft sound like the owner -------------------------------------------

MIN_COMPARE = 50  # messages; fewer say too little
RARE = 10.0  # percent of the owner's messages
MIN_WORDS = 5  # of a draft, for its vocabulary to mean something
NEW_WORDS = 25.0  # percentage points above what is usual for the owner

GREETING = re.compile(
    r"^\W*(?:привет\w*|здравствуй\w*|добр(?:ый|ое|ого)\s+(?:день|дня|вечер|вечера|утро|утра|времени)|"
    r"hi|hello|hey|dear|good (?:morning|afternoon|evening))\b",
    re.IGNORECASE,
)
STOCK = re.compile(
    r"стоит отметить|важно (?:понимать|отметить)|следует отметить|в современном мире|таким образом|в заключение|"
    r"подводя итог|надеюсь,? (?:это|что это) поможет|(?:буду|будем) рад\w* помочь|"
    r"если (?:у вас )?(?:будут|есть) вопросы|"
    r"не стесняй\w+|отличный вопрос|благодар\w+ за (?:ваш|понимание|обращение)|в рамках|данн(?:ый|ая|ое|ого|ой|ом)\b|"
    r"hope this (?:helps|finds you)|feel free to|(?:do not|don't) hesitate|happy to help|great question|"
    r"\b(?:delve|leverage|seamless\w*|robust)\b|in conclusion|it(?:'s| is) worth noting",
    re.IGNORECASE,
)
MARKUP = re.compile(r"\*\*|__|`|^\s*(?:[-•*—]|\d+[.)])\s", re.MULTILINE)
LONG_WORD = re.compile(r"[^\W\d_]{4,}")

# What a message can have; each is compared with how often the owner's own messages have it.
HABITS: dict[str, Callable[[str], bool]] = {
    "starts with a capital letter": lambda t: starts_lowercase(t) is False,
    "starts with a small letter": lambda t: starts_lowercase(t) is True,
    "ends with a full stop": lambda t: ending(t) == ".",
    "has an exclamation mark": lambda t: "!" in t,
    "ends with a smile )": lambda t: ending(t) in (")", "))"),
    "has an emoji": lambda t: EMOJI.search(t) is not None,
    "has a long dash": lambda t: "—" in t or " – " in t,
    "has typographic quotes": lambda t: any(c in t for c in "«»“”„"),
    "has the letter ё": lambda t: "ё" in t.lower(),
    "has lists or markup": lambda t: MARKUP.search(t) is not None,
    "has paragraphs": lambda t: "\n\n" in t.strip(),
    "starts with a greeting": lambda t: GREETING.search(t) is not None,
    "has stock phrases": lambda t: STOCK.search(t) is not None,
    "swears": has_profanity,
}


def compare(draft: str, own: Sequence[str]) -> dict[str, Any]:
    """What in the draft the owner hardly ever does; ``own`` are their messages, at least one."""
    lengths = sorted(len(t.strip()) for t in own)
    size = len(draft.strip())
    p90 = lengths[min(len(lengths) - 1, int(0.9 * len(lengths)))]
    unlike: list[dict[str, Any]] = []
    as_long = _pct(sum(1 for n in lengths if n >= size), len(own))
    if as_long <= RARE and size > p90:
        unlike.append({"what": "is long", "owner_pct": as_long, "chars": size, "owner_p90": p90})
    for what, has in HABITS.items():
        if has(draft):
            share = _pct(sum(1 for t in own if has(t)), len(own))
            if share <= RARE:
                unlike.append({"what": what, "owner_pct": share})
                if what == "has stock phrases":
                    unlike[-1]["found"] = sorted({m.group(0).lower() for m in STOCK.finditer(draft)})
    words = _words(draft)
    spoken = [_words(t) for t in own]
    seen = Counter(w for said in spoken for w in said)
    new = sorted(w for w in words if w not in seen)
    # The yardstick: how many words of the owner's own message occur in none of their others.
    usual = _pct(sum(1 for said in spoken for w in said if seen[w] == 1), sum(map(len, spoken)))
    share = _pct(len(new), len(words))
    if len(words) >= MIN_WORDS and share >= usual + NEW_WORDS:
        unlike.append({"what": "has words never used here", "draft_pct": share, "owner_pct": usual, "words": new[:15]})
    return {
        "sounds_like_owner": not unlike,
        "unlike_owner": unlike,
        "owner_usually": {
            "chars_median": statistics.median(lengths),
            "chars_p90": p90,
            "pct_start_lowercase": _pct(sum(1 for t in own if starts_lowercase(t)), len(own)),
            "pct_no_final_mark": _pct(sum(1 for t in own if ending(t) == "none"), len(own)),
        },
    }


def _words(text: str) -> set[str]:
    return {w.replace("ё", "е") for w in LONG_WORD.findall(URL.sub(" ", text).lower())}
