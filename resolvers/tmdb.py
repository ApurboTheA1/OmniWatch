from __future__ import annotations

import logging
from typing import Any

import httpx

from config import settings
from resolvers.models import ResolvedMetadata

logger = logging.getLogger(__name__)

TMDB_BASE_URL = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w500"


def _tmdb_auth(api_key: str) -> tuple[dict[str, str], dict[str, str]]:
    """Return TMDB request headers and query parameters for an API key or v4 bearer token."""
    key = api_key.strip()
    if key.startswith("eyJ"):
        return {"Authorization": f"Bearer {key}", "Accept": "application/json"}, {}
    return {}, {"api_key": key}


def _extract_year(date_str: str | None) -> int | None:
    if not date_str or len(date_str) < 4:
        return None
    head = date_str[:4]
    return int(head) if head.isdigit() else None


def _pick_best_tmdb_result(
    results: list[dict[str, Any]],
    title: str,
    year: int | None,
    *,
    is_tv: bool,
) -> dict[str, Any] | None:
    if not results:
        return None
    target_lower = title.strip().lower()
    title_key = "name" if is_tv else "title"
    orig_key = "original_name" if is_tv else "original_title"
    date_key = "first_air_date" if is_tv else "release_date"

    def score(entry: dict[str, Any]) -> tuple[int, int, float]:
        cand_title = str(entry.get(title_key) or "").strip().lower()
        cand_orig = str(entry.get(orig_key) or "").strip().lower()
        exact = 1 if (cand_title == target_lower or cand_orig == target_lower) else 0
        cand_year = _extract_year(entry.get(date_key))
        year_match = 1 if (year and cand_year == year) else 0
        popularity = float(entry.get("popularity") or 0.0)
        return (exact, year_match, popularity)

    return max(results, key=score)


async def _fetch_watch_providers(
    client: httpx.AsyncClient,
    kind: str,
    tmdb_id: int,
    api_key: str,
    region: str,
) -> list[str]:
    try:
        headers, params = _tmdb_auth(api_key)
        resp = await client.get(
            f"{TMDB_BASE_URL}/{kind}/{tmdb_id}/watch/providers",
            headers=headers,
            params=params,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        logger.debug("TMDB watch/providers lookup failed for %s/%s: %s", kind, tmdb_id, exc)
        return []

    region_data = (payload.get("results") or {}).get(region.upper()) or {}
    providers: list[str] = []
    seen: set[str] = set()
    for bucket in ("flatrate", "free", "ads", "rent", "buy"):
        for item in region_data.get(bucket) or []:
            name = str(item.get("provider_name") or "").strip()
            if name and name not in seen:
                seen.add(name)
                providers.append(name)
    return providers


async def _fetch_external_ids(
    client: httpx.AsyncClient,
    kind: str,
    tmdb_id: int,
    api_key: str,
) -> dict[str, Any]:
    try:
        headers, params = _tmdb_auth(api_key)
        resp = await client.get(
            f"{TMDB_BASE_URL}/{kind}/{tmdb_id}/external_ids",
            headers=headers,
            params=params,
        )
        resp.raise_for_status()
        data = resp.json()
        ext: dict[str, Any] = {}
        if data.get("imdb_id"):
            ext["imdb_id"] = data["imdb_id"]
        if data.get("tvdb_id"):
            ext["tvdb_id"] = data["tvdb_id"]
        return ext
    except Exception:
        return {}


async def resolve_tmdb(
    title: str,
    *,
    media_type: str = "movie",
    year: int | None = None,
    author_or_director: str | None = None,
    api_key: str | None = None,
    watch_region: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> ResolvedMetadata | None:
    """Resolve movie or TV show metadata, poster URL, and watch providers via TMDB API v3."""
    key = (api_key if api_key is not None else settings.TMDB_API_KEY).strip()
    if not key:
        return None

    region = (watch_region or settings.WATCH_REGION or "BD").strip().upper()
    is_tv = media_type == "tv"
    kind = "tv" if is_tv else "movie"

    async def _run(http: httpx.AsyncClient) -> ResolvedMetadata | None:
        auth_headers, auth_params = _tmdb_auth(key)
        search_params: dict[str, Any] = {**auth_params, "query": title}
        if year:
            search_params["first_air_date_year" if is_tv else "year"] = year

        resp = await http.get(f"{TMDB_BASE_URL}/search/{kind}", headers=auth_headers, params=search_params)
        resp.raise_for_status()
        results = resp.json().get("results") or []

        # Retry without year constraint if year-filtered search returned nothing
        if not results and year:
            resp = await http.get(
                f"{TMDB_BASE_URL}/search/{kind}",
                headers=auth_headers,
                params={**auth_params, "query": title},
            )
            resp.raise_for_status()
            results = resp.json().get("results") or []

        best = _pick_best_tmdb_result(results, title, year, is_tv=is_tv)
        if not best:
            return None

        tmdb_id = int(best["id"])
        poster_path = best.get("poster_path")
        poster_url = f"{TMDB_IMAGE_BASE}{poster_path}" if poster_path else None
        date_field = "first_air_date" if is_tv else "release_date"
        resolved_year = _extract_year(best.get(date_field)) or year
        canonical_title = str(best.get("name" if is_tv else "title") or title).strip()

        providers = await _fetch_watch_providers(http, kind, tmdb_id, key, region)
        extra_ids = await _fetch_external_ids(http, kind, tmdb_id, key)
        external_ids: dict[str, Any] = {"tmdb_id": tmdb_id, **extra_ids}

        return ResolvedMetadata(
            canonical_title=canonical_title,
            media_type="tv" if is_tv else "movie",
            year=resolved_year,
            author_or_director=author_or_director,
            poster_url=poster_url,
            external_ids=external_ids,
            watch_providers=providers,
            overview=best.get("overview") or None,
            sources=["tmdb"],
        )

    try:
        if client is not None:
            return await _run(client)
        async with httpx.AsyncClient(timeout=12.0) as new_client:
            return await _run(new_client)
    except Exception as exc:
        logger.warning("TMDB resolution failed for '%s': %s", title, exc)
        return None
