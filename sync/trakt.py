from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import httpx

from config import settings
from db.repository import Repository
from sync.models import SyncTargetResult, format_hook_note

logger = logging.getLogger(__name__)

TRAKT_API_URL = "https://api.trakt.tv"
TRAKT_OAUTH_URL = "https://auth.trakt.tv"
TRAKT_SUPPORTED_MEDIA = {"movie", "tv", "anime"}
_OMNIWATCH_LIST_LOCK = asyncio.Lock()
_OMNIWATCH_LIST_CACHE: dict[tuple[str, str], str] = {}


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "omniwatch"


def _trakt_headers(access_token: str, client_id: str) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {access_token}",
        "trakt-api-version": "2",
        "trakt-api-key": client_id,
    }


def _trakt_bucket(item: dict[str, Any]) -> str:
    media_type = str(item.get("media_type") or "").lower()
    if media_type == "movie":
        return "movies"
    if media_type == "anime" and str(item.get("anime_format") or "").lower() == "movie":
        return "movies"
    return "shows"


def _build_trakt_entry(item: dict[str, Any], *, notes: str | None = None) -> dict[str, Any]:
    ext = item.get("external_ids") or {}
    ids: dict[str, Any] = {}
    if ext.get("trakt_id"):
        ids["trakt"] = int(ext["trakt_id"])
    if ext.get("tmdb_id"):
        ids["tmdb"] = int(ext["tmdb_id"])
    if ext.get("imdb_id"):
        ids["imdb"] = str(ext["imdb_id"])
    if ext.get("tvdb_id"):
        ids["tvdb"] = int(ext["tvdb_id"])

    entry: dict[str, Any] = {"title": str(item["title"])}
    if item.get("year"):
        entry["year"] = int(item["year"])
    if ids:
        entry["ids"] = ids
    if notes:
        entry["notes"] = notes
    return entry


async def refresh_trakt_token(
    repo: Repository,
    *,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """Refresh Trakt OAuth2 access token using stored refresh token."""
    refresh_token = (await repo.get_setting("trakt_refresh_token", "") or "").strip()
    client_id = settings.TRAKT_CLIENT_ID.strip()
    client_secret = settings.TRAKT_CLIENT_SECRET.strip()
    if not refresh_token or not client_id:
        return None

    async def _run(http: httpx.AsyncClient) -> str | None:
        payload = {
            "refresh_token": refresh_token,
            "client_id": client_id,
            "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
            "grant_type": "refresh_token",
        }
        if client_secret:
            payload["client_secret"] = client_secret
        resp = await http.post(
            f"{TRAKT_OAUTH_URL}/oauth/token",
            json=payload,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        new_access = str(data.get("access_token") or "").strip()
        new_refresh = str(data.get("refresh_token") or "").strip()
        if new_access:
            await repo.set_setting("trakt_access_token", new_access)
        if new_refresh:
            await repo.set_setting("trakt_refresh_token", new_refresh)
        return new_access or None

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _run(new_client)


async def fetch_trakt_custom_lists(
    repo: Repository | None = None,
    *,
    access_token: str | None = None,
    client_id: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, str]]:
    """Fetch user's personal Trakt lists and cache them in SQLite."""
    tok = (access_token or (await repo.get_setting("trakt_access_token", "") if repo else "") or "").strip()
    cid = (client_id or settings.TRAKT_CLIENT_ID).strip()
    if not tok or not cid:
        return []

    async def _run(http: httpx.AsyncClient) -> list[dict[str, str]]:
        resp = await http.get(
            f"{TRAKT_API_URL}/users/me/lists",
            headers=_trakt_headers(tok, cid),
        )
        resp.raise_for_status()
        raw_lists = resp.json()
        parsed: list[dict[str, str]] = []
        if isinstance(raw_lists, list):
            for lst in raw_lists:
                ids = lst.get("ids") or {}
                slug = str(ids.get("slug") or _slugify(str(lst.get("name") or "")))
                name = str(lst.get("name") or slug)
                parsed.append({"id": slug, "name": name, "slug": slug})
        if repo is not None:
            await repo.save_custom_lists("trakt", parsed)
        return parsed

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _run(new_client)


async def _ensure_omniwatch_list(
    http: httpx.AsyncClient,
    headers: dict[str, str],
    list_name: str,
) -> str | None:
    """Ensure the OmniWatch mirror list exists on Trakt and return its slug."""
    target_slug = _slugify(list_name)
    client_id = headers.get("trakt-api-key", "")
    cache_key = (client_id, target_slug)

    def _find_slug(lists: object) -> str | None:
        if not isinstance(lists, list):
            return None
        for lst in lists:
            if not isinstance(lst, dict):
                continue
            slug = str((lst.get("ids") or {}).get("slug") or "")
            name = str(lst.get("name") or "")
            if slug == target_slug or name.strip().lower() == list_name.strip().lower():
                return slug or target_slug
        return None

    async with _OMNIWATCH_LIST_LOCK:
        cached_slug = _OMNIWATCH_LIST_CACHE.get(cache_key)
        if cached_slug:
            return cached_slug

        resp = await http.get(f"{TRAKT_API_URL}/users/me/lists", headers=headers)
        resp.raise_for_status()
        existing_slug = _find_slug(resp.json())
        if existing_slug:
            _OMNIWATCH_LIST_CACHE[cache_key] = existing_slug
            return existing_slug

        create_resp = await http.post(
            f"{TRAKT_API_URL}/users/me/lists",
            headers=headers,
            json={
                "name": list_name,
                "description": "Media recommendations captured by OmniWatch.",
                "privacy": "private",
                "allow_comments": True,
            },
        )
        if create_resp.status_code == 420:
            logger.warning(
                "Skipping Trakt mirror list %r: free-tier custom list limit reached",
                list_name,
            )
            return None
        if create_resp.status_code == 409:
            existing_resp = await http.get(
                f"{TRAKT_API_URL}/users/me/lists",
                headers=headers,
            )
            existing_resp.raise_for_status()
            existing_slug = _find_slug(existing_resp.json())
            if existing_slug:
                _OMNIWATCH_LIST_CACHE[cache_key] = existing_slug
                return existing_slug
        create_resp.raise_for_status()
        created = create_resp.json()
        created_slug = str((created.get("ids") or {}).get("slug") or target_slug)
        _OMNIWATCH_LIST_CACHE[cache_key] = created_slug
        return created_slug


async def sync_trakt_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    access_token: str | None = None,
    client_id: str | None = None,
    mirror_to_omniwatch: bool | None = None,
    client: httpx.AsyncClient | None = None,
) -> SyncTargetResult:
    """Sync a movie, TV show, or anime to Trakt watchlist, optional custom list, and OmniWatch mirror."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    if repo is not None and not await repo.is_target_enabled("trakt"):
        return SyncTargetResult(
            target="trakt",
            status="skipped",
            detail="Target disabled",
            item_title=title,
            media_type=media_type,
        )

    if media_type not in TRAKT_SUPPORTED_MEDIA:
        return SyncTargetResult(
            target="trakt",
            status="skipped",
            detail=f"Unsupported media_type={media_type}",
            item_title=title,
            media_type=media_type,
        )

    tok = (access_token or (await repo.get_setting("trakt_access_token", "") if repo else "") or "").strip()
    cid = (client_id or settings.TRAKT_CLIENT_ID).strip()
    if not tok or not cid:
        raise RuntimeError("Trakt OAuth token or TRAKT_CLIENT_ID missing")

    if mirror_to_omniwatch is None:
        if repo is not None:
            obs = await repo.get_obsidian_settings()
            mirror_to_omniwatch = obs["mirror_to_omniwatch_list"]
        else:
            mirror_to_omniwatch = settings.MIRROR_TO_OMNIWATCH_LIST

    bucket = _trakt_bucket(item)
    note_text = format_hook_note(item)
    target_list = str(item.get("target_list") or "").strip()

    async def _perform_sync(http: httpx.AsyncClient, token: str) -> SyncTargetResult:
        headers = _trakt_headers(token, cid)
        base_entry = _build_trakt_entry(item)
        wl_resp = await http.post(
            f"{TRAKT_API_URL}/sync/watchlist",
            headers=headers,
            json={bucket: [base_entry]},
        )
        if wl_resp.status_code == 401 and repo is not None and access_token is None:
            refreshed = await refresh_trakt_token(repo, client=http)
            if refreshed:
                headers = _trakt_headers(refreshed, cid)
                wl_resp = await http.post(
                    f"{TRAKT_API_URL}/sync/watchlist",
                    headers=headers,
                    json={bucket: [base_entry]},
                )
        wl_resp.raise_for_status()

        synced_lists: list[str] = ["watchlist"]

        if target_list:
            custom_slug = _slugify(target_list)
            cl_resp = await http.post(
                f"{TRAKT_API_URL}/users/me/lists/{custom_slug}/items",
                headers=headers,
                json={bucket: [_build_trakt_entry(item, notes=note_text)]},
            )
            cl_resp.raise_for_status()
            synced_lists.append(target_list)

        if mirror_to_omniwatch:
            mirror_slug = await _ensure_omniwatch_list(http, headers, settings.OMNIWATCH_LIST_NAME)
            if mirror_slug:
                m_resp = await http.post(
                    f"{TRAKT_API_URL}/users/me/lists/{mirror_slug}/items",
                    headers=headers,
                    json={bucket: [_build_trakt_entry(item, notes=note_text)]},
                )
                m_resp.raise_for_status()
                synced_lists.append(settings.OMNIWATCH_LIST_NAME)

        return SyncTargetResult(
            target="trakt",
            status="synced",
            detail=f"Added to {', '.join(synced_lists)} ({bucket})",
            item_title=title,
            media_type=media_type,
            extra={"lists": synced_lists, "bucket": bucket},
        )

    if client is not None:
        return await _perform_sync(client, tok)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _perform_sync(new_client, tok)
