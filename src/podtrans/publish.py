"""Publish-state machine orthogonal to job `status`.

`status` stays queued/running/done/failed. `publish_state` is draft by
default when a job finishes, then approved / published / unpublished.
Live RSS feeds only ever include `publish_state == "published"`.
"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from podtrans.config import LANG_NAMES
from podtrans.core.srt import parse_srt

PUBLISH_STATES = ("draft", "approved", "published", "unpublished")
EDITABLE_STATES = ("draft", "approved", "unpublished")
PUBLISHABLE_STATES = ("draft", "approved", "unpublished")
MAX_TITLE_LEN = 300
MAX_NOTES_LEN = 20_000
MAX_CHAPTERS = 200
MAX_CHAPTER_TITLE_LEN = 200
MAX_TAGS = 50
MAX_TAG_LEN = 80


class PublishError(Exception):
    def __init__(self, reason: str, status_code: int = 409):
        self.reason = reason
        self.status_code = status_code
        super().__init__(reason)


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def publish_state_of(state: dict) -> str:
    value = state.get("publish_state")
    if value in PUBLISH_STATES:
        return str(value)
    return "draft"


def _chapters_from_srt(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    try:
        cues = parse_srt(str(path))
    except (OSError, ValueError):
        return []
    chapters = []
    for cue in cues[:MAX_CHAPTERS]:
        title = (cue.text or "").split("\n", 1)[0].strip() or "Chapter"
        chapters.append({"start": round(cue.start, 3), "title": title[:MAX_CHAPTER_TITLE_LEN]})
    return chapters


def _show_notes_from_transcript(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    return text[:MAX_NOTES_LEN]


def default_title(state: dict, lang: str) -> str:
    source = state.get("source") or {}
    title = str(source.get("episode_title") or state.get("source_name") or "Episode")
    return title[:MAX_TITLE_LEN]


def ensure_drafts(state: dict, job_dir: Path) -> dict:
    """Fill publish_state + per-language draft metadata after a successful run."""
    if state.get("publish_state") not in PUBLISH_STATES:
        state["publish_state"] = "draft"
    drafts = state.get("drafts")
    if not isinstance(drafts, dict):
        drafts = {}
    artifacts = state.get("artifacts") or {}
    langs = list(state.get("langs") or artifacts.keys())
    source = state.get("source") or {}
    cover_rel = ""
    for candidate in ("cover.jpg", "cover.png", "cover.webp", "cover.jpeg"):
        if (job_dir / candidate).is_file():
            cover_rel = candidate
            break
    for lang in langs:
        if lang not in LANG_NAMES:
            continue
        raw_draft = drafts.get(lang)
        existing = raw_draft if isinstance(raw_draft, dict) else {}
        lang_art = artifacts.get(lang) or {}
        srt_rel = lang_art.get("srt") or f"{lang}/podcast.{lang}.srt"
        transcript_rel = lang_art.get("transcript") or f"{lang}/transcript.{lang}.md"
        chapters = existing.get("chapters")
        if not isinstance(chapters, list) or not chapters:
            chapters = _chapters_from_srt(job_dir / srt_rel)
        notes = existing.get("show_notes")
        if not isinstance(notes, str) or not notes:
            notes = source.get("description") or _show_notes_from_transcript(
                job_dir / transcript_rel
            )
        drafts[lang] = {
            "title": str(existing.get("title") or default_title(state, lang))[:MAX_TITLE_LEN],
            "show_notes": str(notes or "")[:MAX_NOTES_LEN],
            "chapters": chapters,
            "tags": existing.get("tags") if isinstance(existing.get("tags"), list) else [],
            "cover_path": existing.get("cover_path") or cover_rel,
            "artifacts": {
                kind: lang_art[kind]
                for kind in ("audio", "srt", "transcript", "youtube_pack")
                if lang_art.get(kind)
            },
        }
    state["drafts"] = drafts
    return state


def _clean_chapters(raw) -> list[dict]:
    if not isinstance(raw, list):
        raise PublishError("chapters must be a list", 422)
    if len(raw) > MAX_CHAPTERS:
        raise PublishError(f"too many chapters (max {MAX_CHAPTERS})", 422)
    out = []
    for item in raw:
        if not isinstance(item, dict):
            raise PublishError("each chapter must be an object", 422)
        try:
            start = float(item.get("start", 0))
        except (TypeError, ValueError) as e:
            raise PublishError("chapter start must be a number", 422) from e
        title = str(item.get("title") or "").strip()
        if not title or len(title) > MAX_CHAPTER_TITLE_LEN:
            raise PublishError("invalid chapter title", 422)
        out.append({"start": round(start, 3), "title": title})
    return out


def _clean_tags(raw) -> list[str]:
    if not isinstance(raw, list):
        raise PublishError("tags must be a list", 422)
    if len(raw) > MAX_TAGS:
        raise PublishError(f"too many tags (max {MAX_TAGS})", 422)
    out = []
    for tag in raw:
        text = str(tag).strip()
        if not text or len(text) > MAX_TAG_LEN:
            raise PublishError("invalid tag", 422)
        out.append(text)
    return out


def patch_drafts(state: dict, body: dict) -> dict:
    """Update per-language title / show_notes / chapters / tags."""
    if state.get("status") != "done":
        raise PublishError("job is not done", 409)
    if publish_state_of(state) == "published":
        raise PublishError("cannot edit a published draft", 409)
    if not isinstance(body, dict) or not body:
        raise PublishError("body must be a mapping of language -> fields", 422)
    drafts = state.setdefault("drafts", {})
    # Accept either {lang: {fields}} or {lang, title, show_notes, chapters}
    updates: dict[str, dict]
    if "lang" in body and isinstance(body.get("lang"), str):
        updates = {body["lang"]: {k: v for k, v in body.items() if k != "lang"}}
    else:
        updates = {}
        for key, value in body.items():
            if key in LANG_NAMES and isinstance(value, dict):
                updates[key] = value
        if not updates:
            raise PublishError("body must include at least one language", 422)
    for lang, fields in updates.items():
        if lang not in LANG_NAMES:
            raise PublishError(f"unsupported language: {lang}", 422)
        current = drafts.get(lang) if isinstance(drafts.get(lang), dict) else {}
        if "title" in fields:
            title = str(fields["title"]).strip()
            if not title or len(title) > MAX_TITLE_LEN:
                raise PublishError("invalid title", 422)
            current["title"] = title
        if "show_notes" in fields:
            notes = str(fields["show_notes"])
            if len(notes) > MAX_NOTES_LEN:
                raise PublishError("show_notes too long", 422)
            current["show_notes"] = notes
        if "description" in fields and "show_notes" not in fields:
            notes = str(fields["description"])
            if len(notes) > MAX_NOTES_LEN:
                raise PublishError("show_notes too long", 422)
            current["show_notes"] = notes
        if "chapters" in fields:
            current["chapters"] = _clean_chapters(fields["chapters"])
        if "tags" in fields:
            current["tags"] = _clean_tags(fields["tags"])
        drafts[lang] = current
    state["drafts"] = drafts
    return state


def require_done(state: dict) -> None:
    if state.get("status") != "done":
        raise PublishError("job is not done", 409)


def approve_job(state: dict) -> dict:
    require_done(state)
    current = publish_state_of(state)
    if current == "published":
        raise PublishError("cannot approve a published job", 409)
    if current == "approved":
        return state
    state["publish_state"] = "approved"
    state["approved_at"] = now_iso()
    return state


def prepare_publish(state: dict) -> dict:
    """Validate publish is allowed. Idempotent if already published."""
    require_done(state)
    current = publish_state_of(state)
    if current == "published":
        return state
    if current not in PUBLISHABLE_STATES:
        raise PublishError(f"cannot publish from {current}", 409)
    return state


def mark_published(state: dict) -> dict:
    current = publish_state_of(state)
    if current != "published":
        if not state.get("approved_at"):
            state["approved_at"] = now_iso()
        state["publish_state"] = "published"
        state["published_at"] = now_iso()
    return state


def unpublish_job(state: dict) -> dict:
    require_done(state)
    current = publish_state_of(state)
    if current == "unpublished":
        return state
    if current != "published":
        raise PublishError("job is not published", 409)
    state["publish_state"] = "unpublished"
    state["unpublished_at"] = now_iso()
    return state


def draft_summary(job_id: str, state: dict) -> dict:
    raw_drafts = state.get("drafts")
    drafts = raw_drafts if isinstance(raw_drafts, dict) else {}
    summary = {}
    for lang, draft in drafts.items():
        if not isinstance(draft, dict):
            continue
        summary[lang] = {
            "title": draft.get("title") or "",
            "show_notes": (draft.get("show_notes") or "")[:240],
            "chapters": len(draft.get("chapters") or []),
        }
    return {
        "job_id": job_id,
        "status": state.get("status"),
        "publish_state": publish_state_of(state),
        "source_name": state.get("source_name"),
        "langs": state.get("langs") or [],
        "source": state.get("source"),
        "approved_at": state.get("approved_at"),
        "published_at": state.get("published_at"),
        "drafts": summary,
    }
