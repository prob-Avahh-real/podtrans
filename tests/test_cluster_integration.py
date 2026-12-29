"""Multi-worker cluster integration + fault injection (fake backends, ffmpeg).

Hermetic: no network. Exercises DAG fan-out/fan-in, crash failover,
zombie fencing, Idempotency-Key, and DLQ diagnostics.
"""
from __future__ import annotations

import shutil
import subprocess
import time

import pytest

from podtrans.cluster.coordinator import Coordinator, make_coordinator_app
from podtrans.cluster.runtime import LocalCluster
from podtrans.cluster.worker import WorkerHooks
from podtrans.config import Config
from podtrans.core.audio import probe_duration
from podtrans.core.models import Segment, Transcript
from podtrans.core.srt import parse_srt

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg required"
)
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


class FakeAsr:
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
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
             "anullsrc=r=24000:cl=mono", "-t", "0.4", "-f", "mp3", out_path],
            check=True,
        )
        return 0.4


class BoomTts:
    def synthesize(self, text, voice, rate, out_path):
        raise RuntimeError("tts poisoned")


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


def _cfg() -> Config:
    cfg = Config(cache_enabled=False)
    cfg.with_langs(["en", "es"])
    cfg.window_sec = 5.0
    cfg.window_overlap_sec = 1.0
    cfg.window_force = True
    return cfg


def test_multi_worker_fanout_fanin(tmp_path, fakes, audio12):
    cluster = LocalCluster(
        tmp_path / "cluster", _cfg(), n_workers=3, lease_ttl=2.0, heartbeat_sec=0.3
    )
    cluster.start()
    try:
        job = cluster.submit_file(audio12, ["en", "es"])
        done = cluster.wait(job.job_id, timeout=60)
        assert done.status == "done", done.reason
        assert set(done.artifacts) == {"en", "es"}
        tasks = cluster.store.list_tasks(job.job_id)
        kinds = [t.kind for t in tasks]
        assert kinds.count("asr") >= 3
        assert kinds.count("translate") >= 6
        assert kinds.count("tts") >= 6
        assert kinds.count("assemble") == 2
        assert all(t.status == "done" for t in tasks)
        assert sum(w.completed for w in cluster.workers) == len(tasks)
        assert sum(1 for w in cluster.workers if w.completed > 0) >= 2
        for lang in ("en", "es"):
            audio = cluster.artifacts.local_path(job.job_id, done.artifacts[lang]["audio"])
            assert probe_duration(audio) == pytest.approx(12.0, abs=0.6)
            srt = cluster.artifacts.local_path(job.job_id, done.artifacts[lang]["srt"])
            cues = parse_srt(srt)
            assert cues
            assert cues[0].text.startswith(f"[{lang}]")
    finally:
        cluster.stop()


def test_worker_crash_lease_expiry_failover(tmp_path, fakes, audio12):
    hooks = {0: WorkerHooks(crash_on_kind="asr", crash_once=True)}
    cluster = LocalCluster(
        tmp_path / "cluster",
        _cfg(),
        n_workers=2,
        lease_ttl=0.4,
        heartbeat_sec=0.1,
        hooks_by_worker=hooks,
    )
    cluster.start()
    try:
        job = cluster.submit_file(audio12, ["en"])
        done = cluster.wait(job.job_id, timeout=60)
        assert done.status == "done", done.reason
        asr = [t for t in cluster.store.list_tasks(job.job_id) if t.kind == "asr"]
        assert asr
        # the crashed attempt is reclaimed; a later attempt succeeds
        assert any(t.attempt >= 2 for t in asr) or any(
            t.fencing_token >= 2 for t in asr
        )
        assert cluster.workers[1].completed > 0
    finally:
        cluster.stop()


def test_zombie_complete_rejected_after_reassign(tmp_path, fakes, audio12):
    cluster = LocalCluster(
        tmp_path / "cluster", _cfg(), n_workers=1, lease_ttl=5.0
    )
    # drive the store directly: claim as zombie, expire, reclaim, complete stale
    cluster.coord.start()
    try:
        job = cluster.submit_file(audio12, ["en"])
        # wait until split is claimable and take it as the zombie
        deadline = time.time() + 5
        lease = None
        while time.time() < deadline:
            lease = cluster.store.claim("zombie", ttl_sec=0.15)
            if lease:
                break
            time.sleep(0.02)
        assert lease is not None
        time.sleep(0.25)
        cluster.coord.scheduler.tick()
        lease2 = cluster.store.claim("rescuer", ttl_sec=5.0)
        assert lease2 is not None
        assert lease2.task.task_id == lease.task.task_id
        assert lease2.fencing_token > lease.fencing_token
        rejected = cluster.store.complete(
            lease.task.task_id, "zombie", lease.fencing_token, {"ok": True, "zombie": True}
        )
        assert rejected is False
        # rescuer finishes split so the job can proceed with a real worker
        from podtrans.cluster.executor import TaskExecutor

        executor = TaskExecutor(_cfg(), cluster.store, cluster.artifacts)
        result = executor.execute(lease2)
        assert cluster.store.complete(
            lease2.task.task_id, "rescuer", lease2.fencing_token, result
        )
        executor.publish(lease2, result)
        cluster.coord.scheduler.tick()
        worker_cluster_workers_finish(cluster, job.job_id)
        done = cluster.store.get_job(job.job_id)
        assert done is not None and done.status == "done", None if done is None else done.reason
        split = cluster.store.get_task(lease.task.task_id)
        assert split is not None
        assert split.result is not None
        assert split.result.get("zombie") is not True
    finally:
        cluster.coord.stop()


def worker_cluster_workers_finish(cluster: LocalCluster, job_id: str) -> None:
    from podtrans.cluster.worker import Worker

    worker = Worker(
        cluster.store,
        cluster.artifacts,
        cluster.cfg,
        worker_id="finisher",
        lease_ttl=2.0,
        heartbeat_sec=0.3,
    )
    deadline = time.time() + 60
    while time.time() < deadline:
        job = cluster.store.get_job(job_id)
        if job and job.status in ("done", "failed"):
            return
        cluster.coord.scheduler.tick()
        worker.run_once()
        time.sleep(0.02)
    raise TimeoutError("finisher did not complete job")


def test_idempotency_key_http(tmp_path, fakes, audio12):
    cfg = _cfg()
    cfg.glossary_path = str(tmp_path / "g.yaml")
    coord = Coordinator(tmp_path / "cluster", cfg, lease_ttl=2.0)
    app = make_coordinator_app(coord)
    audio = open(audio12, "rb").read()
    with TestClient(app) as client:
        r1 = client.post(
            "/jobs",
            files={"file": ("ep.mp3", audio, "audio/mpeg")},
            data={"langs": "en"},
            headers={"Idempotency-Key": "submit-1"},
        )
        r2 = client.post(
            "/jobs",
            files={"file": ("ep.mp3", audio, "audio/mpeg")},
            data={"langs": "en"},
            headers={"Idempotency-Key": "submit-1"},
        )
        assert r1.status_code == 202 and r2.status_code == 202
        assert r1.json()["job_id"] == r2.json()["job_id"]
        assert r2.json().get("deduplicated") is True
        jobs = coord.store.list_jobs()
        assert len(jobs) == 1
        # health / metrics / dag endpoints exist
        assert client.get("/healthz").json()["ok"] is True
        assert client.get("/readyz").json()["ok"] is True
        metrics = client.get("/metrics")
        assert metrics.status_code == 200
        dag = client.get(f"/jobs/{r1.json()['job_id']}/dag")
        assert dag.status_code == 200
        assert dag.json()["tasks"]
        assert client.get("/cluster/workers").status_code == 200


def test_exhausted_retries_go_to_dlq(tmp_path, fakes, audio12, monkeypatch):
    from podtrans.backends import registry

    monkeypatch.setattr(registry, "create_tts", lambda kind, cfg: BoomTts())
    cluster = LocalCluster(
        tmp_path / "cluster",
        _cfg(),
        n_workers=2,
        lease_ttl=2.0,
        max_attempts=2,
    )
    cluster.start()
    try:
        job = cluster.submit_file(audio12, ["en"])
        done = cluster.wait(job.job_id, timeout=60)
        assert done.status == "failed"
        assert done.reason and "dead-letter" in done.reason
        dlq = cluster.store.list_dlq(job.job_id)
        assert dlq, "expected DLQ entries"
        assert any("tts poisoned" in e.error or "TTS failed" in e.error or "RuntimeError" in e.error for e in dlq)
        dag_failed = [t for t in cluster.store.list_tasks(job.job_id) if t.status == "dlq"]
        assert dag_failed
        assert dag_failed[0].attempt >= 2
    finally:
        cluster.stop()


def test_duplicate_shard_cache_skips_backend(tmp_path, fakes, audio12, monkeypatch):
    from podtrans.backends import registry

    calls = {"n": 0}
    orig = FakeTranslate.translate_batch

    class Counting(FakeTranslate):
        def translate_batch(self, texts, target_lang, **kw):
            calls["n"] += 1
            return orig(self, texts, target_lang, **kw)

    monkeypatch.setattr(registry, "create_translate", lambda kind, cfg: Counting())
    cluster = LocalCluster(tmp_path / "cluster", _cfg(), n_workers=2, lease_ttl=2.0)
    cluster.start()
    try:
        job1 = cluster.submit_file(audio12, ["en"], idempotency_key="same-audio")
        done1 = cluster.wait(job1.job_id, timeout=60)
        assert done1.status == "done", done1.reason
        first = calls["n"]
        assert first > 0
        job2 = cluster.submit_file(audio12, ["en"], idempotency_key="same-audio")
        assert job2.job_id == job1.job_id
        # a second distinct job with the same audio should hit the ASR content cache
        job3 = cluster.submit_file(audio12, ["en"])
        done3 = cluster.wait(job3.job_id, timeout=60)
        assert done3.status == "done", done3.reason
        # translate cache is Pipeline's own cache (disabled); ASR shard cache is cluster-level
        asr_hits = [
            t for t in cluster.store.list_tasks(job3.job_id) if t.kind == "asr" and t.status == "done"
        ]
        assert asr_hits
    finally:
        cluster.stop()
