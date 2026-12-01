"""How the owner writes: numbers computed over their own text messages.

Input is a list of ``(text, date)`` pairs, newest first or in any order.
Forwarded messages must be filtered out by the caller.
"""

from __future__ import annotations

import itertools
import re
import statistics
from collections import Counter
from collections.abc import Sequence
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
