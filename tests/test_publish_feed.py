"""Publish-state machine and live-feed isolation invariant."""
from xml.etree import ElementTree as ET

import pytest

from podtrans.distribute import publish_job, unpublish_and_refresh
from podtrans.feed import feed_path, render_feed
from podtrans.jobs import JobStore
from podtrans.publish import (
    PublishError,
    approve_job,
    ensure_drafts,
    patch_drafts,
    publish_state_of,
)


def _done_job(store, title="Hello"):
    job_id = store.create("ep.mp3")
    job_dir = store.dir(job_id)
    lang_dir = job_dir / "en"
    lang_dir.mkdir()
    (lang_dir / "podcast.en.mp3").write_bytes(b"MP3DATA")
    (lang_dir / "podcast.en.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nHello world\n", encoding="utf-8"
    )
    (lang_dir / "transcript.en.md").write_text("# hi\n", encoding="utf-8")
    state = store.read(job_id)
    state.update({
        "status": "done",
        "langs": ["en"],
        "artifacts": {
            "en": {
                "audio": "en/podcast.en.mp3",
                "srt": "en/podcast.en.srt",
                "transcript": "en/transcript.en.md",
            }
        },
        "source": {
            "feed_url": "https://example.com/feed.xml",
            "guid": "ep-guid-1",
            "episode_title": title,
            "cover_url": "",
            "pub_date": "Mon, 01 Dec 2026 08:00:00 GMT",
        },
    })
    ensure_drafts(state, job_dir)
    store.write(job_id, state)
    return job_id


def _item_titles(xml_text: str) -> list[str]:
    root = ET.fromstring(xml_text)
    titles = []
    for item in root.findall("./channel/item"):
        titles.append(item.findtext("title") or "")
    return titles


def test_draft_and_approved_stay_out_of_feed(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job_id = _done_job(store, title="Draft Title")
    xml_text = render_feed("en", store.root, store, "https://cdn.example")
    assert _item_titles(xml_text) == []
    state = store.read(job_id)
    approve_job(state)
    store.write(job_id, state)
    xml_text = render_feed("en", store.root, store, "https://cdn.example")
    assert _item_titles(xml_text) == []
    assert "itunes.com/dtds/podcast-1.0.dtd" in xml_text


def test_publish_then_unpublish_feed(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job_id = _done_job(store, title="Live Title")
    state = store.read(job_id)
    patch_drafts(state, {"en": {"title": "Edited Title", "show_notes": "Edited notes"}})
    store.write(job_id, state)
    published = publish_job(
        store, job_id, langs=["en"], build_youtube=False, base_url="https://cdn.example"
    )
    assert published["publish_state"] == "published"
    assert published["approved_at"]
    assert published["published_at"]
    xml_text = feed_path(store.root, "en").read_text(encoding="utf-8")
    assert "Edited Title" in xml_text
    assert "Edited notes" in xml_text
    assert 'type="audio/mpeg"' in xml_text
    assert "<itunes:duration>" in xml_text
    assert f"/jobs/{job_id}/artifacts/en/audio" in xml_text
    # idempotent publish
    again = publish_job(
        store, job_id, langs=["en"], build_youtube=False, base_url="https://cdn.example"
    )
    assert again["publish_state"] == "published"
    unpublished = unpublish_and_refresh(store, job_id, base_url="https://cdn.example")
    assert unpublished["publish_state"] == "unpublished"
    xml_text = feed_path(store.root, "en").read_text(encoding="utf-8")
    assert "Edited Title" not in xml_text
    # artifacts remain
    assert (store.dir(job_id) / "en" / "podcast.en.mp3").is_file()


def test_approve_publish_require_done(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job_id = store.create("ep.mp3")
    state = store.read(job_id)
    with pytest.raises(PublishError, match="not done"):
        approve_job(state)
    with pytest.raises(PublishError, match="not done"):
        publish_job(store, job_id, build_youtube=False)


def test_patch_published_is_conflict(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job_id = _done_job(store)
    publish_job(store, job_id, build_youtube=False, base_url="https://cdn.example")
    state = store.read(job_id)
    with pytest.raises(PublishError, match="published"):
        patch_drafts(state, {"en": {"title": "Nope"}})
    assert publish_state_of(store.read(job_id)) == "published"
