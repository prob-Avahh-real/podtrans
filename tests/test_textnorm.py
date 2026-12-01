from podtrans.core.textnorm import normalize


def test_strip_markdown_and_ws():
    assert normalize("**你好** ,世界", "en") == "你好,世界"


def test_fullwidth_digits_to_ascii():
    assert normalize("２０２４年", "en") == "2024年"


def test_punct_spacing():
    assert normalize("Hello , world !", "en") == "Hello, world!"


def test_ja_preserves_no_punct_fix():
    # ja row has no fix_punct_spacing step
    assert normalize("こんにちは 。", "ja") == "こんにちは 。"


def test_unknown_lang_defaults_to_collapse():
    assert normalize("  a   b  ", "xx") == "a b"
