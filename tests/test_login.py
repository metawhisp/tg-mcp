from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from telethon import errors

from tg_mcp import cli

PHONE = "+10000000000"


class FakeClient:
    """Stands in for TelegramClient during sign-in; each sign_in call takes the next scripted outcome."""

    def __init__(self, outcomes: list, send_error: Exception | None = None):
        self.outcomes = list(outcomes)
        self.send_error = send_error
        self.sent_to: str | None = None
        self.calls: list[dict] = []

    async def send_code_request(self, phone):
        if self.send_error:
            raise self.send_error
        self.sent_to = phone
        return SimpleNamespace(phone_code_hash="hash1")

    async def sign_in(self, phone=None, code=None, *, password=None, phone_code_hash=None):
        self.calls.append({"phone": phone, "code": code, "password": password, "hash": phone_code_hash})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def answers(monkeypatch, typed: list[str], passwords: list[str] | None = None):
    typed_iter = iter(typed)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(typed_iter))
    pw_iter = iter(passwords or [])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(pw_iter))


def run(coro):
    return asyncio.run(coro)


def test_phone_code_signs_in(monkeypatch):
    answers(monkeypatch, [PHONE, "12345"])
    client = FakeClient([None])
    assert run(cli._phone_login(client)) is True
    assert client.sent_to == PHONE
    assert client.calls == [{"phone": PHONE, "code": "12345", "password": None, "hash": "hash1"}]


def test_wrong_code_then_right(monkeypatch):
    answers(monkeypatch, [PHONE, "11111", "12345"])
    client = FakeClient([errors.PhoneCodeInvalidError(request=None), None])
    assert run(cli._phone_login(client)) is True
    assert [c["code"] for c in client.calls] == ["11111", "12345"]


def test_three_wrong_codes_give_up(monkeypatch):
    answers(monkeypatch, [PHONE, "1", "2", "3"])
    client = FakeClient([errors.PhoneCodeInvalidError(request=None)] * 3)
    assert run(cli._phone_login(client)) is False
    assert len(client.calls) == 3


def test_cloud_password_after_code(monkeypatch):
    answers(monkeypatch, [PHONE, "12345"], passwords=["secret"])
    client = FakeClient([errors.SessionPasswordNeededError(request=None), None])
    assert run(cli._phone_login(client)) is True
    assert client.calls[-1]["password"] == "secret"


def test_wrong_password_three_times(monkeypatch):
    answers(monkeypatch, [PHONE, "12345"], passwords=["a", "b", "c"])
    bad = errors.PasswordHashInvalidError(request=None)
    client = FakeClient([errors.SessionPasswordNeededError(request=None), bad, bad, bad])
    assert run(cli._phone_login(client)) is False


@pytest.mark.parametrize(
    "error",
    [
        errors.PhoneCodeExpiredError(request=None),
        errors.PhoneNumberUnoccupiedError(request=None),
        errors.FloodWaitError(request=None, capture=30),
    ],
)
def test_code_step_stops_on_final_errors(monkeypatch, error):
    answers(monkeypatch, [PHONE, "12345"])
    client = FakeClient([error])
    assert run(cli._phone_login(client)) is False
    assert len(client.calls) == 1


@pytest.mark.parametrize(
    "error",
    [errors.PhoneNumberInvalidError(request=None), errors.FloodWaitError(request=None, capture=30)],
)
def test_send_code_errors(monkeypatch, error):
    answers(monkeypatch, ["+1"])
    client = FakeClient([], send_error=error)
    assert run(cli._phone_login(client)) is False
    assert client.calls == []


@pytest.mark.parametrize(("argv", "phone"), [(["login", "--phone"], True), (["login"], False)])
def test_login_flag_reaches_login(monkeypatch, tmp_path, argv, phone):
    seen = {}

    async def fake_login(cfg, wait_s, use_phone):
        seen["phone"] = use_phone
        return 0

    monkeypatch.setattr(cli, "login", fake_login)
    assert cli.main(["--home", str(tmp_path), *argv]) == 0
    assert seen["phone"] is phone


def test_an_empty_answer_is_asked_again(monkeypatch):
    """Telethon takes an empty code for a request to send another one, and reports no error."""
    answers(monkeypatch, ["", PHONE, "", "12345"], passwords=["", "secret"])
    client = FakeClient([errors.SessionPasswordNeededError(request=None), None])
    assert run(cli._phone_login(client)) is True
    assert [(c["code"], c["password"]) for c in client.calls] == [("12345", None), (None, "secret")]
