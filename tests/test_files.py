"""Files in and out: what may be sent, how downloads are named, and oversized media."""

from __future__ import annotations

import io
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from conftest import make_message
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image
from telethon.tl import types
from test_server import make_app, payload

from tg_mcp import media
from tg_mcp.config import Access
from tg_mcp.guard import safe_filename, unique_path
from tg_mcp.media import MediaError, fetch_view, to_image_content
from tg_mcp.server import build_server


async def send(app, path):
    return payload(await build_server(app).call_tool("send_file", {"chat": "me", "path": str(path)}))


@pytest.mark.parametrize(
    "name",
    [".env", ".env.tmp", "tg-mcp.session", "tg-mcp.session-journal", "state.db", "state.db-wal", "audit.jsonl"],
)
async def test_the_servers_own_secrets_are_never_sent(tmp_path, name):
    app, tg, _ = make_app(tmp_path, Access.SEND, send_from=(tmp_path,))
    (tmp_path / name).write_text("secret")
    with pytest.raises(ToolError, match="never sent"):
        await send(app, tmp_path / name)
    assert tg.client.sent == []


@pytest.mark.parametrize("name", [".env", "other.session", ".env.local"])
async def test_sessions_and_env_files_elsewhere_are_never_sent(tmp_path, name):
    shared = tmp_path / "projects"
    shared.mkdir()
    (shared / name).write_text("secret")
    app, tg, _ = make_app(tmp_path / "home", Access.SEND, send_from=(shared,))
    with pytest.raises(ToolError, match="never sent"):
        await send(app, shared / name)
    assert tg.client.sent == []


async def test_a_downloaded_file_can_be_sent(tmp_path):
    app, _, _ = make_app(tmp_path, Access.SEND)
    app.cfg.download_dir.mkdir()
    (app.cfg.download_dir / "report.pdf").write_text("x")
    assert (await send(app, app.cfg.download_dir / "report.pdf"))["message_id"]


def test_long_names_fit_the_file_system_and_keep_their_extension(tmp_path):
    name = safe_filename("я" * 300 + ".pdf", "f")
    assert name.endswith(".pdf")
    first = unique_path(tmp_path, name)
    first.write_text("x")  # raised "File name too long" before
    unique_path(tmp_path, name).write_text("x")


def png(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("1", (width, height)).save(buf, format="PNG")
    return buf.getvalue()


def test_an_image_that_unpacks_to_gigabytes_is_refused(monkeypatch):
    monkeypatch.setattr(media, "MAX_PIXELS", 1000)
    with pytest.raises(MediaError, match="too large"):
        to_image_content(png(50, 50))
    assert to_image_content(png(20, 20)).mime_type == "image/jpeg"


def test_only_ordinary_image_formats_are_decoded():
    buf = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buf, format="PPM")
    with pytest.raises(MediaError, match="not a readable image"):
        to_image_content(buf.getvalue())


def photo_message(size):
    return SimpleNamespace(
        photo=None,
        sticker=None,
        media=None,
        file=SimpleNamespace(mime_type="image/png", size=size, name="a.png"),
        document=SimpleNamespace(thumbs=None),
    )


class Sender:
    """Delivers a file in chunks the way Telethon does, whatever size the message claimed."""

    def __init__(self, chunks: int, chunk: bytes = b"x" * 400):
        self.chunks, self.chunk, self.delivered = chunks, chunk, 0

    async def download_media(self, message, file=None, progress_callback=None, thumb=None):
        out = io.BytesIO() if file is bytes else file
        for _ in range(self.chunks):
            out.write(self.chunk)
            self.delivered += 1
            if progress_callback:
                progress_callback(out.tell(), 0)
        return out.getvalue() if file is bytes else file


async def test_view_media_reads_no_more_than_the_limit(monkeypatch):
    """The size in the message is a claim; the bytes that arrive are counted too."""
    monkeypatch.setattr(media, "MAX_IMAGE_SOURCE_BYTES", 1000)
    sender = Sender(100)
    with pytest.raises(MediaError, match="download_file"):
        await fetch_view(sender, photo_message(None), "tg://x")
    assert sender.delivered == 3


def file_message(name="a.bin", size=None, ext=".bin"):
    f = SimpleNamespace(name=name, size=size, ext=ext, mime_type="application/octet-stream")
    return SimpleNamespace(media=True, file=f, peer_id=types.PeerUser(1000))


async def download(app, tg, message, sender):
    tg.client.messages[5] = message
    tg.client.download_media = sender.download_media
    return payload(await build_server(app).call_tool("download_file", {"chat": "me", "message_id": 5}))


async def test_download_is_private_and_keeps_the_exact_name(tmp_path):
    app, tg, _ = make_app(tmp_path, Access.READ)
    out = await download(app, tg, file_message("README", ext=".txt"), Sender(2))
    path = app.cfg.download_dir / "README"
    assert out["path"] == str(path) and out["size"] == 800
    assert path.stat().st_mode & 0o777 == 0o600


async def test_download_stops_at_the_limit_and_leaves_nothing_behind(tmp_path):
    app, tg, _ = make_app(tmp_path, Access.READ, max_download_mb=1)
    sender = Sender(100, b"x" * 400_000)
    with pytest.raises(ToolError, match="max_download_mb"):
        await download(app, tg, file_message(), sender)
    assert sender.delivered == 3
    assert list(app.cfg.download_dir.iterdir()) == []


async def test_a_link_preview_with_a_picture_and_a_video_gives_the_picture(tmp_path):
    """Telethon describes the picture of such a message but would download the video."""
    now = datetime(2026, 12, 1, tzinfo=UTC)
    photo = types.Photo(
        id=1, access_hash=0, file_reference=b"", date=now, sizes=[types.PhotoSize("s", 80, 80, 300)], dc_id=1
    )
    video = types.Document(
        id=2, access_hash=0, file_reference=b"", date=now, mime_type="video/mp4", size=500, dc_id=1, attributes=[]
    )
    page = types.WebPage(id=3, url="https://e.org", display_url="e.org", hash=0, photo=photo, document=video)
    message = make_message("look", id=8)
    message.media = types.MessageMediaWebPage(page)
    asked = []

    class Client:
        async def download_media(self, what, file, **kw):
            asked.append(what)
            if file is bytes:
                return png(4, 4)
            file.write(b"x")

    await fetch_view(Client(), message, "tg://x")
    await media.download(Client(), message, tmp_path / "f.jpg", 1)
    assert asked == [photo, photo]


async def test_a_long_download_can_renew_its_file_reference(tmp_path):
    """Telethon needs the message for that, not only the file in it."""
    message = make_message("", id=8)
    message.media = types.MessageMediaDocument(
        document=types.Document(
            id=2, access_hash=0, file_reference=b"", date=None, mime_type="video/mp4", size=5, dc_id=1, attributes=[]
        )
    )
    asked = []

    class Client:
        async def download_media(self, what, file, **kw):
            asked.append(what)
            file.write(b"x")

    await media.download(Client(), message, tmp_path / "f.mp4", 1)
    assert asked == [message]
