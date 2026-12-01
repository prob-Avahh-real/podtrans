from podtrans.core.srt import SrtCue, parse_srt, write_srt


def test_round_trip(tmp_path):
    cues = [
        SrtCue(0.0, 2.5, "Hello world"),
        SrtCue(3.125, 5.999, "Second line\nwith break"),
    ]
    p = tmp_path / "t.srt"
    write_srt(cues, str(p))
    parsed = parse_srt(str(p))
    assert len(parsed) == 2
    assert parsed[0].start == 0.0
    assert parsed[0].end == 2.5
    assert parsed[0].text == "Hello world"
    assert parsed[1].start == 3.125
    assert parsed[1].text == "Second line\nwith break"


def test_timestamp_format():
    p = None
    from podtrans.core.srt import _ts

    assert _ts(0) == "00:00:00,000"
    assert _ts(3661.25) == "01:01:01,250"
