"""view_media: hand an image or a PDF from a message to the MCP client."""

from __future__ import annotations

import asyncio
import base64
import io
import warnings
from collections.abc import Callable
from typing import Any

from mcp.types import BlobResourceContents, EmbeddedResource, ImageContent
from PIL import Image

MAX_SIDE = 1568
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_IMAGE_SOURCE_BYTES = 40 * 1024 * 1024
MAX_PIXELS = 100_000_000  # a tiny file can unpack to gigabytes
# What Telegram media really is. Pillow's other decoders would only add attack surface.
IMAGE_FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF")


class MediaError(Exception):
    pass


def stop_after(limit: int, error: Exception) -> Callable[[int, int], None]:
    """Progress callback that aborts a download past ``limit`` bytes, whatever size was announced."""

    def progress(received: int, _total: int) -> None:
        if received > limit:
            raise error

    return progress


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
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)  # MAX_PIXELS is stricter
            img = Image.open(io.BytesIO(raw), formats=IMAGE_FORMATS)
        if img.width * img.height > MAX_PIXELS:
            raise MediaError(f"image is too large to show ({img.width}x{img.height}); use download_file instead")
        img.load()
    except MediaError:
        raise
    except Exception as exc:
        raise MediaError(f"not a readable image: {exc}") from None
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
    return ImageContent(type="image", data=base64.b64encode(buf.getvalue()).decode(), mimeType="image/jpeg")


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
        message,
        file=bytes,
        thumb=-1 if kind == "thumb" else None,
        progress_callback=stop_after(limit, too_big),
    )
    if not raw:
        raise MediaError("Telegram returned no data for this media")
    if kind == "pdf":
        return kind, [to_pdf_resource(raw, uri)]
    return kind, [await asyncio.to_thread(to_image_content, raw)]
