"""Deterministic fake backends for offline pipeline / agent / HTTP tests.

No network, no model download. TTS writes a short silent MP3 via ffmpeg so
the real assemble/encode path still runs.
"""
from __future__ import annotations

import subprocess

from podtrans.core.audio import probe_duration
from podtrans.core.models import Segment, Transcript


class FakeAsr:
    def transcribe(self, path: str) -> Transcript:
        dur = probe_duration(path)
        segs = [
            Segment(0, 0.0, min(2.0, dur), "你好，世界。"),
            Segment(1, min(2.5, max(dur - 0.5, 0.1)), min(dur, 5.0), "这是播客。"),
        ]
        segs = [s for s in segs if s.end > s.start]
        if not segs:
            segs = [Segment(0, 0.0, max(dur, 0.1), "你好。")]
        return Transcript(language="zh", duration=dur, segments=segs)


class FakeTranslate:
    def __init__(self) -> None:
        self.calls = 0

    def translate_batch(self, texts, target_lang, **kw):
        self.calls += 1
        return [f"[{target_lang}] {t}" for t in texts]


class FakeTts:
    def __init__(self) -> None:
        self.calls = 0

    def synthesize(self, text, voice, rate, out_path):
        self.calls += 1
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                "anullsrc=r=24000:cl=mono", "-t", "0.6", "-f", "mp3", out_path,
            ],
            check=True,
        )
        return 0.6


def install_fakes(monkeypatch, translate=None, tts=None, asr=None):
    from podtrans.backends import registry

    asr = asr or FakeAsr()
    translate = translate or FakeTranslate()
    tts = tts or FakeTts()
    monkeypatch.setattr(registry, "create_asr", lambda kind, cfg: asr)
    monkeypatch.setattr(registry, "create_translate", lambda kind, cfg: translate)
    monkeypatch.setattr(registry, "create_tts", lambda kind, cfg: tts)
    return asr, translate, tts


def make_silence_mp3(path: str, seconds: float) -> str:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
            "anullsrc=r=24000:cl=mono", "-t", str(seconds), "-f", "mp3", path,
        ],
        check=True,
    )
    return path
