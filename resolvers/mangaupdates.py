from __future__ import annotations

import logging
from typing import Any

import httpx

from resolvers.models import ResolvedMetadata
from resolvers.synonyms import extract_title_candidates, pick_best_manga_match

logger = logging.getLogger(__name__)

MANGAUPDATES_SEARCH_URL = "https://api.mangaupdates.com/v1/series/search"


def _parse_year(raw_year: Any) -> int | None:
    if isinstance(raw_year, int):
        return raw_year
    if isinstance(raw_year, str) and raw_year.strip()[:4].isdigit():
        return int(raw_year.strip()[:4])
    return None


async def resolve_mangaupdates(
    title: str,
    *,
    year: int | None = None,
    author_or_director: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> ResolvedMetadata | None:
    """Fallback resolver for Korean manhwa, webtoons, and manga via MangaUpdates API v1."""

    async def _run(http: httpx.AsyncClient) -> ResolvedMetadata | None:
        resp = await http.post(
            MANGAUPDATES_SEARCH_URL,
            json={"search": title, "perpage": 5},
        )
        resp.raise_for_status()
        results = resp.json().get("results") or []
        if not results:
            return None

        def _mu_titles(entry: dict[str, Any]) -> list[str]:
            rec_obj = entry.get("record") or entry
            associated = rec_obj.get("associated") or []
            return extract_title_candidates([rec_obj.get("title"), associated])

        best_raw = pick_best_manga_match(
            title,
            results,
            _mu_titles,
            year=year,
            year_extractor=lambda e: _parse_year((e.get("record") or e).get("year")),
        )
        if not best_raw:
            return None
        rec = best_raw.get("record") or best_raw

        series_id = rec.get("series_id")
        if series_id is None:
            return None

        image_url_obj = ((rec.get("image") or {}).get("url")) or {}
        poster_url = image_url_obj.get("original") or image_url_obj.get("thumb")

        authors = rec.get("authors") or []
        creator_name = author_or_director
        if not creator_name and authors:
            first_author = authors[0]
            if isinstance(first_author, dict):
                creator_name = first_author.get("name")
            elif isinstance(first_author, str):
                creator_name = first_author

        genres = [
            str(g.get("genre"))
            for g in (rec.get("genres") or [])
            if isinstance(g, dict) and g.get("genre")
        ]
        return ResolvedMetadata(
            canonical_title=str(rec.get("title") or title).strip(),
            media_type="manga",
            year=_parse_year(rec.get("year")) or year,
            author_or_director=creator_name,
            poster_url=poster_url,
            external_ids={"mangaupdates_id": int(series_id), "mu_series_id": int(series_id)},
            alternate_titles=_mu_titles(best_raw),
            genres=genres,
            overview=rec.get("description") or None,
            sources=["mangaupdates"],
        )

    try:
        if client is not None:
            return await _run(client)
        async with httpx.AsyncClient(timeout=12.0) as new_client:
            return await _run(new_client)
    except Exception as exc:
        logger.warning("MangaUpdates resolution failed for '%s': %s", title, exc)
        return None
