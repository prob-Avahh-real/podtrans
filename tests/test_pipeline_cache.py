"""Cache integration through the real Pipeline: second run on the same cache
root must not call the translate or tts backends again."""
from __future__ import annotations

import shutil
import subprocess

import pytest

from podtrans.config import Config
from podtrans.core.audio import probe_duration
from podtrans.core.models import Segment, Transcript
from podtrans.pipeline import Pipeline

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg required"
)


class CountingAsr:
    def transcribe(self, path):
        dur = probe_duration(path)
        segs = [Segment(i, float(i), float(i) + 0.8, f"第{i}句") for i in range(3)]
        return Transcript(language="zh", duration=dur, segments=segs)


class CountingTranslate:
    def __init__(self):
        self.calls = 0

    def translate_batch(self, texts, target_lang, **kw):
        self.calls += 1
        return [f"EN:{t}" for t in texts]


class CountingTts:
    def __init__(self):
        self.calls = 0

    def synthesize(self, text, voice, rate, out_path):
        self.calls += 1
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
             "anullsrc=r=24000:cl=mono", "-t", "0.5", "-f", "mp3", out_path],
            check=True,
        )
        return 0.5


@pytest.fixture
def counting(monkeypatch):
    import podtrans.backends.registry as registry

    tr = CountingTranslate()
    tt = CountingTts()
    monkeypatch.setattr(registry, "create_asr", lambda kind, cfg: CountingAsr())
    monkeypatch.setattr(registry, "create_translate", lambda kind, cfg: tr)
    monkeypatch.setattr(registry, "create_tts", lambda kind, cfg: tt)
    return tr, tt


@pytest.fixture
def src8(tmp_path):
    path = tmp_path / "src8.mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "anullsrc=r=24000:cl=mono", "-t", "8.0", "-f", "mp3", str(path)],
        check=True,
    )
    return str(path)


def _cfg(cache_dir) -> Config:
    cfg = Config()
    cfg.with_langs(["en"])
    cfg.cache_dir = str(cache_dir)
    cfg.cache_enabled = True
    cfg.window_auto_min_sec = 3600.0  # stay on the plain path
    return cfg


def test_second_run_hits_both_caches(tmp_path, counting, src8):
    cache_root = tmp_path / "cache"
    tr, tt = counting
    cfg = _cfg(cache_root)

    r1 = Pipeline(cfg, str(tmp_path / "w1")).run(src8, cfg.langs)
    assert r1.ok, r1.reason
    assert tr.calls == 1
    assert tt.calls >= 3  # one per segment (no overflow re-synth expected)
    tr_step = next(s for s in r1.steps if s.data.get("step", "").startswith("translate"))
    assert tr_step.data["hits"] == 0 and tr_step.data["misses"] >= 3

    # second pipeline instance, same cache root, same content -> no backend calls
    calls_after_r1 = (tr.calls, tt.calls)
    r2 = Pipeline(_cfg(cache_root), str(tmp_path / "w2")).run(
        src8, _cfg(cache_root).langs
    )
    assert r2.ok, r2.reason
    assert (tr.calls, tt.calls) == calls_after_r1, (
        "translate/tts backends must not be re-billed on cache hits"
    )
    tr_step2 = next(
        s for s in r2.steps if s.data.get("step", "").startswith("translate")
    )
    assert tr_step2.data["hits"] >= 3 and tr_step2.data["misses"] == 0


def test_cache_disabled_never_writes(tmp_path, counting, src8):
    cache_root = tmp_path / "cache"
    cfg = _cfg(cache_root)
    cfg.cache_enabled = False
    Pipeline(cfg, str(tmp_path / "w1")).run(src8, cfg.langs)
    assert not (cache_root / "translate").exists()
    assert not (cache_root / "tts").exists()
