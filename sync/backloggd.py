from __future__ import annotations

import logging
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
    load_session_cookies,
    preflight_browser_target,
    resolve_mirror_flag,
)
from sync.models import SyncTargetResult, format_hook_note

logger = logging.getLogger(__name__)

BACKLOGGD_SUPPORTED_MEDIA = {"game"}
BACKLOGGD_CSV_FIELDS = ["Title", "BackloggdSlug", "BackloggdUrl", "Lists", "Notes"]
_BACKLOGGD_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


async def _lookup_backloggd_http(title: str, cookies: dict[str, str]) -> tuple[str, str]:
    try:
        headers = {
            "User-Agent": _BACKLOGGD_UA,
            "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
        }
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as http:
            resp = await http.get(
                "https://backloggd.com/autocomplete.json",
                params={"query": title},
                headers=headers,
            )
            if resp.status_code == 200:
                suggestions = resp.json().get("suggestions") or []
                if suggestions:
                    slug = str((suggestions[0].get("data") or {}).get("slug") or "").strip()
                    if slug:
                        return slug, f"https://backloggd.com/games/{slug}/"
    except Exception:
        pass
    return "", ""


async def _write_backloggd_csv(
    item: dict[str, Any],
    *,
    lists: list[str],
    slug: str = "",
    url: str = "",
) -> str:
    row = {
        "Title": item.get("title") or "",
        "BackloggdSlug": slug,
        "BackloggdUrl": url,
        "Lists": ", ".join(["Backlog", *lists]),
        "Notes": format_hook_note(item, max_length=300),
    }
    csv_path = await append_csv_fallback("backloggd_fallback.csv", BACKLOGGD_CSV_FIELDS, row)
    return str(csv_path)


async def sync_backloggd_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    mirror_to_omniwatch: bool | None = None,
    browser_manager: BrowserManager | None = None,
) -> SyncTargetResult:
    """Sync a game to Backloggd Backlog/Wishlist + optional omniwatch list mirror."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    skipped = await preflight_browser_target(
        "backloggd", item, supported_media=BACKLOGGD_SUPPORTED_MEDIA, repo=repo
    )
    if skipped is not None:
        return skipped

    mirror = await resolve_mirror_flag(repo, mirror_to_omniwatch)
    target_list = str(item.get("target_list") or "").strip()
    extra_lists: list[str] = []
    if target_list:
        extra_lists.append(target_list)
    if mirror and settings.OMNIWATCH_LIST_NAME.lower() not in {x.lower() for x in extra_lists}:
        extra_lists.append(settings.OMNIWATCH_LIST_NAME.lower())

    mgr = browser_manager or get_browser_manager()
    search_url = f"https://backloggd.com/search/games/{quote_plus(title)}/"

    try:
        async with mgr.page("backloggd") as page:
            resp = await page.goto(search_url, wait_until="domcontentloaded")
            await mgr.assert_authenticated(page, "backloggd")
            status = getattr(resp, "status", None)
            title_text = ""
            try:
                title_text = (await page.title() or "").strip()
            except Exception:
                title_text = ""
            if status == 403 or "establishing a secure connection" in title_text.lower():
                raise SessionExpiredError("Backloggd Bunny Shield blocked headless search (HTTP 403)")

            opened = await click_first_visible(
                page,
                (".game-cover a[href*='/games/']", "a[href*='/games/']"),
            )
            if not opened:
                raise RuntimeError(f"Game not found on Backloggd: '{title}'")

            await page.wait_for_load_state("domcontentloaded")
            await mgr.assert_authenticated(page, "backloggd")

            added = await click_first_visible(
                page,
                (
                    "[data-status='backlog']",
                    "button:has-text('Backlog')",
                    "button:has-text('Wishlist')",
                    "a:has-text('Backlog')",
                ),
            )
            if not added:
                raise RuntimeError(f"Backlog/Wishlist control not found on Backloggd for '{title}'")

            synced_lists = ["Backlog"]
            if extra_lists:
                list_opened = await click_first_visible(
                    page,
                    ("button:has-text('Add to List')", "a:has-text('Add to List')", "button:has-text('Lists')"),
                )
                if list_opened:
                    for list_name in extra_lists:
                        if await click_first_visible(
                            page,
                            (has_text_selector("label", list_name), has_text_selector("li", list_name)),
                            timeout=3000,
                        ):
                            synced_lists.append(list_name)

            return SyncTargetResult(
                target="backloggd",
                status="synced",
                detail=f"Added to {', '.join(synced_lists)}",
                item_title=title,
                media_type=media_type,
                extra={"lists": synced_lists},
            )
    except SessionExpiredError as exc:
        sessions_dir = mgr.session_path("backloggd").parent
        cookies = load_session_cookies("backloggd", sessions_dir=sessions_dir)
        slug, game_url = await _lookup_backloggd_http(title, cookies) if cookies else ("", "")
        csv_path = await _write_backloggd_csv(item, lists=extra_lists, slug=slug, url=game_url)
        return SyncTargetResult(
            target="backloggd",
            status="pending_retry",
            detail=f"{exc} (CSV fallback saved: {csv_path})",
            item_title=title,
            media_type=media_type,
            extra={"csv_fallback": csv_path, "backloggd_url": game_url},
        )
