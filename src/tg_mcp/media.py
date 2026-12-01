"""view_media: hand an image or a PDF from a message to the MCP client."""

from __future__ import annotations

import base64
import io
from typing import Any

from mcp.types import BlobResourceContents, EmbeddedResource, ImageContent
from PIL import Image

MAX_SIDE = 1568
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_IMAGE_SOURCE_BYTES = 40 * 1024 * 1024


class MediaError(Exception):
    pass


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
        img = Image.open(io.BytesIO(raw))
        img.seek(0)
        img.load()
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
    if len(raw) > MAX_PDF_BYTES:
        raise MediaError(f"PDF is {len(raw)} bytes; the limit is {MAX_PDF_BYTES}. Use download_file instead.")
    return EmbeddedResource(
        type="resource",
        resource=BlobResourceContents(uri=uri, mimeType="application/pdf", blob=base64.b64encode(raw).decode()),
    )


async def fetch_view(client: Any, message: Any, uri: str) -> tuple[str, list[Any]]:
    kind = classify(message)
    if kind == "none":
        raise MediaError("this message has no photo, image, PDF or preview to show")
    size = message.file.size if message.file else None
    if kind == "pdf":
        if size and size > MAX_PDF_BYTES:
            raise MediaError(f"PDF is {size} bytes; the limit is {MAX_PDF_BYTES}. Use download_file instead.")
        raw = await client.download_media(message, file=bytes)
        return kind, [to_pdf_resource(raw, uri)]
    if kind == "thumb":
        raw = await client.download_media(message, file=bytes, thumb=-1)
    else:
        if kind == "image" and size and size > MAX_IMAGE_SOURCE_BYTES:
            raise MediaError(f"image is {size} bytes; use download_file instead")
        raw = await client.download_media(message, file=bytes)
    if not raw:
        raise MediaError("Telegram returned no data for this media")
    return kind, [to_image_content(raw)]
