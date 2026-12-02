from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any

import httpx

from config import settings
from db.repository import Repository
from resolvers.id_bridge import ensure_imdb_id, get_bridged_ids
from sync.models import SyncTargetResult, format_hook_note

logger = logging.getLogger(__name__)

NUVIO_SUPPORTED_MEDIA = {"movie", "tv", "anime"}
DEFAULT_NUVIO_API_URL = "https://api.nuvio.tv"
FALLBACK_NUVIO_API_URL = "https://api.nuvioapp.space"
NUVIO_PUBLIC_API_KEY = "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"


def nuvio_base_candidates(api_url: str | None = None) -> list[str]:
    """Return ordered Nuvio API base URLs (primary first, with nuvioapp.space fallback)."""
    primary = (api_url if api_url is not None else settings.NUVIO_API_URL).strip().rstrip("/")
    candidates = [primary or DEFAULT_NUVIO_API_URL]
    if FALLBACK_NUVIO_API_URL not in candidates:
        candidates.append(FALLBACK_NUVIO_API_URL)
    return candidates


def _parse_nuvio_profile_slot(profile_id: str) -> int:
    cleaned = (profile_id or "").strip().lower()
    if cleaned.isdigit():
        return max(1, min(int(cleaned), 6))
    return 1


async def nuvio_request_with_fallback(
    http: httpx.AsyncClient,
    method: str,
    path: str,
    *,
    api_url: str | None = None,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
) -> tuple[httpx.Response, str]:
    """Execute a Nuvio API request, falling back to api.nuvioapp.space on transport/404/5xx errors."""
    candidates = nuvio_base_candidates(api_url)
    last_exc: Exception | None = None
    last_resp: httpx.Response | None = None
    last_base = candidates[0]

    for idx, base in enumerate(candidates):
        has_next = idx + 1 < len(candidates)
        url = f"{base}{path}"
        try:
            resp = await http.request(method, url, headers=headers, json=json_body)
        except httpx.RequestError as exc:
            last_exc = exc
            last_base = base
            if has_next:
                logger.warning("Nuvio request to %s failed (%s); falling back to %s", url, exc, candidates[idx + 1])
                continue
            raise

        last_resp = resp
        last_base = base
        if has_next and (resp.status_code == 404 or resp.status_code >= 500):
            logger.warning(
                "Nuvio request to %s returned HTTP %s; falling back to %s",
                url,
                resp.status_code,
                candidates[idx + 1],
            )
            continue
        return resp, base

    if last_resp is not None:
        return last_resp, last_base
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("No Nuvio API URL candidates configured")


async def login_nuvio(
    http: httpx.AsyncClient,
    *,
    email: str,
    password: str,
    api_url: str | None = None,
) -> tuple[str, str, str]:
    """Authenticate against Nuvio Supabase Auth (/auth/v1/token?grant_type=password)."""
    resp, used_base = await nuvio_request_with_fallback(
        http,
        "POST",
        "/auth/v1/token?grant_type=password",
        api_url=api_url,
        headers={
            "apikey": NUVIO_PUBLIC_API_KEY,
            "Content-Type": "application/json",
        },
        json_body={"email": email.strip(), "password": password},
    )
    resp.raise_for_status()
    data = resp.json()
    session_obj = data.get("session") if isinstance(data.get("session"), dict) else {}
    access_token = str(
        data.get("access_token")
        or data.get("token")
        or session_obj.get("access_token")
        or ""
    ).strip()
    refresh_token = str(
        data.get("refresh_token")
        or session_obj.get("refresh_token")
        or ""
    ).strip()
    return access_token, refresh_token, used_base


def _nuvio_type(item: dict[str, Any]) -> str:
    media_type = str(item.get("media_type") or "").lower()
    if media_type == "movie":
        return "movie"
    if media_type == "anime" and str(item.get("anime_format") or "").lower() == "movie":
        return "movie"
    return "series"


async def _get_nuvio_token(repo: Repository | None, explicit: str | None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    if repo is not None:
        stored = await repo.get_setting("nuvio_access_token", "")
        if stored and stored.strip():
            return stored.strip()
    return settings.NUVIO_API_TOKEN.strip()


async def sync_nuvio_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    access_token: str | None = None,
    api_url: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> SyncTargetResult:
    """Sync a movie, TV show, or anime to Nuvio Cloud Sync via Supabase RPC incremental upsert."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    if repo is not None and not await repo.is_target_enabled("nuvio"):
        return SyncTargetResult(
            target="nuvio",
            status="skipped",
            detail="Target disabled",
            item_title=title,
            media_type=media_type,
        )

    if media_type not in NUVIO_SUPPORTED_MEDIA:
        return SyncTargetResult(
            target="nuvio",
            status="skipped",
            detail=f"Unsupported media_type={media_type}",
            item_title=title,
            media_type=media_type,
        )

    token = await _get_nuvio_token(repo, access_token)
    if not token:
        raise RuntimeError("Nuvio API token missing (run scripts/auth_nuvio.py)")

    profile_id = str(
        item.get("profile_id")
        or (await repo.get_setting("nuvio_profile_id", "") if repo is not None else "")
        or settings.NUVIO_PROFILE_ID
        or "default"
    ).strip() or "default"
    p_profile_id = _parse_nuvio_profile_slot(profile_id)
    nuvio_type = _nuvio_type(item)

    async def _perform(http: httpx.AsyncClient) -> SyncTargetResult:
        bridged_ext = await get_bridged_ids(
            repo,
            title=title or None,
            media_type=media_type or None,
            year=item.get("year"),
            ledger_id=int(item["id"]) if item.get("id") is not None else None,
            seed_ids=item.get("external_ids") or {},
        )
        if bridged_ext:
            item["external_ids"] = bridged_ext

        imdb_id = await ensure_imdb_id(item, repo=repo, client=http) or ""
        ext = item.get("external_ids") or {}
        tmdb_id = ext.get("tmdb_id")
        if imdb_id.startswith("tt"):
            nuvio_id = imdb_id
        elif tmdb_id:
            nuvio_id = f"tmdb:{tmdb_id}"
        else:
            raise RuntimeError(f"Missing IMDb/TMDB ID for Nuvio sync of '{title}'")

        genres = [str(g) for g in (item.get("genres") or ext.get("genres") or []) if g]
        rpc_item: dict[str, Any] = {
            "content_id": nuvio_id,
            "content_type": nuvio_type,
            "name": title,
            "poster": item.get("poster_url") or None,
            "poster_shape": "POSTER",
            "description": format_hook_note(item) or None,
            "release_info": str(item["year"]) if item.get("year") else None,
            "genres": genres or None,
            "added_at": int(datetime.now(timezone.utc).timestamp() * 1000),
        }
        payload: dict[str, Any] = {
            "p_profile_id": p_profile_id,
            "p_items": [{k: v for k, v in rpc_item.items() if v is not None}],
            "p_origin_client_id": "omniwatch",
        }
        resp, _ = await nuvio_request_with_fallback(
            http,
            "POST",
            "/rest/v1/rpc/sync_push_library_items",
            api_url=api_url,
            headers={
                "Authorization": f"Bearer {token}",
                "apikey": NUVIO_PUBLIC_API_KEY,
                "Content-Type": "application/json",
                "X-Nuvio-Profile": profile_id,
            },
            json_body=payload,
        )
        resp.raise_for_status()
        return SyncTargetResult(
            target="nuvio",
            status="synced",
            detail=f"Upserted {nuvio_id} ({nuvio_type}, profile={profile_id}) to Nuvio Cloud",
            item_title=title,
            media_type=media_type,
            extra={
                "nuvio_id": nuvio_id,
                "nuvio_type": nuvio_type,
                "profile_id": profile_id,
                "p_profile_id": p_profile_id,
                "mode": "incremental",
            },
        )

    if client is not None:
        return await _perform(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _perform(new_client)
