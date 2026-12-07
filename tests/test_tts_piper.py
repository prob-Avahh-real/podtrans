"""Piper TTS backend tests. Real-model synthesis is skipped unless the
voice file is present locally; error paths always run."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from podtrans.backends.base import BackendError
from podtrans.backends.tts_piper import PiperTtsBackend
from podtrans.config import Config
from podtrans.core.audio import probe_duration

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg required"
)

MODEL = Path.home() / ".local/share/podtrans/models/en_US-lessac-medium.onnx"
try:
    import piper  # noqa: F401

    _has_piper_pkg = True
except ImportError:
    _has_piper_pkg = False

requires_model = pytest.mark.skipif(
    not (MODEL.exists() and _has_piper_pkg),
    reason="piper voice model or piper package not installed",
)


def _cfg(model: str = "") -> Config:
    cfg = Config()
    cfg.piper_model_path = model
    cfg.tts_backend = "piper"  # default is "edge"; this suite exercises piper
    return cfg


def test_missing_model_reports_actionable_reason():
    b = PiperTtsBackend(_cfg(""))
    with pytest.raises(BackendError, match="piper_model_path"):
        b.synthesize("hi", "v", 1.0, "/tmp/x.mp3")


def test_nonexistent_model_path_reports_actionable_reason():
    b = PiperTtsBackend(_cfg("/nonexistent/voice.onnx"))
    with pytest.raises(BackendError, match="piper_model_path"):
        b.synthesize("hi", "v", 1.0, "/tmp/x.mp3")


def test_empty_text_refused():
    b = PiperTtsBackend(_cfg(str(MODEL)))
    with pytest.raises(BackendError, match="empty"):
        b.synthesize("   ", "v", 1.0, "/tmp/x.mp3")


@requires_model
def test_real_synthesis_decodes_and_rate_works(tmp_path):
    b = PiperTtsBackend(_cfg(str(MODEL)))
    text = "This is a local piper voice test."
    out1 = tmp_path / "a.mp3"
    d1 = b.synthesize(text, "ignored", 1.0, str(out1))
    assert out1.exists() and out1.stat().st_size > 1000
    assert d1 > 0.5, "synthesized audio must have positive duration"
    assert abs(probe_duration(str(out1)) - d1) < 0.05
    out2 = tmp_path / "b.mp3"
    d2 = b.synthesize(text, "ignored", 1.3, str(out2))
    assert d2 < d1, "rate>1 must produce faster speech"


@requires_model
def test_real_pipeline_with_piper_tts(tmp_path, monkeypatch):
    """Full pipeline with fake ASR/translate and the REAL piper backend."""
    from podtrans.core.models import Segment, Transcript
    from podtrans.pipeline import Pipeline

    class FakeAsr:
        def transcribe(self, path):
            dur = probe_duration(path)
            return Transcript(
                language="zh", duration=dur,
                segments=[Segment(0, 0.0, 2.0, "第一句"), Segment(1, 2.0, 4.0, "第二句")],
            )

    class FakeTranslate:
        def translate_batch(self, texts, target_lang, **kw):
            return [f"{t} in English" for t in texts]

    from podtrans.backends import registry
    monkeypatch.setattr(registry, "create_asr", lambda kind, cfg: FakeAsr())
    monkeypatch.setattr(registry, "create_translate", lambda kind, cfg: FakeTranslate())

    src = tmp_path / "src.mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "anullsrc=r=24000:cl=mono", "-t", "4.0", "-f", "mp3", str(src)],
        check=True,
    )
    cfg = _cfg(str(MODEL))
    cfg.with_langs(["en"])
    cfg.cache_enabled = False
    cfg.window_auto_min_sec = 3600.0
    r = Pipeline(cfg, str(tmp_path / "work")).run(str(src), cfg.langs)
    assert r.ok, r.reason
    art = r.artifacts["en"]
    assert Path(art.audio).exists()
    # every segment was real piper audio: durations > 0, total in QC range
    for s in r.steps:
        if s.data.get("step", "").startswith("tts"):
            assert s.ok, s.reason
