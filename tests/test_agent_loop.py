"""Agent loop with scripted fake brain + fake backends (no network).

Asserts: the loop executes tools in order, obeys stop conditions, and a
brain failure degrades to the deterministic pipeline path (observable).
"""
import shutil
import subprocess

import pytest

from podtrans.agent import loop as agent_loop
from podtrans.agent.brain import BrainError, ChatResponse, ToolCall
from podtrans.config import Config

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg required for fake TTS"
)


class FakeBrain:
    """Scripted: inspect -> transcribe -> translate_chunk x1 -> synthesize
    -> assemble -> verify -> finalize."""

    audio = "/x/audio.mp3"  # set by tests to a real file

    def __init__(self, cfg):
        self.cfg = cfg
        self.calls = 0
        self.real_turns = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        if messages == [{"role": "user", "content": "ping"}]:
            return ChatResponse(content="pong")
        self.real_turns += 1
        turn = self.real_turns
        seq = [
            ("inspect_audio", {"path": self.audio}),
            ("transcribe", {"path": self.audio}),
            ("translate_chunk", {"lang": "en", "chunk_index": 0}),
            ("synthesize", {"lang": "en"}),
            ("assemble", {"lang": "en"}),
            ("verify", {}),
        ]
        if turn <= len(seq):
            name, args = seq[turn - 1]
            return ChatResponse(
                content="",
                tool_calls=[
                    ToolCall(id=f"c{turn}", name=name, arguments=args)
                ],
            )
        return ChatResponse(
            content="", tool_calls=[ToolCall(
                id="final", name="finalize", arguments={"summary": "done"}
            )]
        )


class FakeAsr:
    def __init__(self, cfg):
        pass

    def transcribe(self, path):
        from podtrans.core.models import Segment, Transcript

        return Transcript(
            language="zh",
            duration=6.0,
            segments=[
                Segment(0, 0.0, 2.5, "你好，世界。"),
                Segment(1, 3.0, 5.5, "这是播客。"),
            ],
        )


class FakeTranslate:
    def __init__(self, cfg):
        pass

    def translate_batch(self, texts, target_lang, **kw):
        return [f"EN: {t}" for t in texts]


class FakeTts:
    def __init__(self, cfg):
        pass

    def synthesize(self, text, voice, rate, out_path):
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
             "anullsrc=r=24000:cl=mono", "-t", "2.0", "-f", "mp3", out_path],
            check=True,
        )
        return 2.0


@pytest.fixture
def fakes(monkeypatch):
    monkeypatch.setattr(agent_loop, "Brain", FakeBrain)
    import podtrans.agent.tools as tools_mod

    monkeypatch.setattr(tools_mod.registry, "create_asr", lambda kind, cfg: FakeAsr(cfg))
    monkeypatch.setattr(
        tools_mod.registry, "create_translate", lambda kind, cfg: FakeTranslate(cfg)
    )
    monkeypatch.setattr(tools_mod.registry, "create_tts", lambda kind, cfg: FakeTts(cfg))


def test_agent_loop_success(tmp_path, fakes):
    cfg = Config()
    cfg.with_langs(["en"])
    cfg.cache_dir = str(tmp_path / "cache")
    cfg.max_chunk_chars = 1200  # both segments in one chunk
    audio = str(tmp_path / "audio.mp3")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "anullsrc=r=24000:cl=mono", "-t", "6.0", "-f", "mp3", audio],
        check=True,
    )
    FakeBrain.audio = audio
    res = agent_loop.run_agent(cfg, FakeBrain.audio, cfg.langs, str(tmp_path))
    assert res.ok, (res.reason, res.steps)
    assert not res.degraded
    tools_used = [s["tool"] for s in res.steps]
    assert tools_used == [
        "inspect_audio", "transcribe", "translate_chunk",
        "synthesize", "assemble", "verify", "finalize",
    ]
    assert res.artifacts["en"]["audio"].endswith("podcast.en.mp3")
    assert res.verify["ok"]


def test_brain_failure_degrades(tmp_path, monkeypatch):
    class DeadBrain:
        def __init__(self, cfg):
            pass

        def chat(self, messages, tools=None):
            raise BrainError("no network")

    monkeypatch.setattr(agent_loop, "Brain", DeadBrain)
    import podtrans.agent.tools as tools_mod

    monkeypatch.setattr(tools_mod.registry, "create_asr", lambda kind, cfg: FakeAsr(cfg))
    monkeypatch.setattr(
        tools_mod.registry, "create_translate", lambda kind, cfg: FakeTranslate(cfg)
    )
    monkeypatch.setattr(tools_mod.registry, "create_tts", lambda kind, cfg: FakeTts(cfg))
    cfg = Config()
    cfg.with_langs(["en"])
    cfg.cache_dir = str(tmp_path / "cache")
    # real audio file so the degraded deterministic pipeline can inspect it
    audio = str(tmp_path / "audio.mp3")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "anullsrc=r=24000:cl=mono", "-t", "6.0", "-f", "mp3", audio],
        check=True,
    )
    res = agent_loop.run_agent(cfg, audio, cfg.langs, str(tmp_path))
    assert res.degraded
    assert "brain unavailable" in res.reason
    assert res.ok  # deterministic fallback still produced outputs
    assert res.artifacts["en"]["audio"].endswith("podcast.en.mp3")


def test_long_audio_degrades_to_windowed_pipeline(tmp_path, monkeypatch):
    """Inputs beyond window_auto_min_sec skip the agent entirely and fall
    back to the windowed deterministic pipeline, with an observable reason."""
    class DeadBrain:
        def __init__(self, cfg):
            pass

        def chat(self, messages, tools=None):
            raise AssertionError("brain must not be called for long inputs")

    monkeypatch.setattr(agent_loop, "Brain", DeadBrain)
    import podtrans.agent.tools as tools_mod

    monkeypatch.setattr(tools_mod.registry, "create_asr", lambda kind, cfg: FakeAsr(cfg))
    monkeypatch.setattr(
        tools_mod.registry, "create_translate", lambda kind, cfg: FakeTranslate(cfg)
    )
    monkeypatch.setattr(tools_mod.registry, "create_tts", lambda kind, cfg: FakeTts(cfg))
    cfg = Config()
    cfg.with_langs(["en"])
    cfg.cache_dir = str(tmp_path / "cache")
    cfg.window_auto_min_sec = 5.0   # below the 6s input -> must degrade
    cfg.window_sec = 3.0
    cfg.window_overlap_sec = 0.5
    audio = str(tmp_path / "audio.mp3")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "anullsrc=r=24000:cl=mono", "-t", "6.0", "-f", "mp3", audio],
        check=True,
    )
    res = agent_loop.run_agent(cfg, audio, cfg.langs, str(tmp_path))
    assert res.degraded
    assert "window_auto_min_sec" in res.reason
    assert res.ok
    assert res.artifacts["en"]["audio"].endswith("podcast.en.mp3")


def test_agent_rejects_foreign_audio_path(tmp_path, fakes):
    """Tool calls must not follow an LLM-supplied path off the session file."""
    cfg = Config()
    cfg.with_langs(["en"])
    cfg.cache_dir = str(tmp_path / "cache")
    audio = str(tmp_path / "audio.mp3")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "anullsrc=r=24000:cl=mono", "-t", "6.0", "-f", "mp3", audio],
        check=True,
    )
    from podtrans.agent.tools import ToolSession

    session = ToolSession(cfg, audio, cfg.langs, str(tmp_path / "work"))
    out = session.t_inspect_audio("/etc/passwd")
    assert out["ok"] is False
    assert "session audio" in out["reason"]
    out = session.t_transcribe(str(tmp_path / "other.mp3"))
    assert out["ok"] is False
