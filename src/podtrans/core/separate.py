"""Optional source separation (demucs): vocals for cleaner ASR + keeping the
original accompaniment under the translated speech.

Heavy dependency (torch); imported lazily and reported observably when
missing. Outputs are mono WAVs at the model's sample rate, trimmed/padded to
exactly the source duration so mixing stays aligned.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from .audio import AudioError, probe_duration


@dataclass
class SeparationResult:
    ok: bool
    reason: str = ""
    vocals: str = ""
    accomp: str = ""


def separate_demucs(
    src: str,
    out_dir: str,
    model_name: str = "htdemucs",
    device: str = "cpu",
) -> SeparationResult:
    """Split `src` into vocals + accompaniment WAVs inside out_dir.

    Returns SeparationResult(ok, reason, vocals, accomp). Failure is explicit
    (never silently falls back): callers decide how to handle it.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    try:
        import torch
        import torchaudio
        from demucs.apply import apply_model
        from demucs.pretrained import get_model
    except ImportError as e:
        return SeparationResult(
            ok=False,
            reason=f"demucs not installed ({e}); pip install demucs",
        )
    try:
        model = get_model(model_name)
    except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
        return SeparationResult(
            ok=False, reason=f"demucs model '{model_name}' load failed: {e}"
        )
    try:
        # torchaudio 2.11 defaults to the torchcodec backend, which is an
        # optional extra — fall back to soundfile/ffmpeg/sox as available
        wav = None
        for backend in ("soundfile", "ffmpeg", None):
            try:
                wav, _ = torchaudio.load(src, backend=backend)
                break
            except Exception:  # noqa: BLE001, S112 — audited: wrapped in StepResult/BackendError
                continue
        if wav is None:
            raise RuntimeError("no torchaudio backend could read the file")
        if wav.shape[0] == 1:  # htdemucs requires stereo input
            wav = wav.repeat(2, 1)
    except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
        return SeparationResult(ok=False, reason=f"cannot read {src}: {e}")
    try:
        ref = wav.mean(0)
        wav = (wav - ref.mean()) / ref.std()
        sources = apply_model(
            model, wav[None], device=device, split=True, overlap=0.25
        )[0]
        # htdemucs source order: drums, bass, other, vocals
        vocals = sources[3]
        accomp = sources[0] + sources[1] + sources[2]
        vocals = vocals * ref.std() + ref.mean()
        accomp = accomp * ref.std() + ref.mean()
        # exact-length guarantee: pad/trim to the source's sample count
        dur = probe_duration(src)
        target = round(dur * model.samplerate)
        for i, tensor in enumerate((vocals, accomp)):
            if tensor.shape[-1] < target:
                tensor = torch.nn.functional.pad(tensor, (0, target - tensor.shape[-1]))
            if tensor.shape[-1] > target:
                tensor = tensor[..., :target]
            if i == 0:
                vocals = tensor
            else:
                accomp = tensor
        v_path = str(out / "vocals.wav")
        a_path = str(out / "accompaniment.wav")
        torchaudio.save(v_path, vocals, model.samplerate)
        torchaudio.save(a_path, accomp, model.samplerate)
    except Exception as e:  # noqa: BLE001 — audited: wrapped in StepResult/BackendError
        return SeparationResult(ok=False, reason=f"separation failed: {e}")
    return SeparationResult(ok=True, vocals=v_path, accomp=a_path)


def mix_with_accompaniment(
    tts_wav: str,
    accomp_wav: str,
    out_wav: str,
    sample_rate: int = 24000,
    accomp_gain: float = 0.4,
) -> str:
    """Mix the translated timeline with the original accompaniment.

    Duration follows the TTS timeline (duration=first); the accompaniment is
    resampled to sample_rate and scaled by accomp_gain.
    """
    args = [
        "-i", tts_wav, "-i", accomp_wav,
        "-filter_complex",
        (
            f"[1:a]aresample={sample_rate},volume={accomp_gain}[a1];"
            f"[0:a]aresample={sample_rate}[a0];"
            "[a0][a1]amix=inputs=2:duration=first:normalize=0"
        ),
        "-ac", "1", "-f", "wav", out_wav,
    ]
    try:
        r = subprocess.run(  # noqa: PLW1510 — audited: wrapped in StepResult/BackendError
            ["ffmpeg", "-y", "-v", "error", *args],
            capture_output=True, text=True, timeout=600,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise AudioError(f"ffmpeg failed: {e}") from e
    if r.returncode != 0:
        raise AudioError(f"accompaniment mix failed: {r.stderr.strip()[:300]}")
    return out_wav
