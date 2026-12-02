from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote_plus

from db.repository import Repository
from sync.browser_manager import (
    BrowserManager,
    SessionExpiredError,
    click_first_visible,
    get_browser_manager,
    preflight_browser_target,
)
from sync.models import SyncTargetResult

logger = logging.getLogger(__name__)

FABLE_SUPPORTED_MEDIA = {"book"}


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
    search_url = f"https://app.makeitfable.com/search?q={quote_plus(query)}"

    try:
        async with mgr.page("fable") as page:
            await page.goto(search_url, wait_until="domcontentloaded")
            await mgr.assert_authenticated(page, "fable")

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

            return SyncTargetResult(
                target="fable",
                status="synced",
                detail="Added to Want to Read",
                item_title=title,
                media_type=media_type,
            )
    except SessionExpiredError as exc:
        return SyncTargetResult(
            target="fable",
            status="pending_retry",
            detail=str(exc),
            item_title=title,
            media_type=media_type,
        )
