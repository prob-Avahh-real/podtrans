"""HTTP publish gate, RSS poll, feeds, and youtube_pack security."""
import time
from pathlib import Path

import pytest

from podtrans.config import Config
from podtrans.jobs import JobStore
from podtrans.server import make_app
from tests.offline_fakes import make_silence_mp3

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

FEED = Path(__file__).parent / "fixtures" / "sample_feed.xml"


def _fake_runner(audio_path, langs, job_dir, cfg, fail=False):
    artifacts = {}
    for lang in langs:
        d = job_dir / lang
        d.mkdir(parents=True, exist_ok=True)
        make_silence_mp3(str(d / f"podcast.{lang}.mp3"), 1.0)
        (d / f"podcast.{lang}.srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8"
        )
        (d / f"transcript.{lang}.md").write_text(f"MD {lang}", encoding="utf-8")
        artifacts[lang] = {
            "audio": f"{lang}/podcast.{lang}.mp3",
            "srt": f"{lang}/podcast.{lang}.srt",
            "transcript": f"{lang}/transcript.{lang}.md",
        }
    return {"status": "done", "reason": None, "artifacts": artifacts}


def _wait_done(client, job_id, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/jobs/{job_id}")
        assert r.status_code == 200
        if r.json()["status"] in ("done", "failed"):
            return r.json()
        time.sleep(0.05)
    pytest.fail(f"job {job_id} did not finish within {timeout}s")


@pytest.fixture()
def api(tmp_path):
    pytest.importorskip("fastapi")
    audio_bytes = Path(make_silence_mp3(str(tmp_path / "src.mp3"), 1.0)).read_bytes()
    cover_bytes = b"\xff\xd8\xfffakejpeg"

    def fetch(url, max_bytes):
        if url.endswith("feed.xml"):
            return FEED.read_bytes()
        if url.endswith(".mp3"):
            return audio_bytes
        if url.endswith(".jpg"):
            return cover_bytes
        raise RuntimeError(f"unexpected url {url}")

    cfg = Config()
    jobs_root = tmp_path / "jobs"
    client = TestClient(make_app(_fake_runner, jobs_root, cfg, fetch=fetch))
    return tmp_path, jobs_root, client


def _finish_upload(client):
    r = client.post(
        "/jobs",
        files={"file": ("ep.mp3", b"fake-audio", "audio/mpeg")},
        data={"langs": "en"},
    )
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    state = _wait_done(client, job_id)
    assert state["status"] == "done"
    assert state["publish_state"] == "draft"
    return job_id, state


def test_approve_publish_require_done_409(api):
    _, jobs_root, client = api
    store = JobStore(jobs_root)
    job_id = store.create("ep.mp3")
    store.write(job_id, {
        "status": "running",
        "langs": ["en"],
        "artifacts": {},
        "publish_state": "draft",
    })
    assert client.post(f"/jobs/{job_id}/approve").status_code == 409
    assert client.post(f"/jobs/{job_id}/publish", json={}).status_code == 409


def test_draft_gate_feed_publish_unpublish(api):
    _, _, client = api
    job_id, _ = _finish_upload(client)
    listed = client.get("/jobs", params={"publish_state": "draft"}).json()["jobs"]
    assert any(item["job_id"] == job_id for item in listed)
    feed = client.get("/feeds/en.xml")
    assert feed.status_code == 200
    assert feed.headers["content-type"].startswith("application/rss+xml")
    assert job_id not in feed.text
    r = client.patch(
        f"/jobs/{job_id}/draft",
        json={"en": {"title": "Edited EN", "show_notes": "Notes EN",
                     "chapters": [{"start": 0, "title": "Intro"}]}},
    )
    assert r.status_code == 200
    assert client.post(f"/jobs/{job_id}/approve").status_code == 200
    feed = client.get("/feeds/en.xml")
    assert "Edited EN" not in feed.text
    pub = client.post(
        f"/jobs/{job_id}/publish",
        json={"langs": ["en"], "build_youtube": True, "base_url": "http://testserver"},
    )
    assert pub.status_code == 200
    assert pub.json()["publish_state"] == "published"
    feed = client.get("/feeds/en.xml")
    assert "Edited EN" in feed.text
    assert "Notes EN" in feed.text
    assert "<rss " in feed.text
    # idempotent publish
    again = client.post(f"/jobs/{job_id}/publish", json={"build_youtube": False})
    assert again.status_code == 200
    assert again.json()["publish_state"] == "published"
    # published drafts cannot be edited
    blocked = client.patch(
        f"/jobs/{job_id}/draft", json={"en": {"title": "Nope"}}
    )
    assert blocked.status_code == 409
    pack = client.get(f"/jobs/{job_id}/artifacts/en/youtube_pack")
    assert pack.status_code == 200
    assert pack.content[:2] == b"PK"
    un = client.post(f"/jobs/{job_id}/unpublish")
    assert un.status_code == 200
    assert un.json()["publish_state"] == "unpublished"
    feed = client.get("/feeds/en.xml")
    assert "Edited EN" not in feed.text
    # local artifacts remain downloadable
    audio = client.get(f"/jobs/{job_id}/artifacts/en/audio")
    assert audio.status_code == 200


def test_rss_poll_idempotent_and_source(api):
    _, jobs_root, client = api
    body = {"feed_url": "https://example.com/feed.xml", "langs": ["en"]}
    first = client.post("/rss/poll", json=body)
    assert first.status_code == 200
    created = first.json()["created"]
    assert len(created) == 2
    for job_id in created:
        state = _wait_done(client, job_id)
        assert state["status"] == "done"
        assert state["publish_state"] == "draft"
        assert state["source"]["feed_url"] == "https://example.com/feed.xml"
        assert state["source"]["guid"]
    second = client.post("/rss/poll", json=body)
    assert second.status_code == 200
    assert second.json()["created"] == []
    assert second.json()["skipped"] == 2
    assert len(JobStore(jobs_root).iter_ids()) == 2


def test_rss_poll_rejects_bad_url(api):
    _, _, client = api
    r = client.post("/rss/poll", json={"feed_url": "file:///tmp/feed.xml", "langs": ["en"]})
    assert r.status_code == 422


def test_distribution_path_traversal_404(api):
    _, _, client = api
    job_id, _ = _finish_upload(client)
    for evil in ["../cfg", "..%2Fcfg", "a" * 11 + "/"]:
        assert client.get(f"/jobs/{evil}/draft").status_code == 404
        assert client.patch(f"/jobs/{evil}/draft", json={"en": {"title": "x"}}).status_code == 404
        assert client.post(f"/jobs/{evil}/approve").status_code == 404
        assert client.post(f"/jobs/{evil}/publish", json={}).status_code == 404
        assert client.get(f"/jobs/{evil}/artifacts/en/youtube_pack").status_code == 404
    assert client.get("/feeds/xx.xml").status_code == 404
    assert client.get("/feeds/../en.xml").status_code == 404
    assert client.get(f"/jobs/{job_id}/artifacts/en/youtube-pack").status_code == 404
    assert client.get(f"/jobs/{job_id}/artifacts/xx/youtube_pack").status_code == 404
