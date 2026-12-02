from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote_plus

from db.repository import Repository
from resolvers.synonyms import extract_title_candidates, score_manga_title_match
from sync.browser_manager import (
    BrowserManager,
    SessionExpiredError,
    click_first_visible,
    get_browser_manager,
    preflight_browser_target,
)
from sync.models import SyncTargetResult

logger = logging.getLogger(__name__)

COMICK_SUPPORTED_MEDIA = {"manga"}


async def sync_comick_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    mirror_to_omniwatch: bool | None = None,
    browser_manager: BrowserManager | None = None,
) -> SyncTargetResult:
    """Sync a manga/manhwa to ComicK Plan to Read via Playwright session."""
    _ = mirror_to_omniwatch
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    skipped = await preflight_browser_target(
        "comick", item, supported_media=COMICK_SUPPORTED_MEDIA, repo=repo
    )
    if skipped is not None:
        return skipped

    mgr = browser_manager or get_browser_manager()
    search_url = f"https://comick.dev/search?q={quote_plus(title)}"
    query_titles = extract_title_candidates([title, item.get("alternate_titles") or []])

    try:
        async with mgr.page("comick") as page:
            await page.goto(search_url, wait_until="domcontentloaded")
            await mgr.assert_authenticated(page, "comick")

            opened = False
            for sel in ("a[href*='/comic/']", "a[href*='/title/']"):
                loc = page.locator(sel)
                all_fn = getattr(loc, "all", None)
                if callable(all_fn):
                    try:
                        candidates = await all_fn()
                        if candidates:
                            best_cand = None
                            best_score = -1.0
                            for cand in candidates[:8]:
                                text = ""
                                inner_fn = getattr(cand, "inner_text", None)
                                if callable(inner_fn):
                                    text = str(await inner_fn() or "").strip()
                                s = score_manga_title_match(query_titles, text) if text else 0.0
                                if s > best_score:
                                    best_score = s
                                    best_cand = cand
                            if best_cand is not None:
                                await best_cand.click(timeout=5000)
                                opened = True
                                break
                    except Exception:
                        pass
            if not opened:
                opened = await click_first_visible(
                    page,
                    ("a[href*='/comic/']", "a[href*='/title/']"),
                )
            if not opened:
                raise RuntimeError(f"Manga not found on ComicK: '{title}'")

            await page.wait_for_load_state("domcontentloaded")
            await mgr.assert_authenticated(page, "comick")

            added = await click_first_visible(
                page,
                (
                    "button:has-text('Plan to Read')",
                    "[data-status='plan_to_read']",
                    "button:has-text('Follow')",
                    "button:has-text('Add to List')",
                ),
            )
            if not added:
                raise RuntimeError(f"Plan to Read / Follow control not found on ComicK for '{title}'")

            # If clicking Follow/Add to List opened a status menu, select Plan to Read if visible
            await click_first_visible(
                page,
                (
                    "[role='menuitem']:has-text('Plan to Read')",
                    "li:has-text('Plan to Read')",
                ),
                timeout=1500,
            )

            return SyncTargetResult(
                target="comick",
                status="synced",
                detail="Added to Plan to Read on ComicK",
                item_title=title,
                media_type=media_type,
                extra={"status": "plan_to_read"},
            )
    except SessionExpiredError as exc:
        return SyncTargetResult(
            target="comick",
            status="pending_retry",
            detail=str(exc),
            item_title=title,
            media_type=media_type,
        )
