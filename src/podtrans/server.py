"""HTTP API for podtrans: job submission, status, artifact download, glossary.

Jobs run in a background thread pool; state is persisted per-job on disk
(`jobs_root/<job_id>/state.json`) so status survives server restarts.
Interrupted `queued`/`running` jobs are recovered on startup when the upload
is still on disk. `runner` is injected so tests can swap in a fake while
production uses the deterministic Pipeline. FastAPI is imported lazily: the
core package never depends on it (install with `pip install podtrans[server]`).
"""
import copy
import shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

from podtrans.config import LANG_NAMES, Config
from podtrans.jobs import JOB_ID_RE, JobStore, now_iso

ARTIFACT_KINDS = {"audio", "srt", "transcript", "youtube_pack"}
PUBLISH_STATE_FILTERS = {"draft", "approved", "published", "unpublished"}
QUEUE_SIZE = 2
MAX_ACTIVE_JOBS = 32
MAX_UPLOAD_BYTES = 500 * 1024 * 1024  # reject larger uploads before they hit disk
MAX_GLOSSARY_TERMS = 1000
MAX_TERM_LEN = 200
MAX_GLOSS_LEN = 500


def _now_iso() -> str:
    return now_iso()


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
            for kind in ("audio", "srt", "transcript")
            if getattr(art, kind)
        }
    return {
        "status": "done" if pres.ok else "failed",
        "reason": pres.reason if not pres.ok else None,
        "artifacts": artifacts,
        "finished_at": _now_iso(),
    }


# -- app factory ------------------------------------------------------------
def make_app(runner, jobs_root: str | Path, cfg: Config, fetch=None):
    """Build the FastAPI app. `runner(audio_path, langs, job_dir, cfg) -> dict`.

    `fetch(url, max_bytes) -> bytes` is injectable so RSS polls stay offline
    in tests; production uses `podtrans.rss.fetch_bytes`.
    """
    from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
    from fastapi.responses import FileResponse, JSONResponse, Response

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
        if state.get("status") == "done":
            from podtrans.publish import ensure_drafts

            ensure_drafts(state, store.dir(job_id))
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

    def _require_job(job_id: str) -> dict:
        if not JOB_ID_RE.match(job_id):
            raise HTTPException(404, "job not found")
        state = store.read(job_id)
        if state is None:
            raise HTTPException(404, "job not found")
        return state

    def _publish_error(exc) -> None:
        raise HTTPException(exc.status_code, exc.reason)

    @app.get("/jobs")
    async def list_jobs(publish_state: str | None = Query(default=None)):
        if publish_state is not None and publish_state not in PUBLISH_STATE_FILTERS:
            raise HTTPException(422, "publish_state must be draft|approved|published|unpublished")
        from podtrans.publish import draft_summary, publish_state_of

        items = []
        for job_id in store.iter_ids():
            state = store.read(job_id)
            if not state:
                continue
            if publish_state is not None and publish_state_of(state) != publish_state:
                continue
            items.append(draft_summary(job_id, state))
        items.sort(key=lambda item: item.get("job_id") or "")
        return {"jobs": items}

    @app.get("/jobs/{job_id}")
    async def job_status(job_id: str):
        return _require_job(job_id)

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
        media = "application/zip" if kind == "youtube_pack" else None
        return FileResponse(str(path), filename=path.name, media_type=media)

    @app.get("/jobs/{job_id}/draft")
    async def get_draft(job_id: str):
        state = _require_job(job_id)
        from podtrans.publish import draft_summary, ensure_drafts, publish_state_of

        if state.get("status") == "done":
            ensure_drafts(state, store.dir(job_id))
        return {
            "job_id": job_id,
            "status": state.get("status"),
            "publish_state": publish_state_of(state),
            "drafts": state.get("drafts") or {},
            "source": state.get("source"),
            "summary": draft_summary(job_id, state),
        }

    @app.patch("/jobs/{job_id}/draft")
    async def patch_draft(job_id: str, body: dict):
        state = _require_job(job_id)
        from podtrans.publish import PublishError, ensure_drafts, patch_drafts

        if state.get("status") == "done":
            ensure_drafts(state, store.dir(job_id))
        try:
            patch_drafts(state, body)
        except PublishError as e:
            _publish_error(e)
        store.write(job_id, state)
        return {
            "job_id": job_id,
            "publish_state": state.get("publish_state"),
            "drafts": state.get("drafts") or {},
        }

    @app.post("/jobs/{job_id}/approve")
    async def approve(job_id: str):
        state = _require_job(job_id)
        from podtrans.publish import PublishError, approve_job, ensure_drafts

        if state.get("status") == "done":
            ensure_drafts(state, store.dir(job_id))
        try:
            approve_job(state)
        except PublishError as e:
            _publish_error(e)
        store.write(job_id, state)
        return {
            "job_id": job_id,
            "status": state.get("status"),
            "publish_state": state.get("publish_state"),
            "approved_at": state.get("approved_at"),
        }

    @app.post("/jobs/{job_id}/publish")
    async def publish(job_id: str, request: Request):
        _require_job(job_id)
        from podtrans.distribute import publish_job
        from podtrans.publish import PublishError

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 — empty/invalid body means defaults
            body = {}
        if body is None:
            body = {}
        if not isinstance(body, dict):
            raise HTTPException(422, "body must be a JSON object")
        langs = body.get("langs")
        if langs is not None and not isinstance(langs, list):
            raise HTTPException(422, "langs must be a list")
        build_youtube = bool(body.get("build_youtube", True))
        base_url = str(body.get("base_url") or str(request.base_url).rstrip("/"))
        try:
            state = publish_job(
                store,
                job_id,
                langs=[str(c) for c in langs] if langs else None,
                build_youtube=build_youtube,
                base_url=base_url,
            )
        except PublishError as e:
            _publish_error(e)
        return {
            "job_id": job_id,
            "status": state.get("status"),
            "publish_state": state.get("publish_state"),
            "approved_at": state.get("approved_at"),
            "published_at": state.get("published_at"),
        }

    @app.post("/jobs/{job_id}/unpublish")
    async def unpublish(job_id: str, request: Request):
        _require_job(job_id)
        from podtrans.distribute import unpublish_and_refresh
        from podtrans.publish import PublishError

        try:
            state = unpublish_and_refresh(
                store, job_id, base_url=str(request.base_url).rstrip("/")
            )
        except PublishError as e:
            _publish_error(e)
        return {
            "job_id": job_id,
            "status": state.get("status"),
            "publish_state": state.get("publish_state"),
        }

    @app.post("/rss/poll")
    async def rss_poll(body: dict):
        from podtrans.rss import RssError, is_http_url, poll_feed

        if not isinstance(body, dict):
            raise HTTPException(422, "body must be a JSON object")
        feed_url = str(body.get("feed_url") or "").strip()
        if not is_http_url(feed_url):
            raise HTTPException(422, "feed_url must be http or https")
        raw_langs = body.get("langs") or ["en"]
        if isinstance(raw_langs, str):
            codes = [c.strip() for c in raw_langs.split(",") if c.strip()]
        elif isinstance(raw_langs, list):
            codes = [str(c).strip() for c in raw_langs if str(c).strip()]
        else:
            raise HTTPException(422, "langs must be a list or comma-separated string")
        if not codes:
            raise HTTPException(400, "langs: at least one language code required")
        bad = [c for c in codes if c not in allowed_langs]
        if bad:
            raise HTTPException(422, f"unsupported language(s): {', '.join(bad)}")
        if _active_jobs() >= MAX_ACTIVE_JOBS:
            raise HTTPException(429, f"too many active jobs (max {MAX_ACTIVE_JOBS})")
        try:
            result = poll_feed(feed_url, codes, store, fetch=fetch)
        except RssError as e:
            raise HTTPException(422, e.reason) from e
        job_cfg = copy.deepcopy(cfg)
        for job_id in result["created"]:
            audio_path = store.dir(job_id) / "input.bin"
            _submit(str(audio_path), codes, job_id, job_cfg)
        return result

    @app.get("/feeds/{lang}.xml")
    async def serve_feed(lang: str, request: Request):
        if lang not in allowed_langs:
            raise HTTPException(404, "feed not found")
        from podtrans.feed import feed_path, render_feed, write_feed_atomic

        path = feed_path(store.root, lang)
        if not path.is_file():
            xml_text = render_feed(
                lang, store.root, store, str(request.base_url).rstrip("/")
            )
            write_feed_atomic(path, xml_text)
        resolved = path.resolve()
        feeds_root = (store.root / "feeds").resolve()
        if not resolved.is_relative_to(feeds_root) or not resolved.is_file():
            raise HTTPException(404, "feed not found")
        return Response(
            content=resolved.read_text(encoding="utf-8"),
            media_type="application/rss+xml",
        )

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
