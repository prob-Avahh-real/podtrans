"""Coordinator: HTTP API, DAG scheduler, lease/heartbeat manager.

Public endpoints stay compatible with `podtrans serve` (POST /jobs,
GET /jobs/{id}, artifacts, glossary) and add cluster inspection,
health, metrics, DAG dump, and Idempotency-Key.
"""
import re
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from podtrans.cluster.artifacts import LocalArtifactStore
from podtrans.cluster.dag import initial_tasks
from podtrans.cluster.obs import METRICS, log_event
from podtrans.cluster.retry import backoff_seconds
from podtrans.cluster.scheduler import Scheduler
from podtrans.cluster.sqlite_store import SqliteClusterStore
from podtrans.cluster.types import (
    DEFAULT_LEASE_TTL_SEC,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_SCHEDULER_TICK_SEC,
    WORKER_STALE_SEC,
    Job,
)
from podtrans.config import LANG_NAMES, Config
from podtrans.server import (
    ARTIFACT_KINDS,
    JOB_ID_RE,
    MAX_GLOSS_LEN,
    MAX_GLOSSARY_TERMS,
    MAX_TERM_LEN,
    MAX_UPLOAD_BYTES,
)

IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Coordinator:
    def __init__(
        self,
        cluster_dir: str | Path,
        cfg: Config,
        lease_ttl: float = DEFAULT_LEASE_TTL_SEC,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        tick_sec: float = DEFAULT_SCHEDULER_TICK_SEC,
        cluster_token: str = "",
    ):
        self.cluster_dir = Path(cluster_dir)
        self.cluster_dir.mkdir(parents=True, exist_ok=True)
        self.cfg = cfg
        self.lease_ttl = lease_ttl
        self.max_attempts = max_attempts
        self.tick_sec = tick_sec
        self.cluster_token = cluster_token
        self.store = SqliteClusterStore(self.cluster_dir / "cluster.db")
        self.artifacts = LocalArtifactStore(self.cluster_dir / "jobs")
        self.scheduler = Scheduler(self.store, max_attempts=max_attempts)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.ready = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
        self._thread.start()
        self.ready = True
        log_event("info", "coordinator started", cluster_dir=str(self.cluster_dir))

    def stop(self) -> None:
        self.ready = False
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.scheduler.tick()
            except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
                log_event("error", "scheduler tick failed", reason=str(e))
            self._stop.wait(self.tick_sec)

    def submit(
        self,
        source_name: str,
        audio_bytes: bytes,
        langs: list[str],
        spec: dict[str, Any],
        idempotency_key: str | None = None,
    ) -> tuple[Job, bool]:
        """Return (job, deduplicated)."""
        if idempotency_key:
            existing_id = self.store.lookup_idempotency(idempotency_key)
            if existing_id:
                job = self.store.get_job(existing_id)
                if job:
                    return job, True
        job_id = uuid.uuid4().hex[:12]
        job = Job(
            job_id=job_id,
            status="queued",
            source_name=source_name,
            langs=langs,
            spec=spec,
            created_at=_now_iso(),
            idempotency_key=idempotency_key,
        )
        stored = self.store.create_job(job, initial_tasks(job_id, spec, self.max_attempts))
        if stored.job_id != job_id:
            return stored, True
        self.artifacts.put_bytes(job_id, "input.bin", audio_bytes)
        METRICS.inc("podtrans_jobs_submitted_total")
        log_event("info", "job submitted", job_id=job_id, langs=",".join(langs))
        return stored, False

    def check_token(self, header: str | None) -> bool:
        if not self.cluster_token:
            return True
        return header == self.cluster_token


def make_coordinator_app(coord: Coordinator):
    from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
    from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

    from contextlib import asynccontextmanager

    allowed_langs = set(LANG_NAMES)

    @asynccontextmanager
    async def lifespan(_app):
        coord.start()
        try:
            yield
        finally:
            coord.stop()

    app = FastAPI(title="podtrans-coordinator", version="0.2.0", lifespan=lifespan)

    def _internal(request: Request) -> None:
        token = request.headers.get("X-Cluster-Token")
        if not coord.check_token(token):
            raise HTTPException(401, "invalid cluster token")

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "role": "coordinator"}

    @app.get("/readyz")
    async def readyz():
        if not coord.ready:
            raise HTTPException(503, "scheduler not ready")
        return {"ok": True}

    @app.get("/metrics")
    async def metrics():
        workers = coord.store.list_workers(WORKER_STALE_SEC)
        METRICS.set("podtrans_workers_alive", float(sum(1 for w in workers if w.status == "alive")))
        return PlainTextResponse(METRICS.render(), media_type="text/plain; version=0.0.4")

    @app.get("/cluster/workers")
    async def cluster_workers():
        workers = coord.store.list_workers(WORKER_STALE_SEC)
        return {
            "workers": [
                {
                    "worker_id": w.worker_id,
                    "status": w.status,
                    "last_heartbeat": w.last_heartbeat,
                    "meta": w.meta,
                }
                for w in workers
            ]
        }

    @app.post("/jobs")
    async def create_job(
        file: UploadFile = File(...),  # noqa: B008 — FastAPI dependency idiom
        langs: str = Form(default=""),
        window_sec: float | None = Form(default=None),
        window_overlap_sec: float | None = Form(default=None),
        idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        codes = [c.strip() for c in langs.split(",") if c.strip()]
        if not codes:
            raise HTTPException(400, "langs: at least one language code required")
        bad = [c for c in codes if c not in allowed_langs]
        if bad:
            raise HTTPException(422, f"unsupported language(s): {', '.join(bad)}")
        if window_sec is not None and window_sec <= 0:
            raise HTTPException(422, "window_sec must be > 0")
        if window_overlap_sec is not None and window_overlap_sec <= 0:
            raise HTTPException(422, "window_overlap_sec must be > 0")
        if (
            window_sec is not None
            and window_overlap_sec is not None
            and window_overlap_sec >= window_sec
        ):
            raise HTTPException(422, "window_overlap_sec must be < window_sec")
        if idempotency_key_header and not IDEMPOTENCY_RE.match(idempotency_key_header):
            raise HTTPException(422, "invalid Idempotency-Key")

        chunks: list[bytes] = []
        total = 0
        while chunk := await file.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_UPLOAD_BYTES:
                raise HTTPException(413, f"upload exceeds {MAX_UPLOAD_BYTES} bytes")
            chunks.append(chunk)
        audio = b"".join(chunks)
        spec = {
            "window_sec": window_sec if window_sec is not None else coord.cfg.window_sec,
            "window_overlap_sec": (
                window_overlap_sec
                if window_overlap_sec is not None
                else coord.cfg.window_overlap_sec
            ),
            "window_force": window_sec is not None or coord.cfg.window_force,
            "window_auto_min_sec": coord.cfg.window_auto_min_sec,
            "sample_rate": coord.cfg.sample_rate,
            "asr_backend": coord.cfg.asr_backend,
            "translate_backend": coord.cfg.translate_backend,
            "tts_backend": coord.cfg.tts_backend,
            "max_chunk_chars": coord.cfg.max_chunk_chars,
        }
        job, deduped = coord.submit(
            file.filename or "audio.bin",
            audio,
            codes,
            spec,
            idempotency_key=idempotency_key_header,
        )
        body = {"job_id": job.job_id, "status": job.status}
        if deduped:
            body["deduplicated"] = True
        return JSONResponse(body, status_code=202)

    @app.get("/jobs/{job_id}")
    async def job_status(job_id: str):
        if not JOB_ID_RE.match(job_id):
            raise HTTPException(404, "job not found")
        job = coord.store.get_job(job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        return job.to_state()

    @app.get("/jobs/{job_id}/dag")
    async def job_dag(job_id: str):
        if not JOB_ID_RE.match(job_id):
            raise HTTPException(404, "job not found")
        job = coord.store.get_job(job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        tasks = coord.store.list_tasks(job_id)
        dlq = coord.store.list_dlq(job_id)
        return {
            "job_id": job_id,
            "status": job.status,
            "reason": job.reason,
            "tasks": [t.to_dict() for t in tasks],
            "dlq": [
                {
                    "task_id": e.task_id,
                    "kind": e.kind,
                    "shard": e.shard,
                    "attempts": e.attempts,
                    "error": e.error,
                    "created_at": e.created_at,
                }
                for e in dlq
            ],
        }

    @app.get("/jobs/{job_id}/artifacts/{lang}/{kind}")
    async def job_artifact(job_id: str, lang: str, kind: str):
        if not JOB_ID_RE.match(job_id):
            raise HTTPException(404, "job not found")
        if lang not in allowed_langs or kind not in ARTIFACT_KINDS:
            raise HTTPException(404, "artifact not found")
        job = coord.store.get_job(job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        rel = (job.artifacts or {}).get(lang, {}).get(kind)
        if not rel:
            raise HTTPException(404, "artifact not found")
        job_dir = Path(coord.artifacts.job_dir(job_id)).resolve()
        path = (job_dir / rel).resolve()
        if not path.is_relative_to(job_dir) or not path.is_file():
            raise HTTPException(404, "artifact not found")
        return FileResponse(str(path), filename=path.name)

    @app.get("/glossary")
    async def get_glossary():
        return coord.cfg.glossary()

    @app.put("/glossary")
    async def put_glossary(body: dict):
        if not isinstance(body, dict):
            raise HTTPException(422, "body must be {term: {lang: translation}}")
        if len(body) > MAX_GLOSSARY_TERMS:
            raise HTTPException(422, f"too many terms (max {MAX_GLOSSARY_TERMS})")
        data = coord.cfg.glossary()
        for raw_term, per_lang in body.items():
            if (
                not isinstance(raw_term, str)
                or not raw_term.strip()
                or len(raw_term) > MAX_TERM_LEN
            ):
                raise HTTPException(422, f"invalid term {raw_term!r}")
            if not isinstance(per_lang, dict):
                raise HTTPException(422, f"term {raw_term!r}: value must be a mapping")
            clean = {}
            for k, v in per_lang.items():
                if not isinstance(k, str) or len(str(v)) > MAX_GLOSS_LEN:
                    raise HTTPException(422, f"term {raw_term!r}: invalid translation")
                clean[str(k)] = str(v)
            data.setdefault(raw_term.strip(), {}).update(clean)
        try:
            coord.cfg.save_glossary(data)
        except ValueError as e:
            raise HTTPException(409, str(e))
        return data

    # -- internal worker protocol ----------------------------------------
    @app.post("/internal/workers/register")
    async def register_worker(request: Request, body: dict):
        _internal(request)
        worker_id = str(body.get("worker_id") or "")
        if not worker_id:
            raise HTTPException(422, "worker_id required")
        coord.store.heartbeat_worker(worker_id, body.get("meta") or {})
        return {"ok": True}

    @app.post("/internal/tasks/claim")
    async def claim_task(request: Request, body: dict):
        _internal(request)
        worker_id = str(body.get("worker_id") or "")
        if not worker_id:
            raise HTTPException(422, "worker_id required")
        coord.store.heartbeat_worker(worker_id, {"transport": "http"})
        coord.scheduler.tick()
        lease = coord.store.claim(worker_id, coord.lease_ttl)
        if lease is None:
            return {"lease": None}
        return {
            "lease": {
                "worker_id": lease.worker_id,
                "fencing_token": lease.fencing_token,
                "expires_at": lease.expires_at,
                "task": lease.task.to_dict(),
            }
        }

    @app.post("/internal/tasks/{task_id}/heartbeat")
    async def hb_task(task_id: str, request: Request, body: dict):
        _internal(request)
        ok = coord.store.heartbeat_task(
            task_id,
            str(body.get("worker_id") or ""),
            int(body.get("fencing_token") or 0),
            coord.lease_ttl,
        )
        coord.store.heartbeat_worker(str(body.get("worker_id") or ""), {"transport": "http"})
        return {"ok": ok}

    @app.post("/internal/tasks/{task_id}/complete")
    async def complete_task(task_id: str, request: Request, body: dict):
        _internal(request)
        ok = coord.store.complete(
            task_id,
            str(body.get("worker_id") or ""),
            int(body.get("fencing_token") or 0),
            body.get("result") or {},
        )
        if ok:
            coord.scheduler.tick()
        else:
            METRICS.inc("podtrans_fencing_rejects_total")
        return {"ok": ok}

    @app.post("/internal/tasks/{task_id}/fail")
    async def fail_task(task_id: str, request: Request, body: dict):
        _internal(request)
        task = coord.store.get_task(task_id)
        attempt = task.attempt if task else 1
        outcome = coord.store.fail(
            task_id,
            str(body.get("worker_id") or ""),
            int(body.get("fencing_token") or 0),
            str(body.get("error") or "unknown"),
            retry_at=time.time() + backoff_seconds(attempt),
        )
        coord.scheduler.tick()
        return {"outcome": outcome}

    return app


def run_coordinator(
    cfg: Config,
    host: str = "127.0.0.1",
    port: int = 8100,
    cluster_dir: str | Path = ".podtrans-cluster",
    lease_ttl: float = DEFAULT_LEASE_TTL_SEC,
    cluster_token: str = "",
) -> None:
    import uvicorn

    coord = Coordinator(
        cluster_dir, cfg, lease_ttl=lease_ttl, cluster_token=cluster_token
    )
    app = make_coordinator_app(coord)
    uvicorn.run(app, host=host, port=port)
