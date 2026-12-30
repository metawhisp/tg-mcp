"""ffmpeg around Telegram: voice messages out of any recording, still frames out of a video.

Files may come from strangers, so ffmpeg gets a time limit and may open only plain media files,
not playlists that name other files and addresses.
"""

from __future__ import annotations

import array
import json
import math
import shutil
import subprocess
import threading
from collections.abc import Iterable
from pathlib import Path

from telethon import utils
from telethon.tl import types

from .media import MediaError
from .transcribe import CONTAINERS as SOUND_CONTAINERS

CONTAINERS = f"{SOUND_CONTAINERS},gif,avi"
TIMEOUT_S = 180
MAX_VOICE_S = 2 * 3600
WAVE_BARS = 100
WAVE_RATE = 8000


def _need(program: str) -> None:
    if shutil.which(program) is None:
        raise MediaError(f"{program} is not on PATH (brew install ffmpeg; under launchd add /opt/homebrew/bin to PATH)")


def _run(program: str, *arguments: str) -> bytes:
    _need(program)
    quiet = {"stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL}  # a broken file can fill memory with errors
    try:
        done = subprocess.run([program, "-v", "error", *arguments], timeout=TIMEOUT_S, check=False, **quiet)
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
    form = ["-vn", "-ac", "1", "-c:a", "libopus", "-b:a", "32k", "-t", str(MAX_VOICE_S + 1)]
    _run("ffmpeg", "-nostdin", *_source(source), *form, "-y", str(target))
    seconds = seconds_of(target)  # of the result: not every recording says how long it is
    if seconds > MAX_VOICE_S:
        raise MediaError(f"the recording is longer than {MAX_VOICE_S // 60} minutes, too much for a voice message")
    return max(1, round(seconds)), waveform(target, seconds)


def waveform(path: Path, seconds: float) -> bytes:
    """The loudest moment of each of 100 slices, 0-31, as the apps draw them. The sound is read
    slice by slice, so that a long recording does not end up in memory as a whole."""
    step = max(1, math.ceil(seconds * WAVE_RATE / WAVE_BARS))
    _need("ffmpeg")
    plain = ["-ac", "1", "-ar", str(WAVE_RATE), "-f", "s16le", "pipe:1"]
    command = ["ffmpeg", "-v", "error", "-nostdin", *_source(path), *plain]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as sound:
        late = threading.Timer(TIMEOUT_S, sound.kill)
        late.start()
        try:
            peaks = [peak(slice_) for slice_ in iter(lambda: sound.stdout.read(2 * step), b"")]
        finally:
            late.cancel()
    if sound.returncode or not peaks:
        raise MediaError("there is no sound in this file")
    return bars(peaks[:WAVE_BARS])


def peak(sound: bytes) -> int:
    """The loudest sample of 16-bit sound."""
    return max(map(abs, array.array("h", sound[: len(sound) // 2 * 2])), default=0)


def bars(peaks: Iterable[int]) -> bytes:
    top = max(peaks) or 1
    return bytes(loud * 31 // top for loud in peaks)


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
