"""Commands: what they refuse, and what they tell the person at the terminal."""

from __future__ import annotations

import asyncio
import plistlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from telethon import errors
from telethon.sessions import MemorySession

from tg_mcp import cli
from tg_mcp.config import ConfigError, load_config, read_env_file
from tg_mcp.store import Store


@pytest.fixture
def home(tmp_path, monkeypatch):
    for key in ("TG_API_ID", "TG_API_HASH", "TG_MCP_HTTP_TOKEN", "TG_MCP_HOME"):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / "home"
    path.mkdir(mode=0o700)
    (path / ".env").write_text("TG_API_ID=1\nTG_API_HASH=x\n")
    return path


def run(home, *argv):
    return cli.main(["--home", str(home), *argv])


class Client:
    def __init__(self, user_id=1, authorized=False, logs_out=True, error=None):
        self.user_id, self.authorized, self.logs_out, self.error = user_id, authorized, logs_out, error
        self.logged_out = False
        self.session = MemorySession()

    async def connect(self):
        if self.error:
            raise self.error

    async def disconnect(self):
        pass

    async def is_user_authorized(self):
        return self.authorized

    async def get_me(self):
        return SimpleNamespace(id=self.user_id)

    async def log_out(self):
        self.logged_out = True
        return self.logs_out


@pytest.fixture
def client(monkeypatch):
    def use(**kw):
        fake = Client(**kw)
        monkeypatch.setattr(cli, "make_client", lambda cfg: fake)

        async def signed_in(client, wait_s):
            return True

        monkeypatch.setattr(cli, "_qr_login", signed_in)
        return fake

    return use


# ---------------------------------------------------------------- one folder, one account


def test_login_binds_the_folder_to_the_account(home, client):
    client(user_id=1)
    assert run(home, "login") == 0
    assert Store(home / "state.db").owner() == 1


def test_login_with_another_account_is_undone_and_explained(home, client, capsys):
    client(user_id=1)
    run(home, "login")
    other = client(user_id=2)
    assert run(home, "login") == 2
    assert other.logged_out and "--home" in capsys.readouterr().err


def test_a_second_login_points_to_another_folder(home, client, capsys):
    client(user_id=1, authorized=True)
    assert run(home, "login") == 0
    assert "--home" in capsys.readouterr().out


# ---------------------------------------------------------------- logout


def test_logout_without_a_session_touches_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("TG_MCP_HOME", raising=False)
    assert run(tmp_path / "nowhere", "logout") == 0
    assert "Not logged in" in capsys.readouterr().out and not (tmp_path / "nowhere").exists()


@pytest.mark.parametrize(("confirmed", "code"), [(True, 0), (False, 1)])
def test_logout_reports_what_telegram_answered(home, client, capsys, confirmed, code):
    (home / "tg-mcp.session").touch()
    client(authorized=True, logs_out=confirmed)
    assert run(home, "logout") == code
    assert ("revoked" in capsys.readouterr().out) is confirmed


# ---------------------------------------------------------------- errors people can act on


@pytest.mark.parametrize(
    ("error", "hint"),
    [
        (errors.ApiIdInvalidError(request=None), "my.telegram.org"),
        (errors.FloodWaitError(request=None, capture=77), "77 s"),
        (errors.PhoneNumberBannedError(request=None), "PhoneNumberBanned"),
        (ConnectionError("no route"), "no route"),
        (EOFError(), "terminal"),
    ],
)
def test_expected_failures_are_one_line(home, client, capsys, error, hint):
    client(error=error)
    assert run(home, "login") == 2
    err = capsys.readouterr().err
    assert hint in err and err.startswith("tg-mcp: ") and "Traceback" not in err


def test_windows_is_told_so(home, monkeypatch, capsys):
    monkeypatch.setattr(cli.os, "name", "nt")
    code = cli.main(["init"])
    monkeypatch.undo()
    assert code == 2 and "macOS and Linux" in capsys.readouterr().err


async def test_the_qr_wait_ends_on_time(monkeypatch):
    waits = []

    class QR:
        url = "tg://login?token=x"
        expires = datetime.now(UTC) + timedelta(seconds=30)

        async def wait(self, timeout):
            waits.append(timeout)
            await asyncio.sleep(timeout)
            raise TimeoutError

        async def recreate(self):
            raise AssertionError("the time was up")

    async def qr_login():
        return QR()

    monkeypatch.setattr(cli, "print_qr", lambda url: None)
    assert await cli._qr_login(SimpleNamespace(qr_login=qr_login), 0.2) is False
    assert len(waits) == 1 and waits[0] <= 0.2


# ---------------------------------------------------------------- serve


@pytest.mark.parametrize("argv", [("--port", "0"), ("--host", "0.0.0.0")])
def test_serve_checks_the_address_from_the_command_line(home, capsys, argv):
    assert run(home, "serve", "--transport", "http", *argv) == 2
    assert "http." in capsys.readouterr().err


def test_serve_checks_the_token_before_it_opens_the_port(home, monkeypatch, capsys):
    monkeypatch.setenv("TG_MCP_HTTP_TOKEN", "short")
    monkeypatch.setattr("tg_mcp.http.listen_socket", lambda *a: pytest.fail("the port was opened"))
    assert run(home, "serve", "--transport", "http") == 2
    assert "--rotate" in capsys.readouterr().err


# ---------------------------------------------------------------- token


def test_token_is_created_once_and_rotated_on_request(home, capsys):
    assert run(home, "token") == 0
    first = read_env_file(home / ".env")["TG_MCP_HTTP_TOKEN"]
    assert run(home, "token") == 0
    assert read_env_file(home / ".env")["TG_MCP_HTTP_TOKEN"] == first
    assert run(home, "token", "--rotate") == 0
    assert read_env_file(home / ".env")["TG_MCP_HTTP_TOKEN"] != first
    out = capsys.readouterr().out
    assert first not in out and "restart" in out.lower()


def test_a_token_from_the_environment_is_not_rotated_in_the_file(home, monkeypatch, capsys):
    monkeypatch.setenv("TG_MCP_HTTP_TOKEN", "e" * 40)
    assert run(home, "token", "--rotate") == 2
    assert "environment" in capsys.readouterr().err
    assert "TG_MCP_HTTP_TOKEN" not in read_env_file(home / ".env")


def test_headers_are_json_for_a_client_to_read(home, capsys):
    import json

    assert run(home, "headers") == 2
    run(home, "token")
    capsys.readouterr()
    assert run(home, "headers") == 0
    token = read_env_file(home / ".env")["TG_MCP_HTTP_TOKEN"]
    assert json.loads(capsys.readouterr().out) == {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------- launchd


def test_launchd_runs_this_installation_with_an_absolute_home(home, monkeypatch, tmp_path):
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    program = tmp_path / "bin" / "tg-mcp"
    program.parent.mkdir()
    program.touch()
    monkeypatch.setattr(cli.sys, "executable", str(program.with_name("python")))
    plist = plistlib.loads(cli.launchd_plist(load_config(home), "label", cli.own_program()).encode())
    assert plist["ProgramArguments"][0] == str(program)
    assert plist["EnvironmentVariables"]["TG_MCP_HOME"] == str(home)


def test_launchd_exists_only_on_macos(home, monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    with pytest.raises(ConfigError, match="macOS"):
        cli.launchd(replace(load_config(home)), "label", False)


@pytest.mark.parametrize("busy", [False, True])
async def test_a_stop_signal_ends_the_http_server_cleanly(home, monkeypatch, busy):
    """Also while a client is in the middle of a long call."""
    import os
    import signal
    import socket

    import httpx

    import tg_mcp.http
    import tg_mcp.telegram

    stopped = []

    class Telegram:
        def __init__(self, cfg, store):
            self.client = SimpleNamespace(disconnected=asyncio.get_running_loop().create_future())

        async def start(self):
            pass

        async def stop(self):
            stopped.append(True)

    entered = asyncio.Event()

    async def endless(scope, receive, send):
        if scope["type"] == "http":
            entered.set()
            await asyncio.sleep(3600)

    monkeypatch.setattr(tg_mcp.telegram, "Telegram", Telegram)
    monkeypatch.setattr(tg_mcp.http, "build_http_app", lambda server, cfg: endless)
    monkeypatch.setattr(cli, "SHUTDOWN_GRACE_S", 0.2)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    cfg = replace(load_config(home), http_token="t" * 40, http_port=port)
    server = asyncio.create_task(cli.serve(cfg, "http"))
    await asyncio.sleep(0.3)
    if busy:
        call = asyncio.create_task(httpx.AsyncClient(timeout=None).get(f"http://127.0.0.1:{port}/mcp"))
        await entered.wait()
    os.kill(os.getpid(), signal.SIGTERM)
    assert await asyncio.wait_for(server, 5) == 0 and stopped == [True]
    if busy:
        await asyncio.gather(call, return_exceptions=True)
