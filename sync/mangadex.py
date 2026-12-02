from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from config import settings
from db.repository import Repository
from resolvers.id_bridge import get_bridged_ids, merge_external_ids, persist_bridged_ids
from resolvers.synonyms import extract_title_candidates, pick_best_manga_match
from sync.models import SyncTargetResult

logger = logging.getLogger(__name__)

MANGADEX_API_URL = "https://api.mangadex.org"
MANGADEX_TOKEN_URL = "https://auth.mangadex.org/realms/mangadex/protocol/openid-connect/token"
MANGADEX_SUPPORTED_MEDIA = {"manga"}


async def refresh_mangadex_token(
    repo: Repository,
    *,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """Refresh MangaDex OAuth2 access token using stored refresh token and rotate credentials."""
    refresh_token = (await repo.get_setting("mangadex_refresh_token", "") or "").strip()
    client_id = settings.MANGADEX_CLIENT_ID.strip()
    client_secret = settings.MANGADEX_CLIENT_SECRET.strip()
    if not refresh_token or not client_id:
        return None

    form_data: dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    if client_secret:
        form_data["client_secret"] = client_secret

    async def _run(http: httpx.AsyncClient) -> str | None:
        resp = await http.post(MANGADEX_TOKEN_URL, data=form_data)
        if resp.status_code != 200:
            return None
        data = resp.json()
        new_access = str(data.get("access_token") or "").strip()
        new_refresh = str(data.get("refresh_token") or "").strip()
        expires_in = int(data.get("expires_in") or 900)
        if new_access:
            await repo.set_setting("mangadex_access_token", new_access)
            await repo.set_setting("mangadex_token_expires_at", str(int(time.time()) + expires_in))
        if new_refresh:
            await repo.set_setting("mangadex_refresh_token", new_refresh)
        return new_access or None

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _run(new_client)


async def _is_mangadex_token_expired(repo: Repository) -> bool:
    raw_exp = (await repo.get_setting("mangadex_token_expires_at", "") or "").strip()
    if not raw_exp:
        return False
    try:
        return float(raw_exp) <= time.time() + 60.0
    except ValueError:
        return False


async def _lookup_mangadex_id(
    http: httpx.AsyncClient,
    title: str,
    *,
    alternate_titles: list[str] | None = None,
) -> str | None:
    resp = await http.get(
        f"{MANGADEX_API_URL}/manga",
        params={"title": title, "limit": 5},
    )
    resp.raise_for_status()
    data = resp.json().get("data") or []
    if not data:
        return None

    queries = extract_title_candidates([title, alternate_titles or []])

    def _entry_titles(entry: dict[str, Any]) -> list[str]:
        attrs = entry.get("attributes") or {}
        return extract_title_candidates([attrs.get("title") or {}, attrs.get("altTitles") or []])

    best = pick_best_manga_match(queries, data, _entry_titles)
    return str((best or data[0]).get("id") or "") or None


async def sync_mangadex_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    access_token: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> SyncTargetResult:
    """Sync a manga/manhwa to MangaDex reading status 'plan_to_read' via REST API v5."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    if repo is not None and not await repo.is_target_enabled("mangadex"):
        return SyncTargetResult(
            target="mangadex",
            status="skipped",
            detail="Target disabled",
            item_title=title,
            media_type=media_type,
        )

    if media_type not in MANGADEX_SUPPORTED_MEDIA:
        return SyncTargetResult(
            target="mangadex",
            status="skipped",
            detail=f"Unsupported media_type={media_type}",
            item_title=title,
            media_type=media_type,
        )

    tok = (access_token or (await repo.get_setting("mangadex_access_token", "") if repo else "") or "").strip()
    alt_titles = list(item.get("alternate_titles") or [])

    async def _perform(http: httpx.AsyncClient, token: str) -> SyncTargetResult:
        if access_token is None and repo is not None:
            if not token or await _is_mangadex_token_expired(repo):
                rotated = await refresh_mangadex_token(repo, client=http)
                if rotated:
                    token = rotated
        if not token:
            raise RuntimeError("MangaDex OAuth token missing (run scripts/auth_mangadex.py)")

        bridged = await get_bridged_ids(
            repo,
            title=title or None,
            media_type=media_type or None,
            year=item.get("year"),
            ledger_id=int(item["id"]) if item.get("id") is not None else None,
            seed_ids=item.get("external_ids") or {},
        )
        mangadex_id_raw = str(bridged.get("mangadex_id") or "").strip()
        manga_id = mangadex_id_raw or await _lookup_mangadex_id(
            http, title, alternate_titles=alt_titles
        )
        if not manga_id:
            raise RuntimeError(f"Could not resolve MangaDex manga ID for '{title}'")

        if not mangadex_id_raw:
            updated_ids = merge_external_ids(bridged, {"mangadex_id": manga_id})
            item["external_ids"] = updated_ids
            await persist_bridged_ids(
                repo,
                updated_ids,
                title=title or None,
                media_type=media_type or None,
                year=item.get("year"),
                ledger_id=int(item["id"]) if item.get("id") is not None else None,
            )

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        endpoint = f"{MANGADEX_API_URL}/manga/{manga_id}/status"
        resp = await http.post(endpoint, headers=headers, json={"status": "plan_to_read"})
        if resp.status_code == 401 and repo is not None and access_token is None:
            refreshed = await refresh_mangadex_token(repo, client=http)
            if refreshed:
                headers["Authorization"] = f"Bearer {refreshed}"
                resp = await http.post(endpoint, headers=headers, json={"status": "plan_to_read"})
        resp.raise_for_status()

        return SyncTargetResult(
            target="mangadex",
            status="synced",
            detail=f"Set plan_to_read (mangadex_id={manga_id})",
            item_title=title,
            media_type=media_type,
            extra={"mangadex_id": manga_id, "status": "plan_to_read"},
        )

    if client is not None:
        return await _perform(client, tok)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _perform(new_client, tok)
