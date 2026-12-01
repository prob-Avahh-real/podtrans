"""SRT write/parse (round-trip safe)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class SrtCue:
    start: float
    end: float
    text: str


def _ts(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(cues: list[SrtCue], path: str) -> None:
    lines = []
    for i, cue in enumerate(cues, start=1):
        lines += [str(i), f"{_ts(cue.start)} --> {_ts(cue.end)}", cue.text, ""]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def _parse_ts(ts: str) -> float:
    h, m, s = ts.replace(",", ".").split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def parse_srt(path: str) -> list[SrtCue]:
    cues: list[SrtCue] = []
    with open(path, encoding="utf-8") as f:
        blocks = [b for b in f.read().replace("\r\n", "\n").split("\n\n") if b.strip()]
    for block in blocks:
        lines = [ln for ln in block.split("\n") if ln.strip()]
        if len(lines) < 2 or "-->" not in lines[1]:
            continue
        start_s, end_s = lines[1].split("-->")
        cues.append(
            SrtCue(
                start=_parse_ts(start_s.strip()),
                end=_parse_ts(end_s.strip()),
                text="\n".join(lines[2:]),
            )
        )
    return cues
