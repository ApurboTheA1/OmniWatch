from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote_plus

from db.repository import Repository
from sync.browser_manager import (
    BrowserManager,
    SessionExpiredError,
    append_csv_fallback,
    click_first_visible,
    get_browser_manager,
    preflight_browser_target,
)
from sync.models import SyncTargetResult, format_hook_note

logger = logging.getLogger(__name__)

LEAGUEOFCOMICGEEKS_SUPPORTED_MEDIA = {"comic"}
LOCG_CSV_FIELDS = ["Title", "EditionType", "SearchUrl", "Notes"]


async def _write_locg_csv(item: dict[str, Any], *, search_url: str) -> str:
    row = {
        "Title": item.get("title") or "",
        "EditionType": item.get("edition_type") or "",
        "SearchUrl": search_url,
        "Notes": format_hook_note(item, max_length=300),
    }
    csv_path = await append_csv_fallback(
        "leagueofcomicgeeks_fallback.csv",
        LOCG_CSV_FIELDS,
        row,
    )
    return str(csv_path)


async def sync_leagueofcomicgeeks_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    mirror_to_omniwatch: bool | None = None,
    browser_manager: BrowserManager | None = None,
) -> SyncTargetResult:
    """Sync a comic series/issue to League of Comic Geeks Wish List / Read List via Playwright."""
    _ = mirror_to_omniwatch
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    skipped = await preflight_browser_target(
        "leagueofcomicgeeks",
        item,
        supported_media=LEAGUEOFCOMICGEEKS_SUPPORTED_MEDIA,
        repo=repo,
    )
    if skipped is not None:
        return skipped

    mgr = browser_manager or get_browser_manager()
    search_url = f"https://leagueofcomicgeeks.com/search?keyword={quote_plus(title)}"

    try:
        async with mgr.page("leagueofcomicgeeks") as page:
            resp = await page.goto(search_url, wait_until="domcontentloaded")
            await mgr.assert_authenticated(page, "leagueofcomicgeeks")
            status = getattr(resp, "status", None)
            title_text = ""
            try:
                title_text = (await page.title() or "").strip()
            except Exception:
                title_text = ""
            if status == 403 or title_text.lower() == "restricted":
                raise SessionExpiredError(
                    "League of Comic Geeks blocked headless search (HTTP 403 Restricted)"
                )

            opened = await click_first_visible(
                page,
                (
                    "a[href*='/comic/']",
                    "a[href*='/comics/series/']",
                    ".comic-list-item a",
                ),
            )
            if not opened:
                raise RuntimeError(f"Comic not found on League of Comic Geeks: '{title}'")

            await page.wait_for_load_state("domcontentloaded")
            await mgr.assert_authenticated(page, "leagueofcomicgeeks")

            added = await click_first_visible(
                page,
                (
                    "button:has-text('Wish List')",
                    "a:has-text('Wish List')",
                    "button:has-text('Read List')",
                    "a:has-text('Read List')",
                    "[data-action='wishlist']",
                ),
            )
            if not added:
                raise RuntimeError(
                    f"Wish List / Read List control not found on League of Comic Geeks for '{title}'"
                )

            return SyncTargetResult(
                target="leagueofcomicgeeks",
                status="synced",
                detail="Added to Wish List / Read List on League of Comic Geeks",
                item_title=title,
                media_type=media_type,
                extra={"list": "Wish List"},
            )
    except SessionExpiredError as exc:
        csv_path = await _write_locg_csv(item, search_url=search_url)
        return SyncTargetResult(
            target="leagueofcomicgeeks",
            status="pending_retry",
            detail=f"{exc} (CSV fallback saved: {csv_path})",
            item_title=title,
            media_type=media_type,
            extra={"csv_fallback": csv_path},
        )
