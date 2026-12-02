from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import quote_plus

import httpx

from db.repository import Repository
from sync.browser_manager import (
    BrowserManager,
    SessionExpiredError,
    append_csv_fallback,
    click_first_visible,
    get_browser_manager,
    load_session_cookies,
    preflight_browser_target,
)
from sync.models import SyncTargetResult, format_hook_note

logger = logging.getLogger(__name__)

FABLE_SUPPORTED_MEDIA = {"book"}
FABLE_CSV_FIELDS = ["Title", "Author", "ISBN13", "FableBookId", "FableUrl", "Notes"]
_FABLE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


async def _lookup_fable_http(query: str, cookies: dict[str, str]) -> tuple[str, str]:
    try:
        headers = {
            "User-Agent": _FABLE_UA,
            "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
            "Origin": "https://fable.co",
            "Referer": "https://fable.co/",
        }
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as http:
            resp = await http.get(
                "https://api.fable.co/api/books/search/",
                params={"q": query},
                headers=headers,
            )
            if resp.status_code == 200:
                books = ((resp.json().get("response") or {}).get("books")) or []
                if books:
                    book_id = str(books[0].get("id") or "").strip()
                    if book_id:
                        return book_id, f"https://fable.co/book/{book_id}"
    except Exception:
        pass
    return "", ""


async def _write_fable_csv(
    item: dict[str, Any],
    *,
    book_id: str = "",
    url: str = "",
) -> str:
    ext = item.get("external_ids") or {}
    row = {
        "Title": item.get("title") or "",
        "Author": item.get("author_or_director") or "",
        "ISBN13": ext.get("isbn_13") or "",
        "FableBookId": book_id,
        "FableUrl": url,
        "Notes": format_hook_note(item, max_length=300),
    }
    csv_path = await append_csv_fallback("fable_fallback.csv", FABLE_CSV_FIELDS, row)
    return str(csv_path)

_fable_lock: asyncio.Lock | None = None


def _get_fable_lock() -> asyncio.Lock:
    global _fable_lock
    if _fable_lock is None:
        _fable_lock = asyncio.Lock()
    return _fable_lock


async def sync_fable_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    mirror_to_omniwatch: bool | None = None,
    browser_manager: BrowserManager | None = None,
) -> SyncTargetResult:
    """Sync a book to Fable Want to Read."""
    _ = mirror_to_omniwatch
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    skipped = await preflight_browser_target(
        "fable",
        item,
        supported_media=FABLE_SUPPORTED_MEDIA,
        repo=repo,
        allow_isbn_comic=True,
    )
    if skipped is not None:
        return skipped

    mgr = browser_manager or get_browser_manager()
    ext = item.get("external_ids") or {}
    query = str(ext.get("isbn_13") or title)
    search_url = f"https://fable.co/search?q={quote_plus(query)}"

    try:
        async with _get_fable_lock():
            async with mgr.page("fable") as page:
                resp = await page.goto(search_url, wait_until="domcontentloaded")
                await mgr.assert_authenticated(page, "fable")
                if getattr(resp, "status", None) == 429:
                    await asyncio.sleep(2.0)
                    resp = await page.goto(search_url, wait_until="domcontentloaded")
                if getattr(resp, "status", None) == 429:
                    raise SessionExpiredError("Fable rate-limited headless search (HTTP 429)")

                opened = await click_first_visible(
                    page,
                    ("a[href*='/book/']", "a[href*='/books/']"),
                )
                if not opened:
                    raise RuntimeError(f"Book not found on Fable: '{title}'")

                await page.wait_for_load_state("domcontentloaded")
                await mgr.assert_authenticated(page, "fable")

                added = await click_first_visible(
                    page,
                    (
                        "button:has-text('Want to Read')",
                        "button:has-text('Want to read')",
                        "[data-testid='want-to-read']",
                    ),
                )
                if not added:
                    raise RuntimeError(f"Want to Read button not found on Fable for '{title}'")

                await asyncio.sleep(0.8)
                return SyncTargetResult(
                    target="fable",
                    status="synced",
                    detail="Added to Want to Read",
                    item_title=title,
                    media_type=media_type,
                )
    except SessionExpiredError as exc:
        sessions_dir = mgr.session_path("fable").parent
        cookies = load_session_cookies("fable", sessions_dir=sessions_dir)
        book_id, fable_url = await _lookup_fable_http(query, cookies) if cookies else ("", "")
        csv_path = await _write_fable_csv(item, book_id=book_id, url=fable_url)
        return SyncTargetResult(
            target="fable",
            status="pending_retry",
            detail=f"{exc} (CSV fallback saved: {csv_path})",
            item_title=title,
            media_type=media_type,
            extra={"csv_fallback": csv_path, "fable_url": fable_url},
        )
