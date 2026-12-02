from __future__ import annotations

from collections.abc import Awaitable, Callable
import json
import logging
from pathlib import Path
import re
from typing import Any

from db.repository import Repository
from extractors.image_extractor import extract_carousel_images
from extractors.url_normalizer import normalize_url
from extractors.video_extractor import extract_video_content
from resolvers import ResolvedMetadata, resolve_batch_items

logger = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)

ResolverCallable = Callable[..., Awaitable[list[ResolvedMetadata]]]


def cleanup_temp_paths(paths: list[Path]) -> None:
    """Safely remove any leftover temporary media files."""
    for path in paths:
        if path and path.exists():
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug("Failed to delete temp file %s: %s", path, exc)


async def attach_resolutions(
    repo: Repository,
    items: list[dict[str, Any]],
    *,
    resolver: ResolverCallable | None = None,
) -> list[dict[str, Any]]:
    """Resolve canonical metadata, posters, and duplicate badges for extracted items."""
    try:
        if resolver is not None:
            resolved_list = await resolver(items, repo=repo)
        else:
            resolved_list = await resolve_batch_items(items, repo=repo)
    except Exception as exc:
        logger.warning("Metadata resolution skipped due to error: %s", exc)
        return items

    enriched: list[dict[str, Any]] = []
    for raw_item, res in zip(items, resolved_list, strict=False):
        item_copy = dict(raw_item)
        item_copy["resolved_json"] = res.model_dump_json()
        enriched.append(item_copy)
    return enriched


async def ingest_submission(
    *,
    repo: Repository,
    analyzer: Any,
    raw_text: str = "",
    image_paths: list[Path] | None = None,
    resolver: ResolverCallable | None = None,
) -> dict[str, Any] | None:
    """Shared async ingestion pipeline for Web UI and Telegram companion bot."""
    cleaned_text = raw_text.strip()
    images = list(image_paths or [])
    if not cleaned_text and not images:
        raise ValueError("Please provide a URL, text note, or screenshot.")

    url_match = URL_RE.search(cleaned_text)
    source_url: str | None = None
    normalized_url: str | None = None
    platform = "screenshot" if images else "text"
    creator: str | None = None
    video_path: Path | None = None
    text_context = cleaned_text

    try:
        if url_match:
            source_url = url_match.group(0)
            norm = normalize_url(source_url)
            normalized_url = norm.normalized_url
            platform = norm.platform

            cached = await repo.get_cached_url(normalized_url)
            if cached and cached.get("extracted_json"):
                try:
                    cached_items = json.loads(cached["extracted_json"])
                except json.JSONDecodeError:
                    cached_items = []
                if isinstance(cached_items, list) and cached_items:
                    resolved_cached = await attach_resolutions(repo, cached_items, resolver=resolver)
                    batch_id = await repo.create_pending_batch(
                        source_url=source_url,
                        normalized_url=normalized_url,
                        platform=platform,
                        creator=cached.get("creator"),
                        raw_input=cleaned_text,
                        ai_backend="cache",
                        items=resolved_cached,
                    )
                    return await repo.get_batch(batch_id)

            extracted = await extract_video_content(normalized_url, platform)
            if not extracted.video_path and platform in {"instagram", "twitter"}:
                carousel = await extract_carousel_images(normalized_url, platform)
                if carousel.image_paths:
                    images.extend(carousel.image_paths)
            video_path = extracted.video_path
            creator = extracted.creator
            text_context = f"{extracted.text_context}\n\nUser Note:\n{cleaned_text}".strip()

        result = await analyzer.analyze(
            text_context=text_context,
            video_path=video_path,
            image_paths=images,
        )
    finally:
        cleanup_temp_paths([*images, *([video_path] if video_path else [])])

    items_dicts = [item.model_dump() for item in result.items]
    final_creator = result.creator or creator
    if normalized_url:
        await repo.save_cached_url(
            normalized_url=normalized_url,
            platform=platform,
            raw_url=source_url or normalized_url,
            creator=final_creator,
            extracted_json=json.dumps(items_dicts),
        )

    enriched_items = await attach_resolutions(repo, items_dicts, resolver=resolver)
    batch_id = await repo.create_pending_batch(
        source_url=source_url,
        normalized_url=normalized_url,
        platform=platform,
        creator=final_creator,
        raw_input=cleaned_text,
        ai_backend=result.backend_used,
        items=enriched_items,
    )
    return await repo.get_batch(batch_id)
