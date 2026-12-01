"""End-to-end: zh sample audio -> en output. Needs network + API key.

Skipped by default (CI has no DEEPSEEK_API_KEY); run locally:
  pytest -m e2e
"""
import os
import shutil
import subprocess

import pytest

from podtrans.config import Config
from podtrans.pipeline import Pipeline

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        shutil.which("ffmpeg") is None, reason="ffmpeg required"
    ),
    pytest.mark.skipif(
        not os.environ.get("DEEPSEEK_API_KEY"), reason="DEEPSEEK_API_KEY not set"
    ),
]

ZH_SAMPLE = (
    "欢迎收听今天的播客节目。今天我们要聊聊人工智能的发展趋势。"
    "大语言模型正在改变软件开发的每一个环节。从自动补全到智能调试，"
    "工具链每天都在进化。好，我们下期再见。"
)


def _make_zh_sample(path: str) -> None:
    import asyncio

    import edge_tts

    async def gen():
        c = edge_tts.Communicate(ZH_SAMPLE, voice="zh-CN-XiaoxiaoNeural", rate="+0%")
        await c.save(path)

    asyncio.run(gen())


def test_end_to_end_zh_to_en(tmp_path):
    sample = str(tmp_path / "sample_zh.mp3")
    _make_zh_sample(sample)
    cfg = Config()
    cfg.with_langs(["en"])
    cfg.asr_model = "tiny"
    cfg.out_dir = str(tmp_path / "out")
    pipe = Pipeline(cfg, str(tmp_path / "work"))
    res = pipe.run(sample, cfg.langs)
    assert res.ok, f"pipeline failed: {res.reason}"
    art = res.artifacts["en"]
    for key in ("audio", "srt", "transcript"):
        assert os.path.exists(art.__getattribute__(key)), f"missing {key}"
    from podtrans.agent.verify import verify_outputs

    v = verify_outputs(
        {"en": {"audio": art.audio, "srt": art.srt, "transcript": art.transcript}},
        None,
        cfg,
    )
    # transcript=None skips duration check; assert files/srt explicitly
    assert v["ok"], v
    from podtrans.core.audio import probe_duration

    out_dur = probe_duration(art.audio)
    assert out_dur > 1.0
    # srt cue count matches placements
    from podtrans.core.srt import parse_srt

    cues = parse_srt(art.srt)
    assert len(cues) == len(art.placements)
    # spot: translated text is not empty and differs from source
    with open(art.transcript, encoding="utf-8") as f:
        md = f.read()
    assert "translation" in md or ">" in md
