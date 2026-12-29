"""Agent loop: brain (LLM) drives the tools; harness enforces the loop.

Stop conditions (all explicit): brain finalizes / max iterations / verify
passes / hard failure. If the brain is unreachable, the loop DEGRADES to the
deterministic pipeline and reports degraded=True instead of pretending the
agent ran — failures are observable, never disguised.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from podtrans.agent.brain import Brain, BrainError
from podtrans.agent.tools import (
    TOOL_SCHEMAS,
    ToolSession,
    build_system_prompt,
    filter_arguments,
)
from podtrans.config import Config, LangSpec
from podtrans.core.audio import AudioError, probe_duration


@dataclass
class AgentResult:
    ok: bool
    reason: str = ""
    degraded: bool = False
    steps: list[dict] = field(default_factory=list)
    artifacts: dict[str, dict] = field(default_factory=dict)
    verify: dict = field(default_factory=dict)
    summary: str = ""


def run_agent(
    cfg: Config, audio_path: str, specs: list[LangSpec], work_dir: str
) -> AgentResult:
    # Long inputs go straight to the windowed deterministic pipeline: the
    # agent's single-pass transcript cannot hold a 1h+ podcast, and pretending
    # otherwise would fail late. Degraded is observable, never disguised.
    try:
        dur = probe_duration(audio_path)
    except AudioError as e:
        return _degraded_pipeline(
            cfg, audio_path, specs, work_dir, f"probe failed ({e.reason})"
        )
    if dur > cfg.window_auto_min_sec:
        return _degraded_pipeline(
            cfg, audio_path, specs, work_dir,
            f"input {dur:.0f}s exceeds window_auto_min_sec="
            f"{cfg.window_auto_min_sec:.0f}s: agent skipped, windowed pipeline used",
        )

    session = ToolSession(cfg, audio_path, specs, work_dir)
    system = build_system_prompt(specs, audio_path)
    messages: list[dict] = [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": "Produce translated versions of this podcast. Inspect first, "
            "then follow the workflow to completion.",
        },
    ]

    try:
        brain = Brain(cfg)
        brain.chat([{"role": "user", "content": "ping"}])  # connectivity probe
    except BrainError as e:
        return _degraded_pipeline(
            cfg, audio_path, specs, work_dir, f"brain unavailable ({e.reason})"
        )

    handler: dict[str, Callable[..., dict]] = {
        "inspect_audio": session.t_inspect_audio,
        "transcribe": session.t_transcribe,
        "translate_chunk": session.t_translate_chunk,
        "synthesize": session.t_synthesize,
        "assemble": session.t_assemble,
        "verify": session.t_verify,
    }

    result = AgentResult(ok=True)
    summary = ""
    finalized = False
    for _ in range(cfg.agent_max_iter):
        try:
            resp = brain.chat(messages, tools=TOOL_SCHEMAS)
        except BrainError as e:
            return _degraded_pipeline(
                cfg, audio_path, specs, work_dir, f"brain failed mid-run ({e.reason})"
            )
        if resp.tool_calls:
            messages.append(
                {
                    "role": "assistant",
                    "content": resp.content or None,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": str(tc.arguments),
                            },
                        }
                        for tc in resp.tool_calls
                    ],
                }
            )
            for tc in resp.tool_calls:
                if tc.name == "finalize":
                    summary = str(tc.arguments.get("summary", ""))
                    result.steps.append({"tool": tc.name, "ok": True, "summary": summary})
                    finalized = True
                    break
                fn = handler.get(tc.name)
                if fn is None:
                    out = {"ok": False, "reason": f"unknown tool '{tc.name}'"}
                else:
                    try:
                        out = fn(**filter_arguments(tc.name, tc.arguments))
                    except TypeError as e:
                        out = {"ok": False, "reason": f"bad arguments: {e}"}
                    except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
                        out = {"ok": False, "reason": f"{type(e).__name__}: {e}"}
                result.steps.append({"tool": tc.name, **out})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": str(out)[:2000],
                    }
                )
            if finalized:
                break
        else:
            summary = summary or resp.content
            break
    else:
        result.ok = False
        result.reason = f"agent hit max_iter={cfg.agent_max_iter} without finalizing"
        return result

    verify = session.t_verify()
    result.verify = verify
    result.artifacts = session.artifacts
    result.summary = summary
    if not verify.get("ok") and session.artifacts:
        result.ok = False
        result.reason = f"verification failed: {verify.get('reason')}"
    return result


def _degraded_pipeline(
    cfg: Config, audio_path: str, specs: list[LangSpec], work_dir: str, reason: str
) -> AgentResult:
    """Deterministic fallback: same tool executors, no LLM loop."""
    from podtrans.pipeline import Pipeline

    result = AgentResult(ok=False, degraded=True, reason=reason)
    pipe = Pipeline(cfg, work_dir)
    pres = pipe.run(audio_path, specs)
    result.ok = pres.ok
    if pres.ok:
        result.artifacts = {
            code: {"audio": a.audio, "srt": a.srt, "transcript": a.transcript}
            for code, a in pres.artifacts.items()
        }
        from podtrans.agent.verify import verify_outputs

        result.verify = verify_outputs(result.artifacts, None, cfg)
    else:
        result.reason = f"degraded pipeline also failed: {pres.reason}"
    return result
