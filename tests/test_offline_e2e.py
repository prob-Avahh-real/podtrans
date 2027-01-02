"""Offline end-to-end suite: mocked ASR/LLM/TTS, real ffmpeg assembly.

Runs in CI with no API key and no network. Covers the deterministic pipeline,
agent mode (including degraded fallback), long-audio windowing, cache
hit/miss, and the HTTP /jobs lifecycle plus path-traversal rejection.
"""
from __future__ import annotations

import shutil
import time
from pathlib import Path

import pytest

from podtrans.agent import loop as agent_loop
from podtrans.agent.brain import BrainError, ChatResponse, ToolCall
from podtrans.config import Config
from podtrans.core.audio import probe_duration
from podtrans.core.srt import parse_srt
from podtrans.pipeline import Pipeline
from tests.offline_fakes import (
    FakeAsr,
    FakeTranslate,
    FakeTts,
    install_fakes,
    make_silence_mp3,
)

pytestmark = [
    pytest.mark.offline_e2e,
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required"),
]


def _cfg(tmp_path, langs=("en",)) -> Config:
    cfg = Config()
    cfg.with_langs(list(langs))
    cfg.cache_dir = str(tmp_path / "cache")
    cfg.cache_enabled = True
    cfg.window_auto_min_sec = 3600.0
    return cfg


def _assert_artifacts(art_audio: str, art_srt: str, art_transcript: str) -> None:
    for path in (art_audio, art_srt, art_transcript):
        assert Path(path).is_file() and Path(path).stat().st_size > 0, path
    assert probe_duration(art_audio) > 0.5
    cues = parse_srt(art_srt)
    assert cues
    starts = [c.start for c in cues]
    assert starts == sorted(starts)


class ScriptedBrain:
    """Walks the agent workflow with empty-optional args where possible."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.real_turns = 0

    def chat(self, messages, tools=None):
        if messages == [{"role": "user", "content": "ping"}]:
            return ChatResponse(content="pong")
        self.real_turns += 1
        seq = [
            ("inspect_audio", {}),
            ("transcribe", {}),
            ("translate_chunk", {}),
            ("synthesize", {}),
            ("assemble", {}),
            ("verify", {}),
        ]
        if self.real_turns <= len(seq):
            name, args = seq[self.real_turns - 1]
            return ChatResponse(
                content="",
                tool_calls=[ToolCall(id=f"c{self.real_turns}", name=name, arguments=args)],
            )
        return ChatResponse(
            content="",
            tool_calls=[ToolCall(id="final", name="finalize", arguments={"summary": "done"})],
        )


def test_pipeline_normal_flow(tmp_path, monkeypatch):
    install_fakes(monkeypatch)
    audio = make_silence_mp3(str(tmp_path / "in.mp3"), 6.0)
    cfg = _cfg(tmp_path, langs=("en", "es"))
    result = Pipeline(cfg, str(tmp_path / "work")).run(audio, cfg.langs)
    assert result.ok, result.reason
    for code in ("en", "es"):
        art = result.artifacts[code]
        _assert_artifacts(art.audio, art.srt, art.transcript)
        assert f"[{code}]" in Path(art.transcript).read_text(encoding="utf-8")


def test_agent_normal_flow(tmp_path, monkeypatch):
    install_fakes(monkeypatch)
    monkeypatch.setattr(agent_loop, "Brain", ScriptedBrain)
    import podtrans.agent.tools as tools_mod

    asr, translate, tts = FakeAsr(), FakeTranslate(), FakeTts()
    monkeypatch.setattr(tools_mod.registry, "create_asr", lambda kind, cfg: asr)
    monkeypatch.setattr(tools_mod.registry, "create_translate", lambda kind, cfg: translate)
    monkeypatch.setattr(tools_mod.registry, "create_tts", lambda kind, cfg: tts)

    audio = make_silence_mp3(str(tmp_path / "in.mp3"), 6.0)
    cfg = _cfg(tmp_path)
    result = agent_loop.run_agent(cfg, audio, cfg.langs, str(tmp_path / "work"))
    assert result.ok, (result.reason, result.steps)
    assert result.degraded is False
    tools_used = [s["tool"] for s in result.steps]
    assert tools_used == [
        "inspect_audio", "transcribe", "translate_chunk",
        "synthesize", "assemble", "verify", "finalize",
    ]
    art = result.artifacts["en"]
    _assert_artifacts(art["audio"], art["srt"], art["transcript"])
    assert result.verify["ok"]


def test_agent_degrades_on_llm_failure(tmp_path, monkeypatch):
    install_fakes(monkeypatch)

    class DeadBrain:
        def __init__(self, cfg):
            pass

        def chat(self, messages, tools=None):
            raise BrainError("no network")

    monkeypatch.setattr(agent_loop, "Brain", DeadBrain)
    audio = make_silence_mp3(str(tmp_path / "in.mp3"), 6.0)
    cfg = _cfg(tmp_path)
    result = agent_loop.run_agent(cfg, audio, cfg.langs, str(tmp_path / "work"))
    assert result.degraded is True
    assert "brain unavailable" in result.reason
    assert result.ok, result.reason
    art = result.artifacts["en"]
    _assert_artifacts(art["audio"], art["srt"], art["transcript"])


def test_agent_degrades_on_long_audio_windowing(tmp_path, monkeypatch):
    install_fakes(monkeypatch)

    class UnusedBrain:
        def __init__(self, cfg):
            pass

        def chat(self, messages, tools=None):
            raise AssertionError("brain must not run for long inputs")

    monkeypatch.setattr(agent_loop, "Brain", UnusedBrain)
    audio = make_silence_mp3(str(tmp_path / "long.mp3"), 12.0)
    cfg = _cfg(tmp_path)
    cfg.window_auto_min_sec = 5.0
    cfg.window_sec = 5.0
    cfg.window_overlap_sec = 1.0
    result = agent_loop.run_agent(cfg, audio, cfg.langs, str(tmp_path / "work"))
    assert result.degraded is True
    assert "window_auto_min_sec" in result.reason
    assert result.ok, result.reason
    art = result.artifacts["en"]
    _assert_artifacts(art["audio"], art["srt"], art["transcript"])
    # windowed output stays aligned to the source (no 1s single-pass tail)
    assert probe_duration(art["audio"]) == pytest.approx(
        probe_duration(audio), abs=0.6
    )


def test_pipeline_windowed_long_audio(tmp_path, monkeypatch):
    install_fakes(monkeypatch)
    audio = make_silence_mp3(str(tmp_path / "long.mp3"), 12.0)
    cfg = _cfg(tmp_path)
    cfg.window_force = True
    cfg.window_sec = 5.0
    cfg.window_overlap_sec = 1.0
    result = Pipeline(cfg, str(tmp_path / "work")).run(audio, cfg.langs)
    assert result.ok, result.reason
    assert any(s.data.get("step") == "windowed" for s in result.steps)
    art = result.artifacts["en"]
    _assert_artifacts(art.audio, art.srt, art.transcript)


def test_cache_miss_then_hit(tmp_path, monkeypatch):
    _, translate, tts = install_fakes(monkeypatch)
    audio = make_silence_mp3(str(tmp_path / "in.mp3"), 6.0)
    cfg = _cfg(tmp_path)
    first = Pipeline(cfg, str(tmp_path / "w1")).run(audio, cfg.langs)
    assert first.ok, first.reason
    assert translate.calls >= 1
    assert tts.calls >= 1
    miss_step = next(s for s in first.steps if str(s.data.get("step", "")).startswith("translate"))
    assert miss_step.data["misses"] >= 1
    assert miss_step.data["hits"] == 0

    calls_after_first = (translate.calls, tts.calls)
    second = Pipeline(_cfg(tmp_path), str(tmp_path / "w2")).run(audio, _cfg(tmp_path).langs)
    assert second.ok, second.reason
    assert (translate.calls, tts.calls) == calls_after_first
    hit_step = next(s for s in second.steps if str(s.data.get("step", "")).startswith("translate"))
    assert hit_step.data["hits"] >= 1
    assert hit_step.data["misses"] == 0


def _wait_done(client, job_id, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/jobs/{job_id}")
        assert r.status_code == 200
        if r.json()["status"] in ("done", "failed"):
            return r.json()
        time.sleep(0.05)
    pytest.fail(f"job {job_id} did not finish within {timeout}s")


def test_http_jobs_lifecycle_and_path_traversal(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from podtrans.server import make_app, run_job

    install_fakes(monkeypatch)
    audio = make_silence_mp3(str(tmp_path / "in.mp3"), 6.0)
    cfg = _cfg(tmp_path)
    jobs_root = tmp_path / "jobs"
    client = TestClient(make_app(run_job, jobs_root, cfg))

    with open(audio, "rb") as fh:
        r = client.post(
            "/jobs",
            files={"file": ("ep.mp3", fh, "audio/mpeg")},
            data={"langs": "en"},
        )
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    state = _wait_done(client, job_id)
    assert state["status"] == "done", state
    for kind in ("audio", "srt", "transcript"):
        dl = client.get(f"/jobs/{job_id}/artifacts/en/{kind}")
        assert dl.status_code == 200
        assert dl.content

    for evil in ["../cfg", "..%2Fcfg", "a" * 11 + "/"]:
        assert client.get(f"/jobs/{evil}/artifacts/en/audio").status_code == 404
    assert client.get(f"/jobs/{job_id}/artifacts/../en/audio").status_code == 404
    assert client.get(f"/jobs/{job_id}/artifacts/en/state.json").status_code == 404
    assert client.get("/jobs/0123456789ab/artifacts/en/audio").status_code == 404

    # poisoned state.json must not escape the job directory
    secret = tmp_path / "secret.txt"
    secret.write_text("do not serve", encoding="utf-8")
    from podtrans.server import JobStore

    store = JobStore(jobs_root)
    poisoned = store.create("ep.mp3")
    store.write(poisoned, {
        "status": "done",
        "reason": None,
        "artifacts": {"en": {"audio": "../../secret.txt"}},
        "langs": ["en"],
    })
    leak = client.get(f"/jobs/{poisoned}/artifacts/en/audio")
    assert leak.status_code == 404
    assert b"do not serve" not in leak.content


def test_rss_publish_gate_and_youtube_pack(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from podtrans.server import make_app, run_job

    install_fakes(monkeypatch)
    audio = make_silence_mp3(str(tmp_path / "in.mp3"), 4.0)
    audio_bytes = Path(audio).read_bytes()
    feed_xml = (Path(__file__).parent / "fixtures" / "sample_feed.xml").read_bytes()

    def fetch(url, max_bytes):
        if url.endswith("feed.xml"):
            return feed_xml
        if url.endswith(".mp3"):
            return audio_bytes
        return b""

    cfg = _cfg(tmp_path)
    jobs_root = tmp_path / "jobs"
    client = TestClient(make_app(run_job, jobs_root, cfg, fetch=fetch))
    first = client.post(
        "/rss/poll",
        json={"feed_url": "https://example.com/feed.xml", "langs": ["en"]},
    )
    assert first.status_code == 200
    created = first.json()["created"]
    assert created
    job_id = created[0]
    state = _wait_done(client, job_id)
    assert state["status"] == "done", state
    assert state["publish_state"] == "draft"
    feed = client.get("/feeds/en.xml")
    assert feed.status_code == 200
    assert state["source"]["episode_title"] not in feed.text or "<item>" not in feed.text
    client.patch(
        f"/jobs/{job_id}/draft",
        json={"en": {"title": "E2E Title", "show_notes": "E2E notes"}},
    )
    pub = client.post(
        f"/jobs/{job_id}/publish",
        json={"langs": ["en"], "build_youtube": True, "base_url": "http://testserver"},
    )
    assert pub.status_code == 200, pub.text
    feed = client.get("/feeds/en.xml")
    assert "E2E Title" in feed.text
    assert "E2E notes" in feed.text
    pack = client.get(f"/jobs/{job_id}/artifacts/en/youtube_pack")
    assert pack.status_code == 200
    second = client.post(
        "/rss/poll",
        json={"feed_url": "https://example.com/feed.xml", "langs": ["en"]},
    )
    assert second.json()["created"] == []
    client.post(f"/jobs/{job_id}/unpublish")
    feed = client.get("/feeds/en.xml")
    assert "E2E Title" not in feed.text
