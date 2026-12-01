from podtrans.core.chunks import chunk_segments, context_for
from podtrans.core.models import Segment


def segs(n, chars=100):
    return [Segment(idx=i, start=i, end=i + 1, text="字" * chars) for i in range(n)]


def test_basic_chunking():
    chunks = chunk_segments(segs(5, 100), max_chars=250)
    assert [len(c) for c in chunks] == [2, 2, 1]


def test_oversized_segment_gets_own_chunk():
    chunks = chunk_segments(segs(1, 2000), max_chars=250)
    assert len(chunks) == 1 and len(chunks[0]) == 1


def test_empty_input():
    assert chunk_segments([], max_chars=250) == []


def test_context_neighbours():
    chunks = chunk_segments(segs(5, 100), max_chars=250)
    assert context_for(chunks, 0) == ("", chunks[1][0].text)
    assert context_for(chunks, 1) == (chunks[0][-1].text, chunks[2][0].text)
    assert context_for(chunks, 2) == (chunks[1][-1].text, "")
