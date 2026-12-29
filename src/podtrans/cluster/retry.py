"""Retry policy: exponential backoff with full jitter."""
from __future__ import annotations

import random


def backoff_seconds(
    attempt: int,
    *,
    base: float = 0.05,
    cap: float = 2.0,
    rng: random.Random | None = None,
) -> float:
    """Delay before retry `attempt` (1-based). Full jitter in [0, exp]."""
    if attempt < 1:
        attempt = 1
    exp = min(cap, base * (2 ** (attempt - 1)))
    r = rng.random() if rng is not None else random.random()
    return exp * r
