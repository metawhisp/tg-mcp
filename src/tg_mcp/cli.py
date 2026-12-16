"""Command line: serve, login, logout, init, token, launchd."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import logging
import os
import secrets
import shutil
import signal
import sys
import time
from pathlib import Path
from xml.sax.saxutils import escape

from . import __version__
from .config import CONFIG_TEMPLATE, Config, ConfigError, ensure_home, load_config, write_env_value, write_private
from .telegram import NotAuthorized, SessionBusy, SessionLock, make_client

log = logging.getLogger("tg_mcp")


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
    from .http import listen_socket

    if transport == "http" and not cfg.http_token:
        raise ConfigError("HTTP transport needs TG_MCP_HTTP_TOKEN; create one with `tg-mcp token`")
    sock = listen_socket(cfg.http_host, cfg.http_port) if transport == "http" else None
    try:
        return await _serve(cfg, transport, sock)
    finally:
        if sock is not None:
            sock.close()


async def _serve(cfg: Config, transport: str, sock) -> int:
    import uvicorn

    from .http import build_http_app
    from .server import App, build_server
    from .store import Store
    from .telegram import Telegram

    ensure_home(cfg.home)
    lock = SessionLock(cfg.lock_path)
    lock.acquire()
    store = Store(cfg.state_db)
    tg = Telegram(cfg, store)
    exit_code = 0
    try:
        await tg.start()
        app = App(cfg, store, tg, transport)
        server = build_server(app)
        uv: uvicorn.Server | None = None
        if transport == "http":
            asgi = build_http_app(server, cfg)
            uv = uvicorn.Server(
                uvicorn.Config(asgi, host=cfg.http_host, port=cfg.http_port, log_level="warning", lifespan="on")
            )
            runner = asyncio.create_task(uv.serve(sockets=[sock]))
            log.info("serving MCP over HTTP at http://%s:%s/mcp", cfg.http_host, cfg.http_port)
        else:
            runner = asyncio.create_task(server.run_stdio_async())
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                with contextlib.suppress(NotImplementedError):
                    loop.add_signal_handler(sig, runner.cancel)
        lost = asyncio.ensure_future(tg.client.disconnected)
        done, _ = await asyncio.wait({runner, lost}, return_when=asyncio.FIRST_COMPLETED)
        if lost in done and not runner.done():
            log.error("Telegram connection is gone for good; exiting so the supervisor can restart")
            exit_code = 1
            if uv is not None:
                uv.should_exit = True
            else:
                runner.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await runner
        lost.cancel()
    finally:
        await tg.stop()
        store.close()
        lock.release()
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
    """Read a line from the terminal without blocking the event loop that keeps Telegram connected."""
    if secret:  # a password may legitimately start or end with a space
        return await asyncio.to_thread(getpass.getpass, prompt)
    return (await asyncio.to_thread(input, prompt)).strip()


async def _password_step(client) -> bool:
    """Two-step verification: the account's cloud password, typed by the owner."""
    from telethon import errors

    for _ in range(3):
        password = await _ask("Two-step verification password: ", secret=True)
        try:
            await client.sign_in(password=password)
            return True
        except errors.PasswordHashInvalidError:
            print("Wrong password, try again.")
    return False


async def _qr_login(client, wait_s: int) -> bool:
    from telethon import errors

    qr = await client.qr_login()
    print("Scan this code in Telegram on your phone: Settings > Devices > Link Desktop Device.\n")
    deadline = time.monotonic() + wait_s
    while True:
        print_qr(qr.url)
        wait = max(5.0, (qr.expires.timestamp() - time.time()))
        try:
            await qr.wait(timeout=wait)
            return True
        except TimeoutError:
            if time.monotonic() > deadline:
                print("Timed out waiting for the scan. Run `tg-mcp login` again.")
                return False
            await qr.recreate()
            print("\nThe code expired; here is a fresh one.\n")
        except errors.SessionPasswordNeededError:
            return await _password_step(client)


async def _phone_login(client) -> bool:
    """Phone number, then the code Telegram sends, then the cloud password if the account has one."""
    from telethon import errors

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
    lock = SessionLock(cfg.lock_path)
    lock.acquire()
    client = make_client(cfg)
    try:
        await client.connect()
        if await client.is_user_authorized():
            me = await client.get_me()
            print(f"Already logged in (user id {me.id}). Use `tg-mcp logout` first to switch accounts.")
            return 0
        ok = await (_phone_login(client) if phone else _qr_login(client, wait_s))
        if not ok:
            return 1
        me = await client.get_me()
        print(f"Logged in (user id {me.id}). Session saved to {cfg.session_path} (mode 600).")
        return 0
    finally:
        await client.disconnect()
        if cfg.session_path.exists():
            os.chmod(cfg.session_path, 0o600)
        lock.release()


async def logout(cfg: Config) -> int:
    lock = SessionLock(cfg.lock_path)
    lock.acquire()
    client = make_client(cfg)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            print("Not logged in.")
            return 0
        await client.log_out()
        print("Logged out; the session is revoked on Telegram's side.")
        return 0
    finally:
        with contextlib.suppress(Exception):
            await client.disconnect()
        lock.release()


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
        print(f"TG_MCP_HTTP_TOKEN already set in {cfg.env_path} or the environment (use --rotate to replace).")
        value = cfg.http_token
    else:
        value = secrets.token_urlsafe(32)
        write_env_value(cfg.env_path, "TG_MCP_HTTP_TOKEN", value)
        print(f"wrote a new TG_MCP_HTTP_TOKEN to {cfg.env_path}")
    if show:
        print(value)
    return 0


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
    program = shutil.which("tg-mcp") or str(Path(sys.argv[0]).resolve())
    plist = launchd_plist(cfg, label, program)
    if not write:
        sys.stdout.write(plist)
        return 0
    target = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(plist, encoding="utf-8")
    print(f"wrote {target}\nstart it with:\n  launchctl bootstrap gui/$(id -u) {target}")
    return 0


# ---------------------------------------------------------------- entry point


def main(argv: list[str] | None = None) -> int:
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
    p_launchd = sub.add_parser("launchd", help="print or write a macOS launchd agent for the HTTP server")
    p_launchd.add_argument("--label", default="io.github.tg-mcp")
    p_launchd.add_argument("--write", action="store_true", help="write it to ~/Library/LaunchAgents")
    args = parser.parse_args(argv)

    setup_logging(args.verbose)
    try:
        cfg = load_config(Path(args.home) if args.home else None)
        if args.command == "serve":
            if args.host or args.port:
                from dataclasses import replace

                cfg = replace(cfg, http_host=args.host or cfg.http_host, http_port=args.port or cfg.http_port)
            return asyncio.run(serve(cfg, args.transport))
        if args.command == "login":
            return asyncio.run(login(cfg, args.wait, args.phone))
        if args.command == "logout":
            return asyncio.run(logout(cfg))
        if args.command == "init":
            return init(cfg)
        if args.command == "token":
            return token(cfg, args.rotate, args.show)
        if args.command == "launchd":
            return launchd(cfg, args.label, args.write)
    except (ConfigError, SessionBusy, NotAuthorized) as exc:
        print(f"tg-mcp: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
