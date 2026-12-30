"""channel_radar: the same news across many channels, who had it first, and which posts took off.

Everything here works on plain ``Post`` records and is computed on this computer. Two posts are
about one story when

* one is a repost of the other, or both are reposts of the same post,
* they link to the same page (links a channel puts under every post do not count),
* their texts share enough rare words. How rare a word is comes from all fetched posts, so
  "OpenAI" says little on a day when everybody writes about it.

Posts are joined by average similarity: a post joins a story when it is like the story as a whole.
Joining by any single similar pair would chain unrelated news together.
"""

from __future__ import annotations

import bisect
import heapq
import itertools
import math
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from telethon import utils
from telethon.helpers import add_surrogate, del_surrogate
from telethon.tl import types

SAME_STORY = 0.22  # average similarity of a post to a story it joins; see tests/test_radar.py
SAME_WORDS = 2.0  # shared words must weigh as much as this many words nobody else used
LINKED = 0.8  # similarity of two posts whose links are all the same
LEAD = 700  # characters: news is told at the start, and posts of all lengths stay comparable
MIN_TEXT = 40
MAX_PAIRS = 1_000_000  # of posts to compare, for each sign; more would take minutes
COMMON = 0.02  # words in more posts than this share do not make two posts worth comparing
DIGEST_LINKS = 5  # a post with this many links of its own is a roundup of several stories
FOOTER_POSTS = 3
FOOTER_SHARE = 0.1
ADVERT = re.compile(r"\berid\b|#реклама\b|^\s*реклама\b|\bна правах рекламы\b|\bо рекламодателе\b", re.I | re.M)
WORD = re.compile(r"\d+(?:[.,]\d+)*|[^\W\d_]+")
ADDRESS = re.compile(r"https?://\S+|\b(?:t\.me|telegram\.me)/\S+|@\w+")
TG_POST = re.compile(r"^(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?(?:c/(\d+)|([A-Za-z]\w{3,}))/(?:\d+/)?(\d+)$")
TRACKING = re.compile(r"^(utm_\w+|erid|fbclid|gclid|yclid|ysclid|igsh|igshid|si|ref|ref_src|s|t|feature|amp)$")
# Upper bounds of the ages, in hours, over which the growth of views is learned.
AGES = (1, 2, 4, 8, 16, 32, 72, 168, math.inf)
MIN_BASELINE = 8  # posts of a channel needed to say what is usual there
MIN_AT_AGE = 20  # posts of one age, over all channels, needed to say how far their views have grown


@dataclass
class Post:
    chat_id: int
    message_id: int
    date: datetime
    text: str = ""
    views: int | None = None
    forwards: int | None = None
    reactions: int = 0
    origin: str | None = None  # "<chat id>/<message id>" of the post this one repeats
    origin_date: datetime | None = None
    links: frozenset[str] = frozenset()
    advert: bool = False
    ids: tuple[int, ...] = ()  # all parts of an album

    @property
    def key(self) -> tuple[int, int]:
        return self.chat_id, self.message_id

    @property
    def same_as(self) -> set[str]:
        """The names this post goes by: its own, one for each part of an album, and the original's."""
        own = {f"{self.chat_id}/{part}" for part in self.ids or (self.message_id,)}
        return own | {self.origin} if self.origin else own


@dataclass
class Story:
    posts: list[Post]  # the earliest first
    why: dict[tuple[int, int], str] = field(default_factory=dict)  # post -> repost | link | text
    alike: dict[tuple[int, int], float] = field(default_factory=dict)  # post -> average to the others
    roundups: list[Post] = field(default_factory=list)

    @property
    def channels(self) -> int:
        return len({p.chat_id for p in self.posts})


# -- from Telegram's messages --------------------------------------------------


def canonical(url: str) -> str | None:
    """One form for the addresses of one page: no scheme, no www, no tracking parameters."""
    if "://" not in url:
        url = f"https://{url}"
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").removeprefix("www.").removeprefix("m.")
    except ValueError:
        return None
    if "." not in host or parts.scheme not in ("http", "https"):
        return None
    path = parts.path.rstrip("/")
    query = urlencode(sorted((k, v) for k, v in parse_qsl(parts.query) if not TRACKING.match(k.lower())))
    if host == "youtu.be":
        return f"youtube.com/watch?v={path.lstrip('/')}"
    if host in ("twitter.com", "vxtwitter.com", "fxtwitter.com"):
        host = "x.com"
    return f"{host}{path}{f'?{query}' if query else ''}"


def links_of(message: Any) -> tuple[frozenset[str], bool]:
    """External pages and other channels' posts a message points to, and whether it is an advert."""
    text = message.message or ""
    raw = []
    for entity, inner in entities_of(message, text):
        if isinstance(entity, types.MessageEntityTextUrl):
            raw.append(entity.url)
        elif isinstance(entity, types.MessageEntityUrl):
            raw.append(inner)
    page = getattr(getattr(message, "media", None), "webpage", None)
    if isinstance(page, types.WebPage):
        raw.append(page.url)
    found = set()
    for url in raw:
        address = canonical(url)
        if address is None:
            continue
        post = TG_POST.match(address)
        if post:
            private, name, message_id = post.groups()
            chat = utils.get_peer_id(types.PeerChannel(int(private))) if private else f"@{name.lower()}"
            found.add(f"{chat}/{message_id}")
        elif not re.match(r"^(t|telegram)\.(me|dog)(/|$)", address):  # a channel or a bot is not a page
            found.add(address)
    advert = bool(ADVERT.search(text)) or any("erid=" in url.lower() for url in raw)
    return frozenset(found), advert


def named(post: Post, names: dict[str, int]) -> Post:
    """The post with its links to "@channel/5" as "<chat id>/5", so that a link to a post is the
    same thing as its repost. ``names`` maps usernames to chat ids."""
    links = set()
    for link in post.links:
        name, slash, message_id = link.partition("/")
        chat_id = names.get(name[1:]) if name.startswith("@") else None
        links.add(f"{chat_id}{slash}{message_id}" if chat_id else link)
    return replace(post, links=frozenset(links))


def entities_of(message: Any, text: str) -> list[tuple[Any, str]]:
    """Telegram counts offsets in UTF-16 units."""
    raw = add_surrogate(text)
    return [(e, del_surrogate(raw[e.offset : e.offset + e.length])) for e in message.entities or []]


def to_posts(chat_id: int, messages: Iterable[Any]) -> list[Post]:
    """A channel's messages as posts: the parts of an album are one."""
    albums: dict[int, list[Any]] = defaultdict(list)
    for m in messages:
        if isinstance(m, types.Message):
            albums[m.grouped_id or -m.id].append(m)
    posts = []
    for parts in albums.values():
        parts.sort(key=lambda m: m.id)
        links: set[str] = set()
        advert = False
        for m in parts:
            own, paid = links_of(m)
            links |= own
            advert |= paid
        first, forwarded = parts[0], parts[0].fwd_from
        origin = None
        if forwarded and isinstance(forwarded.from_id, types.PeerChannel) and forwarded.channel_post:
            origin = f"{utils.get_peer_id(forwarded.from_id)}/{forwarded.channel_post}"
        posts.append(
            Post(
                chat_id=chat_id,
                message_id=first.id,
                date=first.date,
                text="\n".join(m.message for m in parts if m.message),
                views=max((m.views for m in parts if m.views), default=None),
                forwards=max((m.forwards or 0 for m in parts), default=0),
                reactions=sum(r.count for m in parts if m.reactions for r in m.reactions.results),
                origin=origin,
                origin_date=forwarded.date if origin else None,
                links=frozenset(links),
                advert=advert,
                ids=tuple(m.id for m in parts),
            )
        )
    return posts


# -- what a post says ----------------------------------------------------------


def footers(posts: list[Post]) -> dict[int, tuple[set[str], set[str]]]:
    """For each channel the lines and the links it puts under many of its posts."""
    count: Counter = Counter(p.chat_id for p in posts)
    lines: dict[int, Counter] = defaultdict(Counter)
    links: dict[int, Counter] = defaultdict(Counter)
    for p in posts:
        lines[p.chat_id].update({line.strip() for line in p.text.splitlines() if line.strip()})
        links[p.chat_id].update(p.links)

    def often(seen: Counter, total: int) -> set[str]:
        return {what for what, n in seen.items() if n >= FOOTER_POSTS and n >= FOOTER_SHARE * total}

    return {c: (often(lines[c], n), often(links[c], n)) for c, n in count.items()}


def stem(word: str) -> str:
    """Crude on purpose: "гречка" and "гречку", "мэрия" and "мэрии" have to meet."""
    word = word.casefold().replace("ё", "е")
    if word[0].isdigit():
        return word.replace(",", ".")
    if "а" <= word[0] <= "я":
        return re.sub("(?<=...)[аеиоуыэюяйь]+$", "", word[:5])
    return word[:-1] if word.endswith("s") and len(word) > 4 else word


def words_of(text: str, footer: set[str]) -> frozenset[str]:
    kept = "\n".join(line for line in text.splitlines() if line.strip() not in footer)
    kept = ADDRESS.sub(" ", kept)[:LEAD]
    if len(kept.strip()) < MIN_TEXT:
        return frozenset()
    return frozenset(stem(w) for w in WORD.findall(kept) if len(w) > 1 or w.isdigit())


# -- one story, many posts -----------------------------------------------------


def pairs_of(sides: Iterable[tuple[list[int], list[int]]], notes: list[str]) -> set[tuple[int, int]]:
    """Posts that have something in common, by twos: for each thing one post from either side, or
    any two if both sides are the same list. What few posts share says the most and costs the
    least, so it comes first, and what does not fit into the budget is left out, with a note."""
    pairs: set[tuple[int, int]] = set()

    def cost(side: tuple[list[int], list[int]]) -> int:
        one, other = side
        return math.comb(len(one), 2) if one is other else len(one) * len(other)

    for one, other in sorted(sides, key=cost):
        if len(pairs) + cost((one, other)) > MAX_PAIRS:
            note = "too many posts to compare them all: only rarer words, links and reposts were used"
            if note not in notes:
                notes.append(note)
            break
        if one is other:
            pairs.update(itertools.combinations(one, 2))
        else:
            pairs.update((min(a, b), max(a, b)) for a in one for b in other if a != b)
    return pairs


def similarities(
    posts: list[Post], background: list[Post], notes: list[str]
) -> tuple[dict[tuple[int, int], float], list[set[str]]]:
    """How alike the posts are, by index pairs, and the links each of them really means."""
    channel = footers(background)
    nothing: tuple[set[str], set[str]] = (set(), set())
    words = [words_of(p.text, channel.get(p.chat_id, nothing)[0]) for p in posts]
    links = [set(p.links) - channel.get(p.chat_id, nothing)[1] for p in posts]
    seen: Counter = Counter()
    for p in background:
        seen.update(words_of(p.text, channel.get(p.chat_id, nothing)[0]))
    total = max(len(background), len(posts)) + 1
    unique = math.log(total) ** 2 or 1.0  # the weight of a word nobody else uses

    def weight(word: str) -> float:
        return math.log(total / (1 + seen[word])) ** 2 if seen[word] < total - 1 else 0.0

    size = [math.sqrt(sum(map(weight, w))) or 1.0 for w in words]
    holders: dict[str, list[int]] = defaultdict(list)
    for i, own in enumerate(words):
        for word in own:
            if seen[word] <= max(3, COMMON * total):
                holders[word].append(i)
    out: dict[tuple[int, int], float] = {}
    for a, b in pairs_of(((who, who) for who in holders.values()), notes):
        common = sum(map(weight, words[a] & words[b]))
        if common >= SAME_WORDS * unique:
            out[a, b] = common / (size[a] * size[b])

    # Links and reposts are both "points to the same thing"; a post also stands for itself.
    pointing: dict[str, list[int]] = defaultdict(list)
    for i, own in enumerate(links):
        for link in own:
            pointing[link].append(i)
    for a, b in pairs_of(((who, who) for who in pointing.values()), notes):
        shared = len(links[a] & links[b]) ** 2 / (len(links[a]) * len(links[b]))
        out[a, b] = max(out.get((a, b), 0.0), LINKED * shared)
    same: dict[str, list[int]] = defaultdict(list)
    for i, p in enumerate(posts):
        for own in p.same_as:
            same[own].append(i)
    out |= dict.fromkeys(pairs_of(((who, who) for who in same.values()), notes), 1.0)
    to_the_post = ((pointing[own], who) for own, who in same.items() if own in pointing)
    for a, b in pairs_of(to_the_post, notes):
        shares = [LINKED / len(links[x]) for x, y in ((a, b), (b, a)) if links[x] & posts[y].same_as]
        out[a, b] = max(out.get((a, b), 0.0), *shares)
    return out, links


def join(count: int, alike: dict[tuple[int, int], float]) -> list[list[int]]:
    """Average linkage: the two most similar groups are joined while that similarity is enough."""
    groups: dict[int, list[int]] = {i: [i] for i in range(count)}
    between: dict[int, dict[int, float]] = defaultdict(dict)  # sums of similarities
    queue = []
    for (a, b), value in alike.items():
        between[a][b] = between[b][a] = value
        heapq.heappush(queue, (-value, a, b))
    fresh = itertools.count(count)
    while queue:
        value, a, b = heapq.heappop(queue)
        if -value < SAME_STORY:
            break
        if a not in groups or b not in groups:
            continue
        new = next(fresh)
        groups[new] = groups.pop(a) + groups.pop(b)
        near = between.pop(a), between.pop(b)
        for other in (near[0].keys() | near[1].keys()) - {a, b}:
            total = near[0].get(other, 0.0) + near[1].get(other, 0.0)
            between[other].pop(a, None)
            between[other].pop(b, None)
            between[new][other] = between[other][new] = total
            mean = total / (len(groups[new]) * len(groups[other]))
            heapq.heappush(queue, (-mean, min(new, other), max(new, other)))
    return list(groups.values())


def stories(posts: list[Post], background: list[Post], notes: list[str] | None = None) -> list[Story]:
    """Group posts by story. ``background`` is everything known of these channels, the posts
    included: it tells common words from rare ones, and footers from content. ``notes`` gets a
    line if there was too much to compare."""
    ordered = sorted(posts, key=lambda p: (p.date, p.chat_id, p.message_id))
    channel = footers(background)
    roundup = [len(p.links - channel.get(p.chat_id, (set(), set()))[1]) >= DIGEST_LINKS for p in ordered]
    single = [p for p, many in zip(ordered, roundup, strict=True) if not many]
    alike, links = similarities(single, background, notes if notes is not None else [])
    found = []
    told: dict[int, set[str]] = {}
    for group in join(len(single), alike):
        group.sort()
        story = Story([single[i] for i in group])
        for i in group[1:]:
            story.why[single[i].key] = reason(i, group, single, links)
            others = [alike.get((min(i, j), max(i, j)), 0.0) for j in group if j != i]
            story.alike[single[i].key] = statistics.fmean(others)
        told[id(story)] = set().union(*(links[i] | single[i].same_as for i in group))
        found.append(story)
    for p in (p for p, many in zip(ordered, roundup, strict=True) if many):
        for story in found:
            if p.links & told[id(story)]:
                story.roundups.append(p)
    found.extend(Story([p]) for p in (p for p, many in zip(ordered, roundup, strict=True) if many))
    return found


def reason(i: int, group: list[int], posts: list[Post], links: list[set[str]]) -> str:
    """Why a post is in a story, by the plainest sign it shares with any other post there."""
    others = [j for j in group if j != i]
    if any(posts[i].same_as & posts[j].same_as for j in others):
        return "repost"
    if any(links[i] & (links[j] | posts[j].same_as) or links[j] & posts[i].same_as for j in others):
        return "link"
    return "text"


# -- what took off -------------------------------------------------------------


def age_group(post: Post, now: datetime) -> int:
    hours = (now - post.date).total_seconds() / 3600
    return next(n for n, limit in enumerate(AGES) if hours < limit)


def usual_views(posts: list[Post], now: datetime) -> dict[tuple[int, int], float]:
    """For each post the views its channel usually has at that age.

    A post of an hour ago has fewer views than one of last week in every channel, so views are
    split into two factors, the channel and the age, by turns taking out the median of each
    (median polish on logarithms). A channel with too few posts, or an age nobody has enough
    posts of, gets no value rather than a guess.
    """
    values = {p.key: (p.chat_id, age_group(p, now), math.log(p.views)) for p in posts if p.views}
    per_age = Counter(a for _, a, _ in values.values())
    values = {key: v for key, v in values.items() if per_age[v[1]] >= MIN_AT_AGE}
    per_channel = Counter(c for c, _, _ in values.values())
    values = {key: v for key, v in values.items() if per_channel[v[0]] >= MIN_BASELINE}
    channel: dict[int, float] = defaultdict(float)
    age: dict[int, float] = defaultdict(float)
    for _ in range(10):
        for effect, other, mine, theirs in ((channel, age, 0, 1), (age, channel, 1, 0)):
            left = defaultdict(list)
            for v in values.values():
                left[v[mine]].append(v[2] - other[v[theirs]])
            for what, rest in left.items():
                effect[what] = statistics.median(rest)
    return {key: math.exp(channel[c] + age[a]) for key, (c, a, _) in values.items()}


@dataclass
class Rise:
    usual: float  # views the channel usually has at that age
    lift: float  # how many times more this post has
    beats: float  # share of the channel's other recent posts that did worse for their age


def rises(posts: list[Post], now: datetime) -> dict[tuple[int, int], Rise]:
    usual = usual_views(posts, now)
    lifts: dict[int, list[float]] = defaultdict(list)
    found = {}
    for p in posts:
        if p.key in usual:
            lift = p.views / usual[p.key]
            lifts[p.chat_id].append(lift)
            found[p.key] = Rise(usual[p.key], lift, 0.0)
    for values in lifts.values():
        values.sort()
    for (chat_id, _), rise in found.items():
        mates = lifts[chat_id]
        rise.beats = bisect.bisect_left(mates, rise.lift) / (len(mates) - 1)
    return found
