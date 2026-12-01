"""LLM brain: thin OpenAI-compatible chat client with tool-call parsing.

Deliberately dumb: the brain only chats; all knowledge of the pipeline lives
in tools.py. Swap providers by changing base_url/model in config.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, cast


class BrainError(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class ChatResponse:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"


class Brain:
    def __init__(self, cfg):
        self.cfg = cfg
        self._client = None

    def _load(self):
        if self._client is None:
            try:
                from openai import OpenAI
            except ImportError as e:
                raise BrainError(f"openai package not installed ({e})") from e
            key = self.cfg.llm.api_key or os.environ.get("DEEPSEEK_API_KEY", "")
            if not key:
                raise BrainError("no API key: set DEEPSEEK_API_KEY or llm.api_key")
            self._client = OpenAI(
                base_url=self.cfg.llm.base_url, api_key=key, timeout=120
            )
        return self._client

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> ChatResponse:
        client = self._load()
        try:
            if tools:
                resp = client.chat.completions.create(
                    model=self.cfg.llm.model,
                    temperature=self.cfg.llm.temperature,
                    messages=cast(Any, messages),
                    tools=cast(Any, tools),
                )
            else:
                resp = client.chat.completions.create(
                    model=self.cfg.llm.model,
                    temperature=self.cfg.llm.temperature,
                    messages=cast(Any, messages),
                )
            msg = resp.choices[0].message
            tool_calls = []
            for tc in msg.tool_calls or []:
                fn = getattr(tc, "function", None)
                if fn is None:
                    continue
                try:
                    args = json.loads(fn.arguments or "{}")
                except json.JSONDecodeError:
                    args = {"_raw": fn.arguments}
                tool_calls.append(ToolCall(id=tc.id, name=fn.name, arguments=args))
            return ChatResponse(
                content=msg.content or "",
                tool_calls=tool_calls,
                finish_reason=resp.choices[0].finish_reason or "stop",
            )
        except BrainError:
            raise
        except Exception as e:
            raise BrainError(f"{type(e).__name__}: {e}") from e
