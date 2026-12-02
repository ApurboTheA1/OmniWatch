from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any
from urllib.parse import quote

import httpx

from config import settings
from db.repository import Repository
from resolvers.id_bridge import ensure_imdb_id, merge_external_ids, persist_bridged_ids
from sync.models import SyncTargetResult

logger = logging.getLogger(__name__)

STREMIO_API_URL = "https://api.strem.io/api"
CINEMETA_BASE_URL = "https://v3-cinemeta.strem.io"
STREMIO_SUPPORTED_MEDIA = {"movie", "tv", "anime"}


def _stremio_type(item: dict[str, Any]) -> str:
    media_type = str(item.get("media_type") or "").lower()
    if media_type == "movie":
        return "movie"
    if media_type == "anime" and str(item.get("anime_format") or "").lower() == "movie":
        return "movie"
    return "series"


async def _get_stremio_auth_key(repo: Repository | None, explicit: str | None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    if repo is not None:
        stored = await repo.get_setting("stremio_auth_key", "")
        if stored and stored.strip():
            return stored.strip()
    return settings.STREMIO_AUTH_KEY.strip()


async def _resolve_imdb_id(
    http: httpx.AsyncClient,
    *,
    title: str,
    stremio_type: str,
    external_ids: dict[str, Any],
) -> str | None:
    raw_imdb = str(external_ids.get("imdb_id") or "").strip()
    if raw_imdb.startswith("tt"):
        return raw_imdb

    try:
        resp = await http.get(
            f"{CINEMETA_BASE_URL}/catalog/{stremio_type}/top/search={quote(title)}.json"
        )
        if resp.status_code == 200:
            metas = resp.json().get("metas") or []
            if metas:
                cand = str(metas[0].get("imdb_id") or metas[0].get("id") or "").strip()
                if cand.startswith("tt"):
                    return cand
    except Exception as exc:
        logger.debug("Cinemeta IMDb lookup failed for '%s': %s", title, exc)
    return None


async def sync_stremio_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    auth_key: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> SyncTargetResult:
    """Sync a movie, TV show, or anime to Stremio Cloud Datastore libraryItem collection."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    if repo is not None and not await repo.is_target_enabled("stremio"):
        return SyncTargetResult(
            target="stremio",
            status="skipped",
            detail="Target disabled",
            item_title=title,
            media_type=media_type,
        )

    if media_type not in STREMIO_SUPPORTED_MEDIA:
        return SyncTargetResult(
            target="stremio",
            status="skipped",
            detail=f"Unsupported media_type={media_type}",
            item_title=title,
            media_type=media_type,
        )

    key = await _get_stremio_auth_key(repo, auth_key)
    if not key:
        raise RuntimeError("Stremio authKey missing (run scripts/auth_stremio.py)")

    stremio_type = _stremio_type(item)
    ext = item.get("external_ids") or {}

    async def _perform(http: httpx.AsyncClient) -> SyncTargetResult:
        imdb_id = await ensure_imdb_id(item, repo=repo, client=http)
        if not imdb_id:
            imdb_id = await _resolve_imdb_id(
                http,
                title=title,
                stremio_type=stremio_type,
                external_ids=item.get("external_ids") or ext,
            )
            if imdb_id:
                updated_ids = merge_external_ids(item.get("external_ids") or ext, {"imdb_id": imdb_id})
                item["external_ids"] = updated_ids
                await persist_bridged_ids(
                    repo,
                    updated_ids,
                    title=title or None,
                    media_type=media_type or None,
                    year=item.get("year"),
                    ledger_id=int(item["id"]) if item.get("id") is not None else None,
                )
        if not imdb_id:
            raise RuntimeError(f"Could not resolve IMDb ID (tt...) for Stremio sync of '{title}'")

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        library_item = {
            "_id": imdb_id,
            "name": title,
            "type": stremio_type,
            "poster": item.get("poster_url") or "",
            "year": str(item["year"]) if item.get("year") else "",
            "removed": False,
            "temp": False,
            "_ctime": now_iso,
            "_mtime": now_iso,
            "state": {
                "lastWatched": now_iso,
                "timeWatched": 0,
                "timeOffset": 0,
                "overallTimeWatched": 0,
                "timesWatched": 0,
                "flaggedWatched": 0,
                "duration": 0,
                "video_id": "",
                "watched": "",
                "noNotif": False,
            },
        }
        resp = await http.post(
            f"{STREMIO_API_URL}/datastorePut",
            json={
                "authKey": key,
                "collection": "libraryItem",
                "changes": [library_item],
            },
        )
        resp.raise_for_status()
        body = resp.json()
        if isinstance(body, dict) and body.get("error"):
            raise RuntimeError(str(body["error"]))

        return SyncTargetResult(
            target="stremio",
            status="synced",
            detail=f"Synced {imdb_id} ({stremio_type}) to Stremio libraryItem",
            item_title=title,
            media_type=media_type,
            extra={"imdb_id": imdb_id, "stremio_type": stremio_type},
        )

    if client is not None:
        return await _perform(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _perform(new_client)
