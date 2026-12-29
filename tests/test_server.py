"""HTTP API tests: fake runner injected, no real ASR/TTS.

The server layer is exercised end-to-end over HTTP (TestClient):
job lifecycle, artifact download, path traversal, glossary CRUD,
restart recovery, and observable failure.
"""
import time

import pytest

from podtrans.config import Config
from podtrans.server import JobStore, make_app

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient


def _fake_runner(audio_path, langs, job_dir, cfg, fail=False):
    if fail:
        raise RuntimeError("boom")
    artifacts = {}
    for lang in langs:
        d = job_dir / lang
        d.mkdir(parents=True, exist_ok=True)
        files = {
            "audio": f"podcast.{lang}.mp3",
            "srt": f"podcast.{lang}.srt",
            "transcript": f"transcript.{lang}.md",
        }
        (d / files["audio"]).write_bytes(b"MP3" + lang.encode())
        (d / files["srt"]).write_text(f"SRT {lang}", encoding="utf-8")
        (d / files["transcript"]).write_text(f"MD {lang}", encoding="utf-8")
        artifacts[lang] = {k: f"{lang}/{v}" for k, v in files.items()}
    return {"status": "done", "reason": None, "artifacts": artifacts}


@pytest.fixture()
def api(tmp_path):
    cfg = Config()
    cfg.glossary_path = str(tmp_path / "glossary.yaml")
    jobs_root = tmp_path / "jobs"
    runner = _fake_runner
    client = TestClient(make_app(runner, jobs_root, cfg))
    return tmp_path, jobs_root, cfg, runner, client


def _wait_done(client, job_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/jobs/{job_id}")
        assert r.status_code == 200
        if r.json()["status"] in ("done", "failed"):
            return r.json()
        time.sleep(0.05)
    pytest.fail(f"job {job_id} did not finish within {timeout}s")


def test_job_lifecycle_and_artifacts(api):
    _, _, _, _, client = api
    r = client.post(
        "/jobs",
        files={"file": ("ep.mp3", b"fake-audio", "audio/mpeg")},
        data={"langs": "en,es"},
    )
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    state = _wait_done(client, job_id)
    assert state["status"] == "done"
    assert set(state["artifacts"]) == {"en", "es"}
    # artifacts downloadable with exact content
    for lang, kind, expect in [
        ("en", "audio", b"MP3en"),
        ("es", "audio", b"MP3es"),
        ("en", "srt", b"SRT en"),
        ("en", "transcript", b"MD en"),
    ]:
        r = client.get(f"/jobs/{job_id}/artifacts/{lang}/{kind}")
        assert r.status_code == 200
        assert r.content == expect


def test_job_not_found_and_traversal(api):
    _, _, _, _, client = api
    # unknown job ids (any malformed id) -> 404, never filesystem access
    for bad in ["0" * 12, "deadbeef9999"]:
        assert client.get(f"/jobs/{bad}").status_code == 404
        assert client.get(f"/jobs/{bad}/artifacts/en/audio").status_code == 404
    # traversal attempts are rejected by the id/lang/kind allowlists
    for evil in ["../cfg", "..%2Fcfg", "a" * 11 + "/"]:
        assert client.get(f"/jobs/{evil}/artifacts/en/audio").status_code == 404
    assert client.get("/jobs/0123456789ab/artifacts/../en/audio").status_code == 404
    assert client.get("/jobs/0123456789ab/artifacts/en/state.json").status_code == 404
    assert client.get("/jobs/0123456789ab/artifacts/xx/audio").status_code == 404


def test_create_job_validates_langs(api):
    _, _, _, _, client = api
    r = client.post(
        "/jobs", files={"file": ("ep.mp3", b"x", "audio/mpeg")}, data={"langs": ""}
    )
    assert r.status_code == 400
    r = client.post(
        "/jobs", files={"file": ("ep.mp3", b"x", "audio/mpeg")}, data={"langs": "xx"}
    )
    assert r.status_code == 422


def test_runner_failure_is_observable(api):
    _tmp_path, jobs_root, cfg, _, _ = api
    cfg.glossary_path = None  # reset to avoid cross-test coupling

    def failing(audio_path, langs, job_dir, cfg2):
        raise RuntimeError("boom")

    client = TestClient(make_app(failing, jobs_root, cfg))
    r = client.post(
        "/jobs", files={"file": ("ep.mp3", b"x", "audio/mpeg")}, data={"langs": "en"}
    )
    job_id = r.json()["job_id"]
    state = _wait_done(client, job_id)
    assert state["status"] == "failed"
    assert "boom" in state["reason"]


def test_state_survives_restart(api):
    _tmp_path, jobs_root, cfg, runner, client = api
    r = client.post(
        "/jobs", files={"file": ("ep.mp3", b"x", "audio/mpeg")}, data={"langs": "en"}
    )
    job_id = r.json()["job_id"]
    _wait_done(client, job_id)
    # "restart": a fresh app over the same jobs root reads state from disk
    client2 = TestClient(make_app(runner, jobs_root, cfg))
    state = client2.get(f"/jobs/{job_id}").json()
    assert state["status"] == "done"
    assert state["artifacts"]["en"]["audio"] == "en/podcast.en.mp3"


def test_glossary_crud(api):
    _tmp_path, _, _cfg, _, client = api
    assert client.get("/glossary").json() == {}
    r = client.put("/glossary", json={"人工智能": {"en": "AI", "es": "IA"}})
    assert r.status_code == 200
    assert client.get("/glossary").json() == {"人工智能": {"en": "AI", "es": "IA"}}
    # upsert is idempotent and merges per-language
    client.put("/glossary", json={"人工智能": {"fr": "IA"}, "播客": {"en": "podcast"}})
    got = client.get("/glossary").json()
    assert got["人工智能"] == {"en": "AI", "es": "IA", "fr": "IA"}
    assert got["播客"] == {"en": "podcast"}
    # malformed body -> 422
    assert client.put("/glossary", json={"k": "not-a-mapping"}).status_code == 422


def test_glossary_unconfigured_conflict(api):
    _tmp_path, jobs_root, _, _, _ = api
    cfg = Config()  # no glossary_path
    client = TestClient(make_app(_fake_runner, jobs_root, cfg))
    assert client.put("/glossary", json={"x": {"en": "y"}}).status_code == 409


def test_jobstore_roundtrip(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job_id = store.create("ep.mp3")
    assert store.read(job_id)["status"] == "queued"
    store.write(job_id, {"status": "done", "reason": None, "artifacts": {}})
    assert store.read(job_id)["status"] == "done"
    assert store.read("0" * 12) is None


# -- hardening regressions --------------------------------------------------
def test_oversized_upload_rejected(api, monkeypatch):
    _, jobs_root, _, _, client = api
    monkeypatch.setattr("podtrans.server.MAX_UPLOAD_BYTES", 100)
    r = client.post(
        "/jobs",
        files={"file": ("ep.mp3", b"x" * 300, "audio/mpeg")},
        data={"langs": "en"},
    )
    assert r.status_code == 413
    # no leftover job dir for the rejected upload
    assert list(jobs_root.iterdir()) == []


def test_window_param_validation(api):
    _, _, _, _, client = api
    for data in [
        {"langs": "en", "window_sec": "-5"},
        {"langs": "en", "window_sec": "0"},
        {"langs": "en", "window_overlap_sec": "-1"},
        {"langs": "en", "window_sec": "10", "window_overlap_sec": "10"},
        {"langs": "en", "window_sec": "10", "window_overlap_sec": "12"},
    ]:
        r = client.post("/jobs", files={"file": ("e.mp3", b"x", "audio/mpeg")}, data=data)
        assert r.status_code == 422, data


def test_glossary_size_limits(api, monkeypatch):
    _, _, _, _, client = api
    monkeypatch.setattr("podtrans.server.MAX_GLOSS_LEN", 10)
    r = client.put("/glossary", json={"人工智能": {"en": "A" * 11}})
    assert r.status_code == 422
    monkeypatch.setattr("podtrans.server.MAX_TERM_LEN", 3)
    r = client.put("/glossary", json={"waytoolong": {"en": "x"}})
    assert r.status_code == 422


def test_artifact_path_stays_inside_job_dir(tmp_path, api):
    _, jobs_root, _, _, client = api
    secret = tmp_path / "secret.txt"
    secret.write_text("do not serve", encoding="utf-8")
    # create the job directly: POST would race with the async worker,
    # which overwrites state.json before we can poison it
    store = JobStore(jobs_root)
    job_id = store.create("ep.mp3")
    store.write(job_id, {
        "status": "done", "reason": None,
        "artifacts": {"en": {"audio": "../../secret.txt"}},
    })
    r = client.get(f"/jobs/{job_id}/artifacts/en/audio")
    assert r.status_code == 404


def test_concurrent_jobs_get_isolated_cfg(api):
    _, jobs_root, cfg, _, _ = api
    seen = []

    def recording_runner(audio_path, langs, job_dir, job_cfg):
        seen.append((job_cfg.window_sec, job_cfg.window_force))
        return {"status": "done", "reason": None, "artifacts": {}}

    client = TestClient(make_app(recording_runner, jobs_root, cfg))
    for ws in ("60", "120"):
        r = client.post(
            "/jobs",
            files={"file": ("ep.mp3", b"x", "audio/mpeg")},
            data={"langs": "en", "window_sec": ws},
        )
        assert r.status_code == 202
        _wait_done(client, r.json()["job_id"])
    assert sorted(ws for ws, _ in seen) == [60.0, 120.0]
    assert all(force for _, force in seen)
    assert cfg.window_sec == 600.0, "shared config must stay untouched"


def test_empty_upload_rejected(api):
    _, jobs_root, _, _, client = api
    r = client.post(
        "/jobs",
        files={"file": ("ep.mp3", b"", "audio/mpeg")},
        data={"langs": "en"},
    )
    assert r.status_code == 400
    assert list(jobs_root.iterdir()) == []


def test_zero_overlap_accepted(api):
    _, _, _, _, client = api
    r = client.post(
        "/jobs",
        files={"file": ("ep.mp3", b"x", "audio/mpeg")},
        data={"langs": "en", "window_sec": "10", "window_overlap_sec": "0"},
    )
    assert r.status_code == 202
    _wait_done(client, r.json()["job_id"])


def test_interrupted_job_recovers_when_upload_survives(tmp_path):
    jobs_root = tmp_path / "jobs"
    store = JobStore(jobs_root)
    job_id = store.create("ep.mp3")
    (jobs_root / job_id / "input.bin").write_bytes(b"fake-audio")
    store.write(job_id, {
        "status": "running",
        "source_name": "ep.mp3",
        "reason": None,
        "artifacts": {},
        "langs": ["en"],
    })
    cfg = Config()
    client = TestClient(make_app(_fake_runner, jobs_root, cfg))
    state = _wait_done(client, job_id)
    assert state["status"] == "done"
    assert "en" in state["artifacts"]


def test_interrupted_job_fails_without_upload(tmp_path):
    jobs_root = tmp_path / "jobs"
    store = JobStore(jobs_root)
    job_id = store.create("ep.mp3")
    store.write(job_id, {
        "status": "running",
        "source_name": "ep.mp3",
        "reason": None,
        "artifacts": {},
        "langs": ["en"],
    })
    cfg = Config()
    client = TestClient(make_app(_fake_runner, jobs_root, cfg))
    state = client.get(f"/jobs/{job_id}").json()
    assert state["status"] == "failed"
    assert "restart" in (state.get("reason") or "")
