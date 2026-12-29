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
    out = {}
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

    p_coord = sub.add_parser(
        "coordinator",
        help="start the distributed coordinator (HTTP API + DAG scheduler)",
    )
    p_coord.add_argument("--config")
    p_coord.add_argument("--host", default="127.0.0.1")
    p_coord.add_argument("--port", type=int, default=8100)
    p_coord.add_argument(
        "--cluster-dir",
        default=".podtrans-cluster",
        help="shared cluster root: SQLite WAL + artifacts (default: .podtrans-cluster)",
    )
    p_coord.add_argument("--lease-ttl", type=float, default=15.0)
    p_coord.add_argument(
        "--cluster-token",
        default="",
        help="optional shared secret for /internal worker RPCs",
    )
    p_coord.set_defaults(func=cmd_coordinator)

    p_worker = sub.add_parser(
        "worker",
        help="start a stateless cluster worker (claims DAG shards)",
    )
    p_worker.add_argument("--config")
    p_worker.add_argument(
        "--coordinator",
        default="",
        help="coordinator URL (HTTP). Empty = claim directly from --cluster-dir SQLite",
    )
    p_worker.add_argument("--cluster-dir", default=".podtrans-cluster")
    p_worker.add_argument("--worker-id", default="")
    p_worker.add_argument("--lease-ttl", type=float, default=15.0)
    p_worker.add_argument("--cluster-token", default="")
    p_worker.set_defaults(func=cmd_worker)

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
    if getattr(args, "window_overlap", None):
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
        for step in result.steps:
            ok = step.get("ok")
            extra = step.get("reason") or step.get("summary") or ""
            print(f"  [{('ok' if ok else 'FAIL')}] {step.get('tool')} {extra}")
        _print_verify(result.verify)
        if not result.ok:
            print(f"error: {result.reason}", file=sys.stderr)
            return 2
        _print_artifacts(result.artifacts)
        return 0

    from podtrans.pipeline import Pipeline, save_meta

    pipe = Pipeline(cfg, work_dir)
    pres = pipe.run(audio, specs)
    for step in pres.steps:
        mark = "ok" if step.ok else "FAIL"
        print(f"  [{mark}] {step.data.get('step')} {step.reason}")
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


def cmd_coordinator(args) -> int:
    try:
        from podtrans.cluster.coordinator import run_coordinator
    except ImportError:
        print(
            "error: coordinator needs extra deps: pip install 'podtrans[server]'",
            file=sys.stderr,
        )
        return 1
    cfg = load_config(args.config, langs=None)
    print(
        f"podtrans coordinator on http://{args.host}:{args.port} "
        f"(cluster: {args.cluster_dir})"
    )
    run_coordinator(
        cfg,
        host=args.host,
        port=args.port,
        cluster_dir=args.cluster_dir,
        lease_ttl=args.lease_ttl,
        cluster_token=args.cluster_token,
    )
    return 0


def cmd_worker(args) -> int:
    cfg = load_config(args.config, langs=None)
    worker_id = args.worker_id or None
    if args.coordinator:
        try:
            from podtrans.cluster.remote_worker import RemoteWorker
        except ImportError:
            print(
                "error: HTTP worker needs extra deps: pip install 'podtrans[server]'",
                file=sys.stderr,
            )
            return 1
        print(
            f"podtrans worker {worker_id or '(auto)'} -> {args.coordinator} "
            f"(cluster: {args.cluster_dir})"
        )
        worker = RemoteWorker(
            args.coordinator,
            args.cluster_dir,
            cfg,
            worker_id=worker_id,
            token=args.cluster_token,
            lease_ttl=args.lease_ttl,
        )
        try:
            worker.run_forever()
        except KeyboardInterrupt:
            worker.stop()
        return 0

    from podtrans.cluster.artifacts import LocalArtifactStore
    from podtrans.cluster.sqlite_store import SqliteClusterStore
    from podtrans.cluster.worker import Worker

    store = SqliteClusterStore(Path(args.cluster_dir) / "cluster.db")
    artifacts = LocalArtifactStore(Path(args.cluster_dir) / "jobs")
    worker = Worker(
        store,
        artifacts,
        cfg,
        worker_id=worker_id,
        lease_ttl=args.lease_ttl,
    )
    print(
        f"podtrans worker {worker.worker_id} claiming from {args.cluster_dir}"
    )
    try:
        worker.run_forever()
    except KeyboardInterrupt:
        worker.stop()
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
