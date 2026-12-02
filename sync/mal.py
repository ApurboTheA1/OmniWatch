from __future__ import annotations

import logging
from typing import Any

import httpx

from config import settings
from db.repository import Repository
from sync.models import SyncTargetResult, format_hook_note

logger = logging.getLogger(__name__)

MAL_API_URL = "https://api.myanimelist.net/v2"
MAL_TOKEN_URL = "https://myanimelist.net/v1/oauth2/token"
MAL_SUPPORTED_MEDIA = {"anime", "manga"}


async def refresh_mal_token(
    repo: Repository,
    *,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """Refresh MAL OAuth2 token using stored refresh token."""
    refresh_token = (await repo.get_setting("mal_refresh_token", "") or "").strip()
    client_id = settings.MAL_CLIENT_ID.strip()
    if not refresh_token or not client_id:
        return None

    payload: dict[str, str] = {
        "client_id": client_id,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    if settings.MAL_CLIENT_SECRET.strip():
        payload["client_secret"] = settings.MAL_CLIENT_SECRET.strip()

    async def _run(http: httpx.AsyncClient) -> str | None:
        resp = await http.post(MAL_TOKEN_URL, data=payload)
        if resp.status_code != 200:
            return None
        data = resp.json()
        new_access = str(data.get("access_token") or "").strip()
        new_refresh = str(data.get("refresh_token") or "").strip()
        if new_access:
            await repo.set_setting("mal_access_token", new_access)
        if new_refresh:
            await repo.set_setting("mal_refresh_token", new_refresh)
        return new_access or None

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _run(new_client)


async def _lookup_mal_id(
    http: httpx.AsyncClient,
    *,
    title: str,
    media_type: str,
    headers: dict[str, str],
) -> int | None:
    endpoint = "manga" if media_type == "manga" else "anime"
    resp = await http.get(
        f"{MAL_API_URL}/{endpoint}",
        headers=headers,
        params={"q": title, "limit": 1},
    )
    resp.raise_for_status()
    data = resp.json().get("data") or []
    if not data:
        return None
    node = data[0].get("node") or {}
    mal_id = node.get("id")
    return int(mal_id) if mal_id else None


async def sync_mal_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    access_token: str | None = None,
    mirror_to_omniwatch: bool | None = None,
    client: httpx.AsyncClient | None = None,
) -> SyncTargetResult:
    """Sync anime or manga to MyAnimeList plan_to_watch / plan_to_read with hook comments & tags."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    if repo is not None and not await repo.is_target_enabled("mal"):
        return SyncTargetResult(
            target="mal",
            status="skipped",
            detail="Target disabled",
            item_title=title,
            media_type=media_type,
        )

    if media_type not in MAL_SUPPORTED_MEDIA:
        return SyncTargetResult(
            target="mal",
            status="skipped",
            detail=f"Unsupported media_type={media_type}",
            item_title=title,
            media_type=media_type,
        )

    tok = (access_token or (await repo.get_setting("mal_access_token", "") if repo else "") or "").strip()
    if not tok:
        raise RuntimeError("MyAnimeList OAuth token missing")

    if mirror_to_omniwatch is None:
        if repo is not None:
            obs = await repo.get_obsidian_settings()
            mirror_to_omniwatch = obs["mirror_to_omniwatch_list"]
        else:
            mirror_to_omniwatch = settings.MIRROR_TO_OMNIWATCH_LIST

    ext = item.get("external_ids") or {}
    mal_id_raw = ext.get("mal_id")
    status_val = "plan_to_read" if media_type == "manga" else "plan_to_watch"
    comments = format_hook_note(item)

    tags_list: list[str] = []
    if mirror_to_omniwatch:
        tags_list.append(settings.OMNIWATCH_LIST_NAME)
    if item.get("target_list"):
        custom_tag = str(item["target_list"]).strip()
        if custom_tag and custom_tag not in tags_list:
            tags_list.append(custom_tag)

    async def _perform(http: httpx.AsyncClient, token: str) -> SyncTargetResult:
        headers = {"Authorization": f"Bearer {token}"}
        mal_id = int(mal_id_raw) if mal_id_raw else await _lookup_mal_id(
            http, title=title, media_type=media_type, headers=headers
        )
        if not mal_id:
            raise RuntimeError(f"Could not resolve MAL ID for '{title}'")

        form_data: dict[str, str] = {
            "status": status_val,
            "comments": comments,
        }
        if tags_list:
            form_data["tags"] = ", ".join(tags_list)

        endpoint = f"{MAL_API_URL}/{media_type}/{mal_id}/my_list_status"
        resp = await http.patch(endpoint, headers=headers, data=form_data)
        if resp.status_code == 401 and repo is not None and access_token is None:
            refreshed = await refresh_mal_token(repo, client=http)
            if refreshed:
                headers = {"Authorization": f"Bearer {refreshed}"}
                resp = await http.patch(endpoint, headers=headers, data=form_data)
        resp.raise_for_status()

        tag_note = f" + tags [{form_data['tags']}]" if tags_list else ""
        return SyncTargetResult(
            target="mal",
            status="synced",
            detail=f"Set {status_val} (mal_id={mal_id}){tag_note}",
            item_title=title,
            media_type=media_type,
            extra={"mal_id": mal_id, "status": status_val},
        )

    if client is not None:
        return await _perform(client, tok)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _perform(new_client, tok)
