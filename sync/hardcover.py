from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import httpx

from config import settings
from db.repository import Repository
from resolvers.comics import classify_comic_edition
from sync.models import SyncTargetResult, format_hook_note

logger = logging.getLogger(__name__)

HARDCOVER_GRAPHQL_URL = "https://api.hardcover.app/v1/graphql"
HARDCOVER_WANT_TO_READ_STATUS_ID = 1

_hardcover_lock: asyncio.Lock | None = None


def _get_hardcover_lock() -> asyncio.Lock:
    global _hardcover_lock
    if _hardcover_lock is None:
        _hardcover_lock = asyncio.Lock()
    return _hardcover_lock


def _is_retryable_hardcover_error(msg: str) -> bool:
    upper = msg.upper()
    return "429" in upper or "TOO MANY REQUESTS" in upper or "UNIQUEVIOLATION" in upper or "INDEX_USER_BOOKS_ON_USER_STATUS_POSITION" in upper

HARDCOVER_ME_LISTS_QUERY = """
query {
  me {
    id
    lists {
      id
      name
      slug
    }
  }
}
"""

HARDCOVER_SEARCH_QUERY = """
query ($query: String!) {
  search(query: $query, query_type: "Book", per_page: 5, page: 1) {
    results
  }
}
"""

HARDCOVER_INSERT_USER_BOOK = """
mutation ($object: UserBookCreateInput!) {
  insert_user_book(object: $object) {
    id
    error
    user_book {
      id
      status_id
    }
  }
}
"""

HARDCOVER_CREATE_LIST = """
mutation ($object: ListCreateInput!) {
  insert_list(object: $object) {
    id
    error
    list {
      id
      name
      slug
    }
  }
}
"""

HARDCOVER_INSERT_LIST_BOOK = """
mutation ($object: ListBookCreateInput!) {
  insert_list_book(object: $object) {
    id
    error
  }
}
"""


def _clean_bearer(token: str) -> str:
    tok = token.strip()
    if tok.lower().startswith("bearer "):
        tok = tok[7:].strip()
    return tok


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-") or "omniwatch"


async def _get_hardcover_token(repo: Repository | None, explicit: str | None) -> str:
    if explicit and explicit.strip():
        return _clean_bearer(explicit)
    if repo is not None:
        stored = await repo.get_setting("hardcover_api_token", "")
        if stored and stored.strip():
            return _clean_bearer(stored)
    return _clean_bearer(settings.HARDCOVER_API_TOKEN)


async def fetch_hardcover_custom_lists(
    repo: Repository | None = None,
    *,
    api_token: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, str]]:
    """Fetch user's Hardcover lists and cache them in SQLite."""
    tok = await _get_hardcover_token(repo, api_token)
    if not tok:
        return []

    async def _run(http: httpx.AsyncClient) -> list[dict[str, str]]:
        resp = await http.post(
            HARDCOVER_GRAPHQL_URL,
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            json={"query": HARDCOVER_ME_LISTS_QUERY},
        )
        resp.raise_for_status()
        me_data = (resp.json().get("data") or {}).get("me")
        # Hardcover 'me' may return a list or dict depending on schema version
        me_obj = me_data[0] if isinstance(me_data, list) and me_data else (me_data or {})
        raw_lists = me_obj.get("lists") or []
        parsed = [
            {
                "id": str(lst["id"]),
                "name": str(lst.get("name") or lst["id"]),
                "slug": str(lst.get("slug") or _slugify(str(lst.get("name") or ""))),
            }
            for lst in raw_lists
            if lst.get("id") is not None
        ]
        if repo is not None:
            await repo.save_custom_lists("hardcover", parsed)
        return parsed

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _run(new_client)


async def _resolve_hardcover_book_id(
    http: httpx.AsyncClient,
    *,
    headers: dict[str, str],
    title: str,
    isbn_13: str | None,
) -> int | None:
    query_str = isbn_13 or title
    resp = await http.post(
        HARDCOVER_GRAPHQL_URL,
        headers=headers,
        json={"query": HARDCOVER_SEARCH_QUERY, "variables": {"query": query_str}},
    )
    resp.raise_for_status()
    search_block = ((resp.json().get("data") or {}).get("search")) or {}
    results = search_block.get("results") or {}
    hits = results.get("hits") if isinstance(results, dict) else results
    if not hits:
        return None
    first = hits[0]
    doc = first.get("document") if isinstance(first, dict) and "document" in first else first
    book_id = doc.get("id") if isinstance(doc, dict) else None
    return int(book_id) if book_id is not None else None


async def _find_or_create_list_id(
    http: httpx.AsyncClient,
    *,
    headers: dict[str, str],
    list_name_or_id: str,
    create_if_missing: bool,
) -> int | None:
    resp = await http.post(
        HARDCOVER_GRAPHQL_URL,
        headers=headers,
        json={"query": HARDCOVER_ME_LISTS_QUERY},
    )
    resp.raise_for_status()
    me_data = (resp.json().get("data") or {}).get("me")
    me_obj = me_data[0] if isinstance(me_data, list) and me_data else (me_data or {})
    raw_lists = me_obj.get("lists") or []

    target_lower = list_name_or_id.strip().lower()
    for lst in raw_lists:
        if (
            str(lst.get("id")) == list_name_or_id.strip()
            or str(lst.get("name") or "").strip().lower() == target_lower
            or str(lst.get("slug") or "").strip().lower() == target_lower
        ):
            return int(lst["id"])

    if not create_if_missing:
        return None

    create_resp = await http.post(
        HARDCOVER_GRAPHQL_URL,
        headers=headers,
        json={
            "query": HARDCOVER_CREATE_LIST,
            "variables": {
                "object": {
                    "name": list_name_or_id,
                    "description": "Books captured via OmniWatch.",
                    "privacy_setting_id": 2,
                }
            },
        },
    )
    create_resp.raise_for_status()
    created = ((create_resp.json().get("data") or {}).get("insert_list")) or {}
    if created.get("list") and created["list"].get("id"):
        return int(created["list"]["id"])
    return int(created["id"]) if created.get("id") else None


async def sync_hardcover_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    api_token: str | None = None,
    mirror_to_omniwatch: bool | None = None,
    client: httpx.AsyncClient | None = None,
) -> SyncTargetResult:
    """Sync a book to Hardcover Want-to-Read, optional custom list, and OmniWatch mirror."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    if repo is not None and not await repo.is_target_enabled("hardcover"):
        return SyncTargetResult(
            target="hardcover",
            status="skipped",
            detail="Target disabled",
            item_title=title,
            media_type=media_type,
        )

    ext = item.get("external_ids") or {}
    raw_isbn = ext.get("isbn_13") or ext.get("isbn13")
    is_isbn_comic = (
        media_type == "comic"
        and bool(raw_isbn)
        and classify_comic_edition(
            title,
            external_ids=ext,
            explicit_edition=item.get("edition_type"),
        )
        == "collected_edition"
    )
    if media_type != "book" and not is_isbn_comic:
        return SyncTargetResult(
            target="hardcover",
            status="skipped",
            detail=f"Unsupported media_type={media_type}",
            item_title=title,
            media_type=media_type,
        )

    tok = await _get_hardcover_token(repo, api_token)
    if not tok:
        raise RuntimeError("HARDCOVER_API_TOKEN missing")

    if mirror_to_omniwatch is None:
        if repo is not None:
            obs = await repo.get_obsidian_settings()
            mirror_to_omniwatch = obs["mirror_to_omniwatch_list"]
        else:
            mirror_to_omniwatch = settings.MIRROR_TO_OMNIWATCH_LIST

    hardcover_id_raw = ext.get("hardcover_id")
    isbn_13 = str(raw_isbn) if raw_isbn else None
    reason_note = format_hook_note(item)
    target_list = str(item.get("target_list") or "").strip()

    async def _perform_once(http: httpx.AsyncClient) -> SyncTargetResult:
        headers = {
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
        }
        book_id = (
            int(hardcover_id_raw)
            if hardcover_id_raw
            else await _resolve_hardcover_book_id(
                http, headers=headers, title=title, isbn_13=isbn_13
            )
        )
        if not book_id:
            raise RuntimeError(f"Could not find Hardcover book ID for '{title}'")

        ub_resp = await http.post(
            HARDCOVER_GRAPHQL_URL,
            headers=headers,
            json={
                "query": HARDCOVER_INSERT_USER_BOOK,
                "variables": {
                    "object": {
                        "book_id": book_id,
                        "status_id": HARDCOVER_WANT_TO_READ_STATUS_ID,
                    }
                },
            },
        )
        ub_resp.raise_for_status()
        ub_body = ub_resp.json()
        if ub_body.get("errors"):
            raise RuntimeError(str(ub_body["errors"]))
        ub_res = ((ub_body.get("data") or {}).get("insert_user_book")) or {}
        if ub_res.get("error"):
            raise RuntimeError(str(ub_res["error"]))

        synced_lists: list[str] = ["Want to Read"]

        lists_to_add: list[tuple[str, bool]] = []
        if target_list:
            lists_to_add.append((target_list, False))
        if mirror_to_omniwatch:
            lists_to_add.append((settings.OMNIWATCH_LIST_NAME, True))

        for list_name, create_missing in lists_to_add:
            list_id = await _find_or_create_list_id(
                http,
                headers=headers,
                list_name_or_id=list_name,
                create_if_missing=create_missing,
            )
            if list_id is not None:
                lb_resp = await http.post(
                    HARDCOVER_GRAPHQL_URL,
                    headers=headers,
                    json={
                        "query": HARDCOVER_INSERT_LIST_BOOK,
                        "variables": {
                            "object": {
                                "list_id": list_id,
                                "book_id": book_id,
                                "reason": reason_note,
                            }
                        },
                    },
                )
                lb_resp.raise_for_status()
                synced_lists.append(list_name)

        return SyncTargetResult(
            target="hardcover",
            status="synced",
            detail=f"Added to {', '.join(synced_lists)} (book_id={book_id})",
            item_title=title,
            media_type=media_type,
            extra={"book_id": book_id, "lists": synced_lists},
        )

    async def _perform(http: httpx.AsyncClient) -> SyncTargetResult:
        async with _get_hardcover_lock():
            last_exc: Exception | None = None
            for attempt in range(3):
                try:
                    res = await _perform_once(http)
                    await asyncio.sleep(0.45)
                    return res
                except Exception as exc:
                    last_exc = exc
                    if not _is_retryable_hardcover_error(str(exc)) or attempt == 2:
                        raise
                    await asyncio.sleep(1.2 * (attempt + 1))
            assert last_exc is not None
            raise last_exc

    if client is not None:
        return await _perform(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _perform(new_client)
