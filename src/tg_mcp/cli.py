"""Command line: serve, login, logout, init, token, headers, launchd."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import json
import logging
import os
import secrets
import shutil
import signal
import sys
import time
from pathlib import Path
from xml.sax.saxutils import escape

import uvicorn
from telethon import errors

from . import __version__
from .config import (
    CONFIG_TEMPLATE,
    Config,
    ConfigError,
    ensure_home,
    load_config,
    with_http,
    write_env_value,
    write_private,
)
from .store import Store
from .telegram import NotAuthorized, SessionBusy, SessionLock, claim_home, make_client

log = logging.getLogger("tg_mcp")

SHUTDOWN_GRACE_S = 5  # for calls still running when the server is told to stop; launchd kills after 20


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,  # stdout belongs to the stdio transport
    )
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("mcp").setLevel(logging.WARNING)


# ---------------------------------------------------------------- serve


async def serve(cfg: Config, transport: str) -> int:
    from .http import check_token, listen_socket

    sock = None
    if transport == "http":
        check_token(cfg)
        sock = listen_socket(cfg.http_host, cfg.http_port)
    try:
        return await _serve(cfg, transport, sock)
    finally:
        if sock is not None:
            sock.close()


class _HttpServer(uvicorn.Server):
    """uvicorn raises a stop signal again once it is done, which kills the process before the
    Telegram connection and the exports are closed. Signals are handled in _serve instead."""

    def capture_signals(self):
        return contextlib.nullcontext()


async def _serve(cfg: Config, transport: str, sock) -> int:
    from .http import build_http_app
    from .server import App, build_server
    from .telegram import Telegram

    ensure_home(cfg.home)
    lock = SessionLock(cfg.lock_path)
    lock.acquire()
    store = Store(cfg.state_db)
    app = None
    exit_code = 0
    try:
        tg = Telegram(cfg, store)
        app = App(cfg, store, tg, transport)
        await tg.start()
        server = build_server(app)
        if transport == "http":
            uv = _HttpServer(
                uvicorn.Config(
                    build_http_app(server, cfg),
                    host=cfg.http_host,
                    port=cfg.http_port,
                    log_level="warning",
                    lifespan="on",
                    timeout_graceful_shutdown=SHUTDOWN_GRACE_S,
                )
            )
            runner = asyncio.create_task(uv.serve(sockets=[sock]))
            log.info("serving MCP over HTTP at http://%s:%s/mcp", cfg.http_host, cfg.http_port)

            def stop() -> None:
                uv.should_exit = True
        else:
            runner = asyncio.create_task(server.run_stdio_async())
            stop = runner.cancel
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop)
        lost = asyncio.ensure_future(tg.client.disconnected)
        done, _ = await asyncio.wait({runner, lost}, return_when=asyncio.FIRST_COMPLETED)
        if lost in done and not runner.done():
            log.error("Telegram connection is gone for good; exiting so the supervisor can restart")
            exit_code = 1
            stop()
        with contextlib.suppress(asyncio.CancelledError):
            await runner
        lost.cancel()
    finally:
        if app is not None:
            await app.close()
            await app.tg.stop()
        store.close()
        lock.close()
    return exit_code


# ---------------------------------------------------------------- login / logout


def print_qr(url: str) -> None:
    import qrcode

    qr = qrcode.QRCode(border=2)
    qr.add_data(url)
    qr.make(fit=True)
    qr.print_ascii(out=sys.stdout, invert=True)
    sys.stdout.flush()


async def _ask(prompt: str, secret: bool = False) -> str:
    """Read a line from the terminal without blocking the event loop that keeps Telegram connected.
    An empty one is asked for again: Telethon gives an empty code or password a meaning of its own."""
    answer = ""
    while not answer:
        if secret:  # a password may legitimately start or end with a space
            answer = await asyncio.to_thread(getpass.getpass, prompt)
        else:
            answer = (await asyncio.to_thread(input, prompt)).strip()
    return answer


async def _password_step(client) -> bool:
    """Two-step verification: the account's cloud password, typed by the owner."""
    for _ in range(3):
        password = await _ask("Two-step verification password: ", secret=True)
        try:
            await client.sign_in(password=password)
            return True
        except errors.PasswordHashInvalidError:
            print("Wrong password, try again.")
    return False


async def _qr_login(client, wait_s: int) -> bool:
    qr = await client.qr_login()
    print("Scan this code in Telegram on your phone: Settings > Devices > Link Desktop Device.\n")
    deadline = time.monotonic() + wait_s
    while True:
        print_qr(qr.url)
        code_life = max(1.0, qr.expires.timestamp() - time.time())
        try:
            await qr.wait(timeout=min(code_life, max(0.0, deadline - time.monotonic())))
            return True
        except TimeoutError:
            if time.monotonic() >= deadline:
                print("Timed out waiting for the scan. Run `tg-mcp login` again.")
                return False
            await qr.recreate()
            print("\nThe code expired; here is a fresh one.\n")
        except errors.SessionPasswordNeededError:
            return await _password_step(client)


async def _phone_login(client) -> bool:
    """Phone number, then the code Telegram sends, then the cloud password if the account has one."""
    phone = await _ask("Phone number in international format (starting with +): ")
    try:
        sent = await client.send_code_request(phone)
    except errors.PhoneNumberInvalidError:
        print("Telegram does not accept this phone number.")
        return False
    except errors.FloodWaitError as exc:
        print(f"Telegram asks to wait {exc.seconds} seconds before the next code.")
        return False
    print("Telegram sent a login code: a message from Telegram in your Telegram apps, or an SMS.")
    for _ in range(3):
        code = await _ask("Code: ")
        try:
            await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
            return True
        except errors.PhoneCodeInvalidError:
            print("Wrong code, try again.")
        except errors.PhoneCodeExpiredError:
            print("The code expired. Run `tg-mcp login --phone` again.")
            return False
        except errors.PhoneNumberUnoccupiedError:
            print("No Telegram account uses this number. Sign up in a Telegram app first.")
            return False
        except errors.FloodWaitError as exc:
            print(f"Telegram asks to wait {exc.seconds} seconds before the next attempt.")
            return False
        except errors.SessionPasswordNeededError:
            return await _password_step(client)
    return False


async def login(cfg: Config, wait_s: int = 300, phone: bool = False) -> int:
    ensure_home(cfg.home)
    with contextlib.closing(SessionLock(cfg.lock_path)) as lock, contextlib.closing(Store(cfg.state_db)) as store:
        lock.acquire()
        client = make_client(cfg)
        place = []
        try:
            place = list(client.session.get_update_states())
            await client.connect()
            if not await client.is_user_authorized():
                place = []
            else:
                me = await client.get_me()
                claim_home(cfg, store, me)
                print(f"Already logged in (user id {me.id}).")
                print("Another account needs a folder of its own: tg-mcp --home <folder> init, then login.")
                return 0
            if not await (_phone_login(client) if phone else _qr_login(client, wait_s)):
                return 1
            me = await client.get_me()
            try:
                claim_home(cfg, store, me)
            except ConfigError:
                await client.log_out()  # the session made a moment ago; nothing uses it
                raise
            print(f"Logged in (user id {me.id}). Session saved to {cfg.session_path} (mode 600).")
            return 0
        finally:
            await client.disconnect()
            # Telethon has just saved its place in the updates. Nobody listened to them here, so
            # what came while the server was off would be lost: the server goes on from the old place.
            if place:
                for chat, state in place:
                    client.session.set_update_state(chat, state)
                client.session.close()
            if cfg.session_path.exists():
                os.chmod(cfg.session_path, 0o600)


async def logout(cfg: Config) -> int:
    if not cfg.session_path.exists():
        print("Not logged in.")
        return 0
    with contextlib.closing(SessionLock(cfg.lock_path)) as lock:
        lock.acquire()
        client = make_client(cfg)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                print("Not logged in.")
                return 0
            if not await client.log_out():
                print("Telegram did not confirm the logout. End the session in a Telegram app: Settings > Devices.")
                return 1
            print("Logged out; the session is revoked on Telegram's side.")
            return 0
        finally:
            with contextlib.suppress(Exception):
                await client.disconnect()


# ---------------------------------------------------------------- setup helpers


def init(cfg: Config) -> int:
    ensure_home(cfg.home)
    if not cfg.config_path.exists():
        write_private(cfg.config_path, CONFIG_TEMPLATE)
        print(f"wrote {cfg.config_path}")
    else:
        print(f"kept existing {cfg.config_path}")
    if not cfg.env_path.exists():
        write_private(
            cfg.env_path, "# Telegram app credentials from https://my.telegram.org\nTG_API_ID=\nTG_API_HASH=\n"
        )
        print(f"wrote {cfg.env_path} (fill in TG_API_ID and TG_API_HASH)")
    else:
        print(f"kept existing {cfg.env_path}")
    return 0


def token(cfg: Config, rotate: bool, show: bool) -> int:
    ensure_home(cfg.home)
    if cfg.http_token and not rotate:
        print(f"TG_MCP_HTTP_TOKEN is already set, in {cfg.env_path} or the environment (--rotate replaces it).")
        value = cfg.http_token
    elif os.environ.get("TG_MCP_HTTP_TOKEN"):
        raise ConfigError("TG_MCP_HTTP_TOKEN is set in the environment, which wins over .env; change it there")
    else:
        value = secrets.token_urlsafe(32)
        write_env_value(cfg.env_path, "TG_MCP_HTTP_TOKEN", value)
        print(f"Wrote a new TG_MCP_HTTP_TOKEN to {cfg.env_path}.")
        if cfg.http_token:
            print("Restart the server and give its clients the new token; the old one works until then.")
    if show:
        print(value)
    return 0


def headers(cfg: Config) -> int:
    """For clients that ask a command for HTTP headers (headersHelper in Claude Code)."""
    from .http import check_token

    print(json.dumps({"Authorization": f"Bearer {check_token(cfg)}"}))
    return 0


def own_program() -> str:
    """The tg-mcp command of this very installation, not of another one earlier on PATH."""
    beside = Path(sys.executable).with_name("tg-mcp")
    return str(beside) if beside.exists() else shutil.which("tg-mcp") or str(Path(sys.argv[0]).resolve())


def launchd_plist(cfg: Config, label: str, program: str) -> str:
    path_env = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    log_path = cfg.home / "server.log"
    args = [program, "serve", "--transport", "http"]
    arg_xml = "\n".join(f"        <string>{escape(a)}</string>" for a in args)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{escape(label)}</string>
    <key>ProgramArguments</key>
    <array>
{arg_xml}
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>TG_MCP_HOME</key>
        <string>{escape(str(cfg.home))}</string>
        <key>PATH</key>
        <string>{path_env}</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>30</integer>
    <key>StandardOutPath</key>
    <string>{escape(str(log_path))}</string>
    <key>StandardErrorPath</key>
    <string>{escape(str(log_path))}</string>
</dict>
</plist>
"""


def launchd(cfg: Config, label: str, write: bool) -> int:
    if sys.platform != "darwin":
        raise ConfigError("launchd exists only on macOS; elsewhere run `tg-mcp serve --transport http` as a service")
    plist = launchd_plist(cfg, label, own_program())
    if not write:
        sys.stdout.write(plist)
        return 0
    target = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(plist, encoding="utf-8")
    print(f"wrote {target}")
    print(f"start: launchctl bootstrap gui/$(id -u) '{target}'")
    print(f"stop:  launchctl bootout gui/$(id -u)/{label}")
    print(f"log:   {cfg.home / 'server.log'}")
    return 0


# ---------------------------------------------------------------- entry point


def main(argv: list[str] | None = None) -> int:
    if os.name == "nt":
        print("tg-mcp: runs on macOS and Linux only; on Windows use it inside WSL", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(prog="tg-mcp", description="MCP server for a personal Telegram account")
    parser.add_argument("--home", help="settings folder (default: $TG_MCP_HOME or ~/.config/tg-mcp)")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_serve = sub.add_parser("serve", help="run the MCP server")
    p_serve.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    p_serve.add_argument("--host")
    p_serve.add_argument("--port", type=int)
    p_login = sub.add_parser("login", help="log in by QR code, or by phone number and code")
    p_login.add_argument("--phone", action="store_true", help="log in with a phone number and a code from Telegram")
    p_login.add_argument("--wait", type=int, default=300, help="seconds to keep offering fresh QR codes")
    sub.add_parser("logout", help="revoke this server's Telegram session")
    sub.add_parser("init", help="create the settings folder with a config template")
    p_token = sub.add_parser("token", help="create the HTTP bearer token")
    p_token.add_argument("--rotate", action="store_true", help="replace an existing token")
    p_token.add_argument("--show", action="store_true", help="print the token")
    sub.add_parser("headers", help="print the HTTP Authorization header as JSON, for a client's headers helper")
    p_launchd = sub.add_parser("launchd", help="print or write a macOS launchd agent for the HTTP server")
    p_launchd.add_argument("--label", default="io.github.tg-mcp")
    p_launchd.add_argument("--write", action="store_true", help="write it to ~/Library/LaunchAgents")
    args = parser.parse_args(argv)

    setup_logging(args.verbose)
    try:
        cfg = load_config(Path(args.home) if args.home else None)
        if args.command == "serve":
            cfg = with_http(cfg, args.host, args.port)
            return asyncio.run(serve(cfg, args.transport))
        if args.command == "login":
            return asyncio.run(login(cfg, args.wait, args.phone))
        if args.command == "logout":
            return asyncio.run(logout(cfg))
        if args.command == "init":
            return init(cfg)
        if args.command == "token":
            return token(cfg, args.rotate, args.show)
        if args.command == "headers":
            return headers(cfg)
        if args.command == "launchd":
            return launchd(cfg, args.label, args.write)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        problem = explain(exc)
        if problem is None:
            raise
        print(f"tg-mcp: {problem}", file=sys.stderr)
        return 2
    return 1


def explain(exc: Exception) -> str | None:
    """One line about a failure the person at the terminal can do something about; None for a bug."""
    match exc:
        case ConfigError() | SessionBusy() | NotAuthorized():
            return str(exc)
        case errors.ApiIdInvalidError():
            return "Telegram does not know this TG_API_ID / TG_API_HASH pair; copy both from https://my.telegram.org"
        case errors.FloodWaitError():
            return f"Telegram asks to wait {exc.seconds} s before trying again"
        case errors.RPCError():
            return f"Telegram refused: {type(exc).__name__} ({exc.message})"
        case EOFError():
            return "this command asks questions; run it in a terminal"
        case OSError():
            return f"{type(exc).__name__}: {exc}"
    return None


if __name__ == "__main__":
    raise SystemExit(main())
