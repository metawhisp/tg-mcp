"""Speech to text: what may reach ffmpeg and the model, and for how long."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import threading
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from conftest import make_message
from telethon.tl import types

from tg_mcp import transcribe
from tg_mcp.config import load_config
from tg_mcp.guard import Denied
from tg_mcp.store import Store
from tg_mcp.transcribe import TranscribeError, Transcriber, decode

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


def voice(mid=1, size=1000, duration=5):
    return SimpleNamespace(
        id=mid,
        voice=True,
        video_note=None,
        audio=None,
        video=None,
        document=SimpleNamespace(id=900 + mid),
        file=SimpleNamespace(size=size, duration=duration),
    )


class Client:
    """download_media that hands over ``size`` bytes, reporting progress as Telethon does."""

    def __init__(self, size=1000):
        self.size = size

    async def download_media(self, message, file, progress_callback):
        progress_callback(self.size, self.size)
        file.write(b"x" * 10)


@pytest.fixture
def transcriber(tmp_path, monkeypatch):
    monkeypatch.setattr(transcribe, "engine_problem", lambda: None)
    monkeypatch.setattr(transcribe, "decode", lambda path, seconds: ([0.0], False))

    def make(**settings):
        cfg = replace(load_config(tmp_path), **settings)
        t = Transcriber(cfg, Store(cfg.state_db))
        t.runs = []

        def model(audio):
            t.runs.append(audio)
            return {"text": f" run {len(t.runs)} ", "language": "en"}

        t._model = model
        return t

    return make


async def test_result_is_cached_per_language(transcriber):
    first = transcriber()
    assert (await first.transcribe(Client(), 5, voice()))["text"] == "run 1"
    assert (await first.transcribe(Client(), 5, voice()))["cached"] is True
    russian = transcriber(transcribe_language="ru")
    assert (await russian.transcribe(Client(), 5, voice()))["cached"] is False


async def test_the_download_limit_holds_whatever_size_was_announced(transcriber):
    t = transcriber(max_download_mb=1)
    with pytest.raises(Denied, match="1 MB"):
        await t.transcribe(Client(), 5, voice(size=5 * 2**20))
    with pytest.raises(Denied, match="1 MB"):
        await t.transcribe(Client(size=5 * 2**20), 5, voice(size=10))
    assert t.runs == []


async def test_a_cancelled_run_does_not_overlap_the_next_one(transcriber):
    t = transcriber()
    release, active, peak = threading.Event(), [], []

    def model(audio):
        active.append(1)
        peak.append(len(active))
        release.wait(5)
        active.pop()
        return {"text": "ok", "language": "en"}

    t._model = model
    first = asyncio.create_task(t.transcribe(Client(), 5, voice(1)))
    await asyncio.sleep(0.1)
    first.cancel()
    second = asyncio.create_task(t.transcribe(Client(), 5, voice(2)))
    await asyncio.sleep(0.1)
    release.set()
    assert (await second)["text"] == "ok"
    assert max(peak) == 1


@needs_ffmpeg
def test_decoding_stops_at_the_limit(tmp_path):
    path = tmp_path / "tone.ogg"
    make = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=3", str(path)]
    subprocess.run(make, check=True)
    audio, cut = decode(path, 60)
    assert not cut and abs(len(audio) / 16000 - 3) < 0.1
    audio, cut = decode(path, 1)
    assert cut and len(audio) == 16000


@needs_ffmpeg
def test_a_playlist_posing_as_a_voice_message_is_refused(tmp_path):
    """ffmpeg opens the files that a playlist names."""
    make = [
        "ffmpeg",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "sine=duration=1",
        "-f",
        "mpegts",
        str(tmp_path / "secret.ts"),
    ]
    subprocess.run(make, check=True)
    path = tmp_path / "voice.ogg"
    path.write_text("ffconcat version 1.0\nfile secret.ts\n")
    with pytest.raises(TranscribeError, match="not audio"):
        decode(path, 10)


async def test_another_recording_in_the_same_message_is_transcribed_again(transcriber):
    t = transcriber()
    for document_id, cached in ((1, False), (1, True), (2, False)):
        message = voice()
        message.document = SimpleNamespace(id=document_id)
        assert (await t.transcribe(Client(), 5, message))["cached"] is cached


async def test_a_cut_recording_is_reported_whatever_length_was_announced(transcriber, monkeypatch):
    t = transcriber(transcribe_max_minutes=1)
    monkeypatch.setattr(transcribe, "decode", lambda path, seconds: ([0.0], True))
    for _ in range(2):  # fresh, then cached
        assert "first 1 minutes" in (await t.transcribe(Client(), 5, voice(duration=None)))["note"]


def test_a_link_preview_is_not_a_recording():
    now = datetime(2026, 12, 1, tzinfo=UTC)
    video = types.Document(
        id=2,
        access_hash=0,
        file_reference=b"",
        date=now,
        mime_type="video/mp4",
        size=5,
        dc_id=1,
        attributes=[types.DocumentAttributeVideo(duration=5, w=1, h=1)],
    )
    own, linked = make_message("", id=1), make_message("https://e.org", id=2)
    own.media = types.MessageMediaDocument(document=video)
    page = types.WebPage(id=3, url="https://e.org", display_url="e.org", hash=0, document=video)
    linked.media = types.MessageMediaWebPage(page)
    assert transcribe.is_transcribable(own) and not transcribe.is_transcribable(linked)
