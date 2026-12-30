"""Write guards: the audit journal, the send list, and file path confinement."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import threading
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from telethon import errors

from .store import Store, utcnow
from .telegram import ChatNotFound

log = logging.getLogger("tg_mcp.guard")


class Denied(Exception):
    """A write or file operation was refused by configuration."""


class AuditLog:
    """Append-only JSONL journal of every write attempt (mode 600).

    A write to Telegram takes two lines with the same ``op``: one with ``"ok": null`` and
    what is about to happen, before it happens, and one with the outcome. A lone first line
    means the server stopped half way and the outcome is unknown. A refusal is one line.
    """

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def write(self, tool: str, *, ok: bool | None, **fields: Any) -> None:
        record = {"ts": utcnow(), "tool": tool, "ok": ok, **fields}
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        with self._lock:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line)

    def refused(self, tool: str, exc: Exception, **fields: Any) -> None:
        """Journal a call that was turned down before anything was sent to Telegram."""
        self.write(tool, ok=False, refused=str(exc), **fields)
        exc.journaled = True

    def attempt(self, tool: str, **fields: Any) -> Attempt:
        return Attempt(self, tool, fields)


class Attempt:
    """One write to Telegram: ``with log.attempt(...) as attempt: ...; attempt.done(...)``.

    If the first line cannot be written, the body never runs. If the last one cannot, that is
    logged and not raised: the write has happened, and an error would invite a second one.
    """

    def __init__(self, log: AuditLog, tool: str, fields: dict[str, Any]):
        self._log, self._tool, self._fields = log, tool, fields
        self._op = secrets.token_hex(4)
        self._finished = False

    def __enter__(self) -> Attempt:
        self._log.write(self._tool, ok=None, op=self._op, **self._fields)
        return self

    def done(self, **fields: Any) -> None:
        self._finish(True, fields)

    def __exit__(self, _type: Any, exc: BaseException | None, _tb: Any) -> None:
        if exc is None or self._finished:
            return
        if isinstance(exc, asyncio.CancelledError):  # the client gave up or the server is stopping
            done = getattr(exc, "already_changed", None)
            error = "cancelled; outcome unknown" + (f"; already changed: {', '.join(done)}" if done else "")
        else:
            error = f"{type(exc).__name__}: {exc}"
        self._finish(False, {"error": error})
        exc.journaled = True

    def _finish(self, ok: bool, fields: dict[str, Any]) -> None:
        self._finished = True
        try:
            self._log.write(self._tool, ok=ok, op=self._op, chat_id=self._fields.get("chat_id"), **fields)
        except OSError:
            log.exception("journal: the outcome of %s (op %s, ok=%s) was not recorded", self._tool, self._op, ok)


class Question:
    """A question to the owner in Saved Messages, answered there with yes or no.

    The yes must not come from the one who asks: while a question is open, this server writes
    nothing else into Saved Messages, and a question waits for writes that are under way.
    """

    def __init__(self) -> None:
        self._open = False
        self._writing = 0

    @contextlib.contextmanager
    def asking(self) -> Iterator[None]:
        if self._open:
            raise Denied("another message is already waiting for the owner's answer; one question at a time")
        if self._writing:
            raise Denied("something is still being sent to Saved Messages; ask again when it is done")
        self._open = True
        try:
            yield
        finally:
            self._open = False

    @contextlib.contextmanager
    def writing(self) -> Iterator[None]:
        if self._open:
            raise Denied("Saved Messages is closed to this server while a message waits there for the owner's yes")
        self._writing += 1
        try:
            yield
        finally:
            self._writing -= 1


class SendList:
    """Which chats send-level tools may write to.

    A username is resolved once, through ``resolve`` (an async callable from a reference to a
    marked chat id), and the id is kept in the state database: usernames change hands, and the
    next owner of one must not inherit the permission.
    """

    def __init__(self, entries: tuple[str, ...], store: Store):
        self.entries = entries
        self.any = "*" in entries
        self.store = store
        store.keep_pins(entries)

    async def allows(self, chat_id: int, resolve) -> bool:
        if self.any:
            return True
        names = [e for e in self.entries if not re.fullmatch(r"-?\d+", e)]
        if str(chat_id) in self.entries or any(self.store.pinned(e) == chat_id for e in names):
            return True
        for entry in names:
            if self.store.pinned(entry) is not None:
                continue
            try:
                found = await resolve(entry)
            except errors.FloodWaitError:
                raise  # "wait" is not "no"
            except (ChatNotFound, errors.RPCError) as exc:  # allows nothing now; retried next call
                log.warning("access.send_to: %s cannot be looked up: %s", entry, exc)
                continue
            if self.store.pin(entry, found) == chat_id:
                return True
        return False


_UNSAFE = re.compile(r"[^\w.\- ()\[\]]+", re.UNICODE)


MAX_NAME_BYTES = 200  # file systems allow 255 bytes; the rest is room for " (12)"


def safe_filename(name: str, fallback: str) -> str:
    name = unicodedata.normalize("NFC", os.path.basename(name or "")).strip()
    name = _UNSAFE.sub("_", name).strip(" .")
    stem, suffix = os.path.splitext(name)
    if len(suffix.encode()) > 20:  # not an extension, just a dot in a long name
        stem, suffix = name, ""
    room = MAX_NAME_BYTES - len(suffix.encode())
    stem = stem.encode()[:room].decode(errors="ignore")
    return stem + suffix or fallback


def private_dir(path: Path) -> Path:
    """Create a folder only the owner can open (mode 700). An existing folder keeps its mode:
    it may be one the owner chose, like ~/Downloads, and is theirs to set."""
    if not path.is_dir():
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    return path


def unique_path(directory: Path, name: str) -> Path:
    private_dir(directory)
    candidate = directory / name
    stem, suffix = os.path.splitext(name)
    n = 1
    while candidate.exists():
        candidate = directory / f"{stem} ({n}){suffix}"
        n += 1
    return candidate


_SECRET_NAME = re.compile(r"\.env(\..*)?|.*\.session(-journal|-wal|-shm)?", re.IGNORECASE)


def not_secret(path: Path, home: Path) -> Path:
    """Refuse files that would give the account away, even inside an allowed folder: everything
    lying directly in the server's own folder, and .env and Telethon session files anywhere."""
    if path.parent == home.expanduser().resolve() or _SECRET_NAME.fullmatch(path.name):
        raise Denied(f"{path.name} may hold secrets and is never sent")
    return path


def inside(path: Path, roots: tuple[Path, ...]) -> Path:
    """Resolve ``path`` and make sure it lies inside one of ``roots``."""
    resolved = path.expanduser().resolve()
    for root in roots:
        root_resolved = root.expanduser().resolve()
        if resolved == root_resolved or root_resolved in resolved.parents:
            return resolved
    allowed = ", ".join(str(r) for r in roots)
    raise Denied(f"{path} is outside the allowed folders ({allowed})")
