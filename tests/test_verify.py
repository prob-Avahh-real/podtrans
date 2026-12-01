"""verify_outputs: machine-checkable QC, offline (generates tiny wav via ffmpeg)."""
import shutil
import subprocess

import pytest

from podtrans.agent.verify import verify_outputs
from podtrans.config import Config
from podtrans.core.models import Segment, Transcript
from podtrans.core.srt import SrtCue, write_srt

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg required to make test wavs"
)


def _make_wav(path, seconds=1.0):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "anullsrc=r=24000:cl=mono", "-t", str(seconds), path],
        check=True,
    )


def _mk_artifacts(tmp_path, audio_seconds, src_duration, n_segments):
    art = {}
    for lang in ("en",):
        d = tmp_path / lang
        d.mkdir()
        audio = d / f"podcast.{lang}.mp3"
        _make_wav(str(audio), audio_seconds)
        srt = d / f"podcast.{lang}.srt"
        write_srt(
            [SrtCue(start=i * 2.0, end=i * 2.0 + 1.0, text=f"s{i}") for i in range(n_segments)],
            str(srt),
        )
        md = d / f"transcript.{lang}.md"
        md.write_text("hi")
        art[lang] = {"audio": str(audio), "srt": str(srt), "transcript": str(md)}
    transcript = Transcript(
        language="zh",
        duration=src_duration,
        segments=[Segment(i, i * 2.0, i * 2.0 + 1.0, "x") for i in range(n_segments)],
    )
    return art, transcript


def test_all_good(tmp_path):
    art, tr = _mk_artifacts(tmp_path, audio_seconds=10.0, src_duration=10.0, n_segments=5)
    res = verify_outputs(art, tr, Config())
    assert res["ok"], res
    assert all(c["ok"] for c in res["checks"])


def test_duration_out_of_tolerance(tmp_path):
    art, tr = _mk_artifacts(tmp_path, audio_seconds=1.0, src_duration=10.0, n_segments=5)
    res = verify_outputs(art, tr, Config())
    assert not res["ok"]
    assert any(c["item"] == "en:duration" and not c["ok"] for c in res["checks"])


def test_srt_count_mismatch(tmp_path):
    art, tr = _mk_artifacts(tmp_path, audio_seconds=10.0, src_duration=10.0, n_segments=3)
    # overwrite the srt with a different cue count than the transcript
    write_srt([SrtCue(0.0, 1.0, "a")], art["en"]["srt"])
    res = verify_outputs(art, tr, Config())
    assert not res["ok"]
    assert any(c["item"] == "en:srt_count" and not c["ok"] for c in res["checks"])


def test_missing_file(tmp_path):
    art, tr = _mk_artifacts(tmp_path, audio_seconds=10.0, src_duration=10.0, n_segments=5)
    art["en"]["transcript"] = str(tmp_path / "nope.md")
    res = verify_outputs(art, tr, Config())
    assert not res["ok"]


def test_no_artifacts():
    res = verify_outputs({}, None, Config())
    assert not res["ok"]
    assert res["reason"] == "no artifacts produced"
