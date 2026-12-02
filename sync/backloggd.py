from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote_plus

from config import settings
from db.repository import Repository
from sync.browser_manager import (
    BrowserManager,
    SessionExpiredError,
    click_first_visible,
    get_browser_manager,
    has_text_selector,
    preflight_browser_target,
    resolve_mirror_flag,
)
from sync.models import SyncTargetResult

logger = logging.getLogger(__name__)

BACKLOGGD_SUPPORTED_MEDIA = {"game"}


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
            await page.goto(search_url, wait_until="domcontentloaded")
            await mgr.assert_authenticated(page, "backloggd")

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
        return SyncTargetResult(
            target="backloggd",
            status="pending_retry",
            detail=str(exc),
            item_title=title,
            media_type=media_type,
        )
