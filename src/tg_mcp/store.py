"""SQLite state: whose account this is, the owner's mention queue, the transcript cache, the
groups this server created, the accounts behind the usernames in ``access.send_to`` and the open
loops the owner has closed by hand.

The queue is the source of truth for tags. Rows are written by the Telegram
event handler whether or not any MCP client is connected, survive restarts,
and stay pending until a client acknowledges them.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS mentions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id         INTEGER NOT NULL,
    message_id      INTEGER NOT NULL,
    topic_id        INTEGER,
    chat_title      TEXT,
    chat_type       TEXT,
    sender_id       INTEGER,
    sender_name     TEXT,
    sender_username TEXT,
    date            TEXT NOT NULL,
    text            TEXT NOT NULL DEFAULT '',
    reply_to        INTEGER,
    forwarded       INTEGER NOT NULL DEFAULT 0,
    queued_at       TEXT NOT NULL,
    acked_at        TEXT,
    UNIQUE (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS mentions_pending ON mentions (acked_at, id);
CREATE TABLE IF NOT EXISTS transcripts (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    model      TEXT NOT NULL,
    text       TEXT NOT NULL,
    language   TEXT,
    duration   REAL,
    created_at TEXT NOT NULL,
    cut        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, message_id, model)
);
CREATE TABLE IF NOT EXISTS created_groups (
    chat_id    INTEGER PRIMARY KEY,
    title      TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS owner (
    one     INTEGER PRIMARY KEY CHECK (one = 1),
    user_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS send_to_pins (
    entry     TEXT PRIMARY KEY,
    chat_id   INTEGER NOT NULL,
    pinned_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS closed_loops (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    closed_at  TEXT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
"""

MENTION_FIELDS = (
    "chat_id",
    "message_id",
    "topic_id",
    "chat_title",
    "chat_type",
    "sender_id",
    "sender_name",
    "sender_username",
    "date",
    "text",
    "reply_to",
    "forwarded",
)


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        os.chmod(path, 0o600)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # -- whose account ------------------------------------------------------

    def owner(self) -> int | None:
        with self._lock:
            row = self._db.execute("SELECT user_id FROM owner").fetchone()
        return row[0] if row else None

    def claim(self, user_id: int) -> int:
        """Bind this state to the first account that uses it. Returns the account it belongs to."""
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO owner VALUES (1, ?)", (user_id,))
            return self._db.execute("SELECT user_id FROM owner").fetchone()[0]

    # -- accounts behind access.send_to names --------------------------------

    def pinned(self, entry: str) -> int | None:
        with self._lock:
            row = self._db.execute("SELECT chat_id FROM send_to_pins WHERE entry = ?", (entry.lower(),)).fetchone()
        return row[0] if row else None

    def pin(self, entry: str, chat_id: int) -> int:
        """Bind a name to the first account it was looked up as. Returns the one it is bound to."""
        key = entry.lower()
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO send_to_pins VALUES (?, ?, ?)", (key, chat_id, utcnow()))
            return self._db.execute("SELECT chat_id FROM send_to_pins WHERE entry = ?", (key,)).fetchone()[0]

    def keep_pins(self, entries: Iterable[str]) -> None:
        """Forget names that are no longer in the configuration."""
        keep = [e.lower() for e in entries]
        marks = ", ".join("?" for _ in keep)
        with self._lock:
            self._db.execute(f"DELETE FROM send_to_pins WHERE entry NOT IN ({marks})", keep)

    # -- mentions -----------------------------------------------------------

    def add_mention(self, record: dict[str, Any]) -> int | None:
        """Insert a mention. Returns its queue id, or None if it was already queued."""
        values = [record.get(f) for f in MENTION_FIELDS]
        values[MENTION_FIELDS.index("forwarded")] = int(bool(record.get("forwarded")))
        values[MENTION_FIELDS.index("text")] = record.get("text") or ""
        cols = ", ".join((*MENTION_FIELDS, "queued_at"))
        marks = ", ".join("?" for _ in range(len(MENTION_FIELDS) + 1))
        with self._lock:
            cur = self._db.execute(
                f"INSERT OR IGNORE INTO mentions ({cols}) VALUES ({marks})",
                (*values, utcnow()),
            )
            return cur.lastrowid if cur.rowcount else None

    def update_mention(self, chat_id: int, message_id: int, text: str) -> bool:
        """The author edited a tagged message that nobody has handled yet."""
        with self._lock:
            cur = self._db.execute(
                "UPDATE mentions SET text = ? WHERE chat_id = ? AND message_id = ? AND acked_at IS NULL",
                (text, chat_id, message_id),
            )
            return cur.rowcount > 0

    def withdraw_mention(self, chat_id: int, message_id: int) -> bool:
        """The author edited the tag away before anybody handled it."""
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM mentions WHERE chat_id = ? AND message_id = ? AND acked_at IS NULL",
                (chat_id, message_id),
            )
            return cur.rowcount > 0

    def mentions(
        self, *, after_id: int | None = None, include_acked: bool = False, limit: int = 50
    ) -> list[dict[str, Any]]:
        where, args = [], []
        if not include_acked:
            where.append("acked_at IS NULL")
        if after_id is not None:
            where.append("id > ?")
            args.append(after_id)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self._lock:
            rows = self._db.execute(f"SELECT * FROM mentions {clause} ORDER BY id LIMIT ?", (*args, limit)).fetchall()
        return [_mention_row(r) for r in rows]

    def pending_count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM mentions WHERE acked_at IS NULL").fetchone()[0]

    def total_count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM mentions").fetchone()[0]

    def last_mention_id(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COALESCE(MAX(id), 0) FROM mentions").fetchone()[0]

    def ack(self, *, ids: Iterable[int] | None = None, up_to: int | None = None) -> int:
        """Mark mentions handled: the given ids, or every pending id <= up_to."""
        now = utcnow()
        with self._lock:
            if ids is not None:
                id_list = [int(i) for i in ids]
                if not id_list:
                    return 0
                marks = ", ".join("?" for _ in id_list)
                cur = self._db.execute(
                    f"UPDATE mentions SET acked_at = ? WHERE acked_at IS NULL AND id IN ({marks})",
                    (now, *id_list),
                )
            elif up_to is not None:
                cur = self._db.execute(
                    "UPDATE mentions SET acked_at = ? WHERE acked_at IS NULL AND id <= ?",
                    (now, up_to),
                )
            else:
                raise ValueError("pass ids or up_to")
            return cur.rowcount

    # -- transcripts --------------------------------------------------------

    def get_transcript(self, chat_id: int, message_id: int, model: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT text, language, duration, created_at, cut FROM transcripts "
                "WHERE chat_id = ? AND message_id = ? AND model = ?",
                (chat_id, message_id, model),
            ).fetchone()
        return dict(row) if row else None

    def put_transcript(
        self,
        chat_id: int,
        message_id: int,
        model: str,
        text: str,
        language: str | None,
        duration: float | None,
        cut: bool = False,
    ) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO transcripts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (chat_id, message_id, model, text, language, duration, utcnow(), cut),
            )

    # -- groups this server created -----------------------------------------

    def add_created_group(self, chat_id: int, title: str) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO created_groups VALUES (?, ?, ?)", (chat_id, title, utcnow()))

    def is_created_group(self, chat_id: int) -> bool:
        with self._lock:
            row = self._db.execute("SELECT 1 FROM created_groups WHERE chat_id = ?", (chat_id,)).fetchone()
        return row is not None

    # -- closed loops ---------------------------------------------------------

    def close_loop(self, chat_id: int, message_id: int) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO closed_loops (chat_id, message_id, closed_at) VALUES (?, ?, ?)",
                (chat_id, message_id, utcnow()),
            )

    def reopen_loop(self, chat_id: int, message_id: int) -> bool:
        with self._lock, self._db:
            where = (chat_id, message_id)
            return self._db.execute("DELETE FROM closed_loops WHERE chat_id = ? AND message_id = ?", where).rowcount > 0

    def closed_loops(self, chat_id: int) -> set[int]:
        """The messages of a chat whose loops the owner has closed."""
        with self._lock:
            rows = self._db.execute("SELECT message_id FROM closed_loops WHERE chat_id = ?", (chat_id,))
            return {row[0] for row in rows}


def _mention_row(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    out["forwarded"] = bool(out["forwarded"])
    out["queue_id"] = out.pop("id")
    return out
