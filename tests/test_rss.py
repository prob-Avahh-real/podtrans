"""RSS parse, URL allowlist, and guid idempotency."""
from pathlib import Path

import pytest

from podtrans.jobs import JobStore
from podtrans.rss import (
    RssError,
    fetch_bytes,
    is_http_url,
    load_rss_state,
    parse_rss,
    poll_feed,
    sha256_text,
)

FEED = Path(__file__).parent / "fixtures" / "sample_feed.xml"


def test_parse_rss_channel_and_episodes():
    parsed = parse_rss(FEED.read_bytes())
    assert parsed.channel.title == "测试播客"
    assert parsed.channel.author == "Host Name"
    assert parsed.channel.artwork == "https://cdn.example.com/cover.jpg"
    assert parsed.channel.language == "zh-cn"
    assert len(parsed.episodes) == 2
    first = parsed.episodes[0]
    assert first.guid == "ep-guid-1"
    assert first.enclosure_url == "https://cdn.example.com/ep1.mp3"
    assert first.cover_url == "https://cdn.example.com/ep1.jpg"
    second = parsed.episodes[1]
    assert second.guid == sha256_text("https://cdn.example.com/ep2.mp3")
    assert second.title == "第二集"


def test_http_url_allowlist():
    assert is_http_url("https://example.com/a.mp3")
    assert is_http_url("http://example.com/a.mp3")
    assert not is_http_url("file:///etc/passwd")
    assert not is_http_url("ftp://example.com/a.mp3")
    assert not is_http_url("javascript:alert(1)")
    with pytest.raises(RssError, match="http or https"):
        fetch_bytes("file:///etc/passwd", 100)


def test_poll_is_idempotent(tmp_path):
    audio = b"ID3fake-audio-bytes"
    cover = b"\xff\xd8\xfffakejpeg"

    def fetch(url, max_bytes):
        if url.endswith("feed.xml"):
            return FEED.read_bytes()
        if url.endswith(".mp3"):
            return audio
        if url.endswith(".jpg"):
            return cover
        raise RssError(f"unexpected url {url}")

    store = JobStore(tmp_path / "jobs")
    feed_url = "https://example.com/feed.xml"
    first = poll_feed(feed_url, ["en"], store, fetch=fetch)
    assert len(first["created"]) == 2
    assert first["skipped"] == 0
    second = poll_feed(feed_url, ["en"], store, fetch=fetch)
    assert second["created"] == []
    assert second["skipped"] == 2
    assert len(store.iter_ids()) == 2
    state = load_rss_state(store.root)
    seen = state["feeds"][feed_url]["episodes"]
    assert "ep-guid-1" in seen
    job_id = first["created"][0]
    job = store.read(job_id)
    assert job["source"]["feed_url"] == feed_url
    assert job["source"]["guid"] == "ep-guid-1"
    assert job["source"]["episode_title"] == "第一集"
    assert job["publish_state"] == "draft"
    assert (store.dir(job_id) / "input.bin").read_bytes() == audio


def test_poll_rejects_non_http_feed(tmp_path):
    store = JobStore(tmp_path / "jobs")
    with pytest.raises(RssError, match="http or https"):
        poll_feed("file:///tmp/feed.xml", ["en"], store)
