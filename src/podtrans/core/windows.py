"""Windowed processing primitives for long audio.

Pure functions, no I/O: planning windows over a long file, deciding which
transcribed segments belong to which window (overlap dedup), and offsetting
segment timestamps into global time.

Strategy: consecutive windows overlap by `overlap_sec`; a segment belongs to
the window in which its *start* falls, but segments starting inside the
overlap tail of a window are dropped (the next window covers them). This
makes window audio concatenate seamlessly at segment boundaries.
"""
from __future__ import annotations

from dataclasses import dataclass

from podtrans.core.models import Segment


@dataclass(frozen=True)
class Window:
    index: int
    start: float        # global start, seconds
    length: float       # window duration, seconds (clip length for ffmpeg)
    keep_min: float     # relative start >= keep_min is kept (dedup head)
    keep_max: float     # relative start <  keep_max is kept (dedup tail)

    @property
    def end(self) -> float:
        return self.start + self.length


def plan_windows(
    duration: float, window_sec: float, overlap_sec: float
) -> list[Window]:
    """Split [0, duration) into overlapping windows.

    Raises ValueError on bad parameters (non-positive duration/window,
    overlap >= window). Returns [] for zero duration.
    """
    if duration <= 0:
        return []
    if window_sec <= 0:
        raise ValueError("window_sec must be > 0")
    if overlap_sec < 0 or overlap_sec >= window_sec:
        raise ValueError("overlap_sec must be in [0, window_sec)")
    if duration <= window_sec:
        return [Window(index=0, start=0.0, length=duration,
                       keep_min=0.0, keep_max=duration)]
    windows: list[Window] = []
    start = 0.0
    index = 0
    while start < duration:
        length = min(window_sec, duration - start)
        is_last = start + length >= duration
        windows.append(
            Window(
                index=index,
                start=start,
                length=length,
                # windows keep everything from their own start; only the tail
                # beyond the next window's start is dropped, so the kept
                # ranges of consecutive windows are contiguous and gapless
                keep_min=0.0,
                keep_max=length if is_last else length - overlap_sec,
            )
        )
        # Stop after the covering window. Incrementing `start` past a last
        # window whose end equals `duration` used to emit a sliver tail when
        # MP3 encoder padding made probe_duration a few dozen ms long
        # (e.g. 12.048s for a 12s file) — ffmpeg then wrote a 0-frame WAV.
        if is_last:
            break
        start += window_sec - overlap_sec
        index += 1
    return windows


def keep_segment(seg: Segment, win: Window) -> bool:
    """Segment belongs to this window.

    `seg` timestamps are window-relative (a fresh transcription of the cut
    window audio starts at 0), so compare directly against the keep range.
    """
    return win.keep_min <= seg.start < win.keep_max


def offset_segments(segments: list[Segment], delta: float) -> list[Segment]:
    """Shift segment timestamps by delta seconds (relative -> global)."""
    return [
        Segment(idx=seg.idx, start=seg.start + delta, end=seg.end + delta, text=seg.text)
        for seg in segments
    ]


def renumber_segments(segments: list[Segment]) -> list[Segment]:
    """Reassign contiguous global idx in start order."""
    return [
        Segment(idx=i, start=seg.start, end=seg.end, text=seg.text)
        for i, seg in enumerate(sorted(segments, key=lambda s: s.start))
    ]
