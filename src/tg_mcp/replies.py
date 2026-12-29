"""wait_for_reply: wait for someone's answer and let them finish typing.

The caller owns the cursor. Every call passes ``after_id`` and gets back
``next_after_id``; the server keeps no per-chat "already delivered" state, so
a call with the returned cursor can never see the same messages again, and a
call with an old cursor re-reads history instead of hanging.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

MAX_SETTLE_TOTAL_S = 180.0


@dataclass
class ReplyResult:
    messages: list[Any]
    timed_out: bool
    next_after_id: int
    more: bool = False  # history was not read to the end; call again with next_after_id
    own_message_ids: list[int] = field(default_factory=list)
    waited_s: float = 0.0


async def wait_for_reply(
    *,
    after_id: int,
    queue: asyncio.Queue,
    fetch_existing: Callable[[], Awaitable[tuple[list[Any], bool]]],
    accept: Callable[[Any], bool],
    timeout: float,
    settle: float,
    typing_active: Callable[[], bool] = lambda: False,
    max_settle_total: float = MAX_SETTLE_TOTAL_S,
    clock: Callable[[], float] = time.monotonic,
) -> ReplyResult:
    """Collect accepted messages with id > after_id.

    Waits up to ``timeout`` for the first one. After a message arrives it keeps
    collecting until ``settle`` seconds pass with nothing new and no fresh
    typing notification, capped at ``max_settle_total`` after the first.
    ``queue`` must be subscribed before ``fetch_existing`` runs so nothing
    falls between the history read and the live feed. ``fetch_existing`` returns
    the messages after the cursor, oldest first, and whether it stopped before
    the newest one; then the result comes back at once with ``more`` set.
    An edited message replaces the version collected before.
    """
    settle = max(settle, 0.5)
    start = clock()
    collected: dict[int, Any] = {}
    own: set[int] = set()

    def take(message: Any) -> bool:
        if message.id <= after_id:
            return False
        if getattr(message, "out", False):
            own.add(message.id)
            return False
        if not accept(message):
            return False
        known = collected.get(message.id)
        if known is not None and not _is_newer(message, known):
            return False
        collected[message.id] = message
        return True

    def result(cursor: int, *, more: bool = False) -> ReplyResult:
        return ReplyResult(
            messages=[collected[k] for k in sorted(collected)],
            timed_out=not collected and not more,
            next_after_id=cursor,
            more=more,
            own_message_ids=sorted(own),
            waited_s=round(clock() - start, 1),
        )

    existing, partial = await fetch_existing()
    for message in existing:
        take(message)
    if partial:
        cursor = max(m.id for m in existing)
        while not queue.empty():  # edits of what was just read; anything newer is read next time
            message = queue.get_nowait()
            if message.id <= cursor:
                take(message)
        return result(cursor, more=True)
    first_at = last_at = clock() if collected else None

    while True:
        while not queue.empty():  # before any deadline check: what has arrived counts
            if take(queue.get_nowait()):
                last_at = clock()
                first_at = first_at or last_at
        now = clock()
        until = min(last_at + settle, first_at + max_settle_total) if collected else start + timeout
        remaining = until - now
        if remaining <= 0:
            if collected and typing_active() and now < first_at + max_settle_total:
                last_at = now  # still typing: give them one more settle window
                continue
            return result(max(collected, default=after_id))
        try:
            message = await asyncio.wait_for(queue.get(), remaining)
        except TimeoutError:
            continue
        if take(message):
            last_at = clock()
            first_at = first_at or last_at


def _is_newer(message: Any, known: Any) -> bool:
    """Whether ``message``, which came later, is an edit of ``known``. Telegram gives the time
    of an edit in whole seconds, so of two with the same time the later one counts."""
    if message.edit_date is None:
        return False
    return known.edit_date is None or message.edit_date >= known.edit_date
