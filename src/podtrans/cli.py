"""podtrans CLI.

Exit codes: 0 success | 1 usage/input error | 2 pipeline/backend failure.
Failures always print an observable reason to stderr.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile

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

    return parser


def _cfg_for(args) -> Config:
    cfg = load_config(args.config, langs=None)
    cfg.with_langs(args.langs, voices=args.voices)
    if args.asr_model:
        cfg.asr_model = args.asr_model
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
    except Exception as e:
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
    except Exception as e:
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


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
