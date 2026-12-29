"""Local speech-to-text for voice messages, video notes and audio.

Engine: mlx-whisper (Apple MLX, runs on the Apple-silicon GPU) with
whisper-large-v3-turbo by default. Audio never leaves the machine. Install
with the ``voice`` extra; ffmpeg must be on PATH to decode Telegram's OGG/Opus.
Results are cached in SQLite.

The file comes from a stranger, so ffmpeg gets it with a time limit and may open
only plain media files, not playlists that name other files and addresses.
"""

from __future__ import annotations

import array
import asyncio
import importlib.util
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from telethon.tl import types

from .config import Config
from .guard import private_dir
from .media import download
from .store import Store

RATE = 16_000  # samples per second, what whisper works with
DECODE_TIMEOUT_S = 300
CONTAINERS = "ogg,mov,mp4,m4a,3gp,matroska,webm,mp3,wav,flac,aac,amr,aiff,caf"


class TranscribeError(Exception):
    pass


def engine_problem() -> str | None:
    """Why transcription cannot run here, or None when it can."""
    if importlib.util.find_spec("mlx_whisper") is None:
        return "mlx-whisper is not installed; install tg-mcp with the 'voice' extra (Apple silicon only)"
    if shutil.which("ffmpeg") is None:
        return "ffmpeg is not on PATH (brew install ffmpeg; under launchd add /opt/homebrew/bin to PATH)"
    return None


def is_transcribable(message: Any) -> bool:
    if isinstance(getattr(message, "media", None), types.MessageMediaWebPage):
        return False  # what a link leads to, not a recording somebody sent
    return bool(message.voice or message.video_note or message.audio or (message.video and message.file))


def decode(path: Path, seconds: int) -> tuple[array.array, bool]:
    """The first ``seconds`` of a media file as 16-bit mono samples, and whether there was more."""
    command = ["ffmpeg", "-nostdin", "-v", "error"]
    command += ["-protocol_whitelist", "file", "-format_whitelist", CONTAINERS, "-i", f"file:{path}"]
    command += ["-t", str(seconds + 1), "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "pipe:1"]
    try:
        done = subprocess.run(command, capture_output=True, timeout=DECODE_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        raise TranscribeError(f"decoding took longer than {DECODE_TIMEOUT_S} s") from None
    samples = array.array("h", done.stdout[: len(done.stdout) // 2 * 2])
    if done.returncode or not samples:
        raise TranscribeError("this file is not audio that ffmpeg can decode")
    limit = seconds * RATE
    return samples[:limit], len(samples) > limit


class Transcriber:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        # One worker: a run takes the whole GPU, and one whose caller gave up still has to finish.
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="transcribe")

    def close(self) -> None:
        self._worker.shutdown(wait=False, cancel_futures=True)

    async def transcribe(self, client: Any, chat_id: int, message: Any) -> dict[str, Any]:
        if not is_transcribable(message):
            raise TranscribeError("this message has no voice, video note or audio")
        model, minutes = self.cfg.transcribe_model, self.cfg.transcribe_max_minutes
        # Everything the text depends on.
        recording = message.document.id  # the author can put another one into the same message
        key = f"{model} document={recording} language={self.cfg.transcribe_language or 'auto'} minutes={minutes}"
        cached = self.store.get_transcript(chat_id, message.id, key)
        if cached is None:
            problem = engine_problem()
            if problem:
                raise TranscribeError(problem)
            private_dir(self.cfg.tmp_dir)
            with tempfile.TemporaryDirectory(dir=self.cfg.tmp_dir) as tmp:
                path = Path(tmp) / "audio"
                await download(client, message, path, self.cfg.max_download_mb)
                result, cut = await asyncio.get_running_loop().run_in_executor(
                    self._worker, self._run, path, minutes * 60
                )
            text, language = (result.get("text") or "").strip(), result.get("language")
            duration = message.file.duration
            self.store.put_transcript(chat_id, message.id, key, text, language, duration, cut)
        out = cached or {"text": text, "language": language, "duration": duration, "cut": cut}
        out = {**out, "model": model, "cached": cached is not None}
        if out.pop("cut"):
            out["note"] = f"only the first {minutes} minutes (transcribe.max_minutes)"
        return out

    def _run(self, path: Path, seconds: int) -> tuple[dict[str, Any], bool]:
        audio, cut = decode(path, seconds)
        return self._model(audio), cut

    def _model(self, audio: array.array) -> dict[str, Any]:
        import mlx_whisper  # optional dependency, imported only when used
        import numpy as np

        return mlx_whisper.transcribe(
            np.frombuffer(audio, np.int16).astype(np.float32) / 32768.0,
            path_or_hf_repo=self.cfg.transcribe_model,
            language=self.cfg.transcribe_language,
            verbose=None,
        )
