"""Domain models: plain data, no I/O. `ok/reason` everywhere a step can fail."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Segment:
    idx: int
    start: float          # seconds
    end: float            # seconds
    text: str             # source-language text
    translation: str = "" # filled per target language


@dataclass
class Transcript:
    language: str
    duration: float
    segments: list[Segment] = field(default_factory=list)


@dataclass
class Placement:
    """Where one synthesized segment sits on the output timeline."""
    seg_idx: int
    start: float          # seconds on output timeline
    dur: float            # seconds of the (rate-adjusted) audio
    rate: float           # TTS speed factor used (1.0 = natural)


@dataclass
class StepResult:
    ok: bool
    reason: str = ""
    data: dict = field(default_factory=dict)

    @classmethod
    def success(cls, **data) -> "StepResult":
        return cls(ok=True, data=data)

    @classmethod
    def failure(cls, reason: str, **data) -> "StepResult":
        return cls(ok=False, reason=reason, data=data)
