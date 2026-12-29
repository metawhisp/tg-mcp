"""Media of a message: bounded downloads, and images or PDFs handed to the MCP client."""

from __future__ import annotations

import asyncio
import base64
import io
import os
import threading
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.types import BlobResourceContents, EmbeddedResource, ImageContent
from PIL import Image
from telethon.tl import types

from .guard import Denied

MAX_SIDE = 1568
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_IMAGE_SOURCE_BYTES = 40 * 1024 * 1024
MAX_PIXELS = 50_000_000  # a tiny file can unpack to gigabytes
# What Telegram media really is. Pillow's other decoders would only add attack surface.
IMAGE_FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF")
_one_at_a_time = threading.Lock()  # so parallel calls do not add their unpacked images up in memory


class MediaError(Exception):
    pass


def stop_after(limit: int, error: Exception) -> Callable[[int, int], None]:
    """Progress callback that aborts a download past ``limit`` bytes, whatever size was announced."""

    def progress(received: int, _total: int) -> None:
        if received > limit:
            raise error

    return progress


def media_of(message: Any) -> Any:
    """What to ask Telethon for: the message, which lets it renew an expired file reference. But a
    link preview can hold a picture and a file; ``message.file`` then describes the picture, and
    given the message Telethon would download the file."""
    preview = isinstance(getattr(message, "media", None), types.MessageMediaWebPage)
    return message.photo if preview and message.photo else message


async def download(client: Any, message: Any, path: Path, max_mb: int) -> None:
    """Save the message's file to ``path``: a new file, readable by the owner only, never over
    an existing one, never more than ``max_mb``, and gone again if anything fails."""
    limit = max_mb * 2**20
    too_big = Denied(f"the file is larger than {max_mb} MB (files.max_download_mb)")
    if (message.file.size or 0) > limit:
        raise too_big
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            await client.download_media(media_of(message), file=fh, progress_callback=stop_after(limit, too_big))
        if not path.stat().st_size:
            raise MediaError("Telegram returned no data for this file")
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def classify(message: Any) -> str:
    """photo | image | pdf | thumb | none."""
    if message.photo:
        return "photo"
    f = message.file
    mime = (f.mime_type or "") if f else ""
    if message.document is not None:
        if mime == "application/pdf":
            return "pdf"
        if mime.startswith("image/") and not message.sticker:
            return "image"
        if message.sticker and mime == "image/webp":
            return "image"
        if message.document.thumbs or getattr(message.document, "video_thumbs", None):
            return "thumb"
    web = getattr(message.media, "webpage", None)
    if getattr(web, "photo", None) is not None:
        return "photo"
    return "none"


def to_image_content(raw: bytes, max_side: int = MAX_SIDE) -> ImageContent:
    try:
        with _one_at_a_time:
            jpeg = _shrink(raw, max_side)
    except MediaError:
        raise
    except Exception as exc:
        raise MediaError(f"not a readable image: {exc}") from None
    return ImageContent(type="image", data=base64.b64encode(jpeg).decode(), mimeType="image/jpeg")


def _shrink(raw: bytes, max_side: int) -> bytes:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)  # MAX_PIXELS is stricter
        img = Image.open(io.BytesIO(raw), formats=IMAGE_FORMATS)
    if img.width * img.height > MAX_PIXELS:
        raise MediaError(f"image is too large to show ({img.width}x{img.height}); use download_file instead")
    img.draft("RGB", (max_side, max_side))  # JPEG: unpack straight to a smaller size
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        background = Image.new("RGB", img.size, (255, 255, 255))
        background.paste(img, mask=img.split()[-1])
        img = background
    elif img.mode != "RGB":
        img = img.convert("RGB")
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85, optimize=True)
    return buf.getvalue()


def to_pdf_resource(raw: bytes, uri: str) -> EmbeddedResource:
    return EmbeddedResource(
        type="resource",
        resource=BlobResourceContents(uri=uri, mimeType="application/pdf", blob=base64.b64encode(raw).decode()),
    )


async def fetch_view(client: Any, message: Any, uri: str) -> tuple[str, list[Any]]:
    kind = classify(message)
    if kind == "none":
        raise MediaError("this message has no photo, image, PDF or preview to show")
    limit = MAX_PDF_BYTES if kind == "pdf" else MAX_IMAGE_SOURCE_BYTES
    too_big = MediaError(f"the file is larger than {limit // 2**20} MB; use download_file instead")
    if kind in ("pdf", "image") and (message.file.size or 0) > limit:
        raise too_big
    raw = await client.download_media(
        media_of(message),
        file=bytes,
        thumb=-1 if kind == "thumb" else None,
        progress_callback=stop_after(limit, too_big),
    )
    if not raw:
        raise MediaError("Telegram returned no data for this media")
    if kind == "pdf":
        return kind, [to_pdf_resource(raw, uri)]
    return kind, [await asyncio.to_thread(to_image_content, raw)]
