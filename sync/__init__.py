from __future__ import annotations

from sync.anilist import fetch_anilist_custom_lists, sync_anilist_item
from sync.backloggd import sync_backloggd_item
from sync.browser_manager import (
    DEFAULT_CDP_PORT,
    BrowserManager,
    BrowserSessionManager,
    SessionExpiredError,
    SessionMissingError,
    build_chromium_launch_kwargs,
    build_login_browser_command,
    cdp_cookies_to_storage_state,
    clear_browser_session,
    detect_default_browser_executable,
    filter_authenticated_cookies,
    find_browser_executable,
    get_browser_manager,
    has_text_selector,
    is_authenticated_storage_state,
    is_login_redirect,
    parse_netscape_cookies,
    pick_free_cdp_port,
    sync_sessions_from_cookies_txt,
    try_open_tab_in_existing_login_browser,
    verify_browser_session_http,
)
from sync.comick import sync_comick_item
from sync.dispatcher import SyncDispatcher
from sync.fable import sync_fable_item
from sync.goodreads import fetch_goodreads_shelves, sync_goodreads_item
from sync.grouvee import fetch_grouvee_shelves, sync_grouvee_item
from sync.hardcover import fetch_hardcover_custom_lists, sync_hardcover_item
from sync.kitsu import sync_kitsu_item
from sync.leagueofcomicgeeks import sync_leagueofcomicgeeks_item
from sync.letterboxd import sync_letterboxd_item
from sync.mal import sync_mal_item
from sync.mangadex import sync_mangadex_item
from sync.mangaupdates import sync_mangaupdates_item
from sync.models import SyncStatus, SyncTargetResult
from sync.nuvio import sync_nuvio_item
from sync.obsidian import sync_obsidian_item
from sync.seekuel import sync_seekuel_item
from sync.simkl import sync_simkl_item
from sync.storygraph import sync_storygraph_item
from sync.stremio import sync_stremio_item
from sync.trakt import fetch_trakt_custom_lists, sync_trakt_item

__all__ = [
    "BrowserManager",
    "BrowserSessionManager",
    "DEFAULT_CDP_PORT",
    "SessionExpiredError",
    "SessionMissingError",
    "SyncDispatcher",
    "SyncStatus",
    "SyncTargetResult",
    "build_chromium_launch_kwargs",
    "build_login_browser_command",
    "cdp_cookies_to_storage_state",
    "clear_browser_session",
    "detect_default_browser_executable",
    "fetch_anilist_custom_lists",
    "fetch_goodreads_shelves",
    "fetch_grouvee_shelves",
    "fetch_hardcover_custom_lists",
    "fetch_trakt_custom_lists",
    "filter_authenticated_cookies",
    "find_browser_executable",
    "get_browser_manager",
    "has_text_selector",
    "is_authenticated_storage_state",
    "is_login_redirect",
    "parse_netscape_cookies",
    "pick_free_cdp_port",
    "sync_sessions_from_cookies_txt",
    "try_open_tab_in_existing_login_browser",
    "verify_browser_session_http",
    "sync_anilist_item",
    "sync_backloggd_item",
    "sync_comick_item",
    "sync_fable_item",
    "sync_goodreads_item",
    "sync_grouvee_item",
    "sync_hardcover_item",
    "sync_kitsu_item",
    "sync_leagueofcomicgeeks_item",
    "sync_letterboxd_item",
    "sync_mal_item",
    "sync_mangadex_item",
    "sync_mangaupdates_item",
    "sync_nuvio_item",
    "sync_obsidian_item",
    "sync_seekuel_item",
    "sync_simkl_item",
    "sync_storygraph_item",
    "sync_stremio_item",
    "sync_trakt_item",
]
