from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import quote_plus

import httpx

from config import settings
from db.repository import Repository
from sync.browser_manager import (
    BrowserManager,
    SessionExpiredError,
    append_csv_fallback,
    click_first_visible,
    get_browser_manager,
    has_text_selector,
    is_login_redirect,
    load_session_cookies,
    preflight_browser_target,
    resolve_mirror_flag,
)
from sync.models import SyncTargetResult, format_hook_note

logger = logging.getLogger(__name__)

GOODREADS_SUPPORTED_MEDIA = {"book"}
GOODREADS_CSV_FIELDS = ["Title", "Author", "ISBN13", "Exclusive Shelf", "Bookshelves", "My Review"]
_GOODREADS_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_GOODREADS_BOOK_ID_RE = re.compile(r"/book/show/(\d+)")
_GOODREADS_CSRF_RE = re.compile(r'name="csrf-token"\s+content="([^"]+)"')


async def _sync_goodreads_http(
    *,
    query: str,
    shelves: list[str],
    cookies: dict[str, str],
) -> list[str]:
    cookie_hdr = "; ".join(f"{k}={v}" for k, v in cookies.items())
    base_headers = {
        "Cookie": cookie_hdr,
        "User-Agent": _GOODREADS_UA,
        "Accept-Language": "en-US,en;q=0.9",
    }
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as http:
        home_resp = await http.get("https://www.goodreads.com/", headers=base_headers)
        if is_login_redirect(str(home_resp.url)):
            raise SessionExpiredError("Goodreads session expired")
        home_resp.raise_for_status()
        csrf_match = _GOODREADS_CSRF_RE.search(home_resp.text)
        if not csrf_match:
            raise SessionExpiredError("Goodreads CSRF token missing (session expired)")
        csrf = csrf_match.group(1)

        search_resp = await http.get(
            "https://www.goodreads.com/search",
            params={"q": query},
            headers=base_headers,
        )
        if is_login_redirect(str(search_resp.url)):
            raise SessionExpiredError("Goodreads session expired during search")
        search_resp.raise_for_status()
        book_match = _GOODREADS_BOOK_ID_RE.search(search_resp.text)
        if not book_match:
            raise RuntimeError(f"Book not found on Goodreads HTTP search: '{query}'")
        book_id = book_match.group(1)

        post_headers = {
            **base_headers,
            "X-CSRF-Token": csrf,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"https://www.goodreads.com/book/show/{book_id}",
        }
        added: list[str] = []
        for shelf in ["to-read", *shelves]:
            resp = await http.post(
                "https://www.goodreads.com/shelf/add_to_shelf",
                data={"name": shelf, "book_id": book_id, "a": "add"},
                headers=post_headers,
            )
            if is_login_redirect(str(resp.url)):
                raise SessionExpiredError("Goodreads session expired during shelf POST")
            if resp.status_code in {401, 403}:
                raise SessionExpiredError(f"Goodreads HTTP {resp.status_code} during shelf POST")
            resp.raise_for_status()
            added.append("Want to Read" if shelf == "to-read" else shelf)
        return added


async def _write_goodreads_csv(item: dict[str, Any], *, shelves: list[str]) -> str:
    ext = item.get("external_ids") or {}
    row = {
        "Title": item.get("title") or "",
        "Author": item.get("author_or_director") or "",
        "ISBN13": ext.get("isbn_13") or "",
        "Exclusive Shelf": "to-read",
        "Bookshelves": ", ".join(shelves),
        "My Review": format_hook_note(item, max_length=300),
    }
    csv_path = await append_csv_fallback(
        "goodreads_fallback.csv",
        GOODREADS_CSV_FIELDS,
        row,
    )
    return str(csv_path)


async def fetch_goodreads_shelves(
    repo: Repository | None = None,
    *,
    browser_manager: BrowserManager | None = None,
) -> list[dict[str, str]]:
    """Fetch user's Goodreads bookshelves and cache them in SQLite."""
    mgr = browser_manager or get_browser_manager()
    if not mgr.has_session("goodreads"):
        return []

    async with mgr.page("goodreads") as page:
        await page.goto("https://www.goodreads.com/review/list", wait_until="domcontentloaded")
        await mgr.assert_authenticated(page, "goodreads")
        shelf_links = page.locator("#paginatedShelfList a, .userShelf a")
        count = await shelf_links.count()
        shelves: list[dict[str, str]] = []
        seen: set[str] = set()
        for idx in range(min(count, 50)):
            text = (await shelf_links.nth(idx).inner_text()).strip()
            name = text.split("(")[0].strip()
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            shelves.append({"id": name.lower(), "name": name, "slug": name.lower()})
        if repo is not None:
            await repo.save_custom_lists("goodreads", shelves)
        return shelves


async def sync_goodreads_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    mirror_to_omniwatch: bool | None = None,
    browser_manager: BrowserManager | None = None,
) -> SyncTargetResult:
    """Sync a book to Goodreads Want to Read + optional shelf/omniwatch mirror, with CSV fallback."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    skipped = await preflight_browser_target(
        "goodreads",
        item,
        supported_media=GOODREADS_SUPPORTED_MEDIA,
        repo=repo,
        allow_isbn_comic=True,
    )
    if skipped is not None:
        return skipped

    mirror = await resolve_mirror_flag(repo, mirror_to_omniwatch)
    target_list = str(item.get("target_list") or "").strip()
    extra_shelves: list[str] = []
    if target_list:
        extra_shelves.append(target_list)
    if mirror:
        mirror_shelf = settings.OMNIWATCH_LIST_NAME.lower()
        if mirror_shelf not in {s.lower() for s in extra_shelves}:
            extra_shelves.append(mirror_shelf)

    mgr = browser_manager or get_browser_manager()
    ext = item.get("external_ids") or {}
    query = str(ext.get("isbn_13") or title)
    search_url = f"https://www.goodreads.com/search?q={quote_plus(query)}"
    sessions_dir = mgr.session_path("goodreads").parent
    cookies = load_session_cookies("goodreads", sessions_dir=sessions_dir)

    if cookies:
        try:
            synced_http = await _sync_goodreads_http(
                query=query,
                shelves=extra_shelves,
                cookies=cookies,
            )
            return SyncTargetResult(
                target="goodreads",
                status="synced",
                detail=f"Added to {', '.join(synced_http)} (HTTP)",
                item_title=title,
                media_type=media_type,
                extra={"shelves": synced_http, "method": "http"},
            )
        except SessionExpiredError as exc:
            csv_path = await _write_goodreads_csv(item, shelves=extra_shelves)
            return SyncTargetResult(
                target="goodreads",
                status="pending_retry",
                detail=f"{exc} (CSV fallback saved: {csv_path})",
                item_title=title,
                media_type=media_type,
                extra={"csv_fallback": csv_path},
            )
        except Exception as http_exc:
            logger.debug("Goodreads HTTP path fell back to Playwright: %s", http_exc)

    try:
        async with mgr.page("goodreads") as page:
            resp = await page.goto(search_url, wait_until="domcontentloaded")
            await mgr.assert_authenticated(page, "goodreads")
            status = getattr(resp, "status", None)
            body_text = ""
            try:
                body_text = (await page.locator("body").inner_text(timeout=2000)).strip()
            except Exception:
                body_text = ""
            has_results = (
                await page.locator("a.bookTitle").count() > 0
                or await page.locator("a[href*='/book/show/']").count() > 0
            )
            if status == 202 or (status is not None and not body_text and not has_results):
                raise SessionExpiredError(
                    "Goodreads WAF blocked headless search; import the CSV fallback at goodreads.com/review/import"
                )

            opened = await click_first_visible(
                page,
                ("a.bookTitle", "a[href*='/book/show/']"),
            )
            if not opened:
                raise RuntimeError(f"Book not found on Goodreads: '{title}'")

            await page.wait_for_load_state("domcontentloaded")
            await mgr.assert_authenticated(page, "goodreads")

            added_wtr = await click_first_visible(
                page,
                (
                    "button[aria-label*='Want to Read']",
                    "button:has-text('Want to Read')",
                    ".wtrToRead button",
                    "button:has-text('Want to read')",
                ),
            )
            if not added_wtr:
                raise RuntimeError(f"Want to Read button not found on Goodreads for '{title}'")

            synced_shelves = ["Want to Read"]
            if extra_shelves:
                shelf_menu = await click_first_visible(
                    page,
                    (
                        "button[aria-label*='Shelve']",
                        "button:has-text('Edit shelves')",
                        ".wtrShelfButton",
                    ),
                )
                if shelf_menu:
                    for shelf in extra_shelves:
                        sel = f"{has_text_selector('label', shelf)}, {has_text_selector('button', shelf)}"
                        opt = page.locator(sel).first
                        try:
                            if await opt.count() > 0:
                                await opt.click(timeout=3000)
                                synced_shelves.append(shelf)
                        except Exception:
                            continue

            return SyncTargetResult(
                target="goodreads",
                status="synced",
                detail=f"Added to {', '.join(synced_shelves)}",
                item_title=title,
                media_type=media_type,
                extra={"shelves": synced_shelves},
            )
    except SessionExpiredError as exc:
        csv_path = await _write_goodreads_csv(item, shelves=extra_shelves)
        logger.warning("Goodreads session unavailable; wrote CSV fallback to %s", csv_path)
        return SyncTargetResult(
            target="goodreads",
            status="pending_retry",
            detail=f"{exc} (CSV fallback saved: {csv_path})",
            item_title=title,
            media_type=media_type,
            extra={"csv_fallback": csv_path},
        )
