"""Windowed pipeline end-to-end with fake backends (no network, real ffmpeg).

A 12s source with window_sec=5/overlap=1 produces 3 windows; fake ASR emits
segments every 0.7s so overlap-tail dedup is exercised, and stitched output
must be continuous, monotonic, and match the source duration.
"""
import shutil
import subprocess
from itertools import pairwise

import pytest

from podtrans.config import Config
from podtrans.core.audio import probe_duration
from podtrans.core.models import Segment, Transcript
from podtrans.core.srt import parse_srt
from podtrans.pipeline import Pipeline

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg required"
)


class FakeAsr:
    """Uniform segments: one every 0.7s, 0.5s long, within the given audio."""

    def transcribe(self, path):
        dur = probe_duration(path)
        segs, i, t = [], 0, 0.0
        while t < dur - 0.05:
            segs.append(Segment(i, t, min(t + 0.5, dur), f"段{i}"))
            t += 0.7
            i += 1
        return Transcript(language="zh", duration=dur, segments=segs)


class FakeTranslate:
    def translate_batch(self, texts, target_lang, **kw):
        return [f"[{target_lang}] {t}" for t in texts]


class FakeTts:
    def synthesize(self, text, voice, rate, out_path):
        # 0.4s per segment, shorter than every 0.5s slot -> no re-synthesis
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
             "anullsrc=r=24000:cl=mono", "-t", "0.4", "-f", "mp3", out_path],
            check=True,
        )
        return 0.4


@pytest.fixture
def fakes(monkeypatch):
    from podtrans.backends import registry

    monkeypatch.setattr(registry, "create_asr", lambda kind, cfg: FakeAsr())
    monkeypatch.setattr(registry, "create_translate", lambda kind, cfg: FakeTranslate())
    monkeypatch.setattr(registry, "create_tts", lambda kind, cfg: FakeTts())


@pytest.fixture
def audio12(tmp_path):
    path = tmp_path / "src12.mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "anullsrc=r=24000:cl=mono", "-t", "12.0", "-f", "mp3", str(path)],
        check=True,
    )
    return str(path)


def test_windowed_run_stitches_continuously(tmp_path, fakes, audio12):
    cfg = Config(cache_enabled=False)
    cfg.with_langs(["en"])
    cfg.window_sec = 5.0
    cfg.window_overlap_sec = 1.0
    cfg.window_force = True
    pres = Pipeline(cfg, str(tmp_path)).run(audio12, cfg.langs)
    assert pres.ok, pres.reason
    step_names = [s.data.get("step", "") for s in pres.steps]
    assert "windowed" in step_names
    wstep = next(s for s in pres.steps if s.data.get("step") == "windowed")
    assert wstep.data["windows"] == 3

    art = pres.artifacts["en"]
    assert probe_duration(art.audio) == pytest.approx(12.0, abs=0.5)
    cues = parse_srt(art.srt)
    assert cues, "expected stitched cues"
    # monotonic, in range, and no overlap-tail duplicates (0.7s spacing kept)
    for a, b in pairwise(cues):
        assert b.start >= a.start
        assert b.start - a.start > 0.3
    assert cues[0].start >= 0.0
    assert cues[-1].end <= 12.0 + 0.01
    # transcript rows = cue count, window-relative times made global
    md = art.transcript
    with open(md, encoding="utf-8") as f:
        lines = [l for l in f.read().splitlines()
                 if l.startswith("| ") and not l.startswith("| # |")]
    assert len(lines) == len(cues)


def test_windowed_two_langs(tmp_path, fakes, audio12):
    cfg = Config(cache_enabled=False)
    cfg.with_langs(["en", "es"])
    cfg.window_sec = 5.0
    cfg.window_overlap_sec = 1.0
    cfg.window_force = True
    pres = Pipeline(cfg, str(tmp_path)).run(audio12, cfg.langs)
    assert pres.ok, pres.reason
    for code in ("en", "es"):
        art = pres.artifacts[code]
        assert probe_duration(art.audio) == pytest.approx(12.0, abs=0.5)
        cues = parse_srt(art.srt)
        assert cues
        assert cues[0].text.startswith(f"[{code}]")


def test_short_input_not_windowed(tmp_path, fakes, audio12):
    cfg = Config(cache_enabled=False)
    cfg.with_langs(["en"])
    # auto threshold way above the 12s input -> plain single-pass path
    cfg.window_auto_min_sec = 3600.0
    pres = Pipeline(cfg, str(tmp_path)).run(audio12, cfg.langs)
    assert pres.ok, pres.reason
    assert all(s.data.get("step") != "windowed" for s in pres.steps)
    # single-pass timeline keeps its 1s tail silence (M1 behavior)
    assert probe_duration(pres.artifacts["en"].audio) == pytest.approx(13.0, abs=0.5)


class FakeEmptyTailAsr(FakeAsr):
    """Last (short) window is silent — exercises the silence placeholder."""

    def transcribe(self, path):
        if probe_duration(path) < 5.0:
            return Transcript(language="zh", duration=probe_duration(path), segments=[])
        return super().transcribe(path)


def test_silent_window_placeholder(tmp_path, fakes, audio12, monkeypatch):
    from podtrans.backends import registry

    monkeypatch.setattr(registry, "create_asr", lambda kind, cfg: FakeEmptyTailAsr())
    cfg = Config(cache_enabled=False)
    cfg.with_langs(["en"])
    cfg.window_sec = 5.0
    cfg.window_overlap_sec = 1.0
    cfg.window_force = True
    pres = Pipeline(cfg, str(tmp_path)).run(audio12, cfg.langs)
    assert pres.ok, pres.reason
    # the silent 3rd window contributes exact-length silence
    assert probe_duration(pres.artifacts["en"].audio) == pytest.approx(12.0, abs=0.5)
    cues = parse_srt(pres.artifacts["en"].srt)
    assert cues
    assert cues[-1].end < 8.5  # nothing after window 2's end


def test_bad_window_params_fail_observably(tmp_path, fakes, audio12):
    cfg = Config(cache_enabled=False)
    cfg.with_langs(["en"])
    cfg.window_sec = 0.0  # invalid
    cfg.window_force = True
    pres = Pipeline(cfg, str(tmp_path)).run(audio12, cfg.langs)
    assert not pres.ok
    assert "window config invalid" in pres.reason
