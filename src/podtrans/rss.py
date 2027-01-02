"""RSS 2.0 podcast watch: parse, validate URLs, download, idempotent poll.

Stdlib only (`xml.etree.ElementTree`, `urllib`). Seen episodes persist in
`jobs_root/rss_state.json` keyed by `(feed_url, guid)`, with
`sha256(enclosure_url)` as the guid fallback. Repeated polls never create
duplicate jobs.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

MAX_FEED_BYTES = 10 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 500 * 1024 * 1024
FETCH_TIMEOUT_SEC = 60
RSS_STATE_NAME = "rss_state.json"


class RssError(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass
class ChannelMeta:
    title: str = ""
    description: str = ""
    artwork: str = ""
    language: str = ""
    author: str = ""
    link: str = ""


@dataclass
class Episode:
    guid: str
    title: str
    description: str
    pub_date: str
    enclosure_url: str
    cover_url: str = ""


@dataclass
class ParsedFeed:
    channel: ChannelMeta
    episodes: list[Episode] = field(default_factory=list)


def is_http_url(url: str) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urlparse(url.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def local_tag(tag: str) -> str:
    if tag.startswith("{"):
        return tag.rsplit("}", 1)[-1]
    return tag


def _text(el: ET.Element | None) -> str:
    if el is None:
        return ""
    parts = [el.text or ""]
    for child in el:
        parts.append(_text(child))
        if child.tail:
            parts.append(child.tail)
    return "".join(parts).strip()


def _child(el: ET.Element, name: str) -> ET.Element | None:
    for child in el:
        if local_tag(child.tag) == name:
            return child
    return None


def _child_text(el: ET.Element, *names: str) -> str:
    for name in names:
        found = _child(el, name)
        if found is not None:
            text = _text(found)
            if text:
                return text
    return ""


def _itunes_image(el: ET.Element) -> str:
    for child in el:
        if local_tag(child.tag) != "image":
            continue
        href = (child.attrib.get("href") or "").strip()
        if href:
            return href
        url = _child_text(child, "url")
        if url:
            return url
    return ""


def _enclosure_url(item: ET.Element) -> str:
    for child in item:
        if local_tag(child.tag) != "enclosure":
            continue
        url = (child.attrib.get("url") or "").strip()
        if url:
            return url
    return ""


def parse_rss(xml_bytes: bytes | str) -> ParsedFeed:
    """Parse RSS 2.0 channel metadata and episode items."""
    if isinstance(xml_bytes, str):
        xml_bytes = xml_bytes.encode("utf-8")
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise RssError(f"invalid RSS XML: {e}") from e
    channel_el = root if local_tag(root.tag) == "channel" else _child(root, "channel")
    if channel_el is None:
        raise RssError("RSS feed has no channel")
    channel = ChannelMeta(
        title=_child_text(channel_el, "title"),
        description=_child_text(channel_el, "description", "subtitle"),
        artwork=_itunes_image(channel_el),
        language=_child_text(channel_el, "language"),
        author=_child_text(channel_el, "author", "managingEditor"),
        link=_child_text(channel_el, "link"),
    )
    episodes: list[Episode] = []
    for item in channel_el:
        if local_tag(item.tag) != "item":
            continue
        enclosure = _enclosure_url(item)
        guid = _child_text(item, "guid")
        if not guid:
            if not enclosure:
                continue
            guid = sha256_text(enclosure)
        cover = _itunes_image(item) or channel.artwork
        episodes.append(
            Episode(
                guid=guid,
                title=_child_text(item, "title") or guid,
                description=_child_text(item, "description", "summary"),
                pub_date=_child_text(item, "pubDate"),
                enclosure_url=enclosure,
                cover_url=cover,
            )
        )
    return ParsedFeed(channel=channel, episodes=episodes)


def fetch_bytes(
    url: str,
    max_bytes: int,
    timeout: float = FETCH_TIMEOUT_SEC,
) -> bytes:
    """Download `url` with an http/https allowlist and a hard size cap."""
    if not is_http_url(url):
        raise RssError(f"URL must be http or https: {url}")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "podtrans/0.1 (+https://github.com/prob-Avahh-real/podtrans)"
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final = resp.geturl()
            if not is_http_url(final):
                raise RssError(f"redirected to a non-http URL: {final}")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise RssError(f"download exceeds {max_bytes} bytes: {url}")
                chunks.append(chunk)
    except RssError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise RssError(f"download failed: {url}: {e}") from e
    return b"".join(chunks)


def download_to(url: str, dest: Path, max_bytes: int = MAX_DOWNLOAD_BYTES) -> int:
    data = fetch_bytes(url, max_bytes=max_bytes)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    return len(data)


def rss_state_path(jobs_root: str | Path) -> Path:
    return Path(jobs_root) / RSS_STATE_NAME


def load_rss_state(jobs_root: str | Path) -> dict:
    path = rss_state_path(jobs_root)
    if not path.exists():
        return {"feeds": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"feeds": {}}
    if not isinstance(data, dict):
        return {"feeds": {}}
    feeds = data.get("feeds")
    if not isinstance(feeds, dict):
        data["feeds"] = {}
    return data


def save_rss_state(jobs_root: str | Path, state: dict) -> None:
    path = rss_state_path(jobs_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def episode_seen(state: dict, feed_url: str, guid: str) -> bool:
    feed = (state.get("feeds") or {}).get(feed_url) or {}
    episodes = feed.get("episodes") or {}
    return guid in episodes


def mark_episode_seen(
    state: dict,
    feed_url: str,
    guid: str,
    job_id: str,
    enclosure_url: str,
    channel: ChannelMeta | None = None,
) -> None:
    feeds = state.setdefault("feeds", {})
    feed = feeds.setdefault(feed_url, {"channel": {}, "episodes": {}})
    if channel is not None:
        feed["channel"] = {
            "title": channel.title,
            "description": channel.description,
            "artwork": channel.artwork,
            "language": channel.language,
            "author": channel.author,
            "link": channel.link,
        }
    episodes = feed.setdefault("episodes", {})
    episodes[guid] = {
        "job_id": job_id,
        "enclosure_sha256": sha256_text(enclosure_url) if enclosure_url else "",
        "seen_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def channel_for_feed(jobs_root: str | Path, feed_url: str) -> dict:
    state = load_rss_state(jobs_root)
    feed = (state.get("feeds") or {}).get(feed_url) or {}
    channel = feed.get("channel") or {}
    return channel if isinstance(channel, dict) else {}


def source_from_episode(feed_url: str, episode: Episode) -> dict:
    return {
        "feed_url": feed_url,
        "guid": episode.guid,
        "episode_title": episode.title,
        "cover_url": episode.cover_url,
        "pub_date": episode.pub_date,
        "description": episode.description,
        "enclosure_url": episode.enclosure_url,
    }


def _cover_suffix(url: str) -> str:
    path = urlparse(url).path.lower()
    for ext in (".png", ".webp", ".jpeg", ".jpg"):
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".jpg"


def ingest_episode(
    store,
    feed_url: str,
    episode: Episode,
    langs: list[str],
    fetch=None,
) -> str:
    """Download one episode into a new job directory. Returns job_id."""
    if not is_http_url(episode.enclosure_url):
        raise RssError(f"enclosure URL must be http or https: {episode.enclosure_url}")
    getter = fetch or (lambda url, max_bytes: fetch_bytes(url, max_bytes))
    job_id = store.create(episode.title or episode.guid)
    job_dir = store.dir(job_id)
    audio_path = job_dir / "input.bin"
    try:
        data = getter(episode.enclosure_url, MAX_DOWNLOAD_BYTES)
        if not data:
            raise RssError("empty audio download")
        audio_path.write_bytes(data)
        cover_name = ""
        if episode.cover_url and is_http_url(episode.cover_url):
            try:
                cover_bytes = getter(episode.cover_url, MAX_FEED_BYTES)
                if cover_bytes:
                    cover_name = "cover" + _cover_suffix(episode.cover_url)
                    (job_dir / cover_name).write_bytes(cover_bytes)
            except RssError:
                cover_name = ""
        state = store.read(job_id) or {}
        state["langs"] = list(langs)
        state["publish_state"] = "draft"
        state["source"] = source_from_episode(feed_url, episode)
        if cover_name:
            state["cover_path"] = cover_name
        store.write(job_id, state)
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    return job_id


def poll_feed(
    feed_url: str,
    langs: list[str],
    store,
    fetch=None,
) -> dict:
    """Fetch a feed and create jobs for unseen episodes. Idempotent."""
    if not is_http_url(feed_url):
        raise RssError(f"feed URL must be http or https: {feed_url}")
    getter = fetch or (lambda url, max_bytes: fetch_bytes(url, max_bytes))
    xml_bytes = getter(feed_url, MAX_FEED_BYTES)
    parsed = parse_rss(xml_bytes)
    rss_state = load_rss_state(store.root)
    created: list[str] = []
    skipped = 0
    errors: list[dict] = []
    # persist channel metadata even when every episode is already seen
    feeds = rss_state.setdefault("feeds", {})
    feed_entry = feeds.setdefault(feed_url, {"channel": {}, "episodes": {}})
    feed_entry["channel"] = {
        "title": parsed.channel.title,
        "description": parsed.channel.description,
        "artwork": parsed.channel.artwork,
        "language": parsed.channel.language,
        "author": parsed.channel.author,
        "link": parsed.channel.link,
    }
    for episode in parsed.episodes:
        if episode_seen(rss_state, feed_url, episode.guid):
            skipped += 1
            continue
        if not episode.enclosure_url or not is_http_url(episode.enclosure_url):
            errors.append(
                {"guid": episode.guid, "reason": "missing or invalid enclosure URL"}
            )
            continue
        try:
            job_id = ingest_episode(store, feed_url, episode, langs, fetch=getter)
        except Exception as e:  # noqa: BLE001 — audited: poll reports per-episode failure
            errors.append({"guid": episode.guid, "reason": str(e)})
            continue
        mark_episode_seen(
            rss_state,
            feed_url,
            episode.guid,
            job_id,
            episode.enclosure_url,
            channel=parsed.channel,
        )
        created.append(job_id)
    save_rss_state(store.root, rss_state)
    return {
        "feed_url": feed_url,
        "created": created,
        "skipped": skipped,
        "errors": errors,
        "channel": feed_entry["channel"],
    }
