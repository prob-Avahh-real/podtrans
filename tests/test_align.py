import math

import pytest

from podtrans.core.align import compute_placements, rate_percent, timeline_end
from podtrans.core.models import Segment


def mk(segs):
    return [Segment(idx=i, start=s, end=e, text=f"s{i}") for i, (s, e) in enumerate(segs)]


def test_fits_slots_no_speedup():
    segs = mk([(0.0, 2.0), (3.0, 5.0), (7.0, 9.0)])
    durs = [1.5, 1.5, 1.5]
    ps = compute_placements(segs, durs)
    assert [p.rate for p in ps] == [1.0, 1.0, 1.0]
    assert [p.start for p in ps] == [0.0, 3.0, 7.0]
    assert timeline_end(ps) == 8.5


def test_overflow_gets_rate_capped_speedup():
    segs = mk([(0.0, 1.0), (2.0, 3.0)])
    durs = [2.5, 1.0]  # first speech (2.5s) overflows its 2s slot
    ps = compute_placements(segs, durs, rate_cap=1.30)
    assert ps[0].rate == pytest.approx(1.25)  # 2.5/2.0
    assert ps[0].dur == pytest.approx(2.0)
    assert ps[1].rate == 1.0


def test_rate_respects_cap():
    segs = mk([(0.0, 0.5), (1.0, 2.0)])
    durs = [10.0, 1.0]
    ps = compute_placements(segs, durs, rate_cap=1.30)
    assert ps[0].rate == 1.30  # capped, still overflows -> overlap allowed


def test_last_segment_gets_breathing_room():
    segs = mk([(0.0, 2.0)])
    durs = [2.0]
    ps = compute_placements(segs, durs)
    assert ps[0].start == 0.0
    assert ps[0].dur == 2.0


def test_mismatched_lengths_raise():
    with pytest.raises(ValueError):
        compute_placements(mk([(0, 1)]), [1.0, 2.0])


def test_rate_percent_format():
    assert rate_percent(1.0) == "+0%"
    assert rate_percent(1.2) == "+20%"
