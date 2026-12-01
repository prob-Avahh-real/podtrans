"""Translation chunking: group segments into context-bounded batches.

Pure function: given segments and a source-char budget, return groups that
fit the budget while keeping neighbouring context (prev/next segment text)
available to the translation prompt.
"""
from __future__ import annotations

from .models import Segment


def chunk_segments(segments: list[Segment], max_chars: int = 1200) -> list[list[Segment]]:
    """Split segments into chunks whose combined text length <= max_chars.

    A single segment longer than max_chars becomes its own chunk (never
    dropped, never split mid-sentence by force).
    """
    chunks: list[list[Segment]] = []
    cur: list[Segment] = []
    cur_len = 0
    for seg in segments:
        text_len = len(seg.text)
        if cur and cur_len + text_len > max_chars:
            chunks.append(cur)
            cur, cur_len = [], 0
        cur.append(seg)
        cur_len += text_len
    if cur:
        chunks.append(cur)
    return chunks


def context_for(chunks: list[list[Segment]], chunk_index: int) -> tuple[str, str]:
    """Previous/next neighbour text (source language) for translation context."""
    prev_text = chunks[chunk_index - 1][-1].text if chunk_index > 0 else ""
    next_text = chunks[chunk_index + 1][0].text if chunk_index + 1 < len(chunks) else ""
    return prev_text, next_text
