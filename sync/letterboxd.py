from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote_plus

from config import settings
from db.repository import Repository
from sync.browser_manager import (
    BrowserManager,
    SessionExpiredError,
    append_csv_fallback,
    click_first_visible,
    get_browser_manager,
    has_text_selector,
    preflight_browser_target,
    resolve_mirror_flag,
)
from sync.models import SyncTargetResult, format_hook_note

logger = logging.getLogger(__name__)

LETTERBOXD_SUPPORTED_MEDIA = {"movie", "anime"}
LETTERBOXD_ANIME_FILM_FORMATS = {"movie", "ova"}
LETTERBOXD_CSV_FIELDS = ["Title", "Year", "Directors", "tmdbID", "imdbID", "Tags"]


def _is_supported_letterboxd_item(item: dict[str, Any]) -> tuple[bool, str]:
    media_type = str(item.get("media_type") or "").lower()
    if media_type == "movie":
        return True, ""
    if media_type == "anime":
        anime_fmt = str(item.get("anime_format") or "").strip().lower()
        if anime_fmt in LETTERBOXD_ANIME_FILM_FORMATS:
            return True, ""
        return False, "Skips episodic TV/anime automatically"
    return False, f"Unsupported media_type={media_type}"


async def _write_letterboxd_csv(
    item: dict[str, Any],
    *,
    tags: list[str],
) -> str:
    ext = item.get("external_ids") or {}
    row = {
        "Title": item.get("title") or "",
        "Year": item.get("year") or "",
        "Directors": item.get("author_or_director") or "",
        "tmdbID": ext.get("tmdb_id") or "",
        "imdbID": ext.get("imdb_id") or "",
        "Tags": ", ".join(tags),
    }
    csv_path = await append_csv_fallback(
        "letterboxd_fallback.csv",
        LETTERBOXD_CSV_FIELDS,
        row,
    )
    return str(csv_path)


async def sync_letterboxd_item(
    item: dict[str, Any],
    *,
    repo: Repository | None = None,
    mirror_to_omniwatch: bool | None = None,
    browser_manager: BrowserManager | None = None,
) -> SyncTargetResult:
    """Sync a movie or anime film/OVA to Letterboxd Watchlist + optional list/tag, with CSV fallback."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()

    skipped = await preflight_browser_target(
        "letterboxd", item, supported_media=LETTERBOXD_SUPPORTED_MEDIA, repo=repo
    )
    if skipped is not None:
        return skipped

    allowed, reason = _is_supported_letterboxd_item(item)
    if not allowed:
        return SyncTargetResult(
            target="letterboxd",
            status="skipped",
            detail=reason,
            item_title=title,
            media_type=media_type,
        )

    mirror = await resolve_mirror_flag(repo, mirror_to_omniwatch)
    target_list = str(item.get("target_list") or "").strip()
    tags: list[str] = []
    if mirror:
        tags.append(settings.OMNIWATCH_LIST_NAME.lower())
    if target_list and target_list.lower() not in tags:
        tags.append(target_list)

    mgr = browser_manager or get_browser_manager()
    year = item.get("year")
    query = f"{title} {year}".strip() if year else title
    search_url = f"https://letterboxd.com/search/films/{quote_plus(query)}/"

    try:
        async with mgr.page("letterboxd") as page:
            await page.goto(search_url, wait_until="domcontentloaded")
            await mgr.assert_authenticated(page, "letterboxd")
            page_title = ""
            title_fn = getattr(page, "title", None)
            if callable(title_fn):
                try:
                    page_title = str(await title_fn() or "").strip().lower()
                except Exception:
                    page_title = ""
            if any(tok in page_title for tok in ("just a moment", "attention required", "checking your browser")):
                raise SessionExpiredError(
                    "Cloudflare blocked headless Letterboxd sync; import the CSV fallback at letterboxd.com/import"
                )

            clicked_film = await click_first_visible(
                page,
                (
                    "ul.results li .film-title-wrapper a",
                    "ul.results li a[href*='/film/']",
                    "a[href*='/film/']",
                ),
            )
            if not clicked_film:
                raise RuntimeError(f"Film not found on Letterboxd: '{title}'")

            await page.wait_for_load_state("domcontentloaded")
            await mgr.assert_authenticated(page, "letterboxd")

            added_watchlist = await click_first_visible(
                page,
                (
                    "[data-action='watchlist']",
                    "a.add-to-watchlist",
                    "button:has-text('Add to watchlist')",
                    "a:has-text('Add to watchlist')",
                    "button:has-text('Watchlist')",
                ),
            )
            if not added_watchlist:
                raise RuntimeError(f"Watchlist button not found on Letterboxd for '{title}'")

            synced_lists = ["Watchlist"]
            if target_list or mirror:
                list_opened = await click_first_visible(
                    page,
                    (
                        "a.add-this-film",
                        "button:has-text('Add to lists')",
                        "a:has-text('Add to lists')",
                    ),
                )
                if list_opened:
                    note = format_hook_note(item, max_length=250)
                    for list_label in ([target_list] if target_list else []) + (
                        [settings.OMNIWATCH_LIST_NAME] if mirror else []
                    ):
                        sel = f"{has_text_selector('label', list_label)}, {has_text_selector('li', list_label)}"
                        opt = page.locator(sel).first
                        try:
                            if await opt.count() > 0:
                                await opt.click(timeout=3000)
                                synced_lists.append(list_label)
                        except Exception:
                            continue
                    save_btn = page.locator("button:has-text('Save'), input[type='submit']").first
                    try:
                        if await save_btn.count() > 0:
                            note_input = page.locator("textarea[name='notes'], textarea").first
                            if await note_input.count() > 0:
                                await note_input.fill(note)
                            await save_btn.click(timeout=3000)
                    except Exception:
                        pass

            return SyncTargetResult(
                target="letterboxd",
                status="synced",
                detail=f"Added to {', '.join(synced_lists)}",
                item_title=title,
                media_type=media_type,
                extra={"lists": synced_lists, "tags": tags},
            )
    except SessionExpiredError as exc:
        csv_path = await _write_letterboxd_csv(item, tags=tags)
        logger.warning("Letterboxd session unavailable; wrote CSV fallback to %s", csv_path)
        return SyncTargetResult(
            target="letterboxd",
            status="pending_retry",
            detail=f"{exc} (CSV fallback saved: {csv_path})",
            item_title=title,
            media_type=media_type,
            extra={"csv_fallback": csv_path},
        )
