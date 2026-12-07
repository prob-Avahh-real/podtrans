"""DeepSeek (OpenAI-compatible) translation backend.

Batch translation with glossary injection and neighbour context. JSON-mode
output for strict parsing; one retry with an explicit reason on parse failure.
"""
from __future__ import annotations

import json

from podtrans.backends.base import BackendError, TranslateBackend
from podtrans.config import LANG_NAMES


class DeepseekBackend(TranslateBackend):
    kind = "translate"

    def __init__(self, cfg):
        self.cfg = cfg
        self._client = None

    def _load(self):
        if self._client is None:
            import os

            try:
                from openai import OpenAI
            except ImportError as e:
                raise BackendError(f"openai package not installed ({e})") from e
            key = self.cfg.llm.api_key or os.environ.get("DEEPSEEK_API_KEY", "")
            if not key:
                raise BackendError(
                    "no API key: set DEEPSEEK_API_KEY or llm.api_key in config"
                )
            self._client = OpenAI(
                base_url=self.cfg.llm.base_url, api_key=key, timeout=120
            )
        return self._client

    def translate_batch(
        self,
        texts: list[str],
        target_lang: str,
        context_before: str = "",
        context_after: str = "",
        glossary: dict[str, str] | None = None,
    ) -> list[str]:
        client = self._load()
        tgt_name = LANG_NAMES.get(target_lang, target_lang)
        numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(texts))
        gloss_lines = "\n".join(
            f"- {src} -> {dst}" for src, dst in (glossary or {}).items() if dst
        )
        system = (
            "You are a professional podcast translator, translating spoken "
            f"Chinese into {tgt_name}. Preserve meaning, tone, names and "
            "numbers exactly; keep it natural for spoken delivery. Never add "
            "explanations or omit content."
        )
        if gloss_lines:
            system += (
                "\n\nTerminology glossary (use these translations exactly):\n"
                + gloss_lines
            )
        user = (
            f"Translate the following {len(texts)} segments into {tgt_name}. "
            "Respond with ONLY a JSON object: {\"translations\": [\"...\", ...]} "
            "with one string per segment, in order.\n\n"
        )
        if context_before:
            user += f"[Previous segment, for context only]: {context_before}\n"
        user += f"[Segments to translate]:\n{numbered}\n"
        if context_after:
            user += f"[Next segment, for context only]: {context_after}\n"
        last_err = ""
        for attempt in (1, 2):
            try:
                resp = client.chat.completions.create(
                    model=self.cfg.llm.model,
                    temperature=self.cfg.llm.temperature,
                    response_format={"type": "json_object"},
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                )
                payload = json.loads(resp.choices[0].message.content or "")
                out = payload.get("translations")
                if isinstance(out, list) and len(out) == len(texts):
                    return [str(t) for t in out]
                last_err = (
                    f"malformed response: expected {len(texts)} translations, "
                    f"got {type(out).__name__}"
                )
            except Exception as e:  # network / API / JSON errors all retryable here  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
                last_err = f"{type(e).__name__}: {e}"
        raise BackendError(f"translation failed after 2 attempts ({last_err})")
