"""HTTP API for podtrans: job submission, status, artifact download, glossary.

Jobs run in a background thread pool; state is persisted per-job on disk
(`jobs_root/<job_id>/state.json`) so status survives server restarts.
`runner` is injected so tests can swap in a fake while production uses the
deterministic Pipeline. FastAPI is imported lazily: the core package never
depends on it (install with `pip install podtrans[server]`).
"""
import json
import re
import shutil
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from podtrans.config import Config, LANG_NAMES

JOB_ID_RE = re.compile(r"^[a-f0-9]{12}$")
ARTIFACT_KINDS = {"audio", "srt", "transcript"}
QUEUE_SIZE = 2


# -- job state on disk ------------------------------------------------------
class JobStore:
    """Per-job directories under a root; each holds state.json + artifacts."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def create(self, source_name: str) -> str:
        job_id = uuid.uuid4().hex[:12]
        (self.root / job_id).mkdir(parents=True)
        self.write(
            job_id,
            {
                "status": "queued",
                "source_name": source_name,
                "created_at": _now_iso(),
                "reason": None,
                "artifacts": {},
            },
        )
        return job_id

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
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# -- production runner ------------------------------------------------------
def run_job(audio_path: str, langs: list[str], job_dir: Path, cfg: Config) -> dict:
    """Deterministic pipeline as the server worker. Returns the state dict."""
    import copy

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

    def _worker(job_id: str, audio_path: str, langs: list[str]):
        state = store.read(job_id) or {}
        state["status"] = "running"
        store.write(job_id, state)
        try:
            out = runner(audio_path, langs, store.dir(job_id), cfg)
        except Exception as e:  # worker boundary: any failure is observable
            out = {"status": "failed", "reason": f"{type(e).__name__}: {e}"}
        state.update(out)
        store.write(job_id, state)
        try:
            Path(audio_path).unlink(missing_ok=True)
        except OSError:
            pass

    def _submit(audio_path: str, langs: list[str], job_id: str):
        executor.submit(_worker, job_id, audio_path, langs)

    app = FastAPI(title="podtrans", version="0.1.0")

    @app.post("/jobs")
    async def create_job(
        file: UploadFile = File(...),
        langs: str = Form(default=""),
        window_sec: float | None = Form(default=None),
        window_overlap_sec: float | None = Form(default=None),
    ):
        codes = [c.strip() for c in langs.split(",") if c.strip()]
        if not codes:
            raise HTTPException(400, "langs: at least one language code required")
        bad = [c for c in codes if c not in allowed_langs]
        if bad:
            raise HTTPException(422, f"unsupported language(s): {', '.join(bad)}")
        job_id = store.create(file.filename or "audio.bin")
        audio_path = store.dir(job_id) / "input.bin"
        with audio_path.open("wb") as f:
            shutil.copyfileobj(file.file, f)
        if window_sec:
            cfg.window_sec = window_sec
            cfg.window_force = True
        if window_overlap_sec:
            cfg.window_overlap_sec = window_overlap_sec
        _submit(str(audio_path), codes, job_id)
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
        path = store.dir(job_id) / rel
        if not path.is_file():
            raise HTTPException(404, "artifact not found")
        return FileResponse(str(path), filename=path.name)

    @app.get("/glossary")
    async def get_glossary():
        return cfg.glossary()

    @app.put("/glossary")
    async def put_glossary(body: dict):
        if not isinstance(body, dict):
            raise HTTPException(422, "body must be {term: {lang: translation}}")
        data = cfg.glossary()
        for term, per_lang in body.items():
            if not isinstance(per_lang, dict):
                raise HTTPException(422, f"term {term!r}: value must be a mapping")
            data.setdefault(term, {}).update(
                {str(k): str(v) for k, v in per_lang.items()}
            )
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
