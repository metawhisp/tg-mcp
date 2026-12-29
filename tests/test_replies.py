from __future__ import annotations

import asyncio
from types import SimpleNamespace

from tg_mcp.replies import wait_for_reply


def msg(mid: int, sender: int = 7, out: bool = False, text: str = "", edited: int | None = None):
    return SimpleNamespace(id=mid, sender_id=sender, out=out, message=text, edit_date=edited)


def accept_from(uid):
    return lambda m: m.sender_id == uid


async def run(
    queue, existing=(), after_id=100, timeout=2.0, settle=0.5, typing=lambda: False, uid=7, partial=False, delay=0.0
):
    async def fetch():
        await asyncio.sleep(delay)
        return list(existing), partial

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


async def test_a_reply_that_came_during_a_slow_history_request_is_not_lost():
    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait(msg(101))
    res = await run(q, timeout=0.1, delay=0.3)
    assert [m.id for m in res.messages] == [101] and not res.timed_out


async def test_an_edit_while_waiting_replaces_the_text():
    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait(msg(101, text="yes"))
    q.put_nowait(msg(101, text="no", edited=5))
    res = await run(q)
    assert [m.message for m in res.messages] == ["no"]


async def test_an_older_version_never_replaces_a_newer_one():
    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait(msg(101, text="yes"))
    res = await run(q, existing=[msg(101, text="no", edited=5)])
    assert [m.message for m in res.messages] == ["no"]


async def test_an_unfinished_scan_returns_at_once_and_says_where_to_go_on():
    res = await run(asyncio.Queue(), existing=[msg(101), msg(102, sender=8)], partial=True, timeout=60)
    assert [m.id for m in res.messages] == [101]
    assert res.more and res.next_after_id == 102 and not res.timed_out


async def test_the_cursor_moves_to_the_last_returned_message():
    res = await run(asyncio.Queue(), existing=[msg(101), msg(105)])
    assert res.next_after_id == 105 and not res.more
    assert (await run(asyncio.Queue(), timeout=0.1)).next_after_id == 100


async def test_a_partial_read_still_takes_the_edits_that_came_meanwhile():
    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait(msg(101, text="new", edited=5))
    q.put_nowait(msg(150, text="later"))  # past the cursor: the next call reads it
    res = await run(q, existing=[msg(101, text="old"), msg(102)], partial=True)
    assert [(m.id, m.message) for m in res.messages] == [(101, "new"), (102, "")] and res.next_after_id == 102


async def test_the_second_of_two_edits_within_a_second_wins():
    q: asyncio.Queue = asyncio.Queue()
    for text in ("one", "two"):
        q.put_nowait(msg(101, text=text, edited=5))
    assert [m.message for m in (await run(q)).messages] == ["two"]
