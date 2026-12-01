"""Timeline alignment: place synthesized speech onto the original timeline.

Each translated segment is placed at its original start time. When the
synthesized speech is longer than its slot (the gap before the next segment),
a speed-up rate is applied (bounded by rate_cap). The result is a timeline
whose pacing matches the original episode, and whose timestamps feed the SRT.

Pure function: segments + durations in, placements out. Unit-testable without
any TTS.
"""
from __future__ import annotations

from .models import Placement, Segment


def _slot_for(segments: list[Segment], i: int, durations: list[float]) -> float:
    """Seconds available to segment i before the next one starts."""
    if i + 1 < len(segments):
        slot = segments[i + 1].start - segments[i].start
    else:
        # last segment: original speech slot plus breathing room
        slot = max(durations[i], segments[i].end - segments[i].start + 2.0)
    return max(slot, 0.1)


def compute_placements(
    segments: list[Segment],
    durations: list[float],
    rate_cap: float = 1.30,
) -> list[Placement]:
    """Map each segment to a (start, dur, rate) on the output timeline."""
    if len(segments) != len(durations):
        raise ValueError(
            f"len(segments)={len(segments)} != len(durations)={len(durations)}"
        )
    placements: list[Placement] = []
    for i, seg in enumerate(segments):
        dur = max(durations[i], 0.01)
        slot = _slot_for(segments, i, durations)
        rate = 1.0
        if dur > slot:
            rate = min(rate_cap, dur / slot)
            dur = dur / rate
        placements.append(
            Placement(seg_idx=i, start=seg.start, dur=round(dur, 3), rate=round(rate, 3))
        )
    return placements


def rate_percent(rate: float) -> str:
    """edge-tts rate string, e.g. 1.20 -> '+20%'."""
    pct = round((rate - 1.0) * 100)
    return f"{pct:+d}%"


def timeline_end(placements: list[Placement]) -> float:
    return max((p.start + p.dur for p in placements), default=0.0)
