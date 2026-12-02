from __future__ import annotations

import logging
from typing import Any

import httpx

from config import settings
from db.repository import Repository, make_canonical_key
from resolvers.tmdb import _tmdb_auth

logger = logging.getLogger(__name__)

TMDB_BASE_URL = "https://api.themoviedb.org/3"

BRIDGE_ID_KEYS: tuple[str, ...] = (
    "imdb_id",
    "tmdb_id",
    "mal_id",
    "anilist_id",
    "kitsu_id",
    "mu_series_id",
    "mangaupdates_id",
    "mangadex_id",
    "cv_id",
    "metron_id",
    "metron_series_id",
    "metron_issue_id",
    "isbn13",
    "isbn_13",
    "tvdb_id",
    "igdb_id",
    "trakt_id",
)


def normalize_external_ids(ext_ids: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize cross-platform ID aliases (mu_series_id/mangaupdates_id, isbn13/isbn_13)."""
    merged = {k: v for k, v in (ext_ids or {}).items() if v is not None and v != ""}
    if merged.get("mangaupdates_id") and not merged.get("mu_series_id"):
        merged["mu_series_id"] = merged["mangaupdates_id"]
    elif merged.get("mu_series_id") and not merged.get("mangaupdates_id"):
        merged["mangaupdates_id"] = merged["mu_series_id"]

    if merged.get("isbn_13") and not merged.get("isbn13"):
        merged["isbn13"] = merged["isbn_13"]
    elif merged.get("isbn13") and not merged.get("isbn_13"):
        merged["isbn_13"] = merged["isbn13"]
    return merged


def merge_external_ids(*dicts: dict[str, Any] | None) -> dict[str, Any]:
    """Merge multiple external_ids dictionaries while preserving non-empty values and aliases."""
    merged: dict[str, Any] = {}
    for d in dicts:
        if not d:
            continue
        for k, v in d.items():
            if v is not None and v != "":
                merged[k] = v
    return normalize_external_ids(merged)


async def get_bridged_ids(
    repo: Repository | None,
    *,
    canonical_key: str | None = None,
    title: str | None = None,
    media_type: str | None = None,
    year: int | None = None,
    ledger_id: int | None = None,
    seed_ids: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Load persisted cross-platform IDs from SQLite media_items/media_ledger and merge with seed_ids."""
    stored: dict[str, Any] = {}
    if repo is not None:
        stored = await repo.get_media_item_ids(
            canonical_key=canonical_key,
            title=title,
            media_type=media_type,
            year=year,
            ledger_id=ledger_id,
        )
    return merge_external_ids(stored, seed_ids)


async def persist_bridged_ids(
    repo: Repository | None,
    external_ids: dict[str, Any] | None,
    *,
    canonical_key: str | None = None,
    title: str | None = None,
    media_type: str | None = None,
    year: int | None = None,
    ledger_id: int | None = None,
    edition_type: str | None = None,
) -> dict[str, Any]:
    """Persist cross-platform IDs in SQLite media_items (and media_ledger if linked)."""
    norm = normalize_external_ids(external_ids)
    if repo is None or not norm:
        return norm
    key = canonical_key
    if not key and title and media_type:
        key = make_canonical_key(media_type, title, year)
    return await repo.upsert_media_item_ids(
        external_ids=norm,
        canonical_key=key,
        title=title,
        media_type=media_type,
        year=year,
        ledger_id=ledger_id,
        edition_type=edition_type,
    )


async def resolve_imdb_from_tmdb(
    tmdb_id: int | str,
    media_type: str = "movie",
    *,
    api_key: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """Resolve an IMDb ID ('tt...') from a TMDB movie/tv ID via /external_ids."""
    key = (api_key if api_key is not None else settings.TMDB_API_KEY).strip()
    if not key or not tmdb_id:
        return None
    kind = "tv" if str(media_type).lower() in {"tv", "series"} else "movie"

    async def _run(http: httpx.AsyncClient) -> str | None:
        try:
            headers, params = _tmdb_auth(key)
            resp = await http.get(
                f"{TMDB_BASE_URL}/{kind}/{tmdb_id}/external_ids",
                headers=headers,
                params=params,
            )
            if resp.status_code != 200:
                return None
            imdb_id = str(resp.json().get("imdb_id") or "").strip()
            return imdb_id if imdb_id.startswith("tt") else None
        except Exception as exc:
            logger.debug("TMDB external_ids lookup failed for %s/%s: %s", kind, tmdb_id, exc)
            return None

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=10.0) as new_client:
        return await _run(new_client)


async def ensure_imdb_id(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """Return IMDb ID from item/SQLite bridge, or resolve via TMDB external IDs and persist."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()
    year = item.get("year")
    ledger_id = int(item["id"]) if item.get("id") is not None else None

    bridged = await get_bridged_ids(
        repo,
        title=title or None,
        media_type=media_type or None,
        year=year,
        ledger_id=ledger_id,
        seed_ids=item.get("external_ids") or {},
    )
    if bridged:
        item["external_ids"] = bridged

    raw_imdb = str(bridged.get("imdb_id") or "").strip()
    if raw_imdb.startswith("tt"):
        return raw_imdb

    tmdb_id = bridged.get("tmdb_id")
    if not tmdb_id:
        return None

    tmdb_kind = "tv" if media_type == "tv" or (
        media_type == "anime" and str(item.get("anime_format") or "").lower() != "movie"
    ) else "movie"

    imdb_id = await resolve_imdb_from_tmdb(tmdb_id, media_type=tmdb_kind, client=client)
    if not imdb_id and media_type == "anime":
        alt_kind = "movie" if tmdb_kind == "tv" else "tv"
        imdb_id = await resolve_imdb_from_tmdb(tmdb_id, media_type=alt_kind, client=client)

    if imdb_id:
        updated = merge_external_ids(bridged, {"imdb_id": imdb_id})
        item["external_ids"] = updated
        await persist_bridged_ids(
            repo,
            updated,
            title=title or None,
            media_type=media_type or None,
            year=year,
            ledger_id=ledger_id,
        )
    return imdb_id
