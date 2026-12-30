"""export_messages: messages for a period as JSONL, the owner's own or everybody's in named chats.

Runs as a background job inside the server process, on the same Telegram
connection, so the server keeps serving (and keeps queueing tags) meanwhile.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from telethon import utils
from telethon.tl import types

from .guard import private_dir
from .serialize import display_name, has_login_codes, iso, media_brief, reply_to_id, sender_brief
from .store import utcnow
from .telegram import messages_by_owner, messages_since

log = logging.getLogger("tg_mcp.export")


@dataclass
class ExportJob:
    id: str
    path: str
    since: str
    until: str | None
    status: str = "running"
    chats_total: int = 0
    chats_done: int = 0
    messages: int = 0
    error: str | None = None
    started_at: str = field(default_factory=utcnow)
    finished_at: str | None = None

    def public(self) -> dict[str, Any]:
        return asdict(self)


def new_job(export_dir: Path, since: datetime, until: datetime | None, everybody: bool = False) -> ExportJob:
    private_dir(export_dir)
    job_id = secrets.token_hex(4)
    stamp = f"{since:%Y%m%d}-{(until or datetime.now(since.tzinfo)):%Y%m%d}"
    path = export_dir / f"{'' if everybody else 'my_'}messages_{stamp}_{job_id}.jsonl"
    return ExportJob(id=job_id, path=str(path), since=iso(since), until=iso(until) if until else None)


async def run_export(
    tg: Any,
    job: ExportJob,
    since: datetime,
    until: datetime | None,
    chat_refs: list[Any] | None,
    include_forwarded: bool,
    everybody: bool = False,
) -> None:
    client = tg.client
    tmp = Path(job.path + ".part")
    try:
        if chat_refs is not None:
            found = [await tg.resolve(ref) for ref in chat_refs]
            entities = list({utils.get_peer_id(e): e for e in found}.values())  # each chat once
        else:
            dialogs = await tg.dialogs(force=True)
            entities = [
                d.entity
                for d in dialogs
                if d.date and d.date >= since and tg.chat_type(d.entity) not in ("channel", "unavailable")
            ]
        job.chats_total = len(entities)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for entity in entities:
                kind = tg.chat_type(entity)
                chat_id = utils.get_peer_id(entity)
                title = "Saved Messages" if kind == "saved" else display_name(entity)
                if everybody:
                    found = messages_since(client, entity, since, offset_date=until)
                else:
                    found = messages_by_owner(client, entity, tg.me.id, since=since, offset_date=until)
                async for m in found:
                    if not isinstance(m, types.Message) or has_login_codes(m):
                        continue
                    if m.fwd_from is not None and not include_forwarded:
                        continue
                    record = {
                        "chat_id": chat_id,
                        "chat_title": title,
                        "chat_type": kind,
                        "id": m.id,
                        "date": iso(m.date),
                        "text": m.message or "",
                        "reply_to": reply_to_id(m),
                        "forwarded": m.fwd_from is not None,
                        "media": (media_brief(m) or {}).get("type"),
                    }
                    if everybody:
                        record |= {"out": bool(m.out), "sender": sender_brief(m)}
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                    job.messages += 1
                job.chats_done += 1
                await asyncio.sleep(0)
        os.replace(tmp, job.path)
        job.status = "done"
    except asyncio.CancelledError:  # the server is stopping
        job.status = "cancelled"
        tmp.unlink(missing_ok=True)
        raise
    except Exception as exc:
        log.exception("export %s failed", job.id)
        job.status = "failed"
        job.error = f"{type(exc).__name__}: {exc}"
        tmp.unlink(missing_ok=True)
    finally:
        job.finished_at = utcnow()
