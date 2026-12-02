"""Backend contracts. Every backend kind implements one of these interfaces;
failures raise BackendError with an observable `reason`."""
from __future__ import annotations

from abc import ABC, abstractmethod

from podtrans.core.models import Segment, Transcript


class BackendError(Exception):
    def __init__(self, reason: str, empty: bool = False):
        self.reason = reason
        self.empty = empty  # no speech detected (window may be silence)
        super().__init__(reason)


class AsrBackend(ABC):
    kind = "asr"

    @abstractmethod
    def transcribe(self, audio_path: str) -> Transcript:
        """Speech-to-text with timestamps."""


class TranslateBackend(ABC):
    kind = "translate"

    @abstractmethod
    def translate_batch(
        self,
        texts: list[str],
        target_lang: str,
        context_before: str = "",
        context_after: str = "",
        glossary: dict[str, str] | None = None,
    ) -> list[str]:
        """Translate `texts` (order preserved) into target_lang.

        `glossary`: {source_term: target_term} injected into the prompt.
        """


class TtsBackend(ABC):
    kind = "tts"

    @abstractmethod
    def synthesize(
        self, text: str, voice: str, rate: float, out_path: str
    ) -> float:
        """Speak `text` into out_path (mp3). Returns duration in seconds."""


def validate_segment_shape(texts: list[str], segments: list[Segment]) -> None:
    if len(texts) != len(segments):
        raise ValueError(
            f"translate_batch got {len(texts)} texts for {len(segments)} segments"
        )
