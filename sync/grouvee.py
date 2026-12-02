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
    SessionMissingError,
    click_first_visible,
    get_browser_manager,
    has_text_selector,
    is_login_redirect,
    load_session_cookies,
    preflight_browser_target,
    resolve_mirror_flag,
)
from sync.models import SyncTargetResult

logger = logging.getLogger(__name__)

GROUVEE_BASE_URL = "https://www.grouvee.com"
GROUVEE_SUPPORTED_MEDIA = {"game"}
GROUVEE_GAME_HREF_RE = re.compile(r"/games/(\d+)-")
GROUVEE_SHELF_RE = re.compile(r"/shelves/(\d+)-[^\"'>]+[\"'][^>]*>([^<]+)<", re.IGNORECASE)


def _cookie_header(cookies: dict[str, str]) -> dict[str, str]:
    if not cookies:
        return {}
    return {"Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())}


async def fetch_grouvee_shelves(
    repo: Repository | None = None,
    *,
    browser_manager: BrowserManager | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, str]]:
    """Fetch user's Grouvee shelves via session cookies and cache them in SQLite."""
    mgr = browser_manager or get_browser_manager()
    cookies = load_session_cookies("grouvee", sessions_dir=mgr.session_path("grouvee").parent)
    if not cookies and client is None:
        return []

    async def _run(http: httpx.AsyncClient) -> list[dict[str, str]]:
        resp = await http.get(
            f"{GROUVEE_BASE_URL}/shelves/",
            headers=_cookie_header(cookies),
            follow_redirects=True,
        )
        if is_login_redirect(str(resp.url)):
            raise SessionExpiredError("Grouvee session expired")
        resp.raise_for_status()
        shelves: list[dict[str, str]] = []
        seen: set[str] = set()
        for shelf_id, raw_name in GROUVEE_SHELF_RE.findall(resp.text):
            name = raw_name.strip()
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            shelves.append({"id": shelf_id, "name": name, "slug": name.lower()})
        if repo is not None:
            await repo.save_custom_lists("grouvee", shelves)
        return shelves

    if client is not None:
        return await _run(client)
    async with httpx.AsyncClient(timeout=15.0) as new_client:
        return await _run(new_client)


async def _sync_grouvee_http(
    *,
    title: str,
    shelves: list[str],
    cookies: dict[str, str],
    http: httpx.AsyncClient,
) -> list[str]:
    cookie_hdr = _cookie_header(cookies)
    search_resp = await http.get(
        f"{GROUVEE_BASE_URL}/search/",
        params={"q": title},
        headers=cookie_hdr,
        follow_redirects=True,
    )
    if is_login_redirect(str(search_resp.url)):
        raise SessionExpiredError("Grouvee session expired during HTTP search")
    search_resp.raise_for_status()

    match = GROUVEE_GAME_HREF_RE.search(search_resp.text)
    if not match:
        raise RuntimeError(f"Game not found on Grouvee: '{title}'")
    game_id = match.group(1)

    csrf = cookies.get("csrftoken", "")
    headers = {
        **cookie_hdr,
        "Referer": f"{GROUVEE_BASE_URL}/games/{game_id}-",
        "X-CSRFToken": csrf,
    }
    added_shelves: list[str] = []
    for shelf in shelves:
        post_resp = await http.post(
            f"{GROUVEE_BASE_URL}/games/add_to_shelf/",
            data={
                "game_id": game_id,
                "shelf": shelf,
                "csrfmiddlewaretoken": csrf,
            },
            headers=headers,
            follow_redirects=True,
        )
        if is_login_redirect(str(post_resp.url)):
            raise SessionExpiredError("Grouvee session expired during HTTP shelf POST")
        post_resp.raise_for_status()
        added_shelves.append(shelf)
    return added_shelves


async def _sync_grouvee_playwright(
    *,
    title: str,
    shelves: list[str],
    mgr: BrowserManager,
) -> list[str]:
    search_url = f"{GROUVEE_BASE_URL}/search/?q={quote_plus(title)}"
    async with mgr.page("grouvee") as page:
        await page.goto(search_url, wait_until="domcontentloaded")
        await mgr.assert_authenticated(page, "grouvee")

        opened = await click_first_visible(
            page,
            ("a[href*='/games/'][href*='-']", "a[href*='/games/']"),
        )
        if not opened:
            raise RuntimeError(f"Game not found on Grouvee: '{title}'")

        await page.wait_for_load_state("domcontentloaded")
        await mgr.assert_authenticated(page, "grouvee")

        added_shelves: list[str] = []
        for shelf in shelves:
            clicked = await click_first_visible(
                page,
                (
                    has_text_selector("button", shelf),
                    has_text_selector("a", shelf),
                    has_text_selector("label", shelf),
                ),
            )
            if not clicked and shelf.lower() == "wishlist":
                add_menu = await click_first_visible(
                    page,
                    ("button:has-text('Add to Shelf')", "a:has-text('Add to Shelf')"),
                )
                if add_menu:
                    clicked = await click_first_visible(
                        page,
                        (
                            has_text_selector("button", shelf),
                            has_text_selector("a", shelf),
                            has_text_selector("label", shelf),
                        ),
                        timeout=3000,
                    )
                if not clicked:
                    clicked = await click_first_visible(
                        page,
                        ("button:has-text('Backlog')", "a:has-text('Backlog')"),
                        timeout=3000,
                    )
                    if clicked:
                        added_shelves.append("Backlog")
                        continue
            if clicked:
                added_shelves.append(shelf)
        if not added_shelves:
            raise RuntimeError(f"Could not add '{title}' to Grouvee shelf")
        return added_shelves


async def sync_grouvee_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    mirror_to_omniwatch: bool | None = None,
    browser_manager: BrowserManager | None = None,
    client: httpx.AsyncClient | None = None,
) -> SyncTargetResult:
    """Sync a game to Grouvee Wishlist/Backlog + optional custom & OmniWatch shelf mirror."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    skipped = await preflight_browser_target(
        "grouvee", item, supported_media=GROUVEE_SUPPORTED_MEDIA, repo=repo
    )
    if skipped is not None:
        return skipped

    mirror = await resolve_mirror_flag(repo, mirror_to_omniwatch)
    target_list = str(item.get("target_list") or "").strip()
    shelves: list[str] = ["Wishlist"]
    if target_list and target_list.lower() not in {s.lower() for s in shelves}:
        shelves.append(target_list)
    if mirror and settings.OMNIWATCH_LIST_NAME.lower() not in {s.lower() for s in shelves}:
        shelves.append(settings.OMNIWATCH_LIST_NAME)

    mgr = browser_manager or get_browser_manager()
    sessions_dir = mgr.session_path("grouvee").parent
    cookies = load_session_cookies("grouvee", sessions_dir=sessions_dir)

    try:
        if client is not None:
            if not mgr.has_session("grouvee") and not cookies:
                raise SessionMissingError("No saved session for 'grouvee'")
            added = await _sync_grouvee_http(
                title=title, shelves=shelves, cookies=cookies, http=client
            )
        elif cookies:
            try:
                async with httpx.AsyncClient(timeout=15.0) as http:
                    added = await _sync_grouvee_http(
                        title=title, shelves=shelves, cookies=cookies, http=http
                    )
            except SessionExpiredError:
                raise
            except Exception as http_exc:
                logger.debug("Grouvee HTTP path fell back to Playwright: %s", http_exc)
                added = await _sync_grouvee_playwright(title=title, shelves=shelves, mgr=mgr)
        else:
            added = await _sync_grouvee_playwright(title=title, shelves=shelves, mgr=mgr)

        return SyncTargetResult(
            target="grouvee",
            status="synced",
            detail=f"Added to {', '.join(added)}",
            item_title=title,
            media_type=media_type,
            extra={"shelves": added},
        )
    except SessionExpiredError as exc:
        return SyncTargetResult(
            target="grouvee",
            status="pending_retry",
            detail=str(exc),
            item_title=title,
            media_type=media_type,
        )
