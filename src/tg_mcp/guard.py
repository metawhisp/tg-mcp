"""Write guards: the audit journal, the send list, and file path confinement."""

from __future__ import annotations

import json
import os
import re
import threading
import unicodedata
from pathlib import Path
from typing import Any

from .store import utcnow


class Denied(Exception):
    """A write or file operation was refused by configuration."""


class AuditLog:
    """Append-only JSONL journal of every write attempt (mode 600)."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def write(self, tool: str, *, ok: bool, chat_id: int | None = None, **fields: Any) -> None:
        record = {"ts": utcnow(), "tool": tool, "ok": ok, "chat_id": chat_id, **fields}
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(line)


class SendList:
    """Which chats send-level tools may write to.

    Entries are resolved to chat ids lazily through ``resolve`` (an async
    callable from a reference string to a marked chat id) and cached.
    """

    def __init__(self, entries: tuple[str, ...]):
        self.entries = entries
        self.any = "*" in entries
        self._resolved: dict[str, int] = {}

    async def allows(self, chat_id: int, resolve) -> bool:
        if self.any:
            return True
        for entry in self.entries:
            if entry not in self._resolved:
                try:
                    self._resolved[entry] = await resolve(entry)
                except Exception:  # unresolvable now: allows nothing, retried next call
                    continue
        return chat_id in self._resolved.values()


_UNSAFE = re.compile(r"[^\w.\- ()\[\]]+", re.UNICODE)


def safe_filename(name: str, fallback: str) -> str:
    name = unicodedata.normalize("NFC", os.path.basename(name or "")).strip()
    name = _UNSAFE.sub("_", name).strip(" .")
    return name[:150] or fallback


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


def inside(path: Path, roots: tuple[Path, ...]) -> Path:
    """Resolve ``path`` and make sure it lies inside one of ``roots``."""
    resolved = path.expanduser().resolve()
    for root in roots:
        root_resolved = root.expanduser().resolve()
        if resolved == root_resolved or root_resolved in resolved.parents:
            return resolved
    allowed = ", ".join(str(r) for r in roots)
    raise Denied(f"{path} is outside the allowed folders ({allowed})")
