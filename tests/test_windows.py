"""Windowed-processing pure functions."""
from __future__ import annotations

import itertools

import pytest

from podtrans.core.models import Segment
from podtrans.core.windows import (
    keep_segment,
    offset_segments,
    plan_windows,
    renumber_segments,
)


def test_single_window_shorter_than_window():
    wins = plan_windows(30.0, 60.0, 10.0)
    assert len(wins) == 1
    w = wins[0]
    assert (w.start, w.length, w.keep_min, w.keep_max) == (0.0, 30.0, 0.0, 30.0)


def test_two_windows_with_overlap():
    wins = plan_windows(100.0, 60.0, 10.0)
    # 60 + 60 - 10 = 110 >= 100 -> 2 windows
    assert len(wins) == 2
    assert wins[0].start == 0.0 and wins[0].length == 60.0
    assert wins[0].keep_min == 0.0 and wins[0].keep_max == 50.0
    assert wins[1].start == 50.0 and wins[1].length == 50.0
    assert wins[1].keep_min == 0.0 and wins[1].keep_max == 50.0


def test_many_windows_cover_full_range():
    wins = plan_windows(1000.0, 60.0, 10.0)
    assert wins[0].start == 0.0
    assert wins[-1].end == 1000.0
    # consecutive windows overlap by exactly overlap_sec
    for a, b in itertools.pairwise(wins):
        assert b.start == a.end - 10.0


def test_no_gap_between_keep_ranges():
    # kept coverage must be contiguous: window i keeps up to its end-overlap
    # (= next window's start); window i+1 keeps from its own start on.
    wins = plan_windows(500.0, 60.0, 10.0)
    for a, b in itertools.pairwise(wins):
        assert a.start + a.keep_max == b.start
        assert b.keep_min == 0.0


def test_encoder_padding_does_not_emit_sliver_tail():
    # 12.048s is typical MP3 padding on a 12s source; hop=4s would otherwise
    # start a 0.048s remainder window after the last covering window.
    wins = plan_windows(12.048, 5.0, 1.0)
    assert len(wins) == 3
    assert wins[-1].end == pytest.approx(12.048)
    assert wins[-1].length > 1.0


def test_bad_params_raise():
    with pytest.raises(ValueError):
        plan_windows(100.0, 0.0, 5.0)
    with pytest.raises(ValueError):
        plan_windows(100.0, 10.0, 10.0)
    assert plan_windows(0.0, 60.0, 10.0) == []


def test_keep_segment_boundaries():
    win = plan_windows(100.0, 60.0, 10.0)[0]  # keep [0, 50)
    seg = lambda s: Segment(idx=0, start=s, end=s + 1, text="x")
    assert keep_segment(seg(0.0), win)
    assert keep_segment(seg(49.9), win)
    assert not keep_segment(seg(50.0), win)   # overlap tail -> next window


def test_offset_and_renumber():
    segs = [Segment(idx=3, start=2.0, end=3.0, text="b"),
            Segment(idx=1, start=0.0, end=1.0, text="a")]
    off = offset_segments(segs, 100.0)
    assert [s.start for s in off] == [102.0, 100.0]
    renumbered = renumber_segments(off)
    assert [s.idx for s in renumbered] == [0, 1]
    assert [s.text for s in renumbered] == ["a", "b"]
