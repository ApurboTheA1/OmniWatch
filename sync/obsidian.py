from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path
import re
import threading
from typing import Any

import yaml

from config import settings
from db.repository import Repository
from sync.models import SyncTargetResult

_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.DOTALL)
_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.Lock] = {}


def _get_path_lock(path: Path) -> threading.Lock:
    resolved = path.resolve()
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[resolved] = lock
        return lock


def sanitize_note_filename(title: str) -> str:
    """Sanitize a media title into a safe Windows/Linux Markdown filename stem."""
    cleaned = _INVALID_FILENAME_CHARS.sub(" ", title).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).rstrip(". ")
    return cleaned or "Untitled"


OBSIDIAN_SECTION_HEADERS: dict[str, str] = {
    "movie": "Movies",
    "tv": "TV Shows",
    "anime": "Anime",
    "manga": "Manga",
    "book": "Books",
    "game": "Games",
    "comic": "Comics",
}


def _get_subfolder_name(media_type: str) -> str:
    mapping = {
        "movie": settings.OBSIDIAN_SUBFOLDER_MOVIE,
        "tv": settings.OBSIDIAN_SUBFOLDER_TV,
        "anime": settings.OBSIDIAN_SUBFOLDER_ANIME,
        "manga": settings.OBSIDIAN_SUBFOLDER_MANGA,
        "book": settings.OBSIDIAN_SUBFOLDER_BOOK,
        "game": settings.OBSIDIAN_SUBFOLDER_GAME,
        "comic": settings.OBSIDIAN_SUBFOLDER_COMIC,
    }
    return mapping.get(media_type.lower(), "Misc")


def _unique_list(existing: Any, additions: list[str]) -> list[str]:
    result: list[str] = []
    if isinstance(existing, list):
        for val in existing:
            s = str(val).strip()
            if s and s not in result:
                result.append(s)
    elif isinstance(existing, str) and existing.strip():
        result.append(existing.strip())
    for val in additions:
        s = str(val).strip()
        if s and s not in result:
            result.append(s)
    return result


def _build_recommendation_bullet(item: dict[str, Any]) -> str:
    creators = item.get("creators") or []
    hooks = item.get("hooks") or []
    urls = item.get("source_urls") or []
    creator = str(item.get("creator") or (creators[-1] if creators else "Manual")).strip()
    hook = str(item.get("hook") or (hooks[-1] if hooks else "")).strip()
    source_url = str(item.get("source_url") or (urls[-1] if urls else "")).strip()
    today = date.today().isoformat()

    parts = [f"- **{creator}** ({today})"]
    if hook:
        parts.append(f": {hook}")
    if source_url:
        parts.append(f" ([source]({source_url}))")
    return "".join(parts)


def _merge_frontmatter(existing_fm: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing_fm)

    title = str(item.get("title") or "").strip()
    media_type = str(item.get("media_type") or "").strip().lower()
    year = item.get("year")
    author = item.get("author_or_director")
    poster = item.get("poster_url")

    merged.setdefault("title", title)
    merged.setdefault("media_type", media_type)
    if year and not merged.get("year"):
        merged["year"] = int(year)
    if author and not merged.get("author_or_director"):
        merged["author_or_director"] = str(author)
    if poster and not merged.get("poster_url"):
        merged["poster_url"] = str(poster)
    merged.setdefault("status", "want")

    existing_ext = merged.get("external_ids")
    new_ext = item.get("external_ids") or {}
    if isinstance(existing_ext, dict):
        merged["external_ids"] = {**new_ext, **existing_ext}
    elif new_ext:
        merged["external_ids"] = dict(new_ext)

    new_creators = [str(c) for c in (item.get("creators") or []) if c]
    if item.get("creator") and str(item["creator"]) not in new_creators:
        new_creators.append(str(item["creator"]))
    merged["creators"] = _unique_list(merged.get("creators"), new_creators)

    new_urls = [str(u) for u in (item.get("source_urls") or []) if u]
    if item.get("source_url") and str(item["source_url"]) not in new_urls:
        new_urls.append(str(item["source_url"]))
    merged["source_urls"] = _unique_list(merged.get("source_urls"), new_urls)

    new_providers = [str(p) for p in (item.get("watch_providers") or []) if p]
    if new_providers or merged.get("watch_providers"):
        merged["watch_providers"] = _unique_list(merged.get("watch_providers"), new_providers)

    new_genres = [str(g).strip() for g in (item.get("genres") or []) if str(g).strip()]
    if new_genres or merged.get("genres"):
        merged["genres"] = _unique_list(merged.get("genres"), new_genres)

    genre_tags = [re.sub(r"[^a-z0-9]+", "-", g.lower()).strip("-") for g in new_genres]
    base_tags = ["omniwatch", media_type] if media_type else ["omniwatch"]
    merged["tags"] = _unique_list(merged.get("tags"), [*base_tags, *(t for t in genre_tags if t)])

    existing_count = int(merged.get("recommendation_count") or 0)
    item_count = int(item.get("recommendation_count") or 1)
    merged["recommendation_count"] = max(existing_count, item_count, len(merged["creators"]) or 1)
    return merged


def _append_creator_recommendation(body: str, bullet: str) -> str:
    heading = "## Creator Recommendations"
    if bullet in body:
        return body

    lines = body.splitlines()
    for idx, line in enumerate(lines):
        if line.strip().lower() == heading.lower():
            # Insert right before the next level-2 heading, or at the end of the section
            insert_at = len(lines)
            for j in range(idx + 1, len(lines)):
                if lines[j].startswith("## "):
                    insert_at = j
                    break
            # Trim blank lines just before insert_at so the bullet sits cleanly in the section
            while insert_at > idx + 1 and lines[insert_at - 1].strip() == "":
                insert_at -= 1
            new_lines = [*lines[:insert_at], bullet, *lines[insert_at:]]
            return "\n".join(new_lines).rstrip() + "\n"

    base = body.rstrip()
    if base:
        return f"{base}\n\n{heading}\n{bullet}\n"
    return f"{heading}\n{bullet}\n"


def _write_inbox_sync(inbox_path: Path, item: dict[str, Any], *, link_note: bool) -> None:
    lock = _get_path_lock(inbox_path)
    with lock:
        inbox_path.parent.mkdir(parents=True, exist_ok=True)
        if not inbox_path.exists():
            inbox_path.write_text("# OmniWatch Inbox\n\n", encoding="utf-8")

        title = str(item.get("title") or "Untitled").strip()
        safe_title = sanitize_note_filename(title)
        display_title = f"[[{safe_title}]]" if link_note else f"**{title}**"
        year_part = f" ({item['year']})" if item.get("year") else ""
        media_type = str(item.get("media_type") or "").lower()

        creators = item.get("creators") or []
        hooks = item.get("hooks") or []
        urls = item.get("source_urls") or []
        creator = str(item.get("creator") or (creators[-1] if creators else "Manual")).strip()
        hook = str(item.get("hook") or (hooks[-1] if hooks else "")).strip()
        source_url = str(item.get("source_url") or (urls[-1] if urls else "")).strip()

        today = date.today().isoformat()
        parts = [f"- [ ] {display_title}{year_part} (`{media_type}`) — {today} via **{creator}**"]
        if hook:
            parts.append(f": {hook}")
        if source_url:
            parts.append(f" ([source]({source_url}))")
        line = "".join(parts) + "\n"

        existing = inbox_path.read_text(encoding="utf-8")
        if line.strip() not in existing:
            if existing and not existing.endswith("\n"):
                existing += "\n"
            inbox_path.write_text(existing + line, encoding="utf-8")


def _write_subfolder_note_sync(note_path: Path, item: dict[str, Any]) -> None:
    lock = _get_path_lock(note_path)
    with lock:
        note_path.parent.mkdir(parents=True, exist_ok=True)
        bullet = _build_recommendation_bullet(item)

        if note_path.exists():
            raw = note_path.read_text(encoding="utf-8")
            match = _FRONTMATTER_RE.match(raw)
            if match:
                fm_raw, body = match.group(1), match.group(2)
                loaded = yaml.safe_load(fm_raw)
                existing_fm = loaded if isinstance(loaded, dict) else {}
            else:
                existing_fm = {}
                body = raw
            merged_fm = _merge_frontmatter(existing_fm, item)
            new_body = _append_creator_recommendation(body, bullet)
        else:
            merged_fm = _merge_frontmatter({}, item)
            title = str(item.get("title") or "Untitled").strip()
            new_body = f"# {title}\n\n## Creator Recommendations\n{bullet}\n"

        dumped_fm = yaml.safe_dump(
            merged_fm,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        ).strip()
        final_content = f"---\n{dumped_fm}\n---\n\n{new_body.lstrip()}"
        note_path.write_text(final_content, encoding="utf-8")


async def sync_obsidian_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    inbox_enabled: bool | None = None,
    split_by_folder: bool | None = None,
    inbox_file: str | Path | None = None,
    media_root: str | Path | None = None,
) -> SyncTargetResult:
    """Write approved media item to rolling Obsidian Inbox and/or Media/<Category>/ note."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    if repo is not None and not await repo.is_target_enabled("obsidian"):
        return SyncTargetResult(
            target="obsidian",
            status="skipped",
            detail="Target disabled",
            item_title=title,
            media_type=media_type,
        )

    if inbox_enabled is None or split_by_folder is None:
        if repo is not None:
            obs = await repo.get_obsidian_settings()
            if inbox_enabled is None:
                inbox_enabled = obs["obsidian_inbox_enabled"]
            if split_by_folder is None:
                split_by_folder = obs["obsidian_split_by_folder"]
        else:
            if inbox_enabled is None:
                inbox_enabled = settings.OBSIDIAN_INBOX_ENABLED
            if split_by_folder is None:
                split_by_folder = settings.OBSIDIAN_SPLIT_BY_FOLDER

    if not inbox_enabled and not split_by_folder:
        return SyncTargetResult(
            target="obsidian",
            status="skipped",
            detail="Obsidian dual-mode outputs disabled",
            item_title=title,
            media_type=media_type,
        )

    written_paths: list[str] = []

    if split_by_folder:
        root = Path(media_root or settings.OBSIDIAN_MEDIA_ROOT)
        subfolder = _get_subfolder_name(media_type)
        note_path = root / subfolder / f"{sanitize_note_filename(title)}.md"
        await asyncio.to_thread(_write_subfolder_note_sync, note_path, item)
        written_paths.append(str(note_path))

    if inbox_enabled:
        inbox_path = Path(inbox_file or settings.OBSIDIAN_INBOX_FILE)
        await asyncio.to_thread(
            _write_inbox_sync,
            inbox_path,
            item,
            link_note=bool(split_by_folder),
        )
        written_paths.append(str(inbox_path))

    return SyncTargetResult(
        target="obsidian",
        status="synced",
        detail=f"Updated {', '.join(written_paths)}",
        item_title=title,
        media_type=media_type,
        extra={"paths": written_paths},
    )
