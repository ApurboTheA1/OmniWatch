from __future__ import annotations

import logging
from typing import Any

import httpx

from config import settings
from db.repository import Repository
from sync.models import SyncTargetResult

logger = logging.getLogger(__name__)

SIMKL_API_URL = "https://api.simkl.com"
SIMKL_SUPPORTED_MEDIA = {"movie", "tv", "anime"}


def _simkl_bucket(item: dict[str, Any]) -> str:
    media_type = str(item.get("media_type") or "").lower()
    if media_type == "movie":
        return "movies"
    if media_type == "anime":
        if str(item.get("anime_format") or "").lower() == "movie":
            return "movies"
        return "anime"
    return "shows"


def _build_simkl_entry(item: dict[str, Any]) -> dict[str, Any]:
    ext = item.get("external_ids") or {}
    ids: dict[str, Any] = {}
    if ext.get("imdb_id"):
        ids["imdb"] = str(ext["imdb_id"])
    if ext.get("tmdb_id"):
        ids["tmdb"] = int(ext["tmdb_id"])
    if ext.get("mal_id"):
        ids["mal"] = int(ext["mal_id"])
    if ext.get("anilist_id"):
        ids["anilist"] = int(ext["anilist_id"])
    if ext.get("tvdb_id"):
        ids["tvdb"] = int(ext["tvdb_id"])

    entry: dict[str, Any] = {
        "title": str(item.get("title") or ""),
        "to": "plantowatch",
    }
    if item.get("year"):
        entry["year"] = int(item["year"])
    if ids:
        entry["ids"] = ids
    return entry


async def sync_simkl_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    access_token: str | None = None,
    client_id: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> SyncTargetResult:
    """Sync a movie, TV show, or anime to Simkl Plan to Watch."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    if repo is not None and not await repo.is_target_enabled("simkl"):
        return SyncTargetResult(
            target="simkl",
            status="skipped",
            detail="Target disabled",
            item_title=title,
            media_type=media_type,
        )

    if media_type not in SIMKL_SUPPORTED_MEDIA:
        return SyncTargetResult(
            target="simkl",
            status="skipped",
            detail=f"Unsupported media_type={media_type}",
            item_title=title,
            media_type=media_type,
        )

    tok = (access_token or (await repo.get_setting("simkl_access_token", "") if repo else "") or "").strip()
    cid = (client_id or settings.SIMKL_CLIENT_ID).strip()
    if not tok or not cid:
        raise RuntimeError("Simkl OAuth token or SIMKL_CLIENT_ID missing")

    bucket = _simkl_bucket(item)
    entry = _build_simkl_entry(item)

    async def _perform(http: httpx.AsyncClient) -> SyncTargetResult:
        resp = await http.post(
            f"{SIMKL_API_URL}/sync/add-to-list",
            headers={
                "Authorization": f"Bearer {tok}",
                "simkl-api-key": cid,
                "Content-Type": "application/json",
            },
            json={bucket: [entry]},
        )
        if resp.status_code >= 400:
            try:
                err_body = resp.json()
                msg = err_body.get("message") or err_body.get("error_description") or err_body.get("error")
                if msg:
                    raise RuntimeError(f"Simkl HTTP {resp.status_code}: {msg}")
            except RuntimeError:
                raise
            except Exception:
                pass
        resp.raise_for_status()
        return SyncTargetResult(
            target="simkl",
            status="synced",
            detail=f"Added to Simkl plantowatch ({bucket})",
            item_title=title,
            media_type=media_type,
            extra={"bucket": bucket, "ids": entry.get("ids") or {}},
        )

    if client is not None:
        return await _perform(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _perform(new_client)
