"""Publish / unpublish orchestration: feeds first, then persist state."""
from __future__ import annotations

from pathlib import Path

from podtrans.config import LANG_NAMES
from podtrans.feed import regenerate_feeds
from podtrans.publish import (
    PublishError,
    ensure_drafts,
    mark_published,
    prepare_publish,
    publish_state_of,
    unpublish_job,
)
from podtrans.youtube import YoutubePackError, build_youtube_pack


def _langs_for(state: dict, requested: list[str] | None) -> list[str]:
    available = [c for c in (state.get("langs") or []) if c in LANG_NAMES]
    if not available:
        available = [
            c for c in (state.get("artifacts") or {}) if c in LANG_NAMES
        ]
    if not requested:
        return available
    bad = [c for c in requested if c not in LANG_NAMES]
    if bad:
        raise PublishError(f"unsupported language(s): {', '.join(bad)}", 422)
    missing = [c for c in requested if c not in available]
    if missing:
        raise PublishError(
            f"job has no artifacts for: {', '.join(missing)}", 422
        )
    return requested


def publish_job(
    store,
    job_id: str,
    *,
    langs: list[str] | None = None,
    build_youtube: bool = True,
    base_url: str = "",
) -> dict:
    state = store.read(job_id)
    if state is None:
        raise PublishError("job not found", 404)
    prepare_publish(state)
    if publish_state_of(state) == "published":
        return state
    job_dir = store.dir(job_id)
    ensure_drafts(state, job_dir)
    target_langs = _langs_for(state, langs)
    if not target_langs:
        raise PublishError("job has no languages to publish", 422)
    if build_youtube:
        artifacts = state.setdefault("artifacts", {})
        for lang in target_langs:
            try:
                zip_path = build_youtube_pack(job_dir, lang, state)
            except YoutubePackError as e:
                raise PublishError(f"youtube pack failed ({lang}): {e.reason}", 500) from e
            rel = str(zip_path.relative_to(job_dir))
            artifacts.setdefault(lang, {})["youtube_pack"] = rel
            drafts = state.setdefault("drafts", {})
            draft = drafts.setdefault(lang, {})
            draft_arts = draft.setdefault("artifacts", {})
            draft_arts["youtube_pack"] = rel
    # Render live feeds including this job BEFORE persisting published.
    regenerate_feeds(
        store.root,
        store,
        target_langs,
        base_url or state.get("publish_base_url") or "",
        extra_ids={job_id},
    )
    if base_url:
        state["publish_base_url"] = base_url
    mark_published(state)
    store.write(job_id, state)
    return state


def unpublish_and_refresh(store, job_id: str, base_url: str = "") -> dict:
    state = store.read(job_id)
    if state is None:
        raise PublishError("job not found", 404)
    unpublish_job(state)
    store.write(job_id, state)
    langs = _langs_for(state, None)
    regenerate_feeds(
        store.root,
        store,
        langs,
        base_url or state.get("publish_base_url") or "",
    )
    return state


def refresh_feeds_for_store(store, langs: list[str], base_url: str = "") -> None:
    regenerate_feeds(Path(store.root), store, langs, base_url)
