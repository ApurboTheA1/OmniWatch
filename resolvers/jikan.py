from __future__ import annotations

import logging
from typing import Any

import httpx

from resolvers.models import ResolvedMetadata
from resolvers.synonyms import extract_title_candidates, pick_best_manga_match

logger = logging.getLogger(__name__)

JIKAN_BASE_URL = "https://api.jikan.moe/v4"


def classify_anime_format(raw_type: str | None) -> str:
    """Classify Jikan anime 'type' into canonical format ('movie', 'tv', 'ova', 'ona', 'special')."""
    normalized = (raw_type or "").strip().lower()
    if normalized == "movie":
        return "movie"
    if normalized in {"ova", "ona", "special"}:
        return normalized
    if "tv" in normalized:
        return "tv"
    return normalized or "tv"


def _jikan_entry_titles(entry: dict[str, Any]) -> list[str]:
    titles_field = entry.get("titles") or []
    structured_titles = [
        t.get("title") for t in titles_field if isinstance(t, dict) and t.get("title")
    ]
    return extract_title_candidates(
        [
            entry.get("title"),
            entry.get("title_english"),
            entry.get("title_japanese"),
            entry.get("title_synonyms") or [],
            structured_titles,
        ]
    )


def _pick_best_jikan_entry(
    entries: list[dict[str, Any]],
    title: str,
    year: int | None,
) -> dict[str, Any] | None:
    return pick_best_manga_match(
        title,
        entries,
        _jikan_entry_titles,
        year=year,
        year_extractor=_extract_jikan_year,
        popularity_extractor=lambda e: int(e.get("members") or 0),
    )


def _extract_jikan_year(entry: dict[str, Any]) -> int | None:
    if isinstance(entry.get("year"), int):
        return entry["year"]
    for block in ("aired", "published"):
        prop = (entry.get(block) or {}).get("prop") or {}
        from_year = (prop.get("from") or {}).get("year")
        if isinstance(from_year, int):
            return from_year
    return None


def _extract_jikan_image(entry: dict[str, Any]) -> str | None:
    images = entry.get("images") or {}
    for fmt in ("jpg", "webp"):
        block = images.get(fmt) or {}
        url = block.get("large_image_url") or block.get("image_url")
        if url:
            return str(url)
    return None


async def resolve_jikan(
    title: str,
    *,
    media_type: str = "anime",
    year: int | None = None,
    author_or_director: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> ResolvedMetadata | None:
    """Resolve anime or manga metadata via Jikan API v4 (MyAnimeList ID, cover, Movie/TV type)."""
    endpoint = "manga" if media_type == "manga" else "anime"

    async def _run(http: httpx.AsyncClient) -> ResolvedMetadata | None:
        resp = await http.get(
            f"{JIKAN_BASE_URL}/{endpoint}",
            params={"q": title, "limit": 5},
        )
        resp.raise_for_status()
        entries = resp.json().get("data") or []
        best = _pick_best_jikan_entry(entries, title, year)
        if not best:
            return None

        mal_id = int(best["mal_id"])
        canonical_title = str(
            best.get("title_english") or best.get("title") or title
        ).strip()
        resolved_year = _extract_jikan_year(best) or year
        poster_url = _extract_jikan_image(best)

        creator_name = author_or_director
        if not creator_name:
            if endpoint == "anime":
                studios = best.get("studios") or []
                if studios:
                    creator_name = studios[0].get("name")
            else:
                authors = best.get("authors") or []
                if authors:
                    creator_name = authors[0].get("name")

        anime_format = classify_anime_format(best.get("type")) if endpoint == "anime" else None
        genres = [
            str(g.get("name"))
            for g in (best.get("genres") or [])
            if isinstance(g, dict) and g.get("name")
        ]

        return ResolvedMetadata(
            canonical_title=canonical_title,
            media_type="manga" if endpoint == "manga" else "anime",
            year=resolved_year,
            author_or_director=creator_name,
            poster_url=poster_url,
            external_ids={"mal_id": mal_id},
            alternate_titles=_jikan_entry_titles(best),
            genres=genres,
            anime_format=anime_format,
            overview=best.get("synopsis") or None,
            sources=["jikan"],
        )

    try:
        if client is not None:
            return await _run(client)
        async with httpx.AsyncClient(timeout=12.0) as new_client:
            return await _run(new_client)
    except Exception as exc:
        logger.warning("Jikan resolution failed for '%s': %s", title, exc)
        return None
