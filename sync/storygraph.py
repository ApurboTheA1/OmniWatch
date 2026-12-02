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
    preflight_browser_target,
    resolve_mirror_flag,
)
from sync.models import SyncTargetResult

logger = logging.getLogger(__name__)

STORYGRAPH_SUPPORTED_MEDIA = {"book"}


async def sync_storygraph_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    mirror_to_omniwatch: bool | None = None,
    browser_manager: BrowserManager | None = None,
) -> SyncTargetResult:
    """Sync a book to StoryGraph To-Read shelf + optional omniwatch tag mirror."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    skipped = await preflight_browser_target(
        "storygraph",
        item,
        supported_media=STORYGRAPH_SUPPORTED_MEDIA,
        repo=repo,
        allow_isbn_comic=True,
    )
    if skipped is not None:
        return skipped

    mirror = await resolve_mirror_flag(repo, mirror_to_omniwatch)
    target_list = str(item.get("target_list") or "").strip()
    tags: list[str] = []
    if target_list:
        tags.append(target_list)
    if mirror:
        mirror_tag = settings.OMNIWATCH_LIST_NAME.lower()
        if mirror_tag not in {t.lower() for t in tags}:
            tags.append(mirror_tag)

    mgr = browser_manager or get_browser_manager()
    ext = item.get("external_ids") or {}
    query = str(ext.get("isbn_13") or title)
    search_url = f"https://app.thestorygraph.com/browse?search_term={quote_plus(query)}"

    try:
        async with mgr.page("storygraph") as page:
            await page.goto(search_url, wait_until="domcontentloaded")
            await mgr.assert_authenticated(page, "storygraph")

            opened = await click_first_visible(
                page,
                (".book-title-author-and-series a[href*='/books/']", "a[href*='/books/']"),
            )
            if not opened:
                raise RuntimeError(f"Book not found on StoryGraph: '{title}'")

            await page.wait_for_load_state("domcontentloaded")
            await mgr.assert_authenticated(page, "storygraph")

            added_to_read = await click_first_visible(
                page,
                (
                    "button:has-text('to read')",
                    "button:has-text('To Read')",
                    "a:has-text('to read')",
                    "[data-status='to-read']",
                ),
            )
            if not added_to_read:
                raise RuntimeError(f"To-Read control not found on StoryGraph for '{title}'")

            applied_tags: list[str] = []
            if tags:
                tag_btn = await click_first_visible(
                    page,
                    ("a:has-text('Tags')", "button:has-text('Add tag')", "button:has-text('Tags')"),
                )
                if tag_btn:
                    tag_input = page.locator("input[name*='tag'], input[placeholder*='tag']").first
                    for tag in tags:
                        try:
                            if await tag_input.count() > 0:
                                await tag_input.fill(tag)
                                await tag_input.press("Enter")
                                applied_tags.append(tag)
                        except Exception:
                            continue

            return SyncTargetResult(
                target="storygraph",
                status="synced",
                detail=f"Added to To Read" + (f" + tags {applied_tags}" if applied_tags else ""),
                item_title=title,
                media_type=media_type,
                extra={"tags": applied_tags},
            )
    except SessionExpiredError as exc:
        return SyncTargetResult(
            target="storygraph",
            status="pending_retry",
            detail=str(exc),
            item_title=title,
            media_type=media_type,
        )
