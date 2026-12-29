"""Who may be written to, and the journal of writes."""

from __future__ import annotations

import asyncio
import json

import pytest
from telethon import errors

from tg_mcp.guard import AuditLog, SendList
from tg_mcp.store import Store
from tg_mcp.telegram import ChatNotFound


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.db")


def resolver(table):
    async def resolve(ref):
        resolve.calls.append(ref)
        answer = table[ref]
        if isinstance(answer, Exception):
            raise answer
        return answer

    resolve.calls = []
    return resolve


async def test_entries_are_resolved_once_and_failures_are_retried(store):
    resolve = resolver({"me": 1, "@friend": 2, "@gone": ChatNotFound("nope")})
    sl = SendList(("me", "@friend", "@gone"), store)
    assert await sl.allows(1, resolve)
    assert await sl.allows(2, resolve)
    assert not await sl.allows(3, resolve)
    assert not await sl.allows(4, resolve)
    assert resolve.calls.count("@friend") == 1 and resolve.calls.count("@gone") == 2
    assert await SendList(("*",), store).allows(42, resolve)
    assert not await SendList((), store).allows(1, resolve)


async def test_a_username_keeps_meaning_the_same_person_after_it_changes_hands(store):
    assert await SendList(("@friend",), store).allows(2, resolver({"@friend": 2}))
    # A restart later, somebody else owns @friend.
    later = SendList(("@friend",), store)
    now_a_stranger = resolver({"@friend": 666})
    assert not await later.allows(666, now_a_stranger)
    assert await later.allows(2, now_a_stranger)


async def test_removing_an_entry_forgets_whom_it_meant(store):
    await SendList(("@friend",), store).allows(2, resolver({"@friend": 2}))
    SendList(("me",), store)
    assert await SendList(("@friend",), store).allows(3, resolver({"@friend": 3}))


async def test_numeric_entries_need_no_lookup(store):
    resolve = resolver({})
    sl = SendList(("-100123", "77"), store)
    assert await sl.allows(-100123, resolve) and await sl.allows(77, resolve)
    assert not await sl.allows(78, resolve)
    assert resolve.calls == []


async def test_a_rate_limit_is_not_mistaken_for_a_refusal(store):
    resolve = resolver({"@friend": errors.FloodWaitError(request=None, capture=30)})
    with pytest.raises(errors.FloodWaitError):
        await SendList(("@friend",), store).allows(2, resolve)


def lines(log):
    return [json.loads(line) for line in log.path.read_text().splitlines()]


def test_an_attempt_is_journaled_before_it_happens(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    with log.attempt("send_message", chat_id=5, text="hi") as attempt:
        (started,) = lines(log)
        assert started["ok"] is None and started["text"] == "hi" and started["chat_id"] == 5
        attempt.done(result={"message_id": 9})
    _, finished = lines(log)
    assert finished["ok"] is True and finished["op"] == started["op"]
    assert finished["result"] == {"message_id": 9} and "text" not in finished


@pytest.mark.parametrize(
    ("error", "expected"),
    [(ValueError("bad"), "ValueError: bad"), (asyncio.CancelledError(), "cancelled; outcome unknown")],
)
def test_an_unfinished_attempt_says_why(tmp_path, error, expected):
    log = AuditLog(tmp_path / "audit.jsonl")
    with pytest.raises(type(error)), log.attempt("send_message", chat_id=5):
        raise error
    assert lines(log)[-1]["ok"] is False and lines(log)[-1]["error"] == expected


def test_nothing_is_attempted_when_the_journal_cannot_be_written(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    log.path.mkdir()  # opening it for writing now fails
    reached = []
    with pytest.raises(OSError), log.attempt("send_message", chat_id=5):
        reached.append(1)
    assert reached == []


def test_a_delivered_message_is_not_reported_as_failed_when_the_journal_breaks(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    with log.attempt("send_message", chat_id=5) as attempt:
        log.path.unlink()
        log.path.mkdir()
        attempt.done(result={})  # logged, not raised: the caller would send it again


async def test_a_name_that_changes_hands_during_the_first_lookup_admits_one_account(tmp_path):
    store = Store(tmp_path / "s.db")
    allowed = SendList(("@friend",), store)
    both_asked = asyncio.Barrier(2)
    answers = iter([5, 6])

    async def resolve(ref):
        chat_id = next(answers)
        await both_asked.wait()
        return chat_id

    verdicts = await asyncio.gather(allowed.allows(5, resolve), allowed.allows(6, resolve))
    assert sorted(verdicts) == [False, True]
