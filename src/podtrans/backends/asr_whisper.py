"""Local faster-whisper ASR backend."""
from __future__ import annotations

from podtrans.backends.base import AsrBackend, BackendError
from podtrans.core.audio import probe_duration
from podtrans.core.models import Segment, Transcript


class WhisperLocalBackend(AsrBackend):
    kind = "asr"

    def __init__(self, cfg):
        self.cfg = cfg
        self._model = None

    def _load(self):
        if self._model is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError as e:
                raise BackendError(
                    f"faster-whisper not installed ({e}); "
                    "pip install faster-whisper"
                ) from e
            try:
                self._model = WhisperModel(
                    self.cfg.asr_model,
                    device=self.cfg.asr_device,
                    compute_type=self.cfg.asr_compute,
                    cpu_threads=self.cfg.asr_threads,
                )
            except Exception as e:  # model download / load failures are varied
                raise BackendError(
                    f"whisper model '{self.cfg.asr_model}' load failed: {e}"
                ) from e
        return self._model

    def transcribe(self, audio_path: str) -> Transcript:
        model = self._load()
        try:
            segments_iter, info = model.transcribe(audio_path, vad_filter=True)
            segments = [
                Segment(idx=i, start=s.start, end=s.end, text=s.text.strip())
                for i, s in enumerate(segments_iter)
            ]
        except Exception as e:
            raise BackendError(f"whisper transcription failed: {e}") from e
        if not segments:
            raise BackendError(
                f"whisper produced no segments for {audio_path} (reason: empty output)",
                empty=True,
            )
        return Transcript(
            language=info.language,
            duration=probe_duration(audio_path),
            segments=segments,
        )
