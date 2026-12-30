"""ffmpeg around Telegram: voice messages out of any recording, still frames out of a video.

Files may come from strangers, so ffmpeg gets a time limit and may open only plain media files,
not playlists that name other files and addresses.
"""

from __future__ import annotations

import array
import json
import shutil
import subprocess
from pathlib import Path

from telethon import utils
from telethon.tl import types

from .media import MediaError
from .transcribe import CONTAINERS as SOUND_CONTAINERS

CONTAINERS = f"{SOUND_CONTAINERS},gif,avi"
TIMEOUT_S = 180
WAVE_BARS = 100
WAVE_RATE = 8000


def _run(program: str, *arguments: str) -> bytes:
    if shutil.which(program) is None:
        raise MediaError(f"{program} is not on PATH (brew install ffmpeg; under launchd add /opt/homebrew/bin to PATH)")
    try:
        done = subprocess.run([program, "-v", "error", *arguments], capture_output=True, timeout=TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        raise MediaError(f"{program} took longer than {TIMEOUT_S} s") from None
    if done.returncode:
        raise MediaError(f"{program} cannot read this file")
    return done.stdout


def _source(path: Path) -> list[str]:
    return ["-protocol_whitelist", "file", "-format_whitelist", CONTAINERS, "-i", f"file:{path}"]


def seconds_of(path: Path) -> float:
    found = json.loads(_run("ffprobe", *_source(path), "-show_entries", "format=duration", "-of", "json"))
    try:
        return float(found["format"]["duration"])
    except (KeyError, ValueError):
        raise MediaError("this file does not say how long it is") from None


def attributes_of(path: Path) -> tuple[list, str]:
    """What Telegram should know about a file: name, type, and the shape and length of a video,
    without which the apps show it as a square."""
    attributes, mime = utils.get_attributes(str(path), supports_streaming=True)
    if any(isinstance(a, types.DocumentAttributeVideo) for a in attributes) and shutil.which("ffprobe"):
        try:
            asked = ["-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "json"]
            (stream,) = json.loads(_run("ffprobe", *_source(path), *asked))["streams"]
            shape = types.DocumentAttributeVideo(
                duration=seconds_of(path), w=stream["width"], h=stream["height"], supports_streaming=True
            )
        except (MediaError, KeyError, ValueError):
            return attributes, mime
        attributes = [shape if isinstance(a, types.DocumentAttributeVideo) else a for a in attributes]
    return attributes, mime


def to_voice(source: Path, target: Path) -> tuple[int, bytes]:
    """Write a recording as Telegram's voice format. Returns its seconds and the bars of its waveform."""
    _run("ffmpeg", "-nostdin", *_source(source), "-vn", "-ac", "1", "-c:a", "libopus", "-b:a", "32k", "-y", str(target))
    raw = _run("ffmpeg", "-nostdin", *_source(target), "-ac", "1", "-ar", str(WAVE_RATE), "-f", "s16le", "pipe:1")
    samples = array.array("h", raw[: len(raw) // 2 * 2])
    if not samples:
        raise MediaError("there is no sound in this file")
    return max(1, round(len(samples) / WAVE_RATE)), bars(samples)


def bars(samples: array.array) -> bytes:
    """The loudest sample of each of 100 slices, 0-31, as the apps draw them."""
    step = max(1, len(samples) // WAVE_BARS)
    peaks = [max(map(abs, samples[i : i + step])) for i in range(0, step * WAVE_BARS, step) if samples[i : i + step]]
    top = max(peaks) or 1
    return bytes(peak * 31 // top for peak in peaks)


def frames(path: Path, count: int, side: int) -> list[tuple[float, bytes]]:
    """``count`` JPEG frames spread evenly over a video, with their seconds."""
    total = seconds_of(path)
    out = []
    for n in range(count):
        at = total * (n + 0.5) / count
        scale = f"scale='min({side},iw)':'min({side},ih)':force_original_aspect_ratio=decrease"
        seek = ["-nostdin", "-ss", f"{at:.3f}", *_source(path)]
        jpeg = _run("ffmpeg", *seek, "-frames:v", "1", "-vf", scale, "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1")
        if jpeg:
            out.append((round(at, 1), jpeg))
    if not out:
        raise MediaError("no frame could be read from this video")
    return out
