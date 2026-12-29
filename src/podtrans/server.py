"""HTTP API for podtrans: job submission, status, artifact download, glossary.

Jobs run in a background thread pool; state is persisted per-job on disk
(`jobs_root/<job_id>/state.json`) so status survives server restarts.
Interrupted `queued`/`running` jobs are recovered on startup when the upload
is still on disk. `runner` is injected so tests can swap in a fake while
production uses the deterministic Pipeline. FastAPI is imported lazily: the
core package never depends on it (install with `pip install podtrans[server]`).
"""
import copy
import json
import re
import shutil
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from podtrans.config import LANG_NAMES, Config

JOB_ID_RE = re.compile(r"^[a-f0-9]{12}$")
ARTIFACT_KINDS = {"audio", "srt", "transcript"}
QUEUE_SIZE = 2
MAX_ACTIVE_JOBS = 32
MAX_UPLOAD_BYTES = 500 * 1024 * 1024  # reject larger uploads before they hit disk
MAX_GLOSSARY_TERMS = 1000
MAX_TERM_LEN = 200
MAX_GLOSS_LEN = 500
MAX_SOURCE_NAME_LEN = 255
_CREATE_ATTEMPTS = 8


# -- job state on disk ------------------------------------------------------
class JobStore:
    """Per-job directories under a root; each holds state.json + artifacts."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def create(self, source_name: str) -> str:
        last_err: Exception | None = None
        for _ in range(_CREATE_ATTEMPTS):
            job_id = uuid.uuid4().hex[:12]
            job_dir = self.root / job_id
            try:
                job_dir.mkdir(parents=False, exist_ok=False)
            except FileExistsError as e:
                last_err = e
                continue
            self.write(
                job_id,
                {
                    "status": "queued",
                    "source_name": source_name[:MAX_SOURCE_NAME_LEN],
                    "created_at": _now_iso(),
                    "reason": None,
                    "artifacts": {},
                    "langs": [],
                },
            )
            return job_id
        raise RuntimeError(f"could not allocate a unique job id: {last_err}")

    def dir(self, job_id: str) -> Path:
        return self.root / job_id

    def write(self, job_id: str, state: dict) -> None:
        path = self.dir(job_id) / "state.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(path)

    def read(self, job_id: str) -> dict | None:
        path = self.dir(job_id) / "state.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def iter_ids(self) -> list[str]:
        if not self.root.exists():
            return []
        return [
            child.name
            for child in self.root.iterdir()
            if child.is_dir() and JOB_ID_RE.match(child.name)
        ]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# -- production runner ------------------------------------------------------
def run_job(audio_path: str, langs: list[str], job_dir: Path, cfg: Config) -> dict:
    """Deterministic pipeline as the server worker. Returns the state dict."""
    from podtrans.pipeline import Pipeline

    # workers share the server's Config; with_langs mutates, so copy per job
    cfg2 = copy.deepcopy(cfg)
    pres = Pipeline(cfg2, str(job_dir)).run(
        audio_path, cfg2.with_langs(langs).langs
    )
    artifacts: dict[str, dict[str, str]] = {}
    for code, art in pres.artifacts.items():
        artifacts[code] = {
            kind: str(Path(getattr(art, kind)).relative_to(job_dir))
            for kind in ARTIFACT_KINDS
            if getattr(art, kind)
        }
    return {
        "status": "done" if pres.ok else "failed",
        "reason": pres.reason if not pres.ok else None,
        "artifacts": artifacts,
        "finished_at": _now_iso(),
    }


# -- app factory ------------------------------------------------------------
def make_app(runner, jobs_root: str | Path, cfg: Config):
    """Build the FastAPI app. `runner(audio_path, langs, job_dir, cfg) -> dict`."""
    from fastapi import FastAPI, File, Form, HTTPException, UploadFile
    from fastapi.responses import FileResponse, JSONResponse

    store = JobStore(jobs_root)
    executor = ThreadPoolExecutor(max_workers=QUEUE_SIZE)
    allowed_langs = set(LANG_NAMES)

    def _worker(job_id: str, audio_path: str, langs: list[str], job_cfg: Config):
        state = store.read(job_id) or {}
        state["status"] = "running"
        store.write(job_id, state)
        try:
            out = runner(audio_path, langs, store.dir(job_id), job_cfg)
        except Exception as e:  # worker boundary: any failure is observable  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
            out = {"status": "failed", "reason": f"{type(e).__name__}: {e}"}
        if not isinstance(out, dict):
            out = {"status": "failed", "reason": "runner returned a non-dict result"}
        state.update(out)
        store.write(job_id, state)
        try:
            Path(audio_path).unlink(missing_ok=True)
        except OSError:
            pass

    def _submit(audio_path: str, langs: list[str], job_id: str, job_cfg: Config):
        executor.submit(_worker, job_id, audio_path, langs, job_cfg)

    def _active_jobs() -> int:
        n = 0
        for job_id in store.iter_ids():
            state = store.read(job_id)
            if state and state.get("status") in ("queued", "running"):
                n += 1
        return n

    def _job_cfg_from_state(state: dict) -> Config:
        job_cfg = copy.deepcopy(cfg)
        window_sec = state.get("window_sec")
        window_overlap_sec = state.get("window_overlap_sec")
        if window_sec is not None:
            job_cfg.window_sec = float(window_sec)
            job_cfg.window_force = True
        if window_overlap_sec is not None:
            job_cfg.window_overlap_sec = float(window_overlap_sec)
        return job_cfg

    def _recover_interrupted() -> None:
        """Re-queue jobs whose upload survived a restart; fail the rest."""
        for job_id in store.iter_ids():
            state = store.read(job_id)
            if not state or state.get("status") not in ("queued", "running"):
                continue
            audio = store.dir(job_id) / "input.bin"
            langs = state.get("langs") or []
            if (
                not audio.is_file()
                or audio.stat().st_size == 0
                or not isinstance(langs, list)
                or not langs
            ):
                state["status"] = "failed"
                state["reason"] = "interrupted by server restart"
                store.write(job_id, state)
                continue
            state["status"] = "queued"
            state["reason"] = None
            store.write(job_id, state)
            _submit(str(audio), [str(c) for c in langs], job_id, _job_cfg_from_state(state))

    @asynccontextmanager
    async def lifespan(_app):
        yield
        executor.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(title="podtrans", version="0.1.0", lifespan=lifespan)
    app.state.executor = executor
    app.state.store = store
    # Recover immediately so a process that never entered the ASGI lifespan
    # (plain TestClient construction, scripts) still resumes interrupted jobs.
    _recover_interrupted()

    @app.post("/jobs")
    async def create_job(
        file: UploadFile = File(...),  # noqa: B008 — FastAPI dependency idiom
        langs: str = Form(default=""),
        window_sec: float | None = Form(default=None),
        window_overlap_sec: float | None = Form(default=None),
    ):
        codes = [c.strip() for c in langs.split(",") if c.strip()]
        # preserve order, drop duplicates so a repeated code is not billed twice
        seen: set[str] = set()
        uniq: list[str] = []
        for code in codes:
            if code not in seen:
                seen.add(code)
                uniq.append(code)
        codes = uniq
        if not codes:
            raise HTTPException(400, "langs: at least one language code required")
        bad = [c for c in codes if c not in allowed_langs]
        if bad:
            raise HTTPException(422, f"unsupported language(s): {', '.join(bad)}")
        if window_sec is not None and window_sec <= 0:
            raise HTTPException(422, "window_sec must be > 0")
        if window_overlap_sec is not None and window_overlap_sec < 0:
            raise HTTPException(422, "window_overlap_sec must be >= 0")
        effective_window = window_sec if window_sec is not None else cfg.window_sec
        if (
            window_overlap_sec is not None
            and window_overlap_sec >= effective_window
        ):
            raise HTTPException(422, "window_overlap_sec must be < window_sec")
        if _active_jobs() >= MAX_ACTIVE_JOBS:
            raise HTTPException(429, f"too many active jobs (max {MAX_ACTIVE_JOBS})")
        job_id = store.create(file.filename or "audio.bin")
        audio_path = store.dir(job_id) / "input.bin"
        total = 0
        try:
            with audio_path.open("wb") as f:
                while chunk := file.file.read(1024 * 1024):
                    total += len(chunk)
                    if total > MAX_UPLOAD_BYTES:
                        raise HTTPException(
                            413, f"upload exceeds {MAX_UPLOAD_BYTES} bytes"
                        )
                    f.write(chunk)
            if total == 0:
                raise HTTPException(400, "empty upload")
        except Exception:
            audio_path.unlink(missing_ok=True)
            shutil.rmtree(store.dir(job_id), ignore_errors=True)
            raise
        # per-job config: window params must not race on the shared cfg
        job_cfg = copy.deepcopy(cfg)
        state = store.read(job_id) or {}
        state["langs"] = codes
        if window_sec is not None:
            job_cfg.window_sec = window_sec
            job_cfg.window_force = True
            state["window_sec"] = window_sec
        if window_overlap_sec is not None:
            job_cfg.window_overlap_sec = window_overlap_sec
            state["window_overlap_sec"] = window_overlap_sec
        store.write(job_id, state)
        _submit(str(audio_path), codes, job_id, job_cfg)
        return JSONResponse(
            {"job_id": job_id, "status": "queued"}, status_code=202
        )

    @app.get("/jobs/{job_id}")
    async def job_status(job_id: str):
        if not JOB_ID_RE.match(job_id):
            raise HTTPException(404, "job not found")
        state = store.read(job_id)
        if state is None:
            raise HTTPException(404, "job not found")
        return state

    @app.get("/jobs/{job_id}/artifacts/{lang}/{kind}")
    async def job_artifact(job_id: str, lang: str, kind: str):
        if not JOB_ID_RE.match(job_id):
            raise HTTPException(404, "job not found")
        if lang not in allowed_langs or kind not in ARTIFACT_KINDS:
            raise HTTPException(404, "artifact not found")
        state = store.read(job_id)
        if state is None:
            raise HTTPException(404, "job not found")
        rel = (state.get("artifacts") or {}).get(lang, {}).get(kind)
        if not rel:
            raise HTTPException(404, "artifact not found")
        job_dir = store.dir(job_id).resolve()
        path = (store.dir(job_id) / rel).resolve()
        if not path.is_relative_to(job_dir) or not path.is_file():
            raise HTTPException(404, "artifact not found")
        return FileResponse(str(path), filename=path.name)

    @app.get("/glossary")
    async def get_glossary():
        return cfg.glossary()

    @app.put("/glossary")
    async def put_glossary(body: dict):
        if not isinstance(body, dict):
            raise HTTPException(422, "body must be {term: {lang: translation}}")
        if len(body) > MAX_GLOSSARY_TERMS:
            raise HTTPException(422, f"too many terms (max {MAX_GLOSSARY_TERMS})")
        data = cfg.glossary()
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
                if (
                    not isinstance(k, str)
                    or k not in allowed_langs
                    or len(str(v)) > MAX_GLOSS_LEN
                ):
                    raise HTTPException(422, f"term {raw_term!r}: invalid translation")
                clean[str(k)] = str(v)
            # store under the stripped key so " AI " and "AI" merge
            data.setdefault(raw_term.strip(), {}).update(clean)
        try:
            cfg.save_glossary(data)
        except ValueError as e:
            raise HTTPException(409, str(e))
        return data

    return app


def run_server(
    cfg: Config,
    host: str = "127.0.0.1",
    port: int = 8100,
    jobs_root: str | Path = ".podtrans-jobs",
):
    import uvicorn

    app = make_app(run_job, jobs_root, cfg)
    uvicorn.run(app, host=host, port=port)
