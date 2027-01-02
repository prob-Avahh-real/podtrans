"""Multilingual distribution RSS 2.0 + iTunes feeds.

Hard invariant: only jobs with `publish_state == "published"` appear in
`feeds/feed.<lang>.xml`. Writes are atomic (`tmp` + `os.replace`).
"""
from __future__ import annotations

import os
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from xml.sax.saxutils import escape

from podtrans.config import LANG_NAMES
from podtrans.core.audio import AudioError, probe_duration
from podtrans.publish import publish_state_of
from podtrans.rss import channel_for_feed, load_rss_state

ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
FEED_DIR_NAME = "feeds"


def feed_dir(jobs_root: str | Path) -> Path:
    return Path(jobs_root) / FEED_DIR_NAME


def feed_path(jobs_root: str | Path, lang: str) -> Path:
    return feed_dir(jobs_root) / f"feed.{lang}.xml"


def _esc(text: str) -> str:
    return escape(text or "", {'"': "&quot;", "'": "&apos;"})


def _rfc822(value: str) -> str:
    raw = (value or "").strip()
    if raw:
        try:
            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                from datetime import UTC

                dt = dt.replace(tzinfo=UTC)
            return format_datetime(dt)
        except (TypeError, ValueError, IndexError):
            pass
    from datetime import UTC, datetime

    return format_datetime(datetime.now(UTC))


def _itunes_duration(seconds: float) -> str:
    total = max(0, round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:d}:{secs:02d}"


def _audio_meta(job_dir: Path, rel: str) -> tuple[int, float]:
    path = (job_dir / rel).resolve()
    if not path.is_relative_to(job_dir.resolve()) or not path.is_file():
        return 0, 0.0
    length = path.stat().st_size
    try:
        duration = probe_duration(str(path))
    except (AudioError, OSError):
        duration = 0.0
    return length, duration


def _channel_meta(jobs_root: Path, published: list[tuple[str, dict]]) -> dict:
    rss_state = load_rss_state(jobs_root)
    feeds = rss_state.get("feeds") or {}
    for _job_id, state in published:
        source = state.get("source") or {}
        feed_url = source.get("feed_url")
        if feed_url and feed_url in feeds:
            channel = (feeds.get(feed_url) or {}).get("channel") or {}
            if channel:
                return channel
        if feed_url:
            channel = channel_for_feed(jobs_root, feed_url)
            if channel:
                return channel
    return {
        "title": "podtrans",
        "description": "Multilingual podcast distribution",
        "artwork": "",
        "language": "",
        "author": "podtrans",
        "link": "",
    }


def published_jobs(store, extra_ids: set[str] | None = None) -> list[tuple[str, dict]]:
    extra_ids = extra_ids or set()
    out: list[tuple[str, dict]] = []
    for job_id in store.iter_ids():
        state = store.read(job_id)
        if not state:
            continue
        published = publish_state_of(state) == "published" or job_id in extra_ids
        done = state.get("status") == "done" or job_id in extra_ids
        if published and done:
            out.append((job_id, state))
    out.sort(key=lambda item: item[1].get("published_at") or item[1].get("created_at") or "")
    return out


def render_feed(
    lang: str,
    jobs_root: str | Path,
    store,
    base_url: str,
    extra_ids: set[str] | None = None,
) -> str:
    if lang not in LANG_NAMES:
        raise ValueError(f"unsupported language: {lang}")
    jobs_root = Path(jobs_root)
    published = published_jobs(store, extra_ids=extra_ids)
    channel = _channel_meta(jobs_root, published)
    base = (base_url or "").rstrip("/")
    channel_title = channel.get("title") or "podtrans"
    channel_desc = channel.get("description") or channel_title
    channel_link = channel.get("link") or base or ""
    author = channel.get("author") or ""
    artwork = channel.get("artwork") or ""
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<rss version="2.0" xmlns:itunes="{ITUNES_NS}">',
        "<channel>",
        f"<title>{_esc(channel_title)}</title>",
        f"<link>{_esc(channel_link)}</link>",
        f"<description>{_esc(channel_desc)}</description>",
        f"<language>{_esc(lang)}</language>",
    ]
    if author:
        lines.append(f"<itunes:author>{_esc(author)}</itunes:author>")
    if artwork:
        lines.append(f'<itunes:image href="{_esc(artwork)}"/>')
    for job_id, state in published:
        drafts = state.get("drafts") or {}
        draft = drafts.get(lang) if isinstance(drafts, dict) else None
        if not isinstance(draft, dict):
            continue
        artifacts = (state.get("artifacts") or {}).get(lang) or {}
        audio_rel = artifacts.get("audio")
        if not audio_rel:
            continue
        job_dir = store.dir(job_id)
        length, duration = _audio_meta(job_dir, audio_rel)
        source = state.get("source") or {}
        guid = f"{source.get('guid') or job_id}:{lang}"
        title = draft.get("title") or source.get("episode_title") or job_id
        notes = draft.get("show_notes") or ""
        pub = source.get("pub_date") or state.get("published_at") or ""
        enclosure = (
            f"{base}/jobs/{job_id}/artifacts/{lang}/audio"
            if base
            else f"/jobs/{job_id}/artifacts/{lang}/audio"
        )
        cover = source.get("cover_url") or artwork
        lines.extend(
            [
                "<item>",
                f"<title>{_esc(str(title))}</title>",
                f"<description>{_esc(str(notes))}</description>",
                f"<itunes:summary>{_esc(str(notes))}</itunes:summary>",
                f'<guid isPermaLink="false">{_esc(guid)}</guid>',
                f"<pubDate>{_esc(_rfc822(str(pub)))}</pubDate>",
                (
                    f'<enclosure url="{_esc(enclosure)}" length="{int(length)}" '
                    f'type="audio/mpeg"/>'
                ),
                f"<itunes:duration>{_esc(_itunes_duration(duration))}</itunes:duration>",
            ]
        )
        if cover:
            lines.append(f'<itunes:image href="{_esc(str(cover))}"/>')
        lines.append("</item>")
    lines.extend(["</channel>", "</rss>", ""])
    return "\n".join(lines)


def write_feed_atomic(path: Path, xml_text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(xml_text, encoding="utf-8")
    os.replace(tmp, path)


def regenerate_feeds(
    jobs_root: str | Path,
    store,
    langs: list[str],
    base_url: str,
    extra_ids: set[str] | None = None,
) -> list[str]:
    written = []
    for lang in langs:
        if lang not in LANG_NAMES:
            continue
        xml_text = render_feed(
            lang, jobs_root, store, base_url, extra_ids=extra_ids
        )
        write_feed_atomic(feed_path(jobs_root, lang), xml_text)
        written.append(lang)
    return written
