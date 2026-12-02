from __future__ import annotations

import logging
from typing import Any

import httpx

from config import settings
from db.repository import Repository
from resolvers.id_bridge import get_bridged_ids, merge_external_ids, persist_bridged_ids
from resolvers.mangaupdates import resolve_mangaupdates
from sync.models import SyncTargetResult, format_hook_note

logger = logging.getLogger(__name__)

MANGAUPDATES_API_URL = "https://api.mangaupdates.com/v1"
MANGAUPDATES_SUPPORTED_MEDIA = {"manga"}


async def _login_mangaupdates(http: httpx.AsyncClient, repo: Repository | None) -> str | None:
    username = settings.MANGAUPDATES_USERNAME.strip()
    password = settings.MANGAUPDATES_PASSWORD.strip()
    if not username or not password:
        return None
    login_resp = await http.put(
        f"{MANGAUPDATES_API_URL}/account/login",
        json={"username": username, "password": password},
    )
    login_resp.raise_for_status()
    token = str(((login_resp.json().get("context")) or {}).get("session_token") or "").strip()
    if token and repo is not None:
        await repo.set_setting("mangaupdates_session_token", token)
    return token or None


async def _get_mangaupdates_token(
    http: httpx.AsyncClient,
    repo: Repository | None,
    explicit: str | None,
) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    if repo is not None:
        stored = (await repo.get_setting("mangaupdates_session_token", "") or "").strip()
        if stored:
            return stored

    token = await _login_mangaupdates(http, repo)
    if token:
        return token

    raise RuntimeError("MangaUpdates session token or credentials missing")


async def sync_mangaupdates_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    session_token: str | None = None,
    list_id: int | None = None,
    client: httpx.AsyncClient | None = None,
) -> SyncTargetResult:
    """Sync a manga/manhwa to MangaUpdates reading/wish list via REST API v1."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    if repo is not None and not await repo.is_target_enabled("mangaupdates"):
        return SyncTargetResult(
            target="mangaupdates",
            status="skipped",
            detail="Target disabled",
            item_title=title,
            media_type=media_type,
        )

    if media_type not in MANGAUPDATES_SUPPORTED_MEDIA:
        return SyncTargetResult(
            target="mangaupdates",
            status="skipped",
            detail=f"Unsupported media_type={media_type}",
            item_title=title,
            media_type=media_type,
        )

    target_list_id = int(list_id if list_id is not None else settings.MANGAUPDATES_LIST_ID)

    async def _perform(http: httpx.AsyncClient) -> SyncTargetResult:
        token = await _get_mangaupdates_token(http, repo, session_token)
        bridged = await get_bridged_ids(
            repo,
            title=title or None,
            media_type=media_type or None,
            year=item.get("year"),
            ledger_id=int(item["id"]) if item.get("id") is not None else None,
            seed_ids=item.get("external_ids") or {},
        )
        mu_id_raw = bridged.get("mu_series_id") or bridged.get("mangaupdates_id")
        if mu_id_raw:
            series_id = int(mu_id_raw)
        else:
            resolved = await resolve_mangaupdates(
                title,
                year=item.get("year"),
                author_or_director=item.get("author_or_director"),
                client=http,
            )
            if not resolved or not (
                resolved.external_ids.get("mu_series_id") or resolved.external_ids.get("mangaupdates_id")
            ):
                raise RuntimeError(f"Could not resolve MangaUpdates series_id for '{title}'")
            series_id = int(
                resolved.external_ids.get("mu_series_id") or resolved.external_ids["mangaupdates_id"]
            )
            updated_ids = merge_external_ids(
                bridged, {"mu_series_id": series_id, "mangaupdates_id": series_id}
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

        payload = [
            {
                "series": {"id": series_id},
                "list_id": target_list_id,
                "metadata": {"user_comment": format_hook_note(item, max_length=255)},
            }
        ]
        resp = await http.post(
            f"{MANGAUPDATES_API_URL}/lists/series",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        if resp.status_code == 401 and session_token is None:
            fresh_tok = await _login_mangaupdates(http, repo)
            if fresh_tok:
                resp = await http.post(
                    f"{MANGAUPDATES_API_URL}/lists/series",
                    headers={
                        "Authorization": f"Bearer {fresh_tok}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
        resp.raise_for_status()
        return SyncTargetResult(
            target="mangaupdates",
            status="synced",
            detail=f"Added series_id={series_id} to MangaUpdates list_id={target_list_id}",
            item_title=title,
            media_type=media_type,
            extra={"series_id": series_id, "list_id": target_list_id},
        )

    if client is not None:
        return await _perform(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _perform(new_client)
