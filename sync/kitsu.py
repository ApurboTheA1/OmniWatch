from __future__ import annotations

import logging
from typing import Any

import httpx

from db.repository import Repository
from resolvers.id_bridge import get_bridged_ids, merge_external_ids, persist_bridged_ids
from sync.models import SyncTargetResult, format_hook_note

logger = logging.getLogger(__name__)

KITSU_API_URL = "https://kitsu.io/api/edge"
KITSU_OAUTH_URL = "https://kitsu.io/api/oauth/token"
KITSU_SUPPORTED_MEDIA = {"anime", "manga"}


async def _get_kitsu_user_id(
    http: httpx.AsyncClient,
    headers: dict[str, str],
    repo: Repository | None,
) -> str | None:
    if repo is not None:
        cached = (await repo.get_setting("kitsu_user_id", "") or "").strip()
        if cached:
            return cached

    resp = await http.get(
        f"{KITSU_API_URL}/users",
        headers=headers,
        params={"filter[self]": "true"},
    )
    resp.raise_for_status()
    data = resp.json().get("data") or []
    if not data:
        return None
    user_id = str(data[0].get("id") or "").strip()
    if user_id and repo is not None:
        await repo.set_setting("kitsu_user_id", user_id)
    return user_id or None


async def _resolve_kitsu_media_id(
    http: httpx.AsyncClient,
    *,
    headers: dict[str, str],
    title: str,
    media_type: str,
    mal_id: int | None,
) -> str | None:
    if mal_id:
        map_resp = await http.get(
            f"{KITSU_API_URL}/mappings",
            headers=headers,
            params={
                "filter[externalSite]": f"myanimelist/{media_type}",
                "filter[externalId]": str(mal_id),
                "include": "item",
            },
        )
        if map_resp.status_code == 200:
            included = map_resp.json().get("included") or []
            if included and included[0].get("id"):
                return str(included[0]["id"])

    search_resp = await http.get(
        f"{KITSU_API_URL}/{media_type}",
        headers=headers,
        params={"filter[text]": title, "page[limit]": 5},
    )
    search_resp.raise_for_status()
    results = search_resp.json().get("data") or []
    if not results:
        return None
    return str(results[0].get("id") or "").strip() or None


async def sync_kitsu_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    access_token: str | None = None,
    user_id: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> SyncTargetResult:
    """Sync an anime or manga to Kitsu library-entries with status='planned'."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    if repo is not None and not await repo.is_target_enabled("kitsu"):
        return SyncTargetResult(
            target="kitsu",
            status="skipped",
            detail="Target disabled",
            item_title=title,
            media_type=media_type,
        )

    if media_type not in KITSU_SUPPORTED_MEDIA:
        return SyncTargetResult(
            target="kitsu",
            status="skipped",
            detail=f"Unsupported media_type={media_type}",
            item_title=title,
            media_type=media_type,
        )

    tok = (access_token or (await repo.get_setting("kitsu_access_token", "") if repo else "") or "").strip()
    if not tok:
        raise RuntimeError("Kitsu OAuth token missing (run scripts/auth_kitsu.py)")

    notes = format_hook_note(item)

    async def _perform(http: httpx.AsyncClient) -> SyncTargetResult:
        headers = {
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/vnd.api+json",
            "Accept": "application/vnd.api+json",
        }
        uid = (user_id or "").strip() or await _get_kitsu_user_id(http, headers, repo)
        if not uid:
            raise RuntimeError("Could not resolve Kitsu authenticated user ID")

        bridged = await get_bridged_ids(
            repo,
            title=title or None,
            media_type=media_type or None,
            year=item.get("year"),
            ledger_id=int(item["id"]) if item.get("id") is not None else None,
            seed_ids=item.get("external_ids") or {},
        )
        kitsu_id_raw = bridged.get("kitsu_id")
        mal_id_raw = bridged.get("mal_id")

        kitsu_media_id = (
            str(kitsu_id_raw)
            if kitsu_id_raw
            else await _resolve_kitsu_media_id(
                http,
                headers=headers,
                title=title,
                media_type=media_type,
                mal_id=int(mal_id_raw) if mal_id_raw else None,
            )
        )
        if not kitsu_media_id:
            raise RuntimeError(f"Could not resolve Kitsu {media_type} ID for '{title}'")

        if not kitsu_id_raw:
            updated_ids = merge_external_ids(
                bridged,
                {"kitsu_id": int(kitsu_media_id) if kitsu_media_id.isdigit() else kitsu_media_id},
            )
            item["external_ids"] = updated_ids
            await persist_bridged_ids(
                repo,
                updated_ids,
                title=title or None,
                media_type=media_type or None,
                year=item.get("year"),
                ledger_id=int(item["id"]) if item.get("id") is not None else None,
            )

        payload = {
            "data": {
                "type": "libraryEntries",
                "attributes": {
                    "status": "planned",
                    "notes": notes,
                },
                "relationships": {
                    "user": {"data": {"type": "users", "id": uid}},
                    media_type: {"data": {"type": media_type, "id": kitsu_media_id}},
                },
            }
        }
        resp = await http.post(
            f"{KITSU_API_URL}/library-entries",
            headers=headers,
            json=payload,
        )
        resp.raise_for_status()
        return SyncTargetResult(
            target="kitsu",
            status="synced",
            detail=f"Added to Kitsu planned ({media_type}_id={kitsu_media_id})",
            item_title=title,
            media_type=media_type,
            extra={"kitsu_id": kitsu_media_id, "status": "planned"},
        )

    if client is not None:
        return await _perform(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _perform(new_client)
