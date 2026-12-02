"""Source separation tests: failure paths always run; real demucs runs are
skipped unless the heavy deps are installed (CI stays light)."""
from __future__ import annotations

import importlib.util
import subprocess
import wave

import pytest

from podtrans.core.audio import AudioError, probe_duration
from podtrans.core.separate import mix_with_accompaniment, separate_demucs

has_demucs = all(
    importlib.util.find_spec(m) is not None for m in ("torch", "torchaudio", "demucs")
)
requires_demucs = pytest.mark.skipif(not has_demucs, reason="demucs not installed")


def _make_mix(tmp_path, secs=5.0, sr=24000):
    src = tmp_path / "mix.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={secs}",
         "-f", "lavfi", "-i", f"anoisesrc=colour=pink:duration={secs}",
         "-filter_complex",
         "[0:a]volume=0.8[a0];[1:a]volume=0.5[a1];[a0][a1]amix=inputs=2:normalize=0",
         "-ar", str(sr), "-ac", "1", str(src)],
        check=True,
    )
    return str(src)


@requires_demucs
def test_separation_outputs_match_source_length(tmp_path):
    src = _make_mix(tmp_path)
    r = separate_demucs(src, str(tmp_path / "sep"))
    assert r.ok, r.reason
    src_dur = probe_duration(src)
    for path in (r.vocals, r.accomp):
        assert abs(probe_duration(path) - src_dur) < 0.01, (
            f"{path} duration drifted from source"
        )
        with wave.open(path, "rb") as w:
            assert w.getnchannels() in (1, 2)


def test_missing_demucs_reports_observable_reason(monkeypatch, tmp_path):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *a, **kw):
        if name == "demucs.apply":
            raise ImportError("no demucs")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    r = separate_demucs(_make_mix(tmp_path, secs=1.0), str(tmp_path / "s"))
    assert not r.ok
    assert "pip install demucs" in r.reason


def test_mix_with_accompaniment_keeps_timeline_duration(tmp_path):
    tts = _make_mix(tmp_path, secs=3.0)
    accomp = _make_mix(tmp_path, secs=3.0)
    out = str(tmp_path / "mixed.wav")
    mix_with_accompaniment(tts, accomp, out, 24000, 0.4)
    assert abs(probe_duration(out) - 3.0) < 0.02
    with wave.open(out, "rb") as w:
        assert w.getframerate() == 24000
        assert w.getnchannels() == 1


def test_mix_failure_is_observable(tmp_path):
    with pytest.raises(AudioError, match="mix failed"):
        mix_with_accompaniment("/nonexistent.wav", "/nonexistent2.wav",
                               str(tmp_path / "x.wav"))


def test_pipeline_reports_separation_failure_explicitly(tmp_path, monkeypatch):
    """separate=True with demucs missing/unusable must fail the run with an
    observable reason, never silently continue unmixed."""
    import podtrans.pipeline as pl
    from podtrans.backends.base import BackendError
    from podtrans.config import Config

    def fail_sep(src, out_dir, model_name, device):
        from podtrans.core.separate import SeparationResult
        return SeparationResult(ok=False, reason="demucs not installed (x); pip install demucs")

    monkeypatch.setattr(pl, "separate_demucs", fail_sep)
    src = _make_mix(tmp_path, secs=1.0)
    cfg = Config(separate=True, cache_enabled=False)
    cfg.with_langs(["en"])
    cfg.window_auto_min_sec = 3600.0
    p = pl.Pipeline(cfg, str(tmp_path / "work"))
    r = p.run(src, cfg.langs)
    assert not r.ok
    assert "pip install demucs" in r.reason
    names = [s.data.get("step") for s in r.steps]
    assert "separate" in names
    assert not any(s.data.get("step") == "transcribe" for s in r.steps)


@requires_demucs
def test_pipeline_with_real_separation_end_to_end(tmp_path, monkeypatch):
    """separate=True with real demucs + fake ASR/translate/TTS: output audio
    stays the source length with accompaniment mixed in."""
    import podtrans.pipeline as pl
    from podtrans.config import Config
    from podtrans.core.audio import probe_duration
    from podtrans.core.models import Segment, Transcript

    class FakeAsr:
        def transcribe(self, path):
            return Transcript(
                language="zh", duration=probe_duration(path),
                segments=[Segment(0, 0.0, 1.5, "第一句"), Segment(1, 1.5, 3.0, "第二句")],
            )

    class FakeTranslate:
        def translate_batch(self, texts, target_lang, **kw):
            return [f"tr {t}" for t in texts]

    class FakeTts:
        def synthesize(self, text, voice, rate, out_path):
            import subprocess
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                 "anullsrc=r=24000:cl=mono", "-t", "1.0", out_path],
                check=True,
            )
            return 1.0

    import podtrans.backends.registry as registry
    monkeypatch.setattr(registry, "create_asr", lambda kind, cfg: FakeAsr())
    monkeypatch.setattr(registry, "create_translate", lambda kind, cfg: FakeTranslate())
    monkeypatch.setattr(registry, "create_tts", lambda kind, cfg: FakeTts())

    src = _make_mix(tmp_path, secs=3.0)
    cfg = Config(separate=True, cache_enabled=False, accompaniment_gain=0.6)
    cfg.with_langs(["en"])
    cfg.window_auto_min_sec = 3600.0
    p = pl.Pipeline(cfg, str(tmp_path / "work"))
    r = p.run(src, cfg.langs)
    assert r.ok, r.reason
    out = r.artifacts["en"].audio
    # single-pass assembly keeps a 1s tail silence after the source
    assert abs(probe_duration(out) - (3.0 + 1.0)) < 0.15, (
        "output drifted from source length"
    )
    # separate step succeeded and ASR ran on the vocal stem
    sep_steps = [s for s in r.steps if s.data.get("step") == "separate"]
    assert sep_steps and sep_steps[0].ok
