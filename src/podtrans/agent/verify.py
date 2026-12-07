"""QC verification: machine-checkable claims about the outputs.

Checks (each with ok/reason):
  1. every expected artifact file exists and is non-empty
  2. final audio duration within [dur_min_ratio, dur_max_ratio] of source
  3. SRT cue count == transcript segment count
  4. SRT is parseable and monotonic
"""
from __future__ import annotations

from pathlib import Path

from podtrans.core.audio import probe_duration
from podtrans.core.srt import parse_srt


def verify_outputs(
    artifacts: dict[str, dict], transcript, cfg
) -> dict:
    checks: list[dict] = []
    ok = True
    if not artifacts:
        return {"ok": False, "reason": "no artifacts produced", "checks": checks}
    for lang, art in artifacts.items():
        for key in ("audio", "srt", "transcript"):
            path = art.get(key, "")
            if not path or not Path(path).exists():
                checks.append({"ok": False, "item": f"{lang}:{key}", "reason": "missing file"})
                ok = False
            elif Path(path).stat().st_size == 0:
                checks.append({"ok": False, "item": f"{lang}:{key}", "reason": "empty file"})
                ok = False
            else:
                checks.append({"ok": True, "item": f"{lang}:{key}", "reason": "present"})
        if art.get("audio"):
            try:
                dur = probe_duration(art["audio"])
                src = transcript.duration if transcript else None
                if src:
                    ratio = dur / src
                    lo, hi = cfg.dur_min_ratio, cfg.dur_max_ratio
                    if not (lo <= ratio <= hi):
                        checks.append({
                            "ok": False,
                            "item": f"{lang}:duration",
                            "reason": f"output {dur:.1f}s vs source {src:.1f}s (ratio {ratio:.2f} outside {lo}-{hi})",
                        })
                        ok = False
                    else:
                        checks.append({
                            "ok": True,
                            "item": f"{lang}:duration",
                            "reason": f"{dur:.1f}s vs source {src:.1f}s (ratio {ratio:.2f})",
                        })
            except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
                checks.append({"ok": False, "item": f"{lang}:duration", "reason": f"probe failed: {e}"})
                ok = False
        if art.get("srt") and transcript:
            try:
                cues = parse_srt(art["srt"])
                if len(cues) != len(transcript.segments):
                    checks.append({
                        "ok": False,
                        "item": f"{lang}:srt_count",
                        "reason": f"{len(cues)} cues vs {len(transcript.segments)} segments",
                    })
                    ok = False
                else:
                    times = [c.start for c in cues]
                    if times != sorted(times):
                        checks.append({"ok": False, "item": f"{lang}:srt_order", "reason": "non-monotonic"})
                        ok = False
                    else:
                        checks.append({"ok": True, "item": f"{lang}:srt", "reason": f"{len(cues)} cues, monotonic"})
            except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
                checks.append({"ok": False, "item": f"{lang}:srt", "reason": f"parse failed: {e}"})
                ok = False
    return {"ok": ok, "reason": "" if ok else "one or more checks failed", "checks": checks}
