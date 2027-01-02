"""YouTube delivery pack: 1080p still-image MP4 + metadata, no OAuth upload."""
from __future__ import annotations

import json
import os
import shutil
import zipfile
from pathlib import Path

from podtrans.core.audio import AudioError, _run_ffmpeg, probe_duration
from podtrans.core.srt import parse_srt


class YoutubePackError(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def youtube_dir(job_dir: Path, lang: str) -> Path:
    return job_dir / "youtube" / lang


def pack_zip_path(job_dir: Path, lang: str) -> Path:
    return youtube_dir(job_dir, lang) / "youtube-pack.zip"


def _fmt_chapter(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:d}:{secs:02d}"


def chapters_from_draft(draft: dict, srt_path: Path | None) -> list[dict]:
    chapters = draft.get("chapters")
    if isinstance(chapters, list) and chapters:
        out = []
        for item in chapters:
            if not isinstance(item, dict):
                continue
            try:
                start = float(item.get("start", 0))
            except (TypeError, ValueError):
                continue
            title = str(item.get("title") or "Chapter")
            out.append({"start": start, "title": title})
        if out:
            return out
    if srt_path and srt_path.is_file():
        try:
            cues = parse_srt(str(srt_path))
        except (OSError, ValueError):
            return [{"start": 0.0, "title": "Start"}]
        return [
            {"start": cue.start, "title": (cue.text or "Chapter").split("\n", 1)[0]}
            for cue in cues
        ]
    return [{"start": 0.0, "title": "Start"}]


def render_description(
    draft: dict,
    chapters: list[dict],
    source_title: str,
    lang: str,
) -> str:
    title = str(draft.get("title") or source_title or "Episode")
    notes = str(draft.get("show_notes") or "")
    tags = draft.get("tags") if isinstance(draft.get("tags"), list) else []
    lines = [title, "", notes, "", "Chapters:"]
    if not chapters:
        chapters = [{"start": 0.0, "title": "Start"}]
    # YouTube requires the first chapter at 0:00
    if float(chapters[0].get("start") or 0) > 0:
        lines.append("0:00 Start")
    for chapter in chapters:
        lines.append(f"{_fmt_chapter(float(chapter.get('start') or 0))} {chapter.get('title')}")
    if source_title and source_title != title:
        lines.extend(["", "Original title:", source_title])
    if notes:
        lines.extend(["", "Show notes:", notes])
    if tags:
        lines.extend(["", "Tags: " + ", ".join(str(t) for t in tags)])
    lines.extend(["", f"Language: {lang}"])
    return "\n".join(lines).strip() + "\n"


def _cover_path(job_dir: Path, draft: dict) -> Path | None:
    rel = draft.get("cover_path") or ""
    candidates = []
    if rel:
        candidates.append(job_dir / rel)
    for name in ("cover.jpg", "cover.png", "cover.webp", "cover.jpeg"):
        candidates.append(job_dir / name)
    job_root = job_dir.resolve()
    for path in candidates:
        resolved = path.resolve()
        if resolved.is_relative_to(job_root) and resolved.is_file():
            return resolved
    return None


def render_video(audio_path: Path, dest: Path, cover: Path | None, title: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        duration = probe_duration(str(audio_path))
    except AudioError as e:
        raise YoutubePackError(e.reason) from e
    if duration <= 0:
        raise YoutubePackError(f"audio has zero duration: {audio_path}")
    scale = (
        "scale=1920:1080:force_original_aspect_ratio=decrease,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
    )
    if cover is not None:
        args = [
            "-loop", "1", "-i", str(cover), "-i", str(audio_path),
            "-vf", scale, "-c:v", "libx264", "-tune", "stillimage",
            "-c:a", "aac", "-b:a", "128k", "-shortest", "-pix_fmt", "yuv420p",
            str(dest),
        ]
        try:
            _run_ffmpeg(args, f"youtube video failed: {dest}")
            return
        except AudioError:
            # fall through to the solid-background path
            pass
    # Solid background; drawtext is optional because some ffmpeg builds omit it.
    safe_title = "".join(ch if ch.isalnum() or ch in " -_" else " " for ch in title)[:60]
    vf = scale
    if safe_title.strip():
        vf = (
            f"{scale},drawtext=text='{safe_title.strip()}':fontcolor=white:"
            "fontsize=48:x=(w-text_w)/2:y=(h-text_h)/2"
        )
    args = [
        "-f", "lavfi", "-i", f"color=c=0x111827:s=1920x1080:d={duration:.3f}",
        "-i", str(audio_path),
        "-vf", vf, "-c:v", "libx264", "-tune", "stillimage",
        "-c:a", "aac", "-b:a", "128k", "-shortest", "-pix_fmt", "yuv420p",
        str(dest),
    ]
    try:
        _run_ffmpeg(args, f"youtube video failed: {dest}")
    except AudioError:
        args_plain = [
            "-f", "lavfi", "-i", f"color=c=0x111827:s=1920x1080:d={duration:.3f}",
            "-i", str(audio_path),
            "-vf", scale, "-c:v", "libx264", "-tune", "stillimage",
            "-c:a", "aac", "-b:a", "128k", "-shortest", "-pix_fmt", "yuv420p",
            str(dest),
        ]
        try:
            _run_ffmpeg(args_plain, f"youtube video failed: {dest}")
        except AudioError as e:
            raise YoutubePackError(e.reason) from e


def build_youtube_pack(
    job_dir: Path,
    lang: str,
    state: dict,
) -> Path:
    """Write youtube/<lang>/ artifacts and youtube-pack.zip. Returns the zip path."""
    artifacts = (state.get("artifacts") or {}).get(lang) or {}
    audio_rel = artifacts.get("audio")
    srt_rel = artifacts.get("srt")
    if not audio_rel:
        raise YoutubePackError(f"missing audio artifact for {lang}")
    job_root = job_dir.resolve()
    audio_path = (job_dir / audio_rel).resolve()
    if not audio_path.is_relative_to(job_root) or not audio_path.is_file():
        raise YoutubePackError(f"audio artifact escapes job dir: {audio_rel}")
    srt_path = (job_dir / srt_rel).resolve() if srt_rel else None
    if srt_path is not None and (
        not srt_path.is_relative_to(job_root) or not srt_path.is_file()
    ):
        srt_path = None
    drafts = state.get("drafts") or {}
    raw_draft = drafts.get(lang) if isinstance(drafts, dict) else None
    draft = raw_draft if isinstance(raw_draft, dict) else {}
    source = state.get("source") or {}
    source_title = str(source.get("episode_title") or state.get("source_name") or "")
    out_dir = youtube_dir(job_dir, lang)
    out_dir.mkdir(parents=True, exist_ok=True)
    video_path = out_dir / f"video.{lang}.mp4"
    sub_path = out_dir / f"subtitles.{lang}.srt"
    meta_path = out_dir / f"metadata.{lang}.json"
    desc_path = out_dir / f"description.{lang}.txt"
    zip_path = pack_zip_path(job_dir, lang)

    render_video(audio_path, video_path, _cover_path(job_dir, draft), str(draft.get("title") or source_title))
    if srt_path is not None:
        shutil.copyfile(srt_path, sub_path)
    else:
        sub_path.write_text("", encoding="utf-8")
    chapters = chapters_from_draft(draft, srt_path)
    description = render_description(draft, chapters, source_title, lang)
    desc_path.write_text(description, encoding="utf-8")
    metadata = {
        "title": draft.get("title") or source_title,
        "description": description,
        "language": lang,
        "tags": draft.get("tags") or [],
        "chapters": chapters,
        "source_title": source_title,
        "show_notes": draft.get("show_notes") or "",
    }
    meta_path.write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tmp_zip = zip_path.with_name(zip_path.name + ".tmp")
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in (
            video_path.name,
            sub_path.name,
            meta_path.name,
            desc_path.name,
        ):
            zf.write(out_dir / name, arcname=name)
    os.replace(tmp_zip, zip_path)
    return zip_path
