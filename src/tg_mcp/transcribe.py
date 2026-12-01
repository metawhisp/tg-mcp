"""Local speech-to-text for voice messages, video notes and audio.

Engine: mlx-whisper (Apple MLX, runs on the Apple-silicon GPU) with
whisper-large-v3-turbo by default. Audio never leaves the machine. Install
with the ``voice`` extra; ffmpeg must be on PATH to decode Telegram's OGG/Opus.
Results are cached in SQLite per (chat, message, model).
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import shutil
import tempfile
from typing import Any

from .config import Config
from .store import Store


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
    return bool(message.voice or message.video_note or message.audio or (message.video and message.file))


class Transcriber:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self._lock = asyncio.Lock()

    async def transcribe(self, client: Any, chat_id: int, message: Any) -> dict[str, Any]:
        if not is_transcribable(message):
            raise TranscribeError("this message has no voice, video note or audio")
        model = self.cfg.transcribe_model
        cached = self.store.get_transcript(chat_id, message.id, model)
        if cached:
            return {**cached, "model": model, "cached": True}
        problem = engine_problem()
        if problem:
            raise TranscribeError(problem)
        self.cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.cfg.tmp_dir, 0o700)
        async with self._lock:  # one model run at a time; it uses the whole GPU
            with tempfile.TemporaryDirectory(dir=self.cfg.tmp_dir) as tmp:
                path = await client.download_media(message, file=os.path.join(tmp, "audio"))
                if not path:
                    raise TranscribeError("Telegram returned no data for this media")
                result = await asyncio.to_thread(self._run, path)
        text = (result.get("text") or "").strip()
        language = result.get("language")
        duration = message.file.duration if message.file else None
        self.store.put_transcript(chat_id, message.id, model, text, language, duration)
        return {"text": text, "language": language, "duration": duration, "model": model, "cached": False}

    def _run(self, path: str) -> dict[str, Any]:
        import mlx_whisper  # optional dependency, imported only when used

        return mlx_whisper.transcribe(
            path,
            path_or_hf_repo=self.cfg.transcribe_model,
            language=self.cfg.transcribe_language,
            verbose=None,
        )
