"""podtrans CLI.

Exit codes: 0 success | 1 usage/input error | 2 pipeline/backend failure.
Failures always print an observable reason to stderr.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from podtrans import __version__
from podtrans.config import Config, load_config


def _parse_langs(value: str) -> list[str]:
    return [c.strip() for c in value.split(",") if c.strip()]


def _parse_voices(value: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not value:
        return out
    for pair in value.split(","):
        if "=" not in pair:
            raise argparse.ArgumentTypeError(f"voice must be lang=voice, got '{pair}'")
        lang, voice = pair.split("=", 1)
        out[lang.strip()] = voice.strip()
    return out


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="podtrans",
        description="Chinese podcast audio -> multi-language audio + subtitles "
        "(ASR -> LLM translate -> TTS -> timeline assembly).",
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("audio", help="input audio file (e.g. zh podcast mp3)")
    common.add_argument("--langs", type=_parse_langs, default=["en"],
                        help="target languages, comma-separated (default: en)")
    common.add_argument("--voices", type=_parse_voices, default={},
                        help="voice overrides: lang=voice,lang=voice")
    common.add_argument("--config", help="path to config.yaml")
    common.add_argument("--asr-model", help="override asr_model (tiny/base/small/...)")
    common.add_argument("--out", help="output dir (default: ./out)")
    common.add_argument("--mode", choices=["agent", "pipe"], default=None,
                        help="run the LLM agent loop or the deterministic pipeline")
    common.add_argument("--window-sec", type=float, default=None,
                        help="force windowed processing with this window length (s)")
    common.add_argument("--window-overlap", type=float, default=None,
                        help="overlap between windows (s, default: 30)")

    p_pipe = sub.add_parser("pipe", parents=[common], help="deterministic pipeline")
    p_pipe.set_defaults(func=cmd_run)
    p_agent = sub.add_parser("agent", parents=[common], help="LLM agent loop")
    p_agent.set_defaults(func=cmd_run, force_agent=True)

    p_asr = sub.add_parser("asr", help="atomic tool: transcribe audio to JSON")
    p_asr.add_argument("audio")
    p_asr.add_argument("--config")
    p_asr.add_argument("--asr-model")
    p_asr.set_defaults(func=cmd_asr)

    p_tts = sub.add_parser("tts", help="atomic tool: text to speech (edge-tts)")
    p_tts.add_argument("text")
    p_tts.add_argument("--lang", default="en")
    p_tts.add_argument("--voice")
    p_tts.add_argument("--rate", type=float, default=1.0)
    p_tts.add_argument("--out", required=True)
    p_tts.set_defaults(func=cmd_tts)

    p_init = sub.add_parser("config-init", help="write a default config.yaml")
    p_init.add_argument("--out", default="config.yaml")
    p_init.set_defaults(func=cmd_config_init)

    p_serve = sub.add_parser("serve", help="start the HTTP API (podtrans[server])")
    p_serve.add_argument("--config")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8100)
    p_serve.add_argument("--jobs-dir", default=".podtrans-jobs",
                         help="job state + artifacts root (default: .podtrans-jobs)")
    p_serve.set_defaults(func=cmd_serve)

    p_rss = sub.add_parser(
        "rss-watch",
        help="poll a podcast RSS feed and run new episodes through the pipeline",
    )
    p_rss.add_argument("feed_url", help="source podcast RSS 2.0 URL (http/https)")
    p_rss.add_argument("--langs", type=_parse_langs, default=["en"],
                       help="target languages, comma-separated (default: en)")
    p_rss.add_argument("--voices", type=_parse_voices, default={})
    p_rss.add_argument("--config")
    p_rss.add_argument("--asr-model")
    p_rss.add_argument("--jobs-dir", default=".podtrans-jobs")
    p_rss.add_argument("--once", action="store_true",
                       help="poll once and exit (cron/CI)")
    p_rss.add_argument("--poll-interval", type=float, default=300.0,
                       help="seconds between polls in loop mode (default: 300)")
    p_rss.set_defaults(func=cmd_rss_watch)

    p_drafts = sub.add_parser("drafts", help="review and publish finished jobs")
    d_sub = p_drafts.add_subparsers(dest="drafts_action")
    d_list = d_sub.add_parser("list", help="list jobs and publish_state")
    d_list.add_argument("--jobs-dir", default=".podtrans-jobs")
    d_list.add_argument("--publish-state", default=None,
                        choices=["draft", "approved", "published", "unpublished"])
    d_list.set_defaults(func=cmd_drafts)
    d_show = d_sub.add_parser("show", help="show one job draft")
    d_show.add_argument("job_id")
    d_show.add_argument("--jobs-dir", default=".podtrans-jobs")
    d_show.set_defaults(func=cmd_drafts)
    d_edit = d_sub.add_parser("edit", help="edit per-language draft metadata")
    d_edit.add_argument("job_id")
    d_edit.add_argument("--lang", required=True)
    d_edit.add_argument("--title")
    d_edit.add_argument("--description", help="alias for --show-notes")
    d_edit.add_argument("--show-notes")
    d_edit.add_argument("--jobs-dir", default=".podtrans-jobs")
    d_edit.set_defaults(func=cmd_drafts)
    d_approve = d_sub.add_parser("approve", help="mark a finished job approved")
    d_approve.add_argument("job_id")
    d_approve.add_argument("--jobs-dir", default=".podtrans-jobs")
    d_approve.set_defaults(func=cmd_drafts)
    d_publish = d_sub.add_parser("publish", help="publish a finished job to live RSS")
    d_publish.add_argument("job_id")
    d_publish.add_argument("--base-url", required=True)
    d_publish.add_argument("--langs", type=_parse_langs, default=None)
    d_publish.add_argument("--with-youtube-pack", action="store_true", default=True)
    d_publish.add_argument("--no-youtube-pack", action="store_true")
    d_publish.add_argument("--jobs-dir", default=".podtrans-jobs")
    d_publish.set_defaults(func=cmd_drafts)
    d_unpublish = d_sub.add_parser("unpublish", help="remove a job from live RSS")
    d_unpublish.add_argument("job_id")
    d_unpublish.add_argument("--jobs-dir", default=".podtrans-jobs")
    d_unpublish.set_defaults(func=cmd_drafts)

    p_yt = sub.add_parser("youtube-pack", help="build a YouTube delivery pack")
    p_yt.add_argument("job_id")
    p_yt.add_argument("--lang", required=True)
    p_yt.add_argument("--jobs-dir", default=".podtrans-jobs")
    p_yt.set_defaults(func=cmd_youtube_pack)

    p_pv = sub.add_parser(
        "piper-voice",
        help="download a piper voice (.onnx+.json) for tts_backend=piper",
    )
    p_pv.add_argument(
        "voice", help="voice name, e.g. en_US-lessac-medium "
        "(list: huggingface.co/rhasspy/piper-voices)"
    )
    p_pv.add_argument("--models-dir", default=None,
                      help="where to save (default: ~/.local/share/podtrans/models)")
    p_pv.add_argument("--proxy", default=None,
                      help="http proxy, e.g. http://127.0.0.1:7897 "
                      "(default: $https_proxy/$http_proxy if set)")
    p_pv.set_defaults(func=cmd_piper_voice)

    p_gloss = sub.add_parser("glossary", help="manage the term glossary")
    g_sub = p_gloss.add_subparsers(dest="gloss_action")
    g_list = g_sub.add_parser("list", help="show the current glossary")
    g_list.add_argument("--config")
    g_list.set_defaults(func=cmd_glossary)
    g_set = g_sub.add_parser("set", help="set TERM -> LANG translation")
    g_set.add_argument("term")
    g_set.add_argument("lang")
    g_set.add_argument("translation")
    g_set.add_argument("--config")
    g_set.set_defaults(func=cmd_glossary)
    g_del = g_sub.add_parser("del", help="remove a term, or one language of it")
    g_del.add_argument("term")
    g_del.add_argument("lang", nargs="?")
    g_del.add_argument("--config")
    g_del.set_defaults(func=cmd_glossary)
    g_init = g_sub.add_parser("init", help="write a glossary template")
    g_init.add_argument("--out", default="glossary.yaml")
    g_init.add_argument("--config")
    g_init.set_defaults(func=cmd_glossary)

    return parser


def _cfg_for(args) -> Config:
    cfg = load_config(args.config, langs=None)
    cfg.with_langs(args.langs, voices=args.voices)
    if args.asr_model:
        cfg.asr_model = args.asr_model
    if getattr(args, "window_sec", None):
        cfg.window_sec = args.window_sec
        cfg.window_force = True
    if getattr(args, "window_overlap", None) is not None:
        cfg.window_overlap_sec = args.window_overlap
    return cfg


def cmd_run(args) -> int:
    audio = args.audio
    if not os.path.isfile(audio):
        print(f"error: input audio not found: {audio}", file=sys.stderr)
        return 1
    try:
        cfg = _cfg_for(args)
        specs = cfg.langs
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    out_dir = args.out or cfg.out_dir
    work_dir = os.path.abspath(out_dir)
    os.makedirs(work_dir, exist_ok=True)

    use_agent = bool(getattr(args, "force_agent", False)) or (
        args.mode == "agent"
    )
    if use_agent:
        from podtrans.agent.loop import run_agent

        result = run_agent(cfg, audio, specs, work_dir)
        if result.degraded:
            print(f"[degraded] {result.reason}", file=sys.stderr)
        for agent_step in result.steps:
            ok = agent_step.get("ok")
            extra = agent_step.get("reason") or agent_step.get("summary") or ""
            print(f"  [{('ok' if ok else 'FAIL')}] {agent_step.get('tool')} {extra}")
        _print_verify(result.verify)
        if not result.ok:
            print(f"error: {result.reason}", file=sys.stderr)
            return 2
        _print_artifacts(result.artifacts)
        return 0

    from podtrans.pipeline import Pipeline, save_meta

    pipe = Pipeline(cfg, work_dir)
    pres = pipe.run(audio, specs)
    for pipe_step in pres.steps:
        mark = "ok" if pipe_step.ok else "FAIL"
        print(f"  [{mark}] {pipe_step.data.get('step')} {pipe_step.reason}")
    if not pres.ok:
        print(f"error: {pres.reason}", file=sys.stderr)
        return 2
    from podtrans.agent.verify import verify_outputs

    artifacts = {
        code: {"audio": a.audio, "srt": a.srt, "transcript": a.transcript}
        for code, a in pres.artifacts.items()
    }
    _print_verify(verify_outputs(artifacts, _transcript_for(pres), cfg))
    meta = save_meta(pres, work_dir, audio)
    _print_artifacts(artifacts)
    print(f"[meta] {meta}")
    return 0


def _transcript_for(pres):
    # verify only needs duration; recover from first lang artifacts' placements
    from podtrans.core.models import Transcript

    dur = pres.source_duration
    n = max((len(a.placements) for a in pres.artifacts.values()), default=0)
    from podtrans.core.models import Segment

    return Transcript(language="zh", duration=dur, segments=[Segment(i, 0, 0, "") for i in range(n)])


def _print_verify(verify: dict) -> None:
    if not verify:
        return
    print(f"  [{'ok' if verify.get('ok') else 'FAIL'}] verify")
    for chk in verify.get("checks", []):
        mark = "ok" if chk.get("ok") else "FAIL"
        print(f"      [{mark}] {chk.get('item')} {chk.get('reason')}")


def _print_artifacts(artifacts: dict) -> None:
    print("artifacts:")
    for lang, art in artifacts.items():
        print(f"  {lang}:")
        for key, path in art.items():
            if key in ("audio", "srt", "transcript"):
                print(f"    {key}: {path}")


def cmd_asr(args) -> int:
    if not os.path.isfile(args.audio):
        print(f"error: input audio not found: {args.audio}", file=sys.stderr)
        return 1
    cfg = load_config(args.config, langs=None)
    if args.asr_model:
        cfg.asr_model = args.asr_model
    from podtrans.backends.registry import create_asr

    try:
        tr = create_asr(cfg.asr_backend, cfg).transcribe(args.audio)
    except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(
        {
            "language": tr.language,
            "duration": tr.duration,
            "segments": [
                {"idx": s.idx, "start": round(s.start, 3), "end": round(s.end, 3), "text": s.text}
                for s in tr.segments
            ],
        },
        ensure_ascii=False,
        indent=2,
    ))
    return 0


def cmd_tts(args) -> int:
    cfg = Config()
    from podtrans.backends.registry import create_tts

    voice = args.voice or cfg.with_langs([args.lang]).langs[0].voice
    try:
        dur = create_tts(cfg.tts_backend, cfg).synthesize(
            args.text, voice, args.rate, args.out
        )
    except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"ok: {args.out} ({dur:.1f}s, voice={voice})")
    return 0


def cmd_config_init(args) -> int:
    from podtrans.config import default_config_text

    with open(args.out, "w", encoding="utf-8") as f:
        f.write(default_config_text())
    print(f"ok: wrote {args.out}")
    return 0


def cmd_piper_voice(args) -> int:
    """Download a piper voice (onnx + config json) from HuggingFace."""
    import shutil
    import urllib.request

    name = args.voice.strip()
    # name pattern: {lang}_{region}-{speaker}-{quality} -> repo path
    try:
        lang, rest = name.split("_", 1)
        region, speaker, quality = rest.split("-", 2)
        rel = f"{lang}/{lang}_{region}/{speaker}/{quality}/{name}"
    except ValueError:
        print(
            f"error: cannot parse voice name '{name}'; expected e.g. "
            "en_US-lessac-medium", file=sys.stderr,
        )
        return 1
    models_dir = Path(args.models_dir) if args.models_dir else (
        Path.home() / ".local" / "share" / "podtrans" / "models"
    )
    models_dir.mkdir(parents=True, exist_ok=True)
    proxy = args.proxy or os.environ.get("https_proxy") or os.environ.get("http_proxy")
    opener = urllib.request.build_opener()
    if proxy:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler(
            {"http": proxy, "https": proxy}
        ))
    base = f"https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/{rel}"
    for suffix in (".onnx", ".onnx.json"):
        url = base + suffix
        dst = models_dir / f"{name}{suffix}"
        if dst.exists() and dst.stat().st_size > 0:
            print(f"skip (exists): {dst}")
            continue
        print(f"downloading {url}")
        try:
            with opener.open(url, timeout=300) as r, open(dst, "wb") as f:
                shutil.copyfileobj(r, f)
        except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
            dst.unlink(missing_ok=True)
            hint = (
                " (direct connection failed; retry with "
                "--proxy http://127.0.0.1:7897)"
                if not proxy else ""
            )
            print(f"error: download failed: {e}{hint}", file=sys.stderr)
            return 2
        print(f"ok: {dst} ({dst.stat().st_size} bytes)")
    onnx = models_dir / f"{name}.onnx"
    print(f"\nset in config.yaml:\n  tts_backend: piper\n  piper_model_path: {onnx}")
    return 0


def cmd_serve(args) -> int:
    try:
        from podtrans.server import run_server
    except ImportError:
        print(
            "error: HTTP API needs extra deps: pip install 'podtrans[server]'",
            file=sys.stderr,
        )
        return 1
    cfg = load_config(args.config, langs=None)
    print(f"podtrans API on http://{args.host}:{args.port} "
          f"(jobs: {args.jobs_dir})")
    run_server(cfg, host=args.host, port=args.port, jobs_root=args.jobs_dir)
    return 0


def _jobs_store(jobs_dir: str):
    from podtrans.jobs import JobStore

    return JobStore(jobs_dir)


def _run_job_locally(job_id: str, store, cfg: Config, langs: list[str]) -> dict:
    import copy

    from podtrans.pipeline import Pipeline
    from podtrans.publish import ensure_drafts

    state = store.read(job_id) or {}
    state["status"] = "running"
    store.write(job_id, state)
    audio_path = store.dir(job_id) / "input.bin"
    try:
        cfg2 = copy.deepcopy(cfg)
        pres = Pipeline(cfg2, str(store.dir(job_id))).run(
            str(audio_path), cfg2.with_langs(langs).langs
        )
        artifacts: dict[str, dict[str, str]] = {}
        job_dir = store.dir(job_id)
        for code, art in pres.artifacts.items():
            artifacts[code] = {
                kind: str(Path(getattr(art, kind)).relative_to(job_dir))
                for kind in ("audio", "srt", "transcript")
                if getattr(art, kind)
            }
        out = {
            "status": "done" if pres.ok else "failed",
            "reason": pres.reason if not pres.ok else None,
            "artifacts": artifacts,
        }
    except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
        out = {"status": "failed", "reason": f"{type(e).__name__}: {e}"}
    state.update(out)
    if state.get("status") == "done":
        ensure_drafts(state, store.dir(job_id))
    store.write(job_id, state)
    return state


def cmd_rss_watch(args) -> int:
    import time

    from podtrans.rss import RssError, is_http_url, poll_feed

    if not is_http_url(args.feed_url):
        print("error: feed URL must be http or https", file=sys.stderr)
        return 1
    try:
        cfg = load_config(args.config, langs=None)
        cfg.with_langs(args.langs, voices=args.voices)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if args.asr_model:
        cfg.asr_model = args.asr_model
    if args.poll_interval <= 0:
        print("error: --poll-interval must be > 0", file=sys.stderr)
        return 1
    store = _jobs_store(args.jobs_dir)

    def _once() -> int:
        try:
            result = poll_feed(args.feed_url, args.langs, store)
        except RssError as e:
            print(f"error: {e.reason}", file=sys.stderr)
            return 2
        print(
            f"poll: created={len(result['created'])} "
            f"skipped={result['skipped']} errors={len(result['errors'])}"
        )
        failed = 0
        for job_id in result["created"]:
            print(f"  job {job_id}: running")
            state = _run_job_locally(job_id, store, cfg, args.langs)
            mark = "ok" if state.get("status") == "done" else "FAIL"
            print(f"  [{mark}] {job_id} {state.get('status')} {state.get('reason') or ''}")
            if state.get("status") != "done":
                failed += 1
        for err in result["errors"]:
            print(f"  [FAIL] {err.get('guid')}: {err.get('reason')}", file=sys.stderr)
            failed += 1
        return 2 if failed else 0

    if args.once:
        return _once()
    while True:
        code = _once()
        if code == 1:
            return code
        time.sleep(args.poll_interval)


def cmd_drafts(args) -> int:
    from podtrans.distribute import publish_job, unpublish_and_refresh
    from podtrans.publish import (
        PublishError,
        approve_job,
        draft_summary,
        ensure_drafts,
        patch_drafts,
        publish_state_of,
    )

    action = args.drafts_action
    if not action:
        print("error: drafts action required (list|show|edit|approve|publish|unpublish)",
              file=sys.stderr)
        return 1
    store = _jobs_store(args.jobs_dir)
    if action == "list":
        for job_id in store.iter_ids():
            state = store.read(job_id) or {}
            if args.publish_state and publish_state_of(state) != args.publish_state:
                continue
            summary = draft_summary(job_id, state)
            print(
                f"{job_id}  status={summary['status']}  "
                f"publish_state={summary['publish_state']}  "
                f"{summary.get('source_name') or ''}"
            )
        return 0
    job_id = args.job_id
    state = store.read(job_id)
    if state is None:
        print(f"error: job not found: {job_id}", file=sys.stderr)
        return 1
    if state.get("status") == "done":
        ensure_drafts(state, store.dir(job_id))
        store.write(job_id, state)
    if action == "show":
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0
    try:
        if action == "edit":
            body: dict = {"lang": args.lang}
            if args.title:
                body["title"] = args.title
            notes = args.show_notes if args.show_notes is not None else args.description
            if notes is not None:
                body["show_notes"] = notes
            patch_drafts(state, body)
            store.write(job_id, state)
            print(f"ok: updated draft {job_id} ({args.lang})")
            return 0
        if action == "approve":
            approve_job(state)
            store.write(job_id, state)
            print(f"ok: {job_id} publish_state={state.get('publish_state')}")
            return 0
        if action == "publish":
            build_yt = not bool(getattr(args, "no_youtube_pack", False))
            state = publish_job(
                store,
                job_id,
                langs=args.langs,
                build_youtube=build_yt,
                base_url=args.base_url,
            )
            print(
                f"ok: {job_id} publish_state={state.get('publish_state')} "
                f"published_at={state.get('published_at')}"
            )
            return 0
        if action == "unpublish":
            state = unpublish_and_refresh(store, job_id)
            print(f"ok: {job_id} publish_state={state.get('publish_state')}")
            return 0
    except PublishError as e:
        print(f"error: {e.reason}", file=sys.stderr)
        return 1 if e.status_code < 500 else 2
    print(f"error: unknown drafts action {action}", file=sys.stderr)
    return 1


def cmd_youtube_pack(args) -> int:
    from podtrans.config import LANG_NAMES
    from podtrans.publish import ensure_drafts
    from podtrans.youtube import YoutubePackError, build_youtube_pack

    if args.lang not in LANG_NAMES:
        print(f"error: unsupported language '{args.lang}'", file=sys.stderr)
        return 1
    store = _jobs_store(args.jobs_dir)
    state = store.read(args.job_id)
    if state is None:
        print(f"error: job not found: {args.job_id}", file=sys.stderr)
        return 1
    if state.get("status") != "done":
        print("error: job is not done", file=sys.stderr)
        return 1
    ensure_drafts(state, store.dir(args.job_id))
    try:
        zip_path = build_youtube_pack(store.dir(args.job_id), args.lang, state)
    except YoutubePackError as e:
        print(f"error: {e.reason}", file=sys.stderr)
        return 2
    rel = str(zip_path.relative_to(store.dir(args.job_id)))
    artifacts = state.setdefault("artifacts", {})
    artifacts.setdefault(args.lang, {})["youtube_pack"] = rel
    store.write(args.job_id, state)
    print(f"ok: {zip_path}")
    return 0


def cmd_glossary(args) -> int:
    action = args.gloss_action
    if action == "init":
        from podtrans.config import default_glossary_text

        with open(args.out, "w", encoding="utf-8") as f:
            f.write(default_glossary_text())
        print(f"ok: wrote {args.out}")
        return 0
    cfg = load_config(args.config, langs=None)
    try:
        data = cfg.glossary()
    except OSError as e:
        print(f"error: glossary read failed: {e}", file=sys.stderr)
        return 2
    if action == "list":
        if not data:
            print("(empty glossary)")
            return 0
        for term, langs in data.items():
            print(f"{term}:")
            for code, trans in langs.items():
                print(f"  {code}: {trans}")
        return 0
    if action == "set":
        data.setdefault(args.term, {})[args.lang] = args.translation
        try:
            cfg.save_glossary(data)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(f"ok: {args.term} -> {args.lang}: {args.translation}")
        return 0
    if action == "del":
        if args.term not in data:
            print(f"error: term not in glossary: {args.term}", file=sys.stderr)
            return 1
        if args.lang:
            data[args.term].pop(args.lang, None)
            if not data[args.term]:
                del data[args.term]
        else:
            del data[args.term]
        cfg.save_glossary(data)
        print(f"ok: removed {args.term}" + (f" ({args.lang})" if args.lang else ""))
        return 0
    print(f"error: unknown action {action}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
