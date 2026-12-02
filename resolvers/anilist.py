from __future__ import annotations

import logging
from typing import Any

import httpx

from resolvers.models import ResolvedMetadata
from resolvers.synonyms import extract_title_candidates, pick_best_manga_match

logger = logging.getLogger(__name__)

ANILIST_GRAPHQL_URL = "https://graphql.anilist.co"

ANILIST_SEARCH_QUERY = """
query ($search: String, $type: MediaType) {
  Page(page: 1, perPage: 5) {
    media(search: $search, type: $type) {
      id
      idMal
      format
      seasonYear
      startDate { year }
      title {
        romaji
        english
        native
      }
      synonyms
      genres
      coverImage {
        extraLarge
        large
      }
      studios(isMain: true) {
        nodes { name }
      }
      staff(perPage: 3) {
        edges {
          role
          node {
            name { full }
          }
        }
      }
    }
  }
}
"""


def _map_anilist_format(fmt: str | None) -> str | None:
    if not fmt:
        return None
    mapping = {
        "MOVIE": "movie",
        "TV": "tv",
        "TV_SHORT": "tv",
        "OVA": "ova",
        "ONA": "ona",
        "SPECIAL": "special",
    }
    return mapping.get(fmt.upper(), fmt.lower())


def _anilist_entry_titles(entry: dict[str, Any]) -> list[str]:
    t = entry.get("title") or {}
    return extract_title_candidates(
        [
            t.get("english"),
            t.get("romaji"),
            t.get("native"),
            entry.get("synonyms") or [],
        ]
    )


def _pick_best_anilist(
    items: list[dict[str, Any]],
    title: str,
    year: int | None,
) -> dict[str, Any] | None:
    return pick_best_manga_match(
        title,
        items,
        _anilist_entry_titles,
        year=year,
        year_extractor=lambda e: e.get("seasonYear") or (e.get("startDate") or {}).get("year"),
    )


async def resolve_anilist(
    title: str,
    *,
    media_type: str = "anime",
    year: int | None = None,
    author_or_director: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> ResolvedMetadata | None:
    """Resolve anime or manga AniList ID, MAL ID, format, and cover art via AniList GraphQL."""
    anilist_type = "MANGA" if media_type == "manga" else "ANIME"

    async def _run(http: httpx.AsyncClient) -> ResolvedMetadata | None:
        resp = await http.post(
            ANILIST_GRAPHQL_URL,
            json={
                "query": ANILIST_SEARCH_QUERY,
                "variables": {"search": title, "type": anilist_type},
            },
        )
        resp.raise_for_status()
        media_list = (((resp.json().get("data") or {}).get("Page") or {}).get("media")) or []
        best = _pick_best_anilist(media_list, title, year)
        if not best:
            return None

        titles = best.get("title") or {}
        canonical_title = str(
            titles.get("english") or titles.get("romaji") or titles.get("native") or title
        ).strip()

        cover = best.get("coverImage") or {}
        poster_url = cover.get("extraLarge") or cover.get("large")
        resolved_year = best.get("seasonYear") or (best.get("startDate") or {}).get("year") or year

        ext_ids: dict[str, Any] = {"anilist_id": int(best["id"])}
        if best.get("idMal"):
            ext_ids["mal_id"] = int(best["idMal"])

        creator_name = author_or_director
        if not creator_name:
            studios = ((best.get("studios") or {}).get("nodes")) or []
            if studios and anilist_type == "ANIME":
                creator_name = studios[0].get("name")
            else:
                edges = ((best.get("staff") or {}).get("edges")) or []
                if edges:
                    creator_name = ((edges[0].get("node") or {}).get("name") or {}).get("full")

        anime_format = _map_anilist_format(best.get("format")) if anilist_type == "ANIME" else None
        genres = [str(g) for g in (best.get("genres") or []) if g]

        return ResolvedMetadata(
            canonical_title=canonical_title,
            media_type="manga" if anilist_type == "MANGA" else "anime",
            year=resolved_year,
            author_or_director=creator_name,
            poster_url=poster_url,
            external_ids=ext_ids,
            alternate_titles=_anilist_entry_titles(best),
            genres=genres,
            anime_format=anime_format,
            sources=["anilist"],
        )

    try:
        if client is not None:
            return await _run(client)
        async with httpx.AsyncClient(timeout=12.0) as new_client:
            return await _run(new_client)
    except Exception as exc:
        logger.warning("AniList resolution failed for '%s': %s", title, exc)
        return None
