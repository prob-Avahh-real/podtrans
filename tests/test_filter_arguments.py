import pytest

from podtrans.agent.tools import filter_arguments


def test_drops_sdk_junk_keys():
    out = filter_arguments(
        "transcribe",
        {"path": "a.mp3", "_raw": {"x": 1}, "arguments": "bogus"},
    )
    assert out == {"path": "a.mp3"}


def test_coerces_integer():
    out = filter_arguments("translate_chunk", {"lang": "en", "chunk_index": "2"})
    assert out == {"lang": "en", "chunk_index": 2}


def test_missing_required_raises():
    with pytest.raises(TypeError):
        filter_arguments("finalize", {})  # summary is required


def test_optional_chunk_index_ok():
    out = filter_arguments("translate_chunk", {"lang": "en"})
    assert out == {"lang": "en"}


def test_translate_chunk_all_optional():
    out = filter_arguments("translate_chunk", {})
    assert out == {}


def test_uncoercible_raises():
    with pytest.raises(TypeError):
        filter_arguments("translate_chunk", {"lang": "en", "chunk_index": "abc"})


def test_unknown_tool_passthrough():
    out = filter_arguments("nope", {"a": 1})
    assert out == {"a": 1}
