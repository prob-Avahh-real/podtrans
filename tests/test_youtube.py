"""YouTube delivery pack: ffmpeg MP4 + SRT + metadata + zip."""
import json
import shutil
import zipfile

import pytest

from podtrans.jobs import JobStore
from podtrans.publish import ensure_drafts
from podtrans.youtube import build_youtube_pack, youtube_dir
from tests.offline_fakes import make_silence_mp3

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")


def test_youtube_pack_layout_and_zip(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job_id = store.create("ep.mp3")
    job_dir = store.dir(job_id)
    lang_dir = job_dir / "en"
    lang_dir.mkdir()
    make_silence_mp3(str(lang_dir / "podcast.en.mp3"), 1.2)
    (lang_dir / "podcast.en.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nHello chapter\n", encoding="utf-8"
    )
    state = store.read(job_id)
    state.update({
        "status": "done",
        "langs": ["en"],
        "artifacts": {
            "en": {"audio": "en/podcast.en.mp3", "srt": "en/podcast.en.srt"}
        },
        "source": {"episode_title": "原始标题", "guid": "g1"},
    })
    ensure_drafts(state, job_dir)
    state["drafts"]["en"]["title"] = "Translated Title"
    state["drafts"]["en"]["show_notes"] = "Translated notes"
    zip_path = build_youtube_pack(job_dir, "en", state)
    out = youtube_dir(job_dir, "en")
    assert (out / "video.en.mp4").is_file()
    assert (out / "video.en.mp4").stat().st_size > 0
    assert (out / "subtitles.en.srt").read_text(encoding="utf-8").startswith("1")
    meta = json.loads((out / "metadata.en.json").read_text(encoding="utf-8"))
    assert meta["title"] == "Translated Title"
    desc = (out / "description.en.txt").read_text(encoding="utf-8")
    assert "Translated Title" in desc
    assert "Translated notes" in desc
    assert "0:00" in desc
    assert "原始标题" in desc
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
    assert names == {
        "video.en.mp4",
        "subtitles.en.srt",
        "metadata.en.json",
        "description.en.txt",
    }
