from __future__ import annotations

import asyncio
from types import SimpleNamespace

from tg_mcp.replies import wait_for_reply


def msg(mid: int, sender: int = 7, out: bool = False):
    return SimpleNamespace(id=mid, sender_id=sender, out=out)


def accept_from(uid):
    return lambda m: m.sender_id == uid


async def run(queue, existing=(), after_id=100, timeout=2.0, settle=0.5, typing=lambda: False, uid=7):
    async def fetch():
        return list(existing)

    return await wait_for_reply(
        after_id=after_id,
        queue=queue,
        fetch_existing=fetch,
        accept=accept_from(uid),
        timeout=timeout,
        settle=settle,
        typing_active=typing,
    )


async def test_times_out_when_nobody_answers():
    res = await run(asyncio.Queue(), timeout=0.3)
    assert res.timed_out and res.messages == []


async def test_collects_a_burst_and_waits_for_quiet():
    q: asyncio.Queue = asyncio.Queue()

    async def feed():
        await asyncio.sleep(0.1)
        q.put_nowait(msg(101))
        await asyncio.sleep(0.3)
        q.put_nowait(msg(102))
        await asyncio.sleep(0.3)
        q.put_nowait(msg(103))

    task = asyncio.create_task(feed())
    res = await run(q, settle=0.5)
    await task
    assert [m.id for m in res.messages] == [101, 102, 103]
    assert not res.timed_out


async def test_history_since_cursor_counts_and_old_ids_do_not():
    res = await run(asyncio.Queue(), existing=[msg(99), msg(100), msg(101)], settle=0.5)
    assert [m.id for m in res.messages] == [101]


async def test_next_cursor_never_returns_the_same_messages():
    q: asyncio.Queue = asyncio.Queue()
    history = [msg(101), msg(102)]
    first = await run(q, existing=history, settle=0.5)
    cursor = max(m.id for m in first.messages)
    second = await run(asyncio.Queue(), existing=history, after_id=cursor, timeout=0.3)
    assert second.timed_out and second.messages == []


async def test_live_message_seen_both_in_history_and_feed_is_returned_once():
    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait(msg(101))
    res = await run(q, existing=[msg(101)], settle=0.5)
    assert [m.id for m in res.messages] == [101]


async def test_other_senders_and_own_messages_are_not_collected():
    q: asyncio.Queue = asyncio.Queue()
    res = await run(q, existing=[msg(101, sender=8), msg(102, sender=1, out=True), msg(103)], settle=0.5)
    assert [m.id for m in res.messages] == [103]
    assert res.own_message_ids == [102]


async def test_typing_extends_the_settle_window():
    q: asyncio.Queue = asyncio.Queue()
    typing = {"on": True}

    async def feed():
        await asyncio.sleep(0.9)  # longer than settle, but they were typing
        typing["on"] = False
        q.put_nowait(msg(102))

    task = asyncio.create_task(feed())
    res = await run(q, existing=[msg(101)], settle=0.4, typing=lambda: typing["on"])
    await task
    assert [m.id for m in res.messages] == [101, 102]
