"""OpenAI-compatible ASR backend tests with a fake client (no network)."""
from __future__ import annotations

import subprocess

import pytest

from podtrans.backends.asr_openai import OpenAIAsrBackend
from podtrans.backends.base import BackendError
from podtrans.config import Config

pytestmark = pytest.mark.skipif(
    not __import__("shutil").which("ffmpeg"), reason="ffmpeg required"
)


class _Seg:
    def __init__(self, start, end, text):
        self.start, self.end, self.text = start, end, text


class _Resp:
    language = "zh"

    def __init__(self):
        self.segments = [_Seg(0.0, 1.5, "第一句"), _Seg(1.5, 3.0, "第二句")]


class _Transcriptions:
    def __init__(self, resp=None, error=None):
        self.resp = resp if resp is not None else _Resp()
        self.error = error
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        if self.error:
            raise self.error
        return self.resp


class _FakeClient:
    def __init__(self, resp=None, error=None):
        self.audio = type("Audio", (), {
            "transcriptions": _Transcriptions(resp, error)
        })()


def _make_src(tmp_path, secs=2.0):
    src = tmp_path / "src.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "anullsrc=r=24000:cl=mono", "-t", str(secs), str(src)],
        check=True,
    )
    return str(src)


def _backend(client, **cfg_kw):
    cfg = Config(**cfg_kw)
    b = OpenAIAsrBackend(cfg)
    b._client = client
    return b


def test_transcribes_segments_from_verbose_json(tmp_path):
    src = _make_src(tmp_path)
    client = _FakeClient()
    tr = client.audio.transcriptions
    b = _backend(client)
    t = b.transcribe(src)
    assert [s.text for s in t.segments] == ["第一句", "第二句"]
    assert [(s.start, s.end) for s in t.segments] == [(0.0, 1.5), (1.5, 3.0)]
    assert t.language == "zh"
    assert abs(t.duration - 2.0) < 0.1
    call = tr.calls[0]
    assert call["response_format"] == "verbose_json"
    assert call["model"] == "small"  # asr_openai_model empty -> asr_model


def test_model_override_and_dict_resp(tmp_path):
    src = _make_src(tmp_path)
    dict_resp = {
        "language": "en",
        "segments": [{"start": 0.0, "end": 1.0, "text": "hi"}],
    }
    client = _FakeClient(dict_resp)
    b = _backend(client, asr_openai_model="whisper-large")
    t = b.transcribe(src)
    assert t.segments[0].text == "hi"
    assert client.audio.transcriptions.calls[0]["model"] == "whisper-large"


def test_empty_segments_reports_empty_reason(tmp_path):
    src = _make_src(tmp_path)
    empty = type("R", (), {"language": "zh", "segments": []})()
    b = _backend(_FakeClient(empty))
    with pytest.raises(BackendError) as ei:
        b.transcribe(src)
    assert ei.value.empty


def test_api_failure_is_observable(tmp_path):
    src = _make_src(tmp_path)
    b = _backend(_FakeClient(error=RuntimeError("connection refused")))
    with pytest.raises(BackendError, match="connection refused"):
        b.transcribe(src)
