"""Agent tools: the executable surface over the pipeline.

The deterministic pipeline and the agent share these executors, so a tool
call and a pipeline step can never drift apart. Every tool returns
{ok, reason?, ...}; failures are observable, never disguised as success.
"""
from __future__ import annotations

from pathlib import Path

from podtrans.backends import registry
from podtrans.backends.base import BackendError
from podtrans.config import Config, LangSpec
from podtrans.core.align import compute_placements
from podtrans.core.audio import assemble_timeline, encode_mp3, probe_duration, to_wav
from podtrans.core.chunks import chunk_segments, context_for
from podtrans.core.models import Transcript
from podtrans.core.srt import SrtCue, write_srt
from podtrans.core.textnorm import normalize

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "inspect_audio",
            "description": "Probe the input audio: duration and readability. path defaults to the session audio.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Audio file path (optional)"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "transcribe",
            "description": "Speech-to-text the audio into timestamped segments (source language, e.g. zh). path defaults to the session audio.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Audio file path (optional)"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "translate_chunk",
            "description": "Translate one chunk of segments into the target language (glossary + context). If chunk_index is omitted, the next untranslated chunk is used automatically.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lang": {"type": "string", "description": "Target language code"},
                    "chunk_index": {"type": "integer", "description": "0-based chunk index (optional; auto-advances)"},
                },
                "required": ["lang"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "synthesize",
            "description": "Run TTS for all segments of a language at natural rate; returns durations. If lang is omitted, the next fully-translated language is used automatically.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lang": {"type": "string", "description": "Target language code (optional; auto-advances)"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "assemble",
            "description": "Align synthesized speech to the original timeline and export final mp3 + SRT + transcript for a language. If lang is omitted, the next synthesized language is used automatically.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lang": {"type": "string", "description": "Target language code (optional; auto-advances)"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "verify",
            "description": "Check outputs: files exist, durations within tolerance, SRT cue count matches segments.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finalize",
            "description": "Finish with a summary report of what was produced.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "One-paragraph summary"},
                },
                "required": ["summary"],
            },
        },
    },
]


class ToolSession:
    """Stateful executor shared by agent loop and deterministic pipeline."""

    def __init__(self, cfg: Config, audio_path: str, specs: list[LangSpec], work_dir: str):
        self.cfg = cfg
        self.audio_path = audio_path
        self.specs = {s.code: s for s in specs}
        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.transcript: Transcript | None = None
        self.chunks: dict[str, list] = {}
        self.translated: dict[str, dict[int, str]] = {}
        self.durations: dict[str, list[float]] = {}
        self.seg_wavs: dict[str, list[str]] = {}
        self.artifacts: dict[str, dict] = {}
        self.verified: dict = {}
        self._asr = None
        self._translate = None
        self._tts = None

    # ---- backend accessors (lazy) --------------------------------------
    def asr(self):
        if self._asr is None:
            self._asr = registry.create_asr(self.cfg.asr_backend, self.cfg)
        return self._asr

    def translate(self):
        if self._translate is None:
            self._translate = registry.create_translate(self.cfg.translate_backend, self.cfg)
        return self._translate

    def tts(self):
        if self._tts is None:
            self._tts = registry.create_tts(self.cfg.tts_backend, self.cfg)
        return self._tts

    def lang_dir(self, code: str) -> Path:
        d = self.work_dir / code
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ---- tools -----------------------------------------------------------
    # path / chunk_index are optional on purpose: real LLMs emit empty-args
    # tool calls; stateful defaults (session audio path, auto-advancing
    # chunk) keep those calls from failing the loop.

    def _seg_text(self, lang: str, idx: int) -> str:
        """Translation text for a segment in a language (per-lang store, NOT
        the shared Segment.translation, which a later language overwrites)."""
        return self.translated.get(lang, {}).get(idx, "")

    def t_inspect_audio(self, path: str | None = None) -> dict:
        path = path or self.audio_path
        try:
            dur = probe_duration(path)
        except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
            return {"ok": False, "reason": f"cannot read audio: {e}"}
        return {"ok": True, "duration": round(dur, 3), "exists": Path(path).exists()}

    def t_transcribe(self, path: str | None = None) -> dict:
        path = path or self.audio_path
        try:
            tr = self.asr().transcribe(path)
        except BackendError as e:
            return {"ok": False, "reason": e.reason}
        if not tr.segments:
            return {"ok": False, "reason": "transcription produced no segments"}
        self.transcript = tr
        for code in self.specs:
            self.chunks[code] = chunk_segments(tr.segments, self.cfg.max_chunk_chars)
        return {
            "ok": True,
            "language": tr.language,
            "duration": round(tr.duration, 2),
            "segments": len(tr.segments),
            "chunks": {c: len(ch) for c, ch in self.chunks.items()},
        }

    def t_translate_chunk(self, lang: str, chunk_index: int | None = None) -> dict:
        if lang not in self.specs:
            return {"ok": False, "reason": f"unknown language '{lang}'"}
        if self.transcript is None:
            return {"ok": False, "reason": "transcribe first"}
        chunks = self.chunks[lang]
        store = self.translated.setdefault(lang, {})
        if chunk_index is None:
            # auto-advance: first chunk with an untranslated segment
            chunk_index = next(
                (i for i, ch in enumerate(chunks) if any(s.idx not in store for s in ch)),
                None,
            )
            if chunk_index is None:
                return {"ok": True, "already_done": True, "chunks": len(chunks)}
        if not (0 <= chunk_index < len(chunks)):
            return {"ok": False, "reason": f"chunk_index {chunk_index} out of range 0..{len(chunks)-1}"}
        chunk = chunks[chunk_index]
        before, after = context_for(chunks, chunk_index)
        glossary = {
            src: per_lang.get(lang, "")
            for src, per_lang in self.cfg.glossary().items()
        }
        glossary = {k: v for k, v in glossary.items() if v}
        try:
            out = self.translate().translate_batch(
                [s.text for s in chunk],
                target_lang=lang,
                context_before=before,
                context_after=after,
                glossary=glossary,
            )
        except BackendError as e:
            return {"ok": False, "reason": e.reason}
        if len(out) != len(chunk):
            return {"ok": False, "reason": f"backend returned {len(out)} for {len(chunk)}"}
        for seg, t in zip(chunk, out):
            store[seg.idx] = t
        return {"ok": True, "segments": len(chunk), "sample": out[0][:80]}

    def _ready(self, lang: str) -> bool:
        """All segments translated for this language (per-lang store)."""
        if self.transcript is None:
            return False
        store = self.translated.get(lang, {})
        return all(s.idx in store for s in self.transcript.segments)

    def t_synthesize(self, lang: str | None = None) -> dict:
        if self.transcript is None:
            return {"ok": False, "reason": "transcribe first"}
        if lang is None:
            # auto-advance: first fully-translated language not yet synthesized
            lang = next(
                (c for c in self.specs if self._ready(c) and c not in self.durations),
                None,
            )
            if lang is None:
                if all(c in self.durations for c in self.specs):
                    return {"ok": True, "already_done": True}
                return {"ok": False, "reason": "no language is fully translated yet"}
        if lang not in self.specs:
            return {"ok": False, "reason": f"unknown language '{lang}'"}
        store = self.translated.get(lang, {})
        missing = [s.idx for s in self.transcript.segments if s.idx not in store]
        if missing:
            return {"ok": False, "reason": f"'{lang}': {len(missing)} segments not translated yet (e.g. idx {missing[:3]})"}
        spec = self.specs[lang]
        d = self.lang_dir(lang)
        durations: list[float] = []
        seg_wavs: list[str] = []
        for seg in self.transcript.segments:
            text = normalize(self._seg_text(lang, seg.idx), spec.code)
            mp3_path = d / f"seg_{seg.idx:04d}.mp3"
            wav_path = d / f"seg_{seg.idx:04d}.wav"
            try:
                dur = self.tts().synthesize(text, spec.voice, 1.0, str(mp3_path))
                to_wav(str(mp3_path), str(wav_path), self.cfg.sample_rate)
            except BackendError as e:
                return {"ok": False, "reason": f"seg {seg.idx}: {e.reason}"}
            durations.append(dur)
            seg_wavs.append(str(wav_path))
        self.durations[lang] = durations
        self.seg_wavs[lang] = seg_wavs
        return {"ok": True, "segments": len(durations), "total_speech": round(sum(durations), 1)}

    def t_assemble(self, lang: str | None = None) -> dict:
        if self.transcript is None:
            return {"ok": False, "reason": "transcribe first"}
        if lang is None:
            # auto-advance: first synthesized language not yet assembled
            lang = next(
                (c for c in self.specs if c in self.durations and c not in self.artifacts),
                None,
            )
            if lang is None:
                if all(c in self.artifacts for c in self.specs):
                    return {"ok": True, "already_done": True}
                return {"ok": False, "reason": "no language is synthesized yet"}
        if lang not in self.durations:
            return {"ok": False, "reason": f"'{lang}' not synthesized yet"}
        spec = self.specs[lang]
        d = self.lang_dir(lang)
        durations = self.durations[lang]
        seg_wavs = self.seg_wavs[lang]
        try:
            placements = compute_placements(
                self.transcript.segments, durations, self.cfg.rate_cap
            )
            for p in placements:
                if p.rate > 1.01:
                    seg = self.transcript.segments[p.seg_idx]
                    text = normalize(self._seg_text(lang, p.seg_idx), spec.code)
                    mp3_path = d / f"seg_{p.seg_idx:04d}.mp3"
                    dur = self.tts().synthesize(text, spec.voice, p.rate, str(mp3_path))
                    to_wav(str(mp3_path), seg_wavs[p.seg_idx], self.cfg.sample_rate)
                    p.dur = round(dur / p.rate, 3)
            wav_out = d / "full.wav"
            assemble_timeline(
                placements, seg_wavs, self.transcript.duration,
                str(wav_out), self.cfg.sample_rate,
            )
            audio = encode_mp3(str(wav_out), str(d / f"podcast.{lang}.mp3"), self.cfg.mp3_bitrate)
            cues = [
                SrtCue(
                    start=round(p.start, 3),
                    end=round(p.start + p.dur, 3),
                    text=normalize(self._seg_text(lang, p.seg_idx), spec.code),
                )
                for p in placements
            ]
            srt_path = d / f"podcast.{lang}.srt"
            write_srt(cues, str(srt_path))
            md_path = d / f"transcript.{lang}.md"
            lines = [f"# Transcript — {spec.name} ({spec.code})", ""]
            for seg in self.transcript.segments:
                lines.append(f"**{seg.start:.1f}s**  {seg.text}\n> {self._seg_text(lang, seg.idx)}")
            md_path.write_text("\n".join(lines), encoding="utf-8")
            self.artifacts[lang] = {
                "audio": str(audio), "srt": str(srt_path), "transcript": str(md_path),
                "placements": placements,
            }
            return {
                "ok": True,
                "audio": str(audio),
                "srt": str(srt_path),
                "speedups": sum(1 for p in placements if p.rate > 1.01),
            }
        except BackendError as e:
            return {"ok": False, "reason": e.reason}

    def t_verify(self) -> dict:
        from podtrans.agent.verify import verify_outputs

        res = verify_outputs(self.artifacts, self.transcript, self.cfg)
        self.verified = res
        return {"ok": res["ok"], "reason": res.get("reason", ""), "checks": res["checks"]}


def build_system_prompt(specs: list[LangSpec], audio_path: str) -> str:
    langs = ", ".join(f"{s.name} ({s.code})" for s in specs)
    return (
        "You orchestrate a podcast translation pipeline. The input is a Chinese "
        f"podcast audio file: {audio_path}. Produce versions in: {langs}.\n"
        "Workflow: inspect_audio -> transcribe -> for each language: translate_chunk "
        "until all chunks are done -> synthesize -> assemble. Then verify, and if "
        "anything fails, read the reason and retry the failed step (a TTS segment can "
        "be retried by re-running synthesize). Finish with finalize(summary).\n"
        "All arguments are optional: omitted chunk_index advances chunks, omitted "
        "lang advances languages. Do not skip steps and do not call verify before "
        "assemble for all languages."
    )


def filter_arguments(tool_name: str, arguments: dict) -> dict:
    """Drop keys the model hallucinated (SDK-injected _raw/arguments, unknown
    fields) and coerce types to the declared JSON schema. Real LLM tool calls
    are messy; strict **kwargs dispatch fails on the junk, which poisons the
    loop. Returns a dict safe to pass to the handler.

    Raises TypeError when a declared argument is missing or un-coercible so
    the loop can report 'bad arguments' instead of crashing.
    """
    schema = next(
        (
            t["function"]
            for t in TOOL_SCHEMAS
            if t["function"]["name"] == tool_name
        ),
        None,
    )
    if schema is None:
        return arguments  # unknown tool -> handler lookup will fail with reason
    props: dict[str, dict] = schema["parameters"].get("properties", {})
    required: set[str] = set(schema["parameters"].get("required", []))
    clean: dict = {}
    for key, value in arguments.items():
        if key not in props:
            continue  # junk key: drop silently
        ptype = props[key].get("type")
        try:
            if ptype == "integer" and not isinstance(value, bool):
                clean[key] = int(value)
            elif ptype == "string":
                clean[key] = str(value)
            elif ptype == "boolean":
                clean[key] = bool(value)
            else:
                clean[key] = value
        except (TypeError, ValueError):
            raise TypeError(f"cannot coerce {key!r} to {ptype}")
    missing = required - set(clean)
    if missing:
        raise TypeError(f"missing required arguments: {sorted(missing)}")
    return clean
