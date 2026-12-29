"""Audit/hardening regressions: boundary behavior locked in during the
2026-12 security & code audit. No network, no heavy deps (ffmpeg only)."""
import pytest

from podtrans.config import Config, LangSpec
from podtrans.core.audio import AudioError, assemble_timeline, make_silence_wav
from podtrans.core.models import Placement
from podtrans.pipeline import Pipeline


def test_assemble_timeline_rejects_placement_at_or_beyond_total(tmp_path):
    """With tail_sec=0, offset == len(buf) (start == total) must refuse
    instead of silently producing empty output via negative indexing."""
    wav = str(tmp_path / "seg.wav")
    make_silence_wav(wav, 1.0)
    for bad_start in (1.0, 1.5):
        with pytest.raises(AudioError, match="outside the timeline"):
            assemble_timeline(
                placements=[Placement(seg_idx=0, start=bad_start, dur=1.0, rate=1.0)],
                seg_wavs=[wav],
                total=1.0,
                out_wav=str(tmp_path / "out.wav"),
                sample_rate=24000,
                tail_sec=0.0,
            )


def test_assemble_timeline_accepts_last_valid_placement(tmp_path):
    """A placement that ends exactly at total is valid (tail_sec=0)."""
    wav = str(tmp_path / "seg.wav")
    make_silence_wav(wav, 1.0)
    out = assemble_timeline(
        placements=[Placement(seg_idx=0, start=0.5, dur=1.0, rate=1.0)],
        seg_wavs=[wav],
        total=1.0,
        out_wav=str(tmp_path / "out.wav"),
        sample_rate=24000,
        tail_sec=0.0,
    )
    assert out.endswith("out.wav")


def test_probe_duration_empty_wav_is_zero(tmp_path):
    """0-frame WAV makes ffprobe print N/A; probe_duration must return 0.0."""
    import shutil
    import wave

    if shutil.which("ffprobe") is None:
        pytest.skip("ffprobe required")
    path = tmp_path / "empty.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(b"")
    from podtrans.core.audio import probe_duration

    assert probe_duration(str(path)) == 0.0


def test_transcript_rows_escape_pipe(tmp_path):
    """Markdown table cells must escape literal '|' (py3.11-compatible: the
    escape string lives outside the f-string replacement field)."""
    cfg = Config(cache_enabled=False)
    pipe = Pipeline(cfg, str(tmp_path / "work"))
    out = tmp_path / "t.md"
    pipe._write_transcript_rows(
        str(out),
        LangSpec(code="en", name="English", voice="v"),
        duration=3.0,
        rows=[(0.0, 1.0, "a|b", "c|d")],
    )
    content = out.read_text(encoding="utf-8")
    assert "| 0 | 0.0-1.0s | a\\|b | c\\|d |" in content
