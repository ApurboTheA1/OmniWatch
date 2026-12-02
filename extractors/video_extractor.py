from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
from pathlib import Path
import re
from typing import Any
import uuid

from config import settings

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ExtractedContent:
    platform: str
    source_url: str | None = None
    creator: str | None = None
    title: str | None = None
    text_context: str = ""
    video_path: Path | None = None
    image_paths: list[Path] = field(default_factory=list)


def _extract_youtube_video_id(url: str) -> str | None:
    patterns = [
        r"(?:v=|/shorts/|youtu\.be/|/embed/)([A-Za-z0-9_-]{11})",
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None


def _fetch_youtube_transcript_sync(video_id: str) -> str:
    try:
        from youtube_transcript_api import YouTubeTranscriptApi

        api = YouTubeTranscriptApi()
        transcript_list = api.fetch(video_id)
        return " ".join(snippet.text for snippet in transcript_list)
    except Exception as exc:
        logger.debug("No YouTube transcript for %s: %s", video_id, exc)
        return ""


def _build_ydl_opts(
    *,
    out_tmpl: str | None = None,
    include_comments: bool = False,
) -> dict[str, Any]:
    ydl_opts: dict[str, Any] = {
        "format": "bestvideo[height<=360][ext=mp4]+bestaudio[ext=m4a]/best[height<=360][ext=mp4]/best[height<=360]/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "merge_output_format": "mp4",
    }
    if out_tmpl:
        ydl_opts["outtmpl"] = out_tmpl
    if include_comments:
        ydl_opts["getcomments"] = True
        ydl_opts["extractor_args"] = {"youtube": {"max_comments": ["10", "5", "0", "0"]}}
    cookies_path = Path(settings.COOKIES_FILE)
    if cookies_path.exists():
        ydl_opts["cookiefile"] = str(cookies_path)
    return ydl_opts


def _extract_ytdlp_metadata_only_sync(url: str) -> dict[str, Any]:
    import yt_dlp

    ydl_opts = _build_ydl_opts(include_comments=False)
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        return {
            "title": info.get("title"),
            "creator": info.get("uploader") or info.get("channel") or info.get("creator"),
            "description": info.get("description") or "",
            "comments": [],
            "video_path": None,
        }


def _should_skip_youtube_video_download(meta: dict[str, Any], transcript: str) -> bool:
    if len(transcript.strip()) >= 80:
        return True
    has_title = bool(str(meta.get("title") or "").strip())
    desc_len = len(str(meta.get("description") or "").strip())
    return has_title and desc_len >= 150


def _download_with_ytdlp_sync(
    url: str,
    output_dir: Path,
    *,
    include_comments: bool = False,
) -> dict[str, Any]:
    import yt_dlp

    output_dir.mkdir(parents=True, exist_ok=True)
    file_stem = uuid.uuid4().hex
    out_tmpl = str(output_dir / f"{file_stem}.%(ext)s")
    ydl_opts = _build_ydl_opts(out_tmpl=out_tmpl, include_comments=include_comments)

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        downloaded = ydl.prepare_filename(info)
        # Check .mp4 merged path if extension changed
        mp4_candidate = Path(downloaded).with_suffix(".mp4")
        final_path = mp4_candidate if mp4_candidate.exists() else Path(downloaded)
        if not final_path.exists():
            final_path = None  # type: ignore[assignment]

        comments_raw = info.get("comments") or []
        top_comments = [
            f"{c.get('author', 'user')}: {c.get('text', '')}"
            for c in comments_raw[:10]
            if c.get("text")
        ]
        return {
            "title": info.get("title"),
            "creator": info.get("uploader") or info.get("channel") or info.get("creator"),
            "description": info.get("description") or "",
            "comments": top_comments,
            "video_path": final_path,
        }


async def extract_video_content(url: str, platform: str) -> ExtractedContent:
    """Extract caption, transcript, and <=360p MP4 video asynchronously (text-first on YouTube)."""
    output_dir = Path(settings.TEMP_MEDIA_DIR)
    transcript = ""
    meta: dict[str, Any] | None = None

    if platform == "youtube":
        video_id = _extract_youtube_video_id(url)
        if video_id:
            transcript, meta_res = await asyncio.gather(
                asyncio.to_thread(_fetch_youtube_transcript_sync, video_id),
                asyncio.to_thread(_extract_ytdlp_metadata_only_sync, url),
                return_exceptions=True,
            )
            if isinstance(transcript, Exception):
                transcript = ""
            if isinstance(meta_res, dict) and _should_skip_youtube_video_download(meta_res, transcript):
                meta = meta_res

    if meta is None:
        try:
            meta = await asyncio.to_thread(_download_with_ytdlp_sync, url, output_dir, include_comments=False)
        except Exception as exc:
            logger.warning("yt-dlp extraction failed for %s: %s", url, exc)
            return ExtractedContent(
                platform=platform,
                source_url=url,
                text_context=f"URL: {url}\nTranscript:\n{transcript}".strip(),
            )

    parts = [f"URL: {url}"]
    if meta.get("title"):
        parts.append(f"Title: {meta['title']}")
    if meta.get("creator"):
        parts.append(f"Creator: {meta['creator']}")
    if meta.get("description"):
        parts.append(f"Caption/Description:\n{meta['description'][:3000]}")
    if transcript:
        parts.append(f"Transcript:\n{transcript[:6000]}")
    if meta.get("comments"):
        parts.append("Top Comments:\n" + "\n".join(meta["comments"]))

    return ExtractedContent(
        platform=platform,
        source_url=url,
        creator=meta.get("creator"),
        title=meta.get("title"),
        text_context="\n\n".join(parts),
        video_path=meta.get("video_path"),
    )
