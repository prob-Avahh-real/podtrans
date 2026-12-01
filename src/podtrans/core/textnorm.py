"""Per-language text normalization before TTS.

Strategy table, not if-chains per case: NORMALIZE_STEPS[lang] lists named
transformers. Adding a language = adding a row (possibly empty); adding a
transformer = one function + table entry.
"""
from __future__ import annotations

import re

_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
_MARKDOWN_RE = re.compile(r"[*_`#~>|]")
_WS_RE = re.compile(r"[ \t]+")
_PUNCT_SPACE_RE = re.compile(r"\s+([,.!?;:%%)])")


def _strip_markdown(text: str) -> str:
    return _MARKDOWN_RE.sub("", text)


def _ascii_digits(text: str) -> str:
    return text.translate(_FULLWIDTH_DIGITS)


def _collapse_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _fix_punct_spacing(text: str) -> str:
    return _PUNCT_SPACE_RE.sub(r"\1", text)


# Each row: transformers applied left-to-right for that language.
NORMALIZE_STEPS: dict[str, list[str]] = {
    "en": ["strip_markdown", "ascii_digits", "collapse_ws", "fix_punct_spacing"],
    "es": ["strip_markdown", "ascii_digits", "collapse_ws", "fix_punct_spacing"],
    "ja": ["strip_markdown", "ascii_digits", "collapse_ws"],
    "fr": ["strip_markdown", "ascii_digits", "collapse_ws", "fix_punct_spacing"],
    "ko": ["strip_markdown", "ascii_digits", "collapse_ws"],
    "de": ["strip_markdown", "ascii_digits", "collapse_ws", "fix_punct_spacing"],
    "pt": ["strip_markdown", "ascii_digits", "collapse_ws", "fix_punct_spacing"],
    "ru": ["strip_markdown", "ascii_digits", "collapse_ws", "fix_punct_spacing"],
    "it": ["strip_markdown", "ascii_digits", "collapse_ws", "fix_punct_spacing"],
    "id": ["strip_markdown", "ascii_digits", "collapse_ws", "fix_punct_spacing"],
    "vi": ["strip_markdown", "ascii_digits", "collapse_ws", "fix_punct_spacing"],
    "th": ["strip_markdown", "ascii_digits", "collapse_ws"],
    "ar": ["strip_markdown", "ascii_digits", "collapse_ws"],
}

TRANSFORMERS = {
    "strip_markdown": _strip_markdown,
    "ascii_digits": _ascii_digits,
    "collapse_ws": _collapse_ws,
    "fix_punct_spacing": _fix_punct_spacing,
}


def normalize(text: str, lang: str) -> str:
    for step in NORMALIZE_STEPS.get(lang, ["collapse_ws"]):
        text = TRANSFORMERS[step](text)
    return text
