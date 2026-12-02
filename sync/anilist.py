from __future__ import annotations

import logging
from typing import Any

import httpx

from config import settings
from db.repository import Repository
from sync.models import SyncTargetResult, format_hook_note

logger = logging.getLogger(__name__)

ANILIST_GRAPHQL_URL = "https://graphql.anilist.co"
ANILIST_SUPPORTED_MEDIA = {"anime", "manga"}

VIEWER_LISTS_QUERY = """
query {
  Viewer {
    id
    name
    mediaListOptions {
      animeList { customLists }
      mangaList { customLists }
    }
  }
}
"""

MEDIA_LOOKUP_QUERY = """
query ($search: String, $idMal: Int, $type: MediaType) {
  Media(search: $search, idMal: $idMal, type: $type) {
    id
    idMal
  }
}
"""

SAVE_ENTRY_MUTATION = """
mutation ($mediaId: Int, $status: MediaListStatus, $notes: String, $customLists: [String]) {
  SaveMediaListEntry(mediaId: $mediaId, status: $status, notes: $notes, customLists: $customLists) {
    id
    status
    notes
    customLists
  }
}
"""


async def fetch_anilist_custom_lists(
    repo: Repository | None = None,
    *,
    access_token: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, str]]:
    """Fetch user's configured AniList custom lists and cache them in SQLite."""
    tok = (access_token or (await repo.get_setting("anilist_access_token", "") if repo else "") or "").strip()
    if not tok:
        return []

    async def _run(http: httpx.AsyncClient) -> list[dict[str, str]]:
        resp = await http.post(
            ANILIST_GRAPHQL_URL,
            headers={"Authorization": f"Bearer {tok}"},
            json={"query": VIEWER_LISTS_QUERY},
        )
        resp.raise_for_status()
        payload = resp.json()
        viewer = ((payload.get("data") or {}).get("Viewer")) or {}
        if repo is not None and viewer.get("name"):
            await repo.set_setting("anilist_username", str(viewer["name"]))

        opts = viewer.get("mediaListOptions") or {}
        names: list[str] = []
        for bucket in ("animeList", "mangaList"):
            for name in (opts.get(bucket) or {}).get("customLists") or []:
                if name and name not in names:
                    names.append(str(name))
        parsed = [{"id": n, "name": n, "slug": n} for n in names]
        if repo is not None:
            await repo.save_custom_lists("anilist", parsed)
        return parsed

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _run(new_client)


async def _lookup_anilist_id(
    http: httpx.AsyncClient,
    *,
    title: str,
    media_type: str,
    mal_id: int | None,
    headers: dict[str, str],
) -> int | None:
    variables: dict[str, Any] = {"type": media_type.upper()}
    if mal_id:
        variables["idMal"] = mal_id
    else:
        variables["search"] = title

    resp = await http.post(
        ANILIST_GRAPHQL_URL,
        headers=headers,
        json={"query": MEDIA_LOOKUP_QUERY, "variables": variables},
    )
    resp.raise_for_status()
    media = ((resp.json().get("data") or {}).get("Media")) or {}
    return int(media["id"]) if media.get("id") else None


async def sync_anilist_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    access_token: str | None = None,
    mirror_to_omniwatch: bool | None = None,
    client: httpx.AsyncClient | None = None,
) -> SyncTargetResult:
    """Sync anime or manga to AniList PLANNING list with AI hook notes & customLists mirror."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    if repo is not None and not await repo.is_target_enabled("anilist"):
        return SyncTargetResult(
            target="anilist",
            status="skipped",
            detail="Target disabled",
            item_title=title,
            media_type=media_type,
        )

    if media_type not in ANILIST_SUPPORTED_MEDIA:
        return SyncTargetResult(
            target="anilist",
            status="skipped",
            detail=f"Unsupported media_type={media_type}",
            item_title=title,
            media_type=media_type,
        )

    tok = (access_token or (await repo.get_setting("anilist_access_token", "") if repo else "") or "").strip()
    if not tok:
        raise RuntimeError("AniList OAuth token missing")

    if mirror_to_omniwatch is None:
        if repo is not None:
            obs = await repo.get_obsidian_settings()
            mirror_to_omniwatch = obs["mirror_to_omniwatch_list"]
        else:
            mirror_to_omniwatch = settings.MIRROR_TO_OMNIWATCH_LIST

    ext = item.get("external_ids") or {}
    anilist_id_raw = ext.get("anilist_id")
    mal_id_raw = ext.get("mal_id")
    notes = format_hook_note(item)

    custom_lists: list[str] = []
    if mirror_to_omniwatch:
        custom_lists.append(settings.OMNIWATCH_LIST_NAME)
    if item.get("target_list"):
        tl = str(item["target_list"]).strip()
        if tl and tl not in custom_lists:
            custom_lists.append(tl)

    async def _perform(http: httpx.AsyncClient) -> SyncTargetResult:
        headers = {
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        media_id = int(anilist_id_raw) if anilist_id_raw else await _lookup_anilist_id(
            http,
            title=title,
            media_type=media_type,
            mal_id=int(mal_id_raw) if mal_id_raw else None,
            headers=headers,
        )
        if not media_id:
            raise RuntimeError(f"Could not resolve AniList ID for '{title}'")

        variables: dict[str, Any] = {
            "mediaId": media_id,
            "status": "PLANNING",
            "notes": notes,
        }
        if custom_lists:
            variables["customLists"] = custom_lists

        resp = await http.post(
            ANILIST_GRAPHQL_URL,
            headers=headers,
            json={"query": SAVE_ENTRY_MUTATION, "variables": variables},
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("errors"):
            # If AniList rejects an unregistered custom list name, retry saving core PLANNING entry
            if custom_lists:
                variables.pop("customLists", None)
                retry_resp = await http.post(
                    ANILIST_GRAPHQL_URL,
                    headers=headers,
                    json={"query": SAVE_ENTRY_MUTATION, "variables": variables},
                )
                retry_resp.raise_for_status()
                retry_body = retry_resp.json()
                if retry_body.get("errors"):
                    raise RuntimeError(str(retry_body["errors"]))
                return SyncTargetResult(
                    target="anilist",
                    status="synced",
                    detail=f"Saved PLANNING (id={media_id})",
                    item_title=title,
                    media_type=media_type,
                    extra={"anilist_id": media_id, "custom_lists": []},
                )
            raise RuntimeError(str(body["errors"]))

        list_note = f" + customLists {custom_lists}" if custom_lists else ""
        return SyncTargetResult(
            target="anilist",
            status="synced",
            detail=f"Saved PLANNING (id={media_id}){list_note}",
            item_title=title,
            media_type=media_type,
            extra={"anilist_id": media_id, "custom_lists": custom_lists},
        )

    if client is not None:
        return await _perform(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _perform(new_client)
