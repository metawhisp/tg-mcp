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
    own_message_ids: list[int] = field(default_factory=list)
    waited_s: float = 0.0


async def wait_for_reply(
    *,
    after_id: int,
    queue: asyncio.Queue,
    fetch_existing: Callable[[], Awaitable[list[Any]]],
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
    falls between the history read and the live feed.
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
        if message.id in collected or not accept(message):
            return False
        collected[message.id] = message
        return True

    for message in await fetch_existing():
        take(message)
    first_at = last_at = clock() if collected else None

    while True:
        now = clock()
        until = min(last_at + settle, first_at + max_settle_total) if collected else start + timeout
        remaining = until - now
        if remaining <= 0:
            if collected and typing_active() and now < first_at + max_settle_total:
                last_at = now  # still typing: give them one more settle window
                continue
            break
        try:
            message = await asyncio.wait_for(queue.get(), remaining)
        except TimeoutError:
            continue
        if take(message):
            last_at = clock()
            if first_at is None:
                first_at = last_at

    return ReplyResult(
        messages=[collected[k] for k in sorted(collected)],
        timed_out=not collected,
        own_message_ids=sorted(own),
        waited_s=round(clock() - start, 1),
    )
