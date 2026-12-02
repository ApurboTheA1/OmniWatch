from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import html
import json
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
import httpx

from ai.analyzer import MediaAnalyzer
from config import (
    ALL_TARGETS,
    BROWSER_TARGETS,
    TARGET_METADATA,
    Settings,
    settings,
    update_env_values,
)
from db.repository import Repository
from extractors.image_extractor import save_uploaded_image
from extractors.pipeline import ingest_submission
from resolvers import resolve_media_item
from sync import (
    BrowserManager,
    SyncDispatcher,
    fetch_anilist_custom_lists,
    fetch_goodreads_shelves,
    fetch_grouvee_shelves,
    fetch_hardcover_custom_lists,
    fetch_trakt_custom_lists,
    find_browser_executable,
    get_browser_manager,
    pick_free_cdp_port,
)
from sync.browser_manager import (
    LOGIN_URLS,
    clear_browser_session,
    is_authenticated_storage_state,
    read_login_stderr,
    sync_sessions_from_cookies_txt,
    try_open_tab_in_existing_login_browser,
)
from web.auth_routes import perform_nuvio_login
from web.credential_verifier import VERIFIABLE_SERVICES, verify_all_services, verify_service
from web.icons import icon_svg

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["icon_svg"] = icon_svg

router = APIRouter()


def _get_repo(request: Request) -> Repository:
    repo = getattr(request.app.state, "repo", None)
    return repo if isinstance(repo, Repository) else Repository()


def _get_analyzer(request: Request) -> MediaAnalyzer:
    analyzer = getattr(request.app.state, "analyzer", None)
    return analyzer if analyzer is not None else MediaAnalyzer()


def _get_browser_manager(request: Request) -> BrowserManager:
    mgr = getattr(request.app.state, "browser_manager", None)
    return mgr if isinstance(mgr, BrowserManager) else get_browser_manager()


def _get_dispatcher(request: Request, repo: Repository) -> SyncDispatcher:
    dispatcher = getattr(request.app.state, "dispatcher", None)
    if dispatcher is not None:
        return dispatcher
    return SyncDispatcher(repo, browser_manager=_get_browser_manager(request))


def _get_env_path(request: Request) -> str:
    return str(getattr(request.app.state, "env_path", ".env"))


def _get_env_example_path(request: Request) -> str:
    return str(getattr(request.app.state, "env_example_path", ".env.example"))


@asynccontextmanager
async def _auth_http_client(request: Request) -> AsyncIterator[httpx.AsyncClient]:
    injected = getattr(request.app.state, "auth_http_client", None)
    if injected is not None:
        yield injected
        return
    async with httpx.AsyncClient(timeout=20.0) as client:
        yield client


@asynccontextmanager
async def _verify_http_client(request: Request) -> AsyncIterator[httpx.AsyncClient]:
    injected = getattr(request.app.state, "verify_http_client", None)
    if injected is not None:
        yield injected
        return
    async with httpx.AsyncClient(timeout=8.0) as client:
        yield client


def _toast_headers(message: str, kind: str = "success") -> dict[str, str]:
    return {"HX-Trigger": json.dumps({"showToast": {"message": message, "type": kind}})}


async def _approval_queue_context(repo: Repository) -> dict[str, Any]:
    return {
        "custom_lists": await repo.get_all_custom_lists(),
        "enabled_targets": sorted(await repo.get_enabled_targets()),
        "target_metadata": TARGET_METADATA,
    }


async def _build_audit_context(repo: Repository) -> dict[str, object]:
    enabled_targets = await repo.get_enabled_targets()
    latest_logs = await repo.get_target_latest_logs()
    sessions_dir = Path(settings.SESSIONS_DIR)
    trakt_ok = bool((await repo.get_setting("trakt_access_token", "") or "").strip())
    mal_ok = bool((await repo.get_setting("mal_access_token", "") or "").strip())
    anilist_ok = bool((await repo.get_setting("anilist_access_token", "") or "").strip())
    hardcover_ok = bool(
        (await repo.get_setting("hardcover_api_token", "") or "").strip()
        or settings.HARDCOVER_API_TOKEN.strip()
    )
    stremio_ok = bool(
        (await repo.get_setting("stremio_auth_key", "") or "").strip()
        or settings.STREMIO_AUTH_KEY.strip()
    )
    nuvio_ok = bool(
        (await repo.get_setting("nuvio_access_token", "") or "").strip()
        or settings.NUVIO_API_TOKEN.strip()
    )
    simkl_ok = bool((await repo.get_setting("simkl_access_token", "") or "").strip())
    kitsu_ok = bool((await repo.get_setting("kitsu_access_token", "") or "").strip())
    mu_ok = bool(
        (await repo.get_setting("mangaupdates_session_token", "") or "").strip()
        or (settings.MANGAUPDATES_USERNAME.strip() and settings.MANGAUPDATES_PASSWORD.strip())
    )
    mangadex_ok = bool(
        (await repo.get_setting("mangadex_access_token", "") or "").strip()
        or (await repo.get_setting("mangadex_refresh_token", "") or "").strip()
    )

    auth_notes = {
        "trakt": "OAuth Ready" if trakt_ok else "Connect via /connections",
        "mal": "OAuth Ready" if mal_ok else "Connect via /connections",
        "anilist": "OAuth Ready" if anilist_ok else "Connect via /connections",
        "hardcover": "API Token Ready" if hardcover_ok else "Token Missing (/connections)",
        "stremio": "Auth Key Ready" if stremio_ok else "Login via /connections",
        "nuvio": "Token Ready" if nuvio_ok else "Login via /connections",
        "simkl": "OAuth Ready" if simkl_ok else "Connect via /connections",
        "kitsu": "OAuth Ready" if kitsu_ok else "Connect via /connections",
        "mangaupdates": "Session / Creds Ready" if mu_ok else "Login via /connections",
        "mangadex": "OAuth Ready" if mangadex_ok else "Connect via /connections",
        "obsidian": "Local Vault Ready",
    }

    target_rows = []
    for key in ALL_TARGETS:
        meta = TARGET_METADATA[key]
        is_browser = key in BROWSER_TARGETS
        session_exists = (
            is_authenticated_storage_state(key, sessions_dir / f"{key}_state.json", require_cookies=True)
            if is_browser
            else False
        )
        auth_note = auth_notes.get(key, "API / OAuth")
        latest = latest_logs.get(key) or {}
        last_status = str(latest.get("status") or "skipped")
        target_rows.append(
            {
                "key": key,
                "name": meta["name"],
                "media": meta["media"],
                "method": meta["method"],
                "enabled": key in enabled_targets,
                "is_browser": is_browser,
                "session_exists": session_exists,
                "auth_note": auth_note,
                "last_status": last_status,
            }
        )
    sync_logs = await repo.list_sync_logs(limit=30)
    return {"target_rows": target_rows, "sync_logs": sync_logs}


def _get_browser_login_locks(request: Request) -> dict[str, asyncio.Lock]:
    locks = getattr(request.app.state, "browser_login_locks", None)
    if not isinstance(locks, dict):
        locks = {}
        request.app.state.browser_login_locks = locks
    return locks


def _get_browser_login_procs(request: Request) -> dict[str, Any]:
    procs = getattr(request.app.state, "browser_login_procs", None)
    if not isinstance(procs, dict):
        procs = {}
        request.app.state.browser_login_procs = procs
    return procs


def _get_browser_login_errors(request: Request) -> dict[str, str]:
    errors = getattr(request.app.state, "browser_login_errors", None)
    if not isinstance(errors, dict):
        errors = {}
        request.app.state.browser_login_errors = errors
    return errors


def _get_browser_login_active(request: Request) -> set[str]:
    active = getattr(request.app.state, "browser_login_active", None)
    if not isinstance(active, set):
        active = set()
        request.app.state.browser_login_active = active
    return active


def _get_browser_login_tasks(request: Request) -> dict[str, asyncio.Task[Any]]:
    tasks = getattr(request.app.state, "browser_login_tasks", None)
    if not isinstance(tasks, dict):
        tasks = {}
        request.app.state.browser_login_tasks = tasks
    return tasks


def _format_login_stderr(raw_stderr: bytes | str | None, returncode: int | None) -> str:
    if isinstance(raw_stderr, bytes):
        text = raw_stderr.decode("utf-8", errors="replace")
    else:
        text = str(raw_stderr or "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines:
        summary = lines[-1]
        if len(summary) > 220:
            summary = summary[:217] + "..."
        return summary
    return f"Browser login failed (exit code {returncode})."


async def _read_proc_stderr(proc: Any) -> bytes | str | None:
    file_text = read_login_stderr(proc)
    if file_text:
        return file_text
    stderr = getattr(proc, "stderr", None)
    if stderr is not None:
        read_fn = getattr(stderr, "read", None)
        if callable(read_fn):
            try:
                data = await read_fn()
                if data:
                    return data
            except Exception:
                pass
    return None


def _proc_returncode(proc: Any) -> int | None:
    returncode = getattr(proc, "returncode", None)
    if returncode is None:
        poll_fn = getattr(proc, "poll", None)
        if callable(poll_fn):
            returncode = poll_fn()
    return returncode


def _is_browser_login_pending(request: Request, target: str) -> bool:
    if target in _get_browser_login_active(request):
        return True
    tasks = _get_browser_login_tasks(request)
    task = tasks.get(target)
    if task is not None:
        if not task.done():
            return True
        tasks.pop(target, None)
    procs = _get_browser_login_procs(request)
    proc = procs.get(target)
    if proc is None:
        return False
    if _proc_returncode(proc) is not None:
        procs.pop(target, None)
        return False
    return True


def _register_login_watcher(request: Request, task: asyncio.Task[Any]) -> None:
    watchers = getattr(request.app.state, "browser_login_watchers", None)
    if not isinstance(watchers, set):
        watchers = set()
        request.app.state.browser_login_watchers = watchers
    watchers.add(task)
    task.add_done_callback(watchers.discard)


async def _watch_login_process(
    request: Request,
    target: str,
    proc: Any,
) -> None:
    procs = _get_browser_login_procs(request)
    errors = _get_browser_login_errors(request)
    try:
        wait_fn = getattr(proc, "wait", None)
        if callable(wait_fn):
            await wait_fn()
        rc = getattr(proc, "returncode", None)
        if rc not in (0, None):
            errors[target] = _format_login_stderr(await _read_proc_stderr(proc), rc)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("Browser login watcher error for %s: %s", target, exc)
    finally:
        if procs.get(target) is proc:
            procs.pop(target, None)


def _track_login_watcher(
    request: Request,
    key: str,
    proc: Any,
) -> None:
    if not callable(getattr(proc, "wait", None)):
        return
    task = asyncio.create_task(_watch_login_process(request, key, proc))
    _register_login_watcher(request, task)


async def _watch_cdp_login(
    request: Request,
    target: str,
    mgr: BrowserManager,
    proc: Any,
    state_path: Path,
    *,
    cdp_port: int | None = None,
    reused_existing: bool = False,
    tracked_target_id: str = "",
) -> None:
    procs = _get_browser_login_procs(request)
    tasks = _get_browser_login_tasks(request)
    errors = _get_browser_login_errors(request)
    try:
        await mgr.attach_cdp_login(
            target,
            proc=proc,
            state_path=state_path,
            cdp_port=cdp_port,
            reused_existing=reused_existing,
            tracked_target_id=tracked_target_id,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("CDP browser login failed for %s: %s", target, exc)
        errors[target] = str(exc)
    finally:
        if procs.get(target) is proc:
            procs.pop(target, None)
        current_task = asyncio.current_task()
        if current_task is not None and tasks.get(target) is current_task:
            tasks.pop(target, None)


async def _launch_browser_login(request: Request, key: str) -> tuple[str, str]:
    """Launch a single guarded native default-browser login window per target and attach over CDP."""
    lock = _get_browser_login_locks(request).setdefault(key, asyncio.Lock())
    active = _get_browser_login_active(request)
    procs = _get_browser_login_procs(request)
    tasks = _get_browser_login_tasks(request)
    errors = _get_browser_login_errors(request)

    if lock.locked() or _is_browser_login_pending(request, key):
        return "already_open", ""

    async with lock:
        if _is_browser_login_pending(request, key):
            return "already_open", ""

        errors.pop(key, None)
        active.add(key)
        try:
            custom_spawner = getattr(request.app.state, "login_spawner", None)
            custom_runner = getattr(request.app.state, "login_runner", None)

            if custom_spawner is not None:
                proc = await custom_spawner(key)
                if proc is None:
                    return "started", ""
                rc = getattr(proc, "returncode", None)
                if rc is not None:
                    if rc != 0:
                        msg = _format_login_stderr(await _read_proc_stderr(proc), rc)
                        errors[key] = msg
                        return "error", msg
                    return "started", ""
                procs[key] = proc
                _track_login_watcher(request, key, proc)
                return "started", ""

            if custom_runner is not None:
                await custom_runner(key)
                return "started", ""

            mgr = _get_browser_manager(request)
            reused = await try_open_tab_in_existing_login_browser(
                key,
                sessions_dir=mgr._sessions_dir,
            )
            if reused is not None:
                existing_port, state_path, tracked_target_id = reused
                task = asyncio.create_task(
                    _watch_cdp_login(
                        request,
                        key,
                        mgr,
                        None,
                        state_path,
                        cdp_port=existing_port,
                        reused_existing=True,
                        tracked_target_id=tracked_target_id,
                    )
                )
                tasks[key] = task
                _register_login_watcher(request, task)
                return "started", ""

            cdp_port = pick_free_cdp_port()
            try:
                proc, state_path, _ = mgr.spawn_login_browser(key, cdp_port=cdp_port)
            except Exception as exc:
                msg = str(exc) or f"Failed to launch browser login: {exc}"
                errors[key] = msg
                return "error", msg

            grace = float(getattr(request.app.state, "login_startup_grace_seconds", 0.25))
            if grace > 0:
                await asyncio.sleep(grace)

            rc = _proc_returncode(proc)
            if rc not in (None, 0):
                msg = _format_login_stderr(await _read_proc_stderr(proc), rc)
                errors[key] = msg
                return "error", msg

            procs[key] = proc
            task = asyncio.create_task(
                _watch_cdp_login(request, key, mgr, proc, state_path, cdp_port=cdp_port)
            )
            tasks[key] = task
            _register_login_watcher(request, task)
            return "started", ""
        finally:
            active.discard(key)


def _build_browser_card(
    request: Request,
    key: str,
    *,
    already_open: bool = False,
) -> dict[str, Any]:
    meta = TARGET_METADATA[key]
    session_path = Path(settings.SESSIONS_DIR) / f"{key}_state.json"
    session_exists = is_authenticated_storage_state(key, session_path, require_cookies=True)
    pending = _is_browser_login_pending(request, key)
    login_error = _get_browser_login_errors(request).get(key, "")
    login_pending = pending and not session_exists and not login_error
    status_message = ""
    if not login_error:
        if already_open:
            status_message = "Browser login window already open — close when signed in."
        elif pending:
            status_message = "Browser login window open — close when signed in."
    BROWSER_CARD_CATEGORIES: dict[str, str] = {
        "letterboxd": "movies-tv",
        "comick": "anime-manga",
        "goodreads": "books",
        "storygraph": "books",
        "fable": "books",
        "seekuel": "books",
        "leagueofcomicgeeks": "comics-games",
        "grouvee": "comics-games",
        "backloggd": "comics-games",
    }
    return {
        "key": key,
        "name": meta["name"],
        "subtitle": f"{meta['media']} — {meta['method']}",
        "kind": "browser",
        "categories": BROWSER_CARD_CATEGORIES.get(key, "all"),
        "requirement": "Optional",
        "help_url": LOGIN_URLS.get(key, ""),
        "help_label": "Open Site ↗",
        "help_steps": [
            f"Click Browser Login below to open {meta['name']} in your desktop browser.",
            "Sign in to your account normally (2FA and captchas work natively).",
            "Close the browser window when signed in — OmniWatch auto-saves your session.",
        ],
        "connected": session_exists,
        "login_pending": login_pending,
        "login_active": pending and not session_exists,
        "login_error": login_error,
        "session_file": f"{key}_state.json",
        "status_message": status_message,
    }


def _initial_verify_badge(configured: bool, *, label: str = "Configured") -> dict[str, Any]:
    if configured:
        return {"ok": False, "status": "configured", "detail": label}
    return {"ok": False, "status": "unconfigured", "detail": "Not Set"}


async def _build_connections_context(request: Request, repo: Repository) -> dict[str, Any]:
    redirect_base = f"http://{settings.WEB_HOST}:{settings.WEB_PORT}/auth"
    core_service_cards = [
        {
            "key": "gemini",
            "name": "Google Gemini",
            "subtitle": "Primary multimodal & text AI (or use local Ollama)",
            "categories": "essential",
            "requirement": "Required",
            "help_url": "https://aistudio.google.com/apikey",
            "help_steps": [
                "Open Google AI Studio and sign in with your Google account.",
                "Click Create API Key and copy the key (starts with AIza...).",
                "Paste it above and click Save (or use local Ollama below instead).",
            ],
            "initial_badge": _initial_verify_badge(bool(settings.GEMINI_API_KEY.strip())),
            "fields": [
                {"key": "GEMINI_API_KEY", "label": "Gemini API Key", "value": settings.GEMINI_API_KEY, "secret": True, "type": "text", "placeholder": "AIzaSy..."},
            ],
        },
        {
            "key": "ollama",
            "name": "Ollama (Local)",
            "subtitle": "Free local vision & text AI fallback",
            "categories": "essential",
            "requirement": "Recommended",
            "help_url": "https://ollama.com",
            "help_steps": [
                "Download and install Ollama from ollama.com.",
                "Run: ollama pull qwen2.5:7b and ollama pull qwen2.5vl:7b.",
                "Keep Ollama running locally on http://localhost:11434/v1.",
            ],
            "initial_badge": _initial_verify_badge(bool(settings.OLLAMA_BASE_URL.strip())),
            "fields": [
                {"key": "OLLAMA_BASE_URL", "label": "Ollama Base URL", "value": settings.OLLAMA_BASE_URL, "secret": False, "type": "text"},
                {"key": "OLLAMA_VISION_MODEL", "label": "Ollama Vision Model", "value": settings.OLLAMA_VISION_MODEL, "secret": False, "type": "text"},
                {"key": "OLLAMA_TEXT_MODEL", "label": "Ollama Text Model", "value": settings.OLLAMA_TEXT_MODEL, "secret": False, "type": "text"},
            ],
        },
        {
            "key": "omniroute",
            "name": "OmniRoute Proxy",
            "subtitle": "Optional OpenAI-compatible proxy",
            "categories": "essential",
            "requirement": "Optional",
            "help_url": "http://localhost:20128",
            "help_steps": [
                "Only needed if you run an OmniRoute proxy on port 20128.",
                "Set OmniRoute Enabled to true and enter your proxy Base URL & API key.",
                "Leave disabled if using Gemini or Ollama directly.",
            ],
            "initial_badge": _initial_verify_badge(bool(settings.OMNIROUTE_API_KEY.strip() or settings.OMNIROUTE_ENABLED)),
            "fields": [
                {"key": "OMNIROUTE_ENABLED", "label": "OmniRoute Enabled", "value": "true" if settings.OMNIROUTE_ENABLED else "false", "secret": False, "type": "bool"},
                {"key": "OMNIROUTE_BASE_URL", "label": "OmniRoute Base URL", "value": settings.OMNIROUTE_BASE_URL, "secret": False, "type": "text"},
                {"key": "OMNIROUTE_API_KEY", "label": "OmniRoute API Key", "value": settings.OMNIROUTE_API_KEY, "secret": True, "type": "text"},
                {"key": "OMNIROUTE_MODEL", "label": "OmniRoute Model", "value": settings.OMNIROUTE_MODEL, "secret": False, "type": "text"},
            ],
        },
        {
            "key": "tmdb",
            "name": "TMDB",
            "subtitle": "Movie & TV posters, IDs & watch providers",
            "categories": "movies-tv",
            "requirement": "Recommended",
            "help_url": "https://www.themoviedb.org/settings/api",
            "help_steps": [
                "Create a free TMDB account and open Settings → API.",
                "Click Create (Developer) and accept the API terms.",
                "Copy your API Key (v3) or Read Access Token (v4) and paste above.",
            ],
            "initial_badge": _initial_verify_badge(bool(settings.TMDB_API_KEY.strip())),
            "fields": [
                {"key": "TMDB_API_KEY", "label": "TMDB API Key / Bearer Token", "value": settings.TMDB_API_KEY, "secret": True, "type": "text"},
                {"key": "WATCH_REGION", "label": "Watch Region (ISO code)", "value": settings.WATCH_REGION, "secret": False, "type": "text", "placeholder": "US, GB, BD..."},
            ],
        },
        {
            "key": "igdb",
            "name": "IGDB (Twitch OAuth)",
            "subtitle": "Video game metadata & cover art",
            "categories": "comics-games",
            "requirement": "Optional",
            "help_url": "https://dev.twitch.tv/console/apps",
            "help_steps": [
                "Sign in to the Twitch Developer Console and click Register Your Application.",
                "Set Category to Application Integration and OAuth Redirect URL to http://localhost.",
                "Click Manage, copy the Client ID, and click New Secret for the Client Secret.",
            ],
            "initial_badge": _initial_verify_badge(bool(settings.IGDB_CLIENT_ID.strip() and settings.IGDB_CLIENT_SECRET.strip())),
            "fields": [
                {"key": "IGDB_CLIENT_ID", "label": "IGDB Client ID", "value": settings.IGDB_CLIENT_ID, "secret": False, "type": "text"},
                {"key": "IGDB_CLIENT_SECRET", "label": "IGDB Client Secret", "value": settings.IGDB_CLIENT_SECRET, "secret": True, "type": "text"},
            ],
        },
        {
            "key": "metron",
            "name": "Metron",
            "subtitle": "Comic issue metadata (HTTP Basic)",
            "categories": "comics-games",
            "requirement": "Optional",
            "help_url": "https://metron.cloud",
            "help_steps": [
                "Create a free account at metron.cloud.",
                "Enter your Metron username and password above.",
                "Click Save & Verify to enable comic issue and series lookups.",
            ],
            "initial_badge": _initial_verify_badge(bool(settings.METRON_USERNAME.strip() and settings.METRON_PASSWORD)),
            "fields": [
                {"key": "METRON_USERNAME", "label": "Metron Username", "value": settings.METRON_USERNAME, "secret": False, "type": "text"},
                {"key": "METRON_PASSWORD", "label": "Metron Password", "value": settings.METRON_PASSWORD, "secret": True, "type": "text"},
            ],
        },
        {
            "key": "comicvine",
            "name": "Comic Vine",
            "subtitle": "Comic series & volume fallback",
            "categories": "comics-games",
            "requirement": "Optional",
            "help_url": "https://comicvine.gamespot.com/api/",
            "help_steps": [
                "Sign in to Comic Vine and open comicvine.gamespot.com/api/.",
                "Copy your personal API key displayed on the page.",
                "Paste it above and click Save.",
            ],
            "initial_badge": _initial_verify_badge(bool(settings.COMICVINE_API_KEY.strip())),
            "fields": [
                {"key": "COMICVINE_API_KEY", "label": "Comic Vine API Key", "value": settings.COMICVINE_API_KEY, "secret": True, "type": "text"},
            ],
        },
        {
            "key": "telegram",
            "name": "Telegram Companion Bot",
            "subtitle": "Optional bot token & user allowlist",
            "categories": "essential",
            "requirement": "Optional",
            "help_url": "https://t.me/BotFather",
            "help_steps": [
                "Message @BotFather on Telegram and send /newbot to generate a Bot Token.",
                "Message @userinfobot on Telegram to get your numeric User ID.",
                "Paste both above, click Save, and restart OmniWatch to launch the bot.",
            ],
            "initial_badge": _initial_verify_badge(bool(settings.TELEGRAM_BOT_TOKEN.strip())),
            "fields": [
                {"key": "TELEGRAM_BOT_TOKEN", "label": "Telegram Bot Token", "value": settings.TELEGRAM_BOT_TOKEN, "secret": True, "type": "text"},
                {"key": "ALLOWED_TELEGRAM_USER_IDS", "label": "Allowed Telegram User IDs", "value": settings.ALLOWED_TELEGRAM_USER_IDS, "secret": False, "type": "text", "placeholder": "123456789"},
            ],
        },
    ]
    core_fields = [field for card in core_service_cards for field in card["fields"]]

    obsidian_fields = [
        {"key": "OBSIDIAN_INBOX_FILE", "label": "Obsidian Inbox File", "value": settings.OBSIDIAN_INBOX_FILE, "wide": True},
        {"key": "OBSIDIAN_MEDIA_ROOT", "label": "Obsidian Media Root", "value": settings.OBSIDIAN_MEDIA_ROOT, "wide": True},
        {"key": "OBSIDIAN_SUBFOLDER_MOVIE", "label": "Movies Subfolder", "value": settings.OBSIDIAN_SUBFOLDER_MOVIE, "wide": False},
        {"key": "OBSIDIAN_SUBFOLDER_TV", "label": "TV Shows Subfolder", "value": settings.OBSIDIAN_SUBFOLDER_TV, "wide": False},
        {"key": "OBSIDIAN_SUBFOLDER_ANIME", "label": "Anime Subfolder", "value": settings.OBSIDIAN_SUBFOLDER_ANIME, "wide": False},
        {"key": "OBSIDIAN_SUBFOLDER_MANGA", "label": "Manga Subfolder", "value": settings.OBSIDIAN_SUBFOLDER_MANGA, "wide": False},
        {"key": "OBSIDIAN_SUBFOLDER_BOOK", "label": "Books Subfolder", "value": settings.OBSIDIAN_SUBFOLDER_BOOK, "wide": False},
        {"key": "OBSIDIAN_SUBFOLDER_GAME", "label": "Games Subfolder", "value": settings.OBSIDIAN_SUBFOLDER_GAME, "wide": False},
        {"key": "OBSIDIAN_SUBFOLDER_COMIC", "label": "Comics Subfolder", "value": settings.OBSIDIAN_SUBFOLDER_COMIC, "wide": False},
        {"key": "COOKIES_FILE", "label": "Cookies File Path", "value": settings.COOKIES_FILE, "wide": False},
    ]

    cookies_path = Path(settings.COOKIES_FILE)
    cookies_exists = cookies_path.exists()
    cookies_bytes = cookies_path.stat().st_size if cookies_exists else 0
    cookies_preview = ""
    if cookies_exists and cookies_bytes <= 16384:
        try:
            cookies_preview = cookies_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            cookies_preview = ""

    direct_status = {
        "stremio": bool(
            (await repo.get_setting("stremio_auth_key", "") or "").strip()
            or settings.STREMIO_AUTH_KEY.strip()
        ),
        "nuvio": bool(
            (await repo.get_setting("nuvio_access_token", "") or "").strip()
            or settings.NUVIO_API_TOKEN.strip()
        ),
        "mangaupdates": bool(
            (await repo.get_setting("mangaupdates_session_token", "") or "").strip()
            or (settings.MANGAUPDATES_USERNAME.strip() and settings.MANGAUPDATES_PASSWORD.strip())
        ),
        "hardcover": bool(
            (await repo.get_setting("hardcover_api_token", "") or "").strip()
            or settings.HARDCOVER_API_TOKEN.strip()
        ),
    }

    direct_badges = {
        key: _initial_verify_badge(is_ok, label="Connected")
        for key, is_ok in direct_status.items()
    }
    obsidian_badge = _initial_verify_badge(
        bool(settings.OBSIDIAN_MEDIA_ROOT.strip() or settings.OBSIDIAN_INBOX_FILE.strip())
    )

    trakt_connected = bool((await repo.get_setting("trakt_access_token", "") or "").strip())
    raw_nuvio_profiles = await repo.get_setting("nuvio_profiles_json", "[]") or "[]"
    try:
        nuvio_profiles = json.loads(raw_nuvio_profiles)
    except json.JSONDecodeError:
        logger.warning("Ignoring invalid cached Nuvio profile data")
        nuvio_profiles = []
    if not isinstance(nuvio_profiles, list):
        nuvio_profiles = []
    mal_connected = bool((await repo.get_setting("mal_access_token", "") or "").strip())
    anilist_connected = bool((await repo.get_setting("anilist_access_token", "") or "").strip())
    simkl_connected = bool((await repo.get_setting("simkl_access_token", "") or "").strip())
    kitsu_connected = bool((await repo.get_setting("kitsu_access_token", "") or "").strip())
    mangadex_connected = bool(
        (await repo.get_setting("mangadex_access_token", "") or "").strip()
        or (await repo.get_setting("mangadex_refresh_token", "") or "").strip()
    )

    oauth_cards = [
        {
            "key": "trakt",
            "name": "Trakt.tv",
            "subtitle": "Movies, TV & Anime Watchlist (OAuth2)",
            "kind": "oauth",
            "categories": "movies-tv",
            "requirement": "Optional",
            "help_url": "https://trakt.tv/oauth/applications/new",
            "redirect_uri": f"{redirect_base}/trakt/callback",
            "show_redirect_uri": True,
            "show_code_fallback": True,
            "show_connect_btn": True,
            "help_steps": [
                "Open Trakt New API Application and name your app (e.g. OmniWatch).",
                "Copy the Redirect URI shown below and paste it into Trakt's Redirect URI box.",
                "Copy the Client ID (and Client Secret if your app has one), click Save, then click Connect Account.",
            ],
            "connected": trakt_connected,
            "initial_badge": _initial_verify_badge(
                trakt_connected or bool(settings.TRAKT_CLIENT_ID.strip()),
                label="Connected" if trakt_connected else "Credentials Saved",
            ),
            "supports_password_grant": False,
            "env_fields": [
                {"key": "TRAKT_CLIENT_ID", "label": "Trakt Client ID", "value": settings.TRAKT_CLIENT_ID, "secret": False},
                {"key": "TRAKT_CLIENT_SECRET", "label": "Trakt Client Secret (optional for PKCE apps)", "value": settings.TRAKT_CLIENT_SECRET, "secret": True},
            ],
        },
        {
            "key": "mal",
            "name": "MyAnimeList",
            "subtitle": "Anime & Manga List (OAuth2 PKCE)",
            "kind": "oauth",
            "categories": "anime-manga",
            "requirement": "Optional",
            "help_url": "https://myanimelist.net/apiconfig",
            "redirect_uri": f"{redirect_base}/mal/callback",
            "show_redirect_uri": True,
            "show_code_fallback": True,
            "show_connect_btn": True,
            "help_steps": [
                "Open MyAnimeList API Config and click Create ID (App Type: web).",
                "Copy the Redirect URI shown below and paste it into App Redirect URL.",
                "Copy Client ID (and optional Secret), click Save, then click Connect Account.",
            ],
            "connected": mal_connected,
            "initial_badge": _initial_verify_badge(
                mal_connected or bool(settings.MAL_CLIENT_ID.strip()),
                label="Connected" if mal_connected else "Credentials Saved",
            ),
            "supports_password_grant": False,
            "env_fields": [
                {"key": "MAL_CLIENT_ID", "label": "MAL Client ID", "value": settings.MAL_CLIENT_ID, "secret": False},
                {"key": "MAL_CLIENT_SECRET", "label": "MAL Client Secret", "value": settings.MAL_CLIENT_SECRET, "secret": True},
            ],
        },
        {
            "key": "anilist",
            "name": "AniList",
            "subtitle": "Anime & Manga GraphQL v2 (OAuth2)",
            "kind": "oauth",
            "categories": "anime-manga",
            "requirement": "Optional",
            "help_url": "https://anilist.co/settings/developer",
            "redirect_uri": f"{redirect_base}/anilist/callback",
            "show_redirect_uri": True,
            "show_code_fallback": True,
            "show_connect_btn": True,
            "help_steps": [
                "Open AniList Developer Settings and click Create New Client.",
                "Copy the Redirect URI shown below and paste it into Redirect URL.",
                "Copy Client ID & Client Secret, click Save, then click Connect Account.",
            ],
            "connected": anilist_connected,
            "initial_badge": _initial_verify_badge(
                anilist_connected or bool(settings.ANILIST_CLIENT_ID.strip() and settings.ANILIST_CLIENT_SECRET.strip()),
                label="Connected" if anilist_connected else "Credentials Saved",
            ),
            "supports_password_grant": False,
            "env_fields": [
                {"key": "ANILIST_CLIENT_ID", "label": "AniList Client ID", "value": settings.ANILIST_CLIENT_ID, "secret": False},
                {"key": "ANILIST_CLIENT_SECRET", "label": "AniList Client Secret", "value": settings.ANILIST_CLIENT_SECRET, "secret": True},
            ],
        },
        {
            "key": "simkl",
            "name": "Simkl",
            "subtitle": "Movies, TV & Anime REST API v2",
            "kind": "oauth",
            "categories": "movies-tv anime-manga",
            "requirement": "Optional",
            "help_url": "https://simkl.com/settings/developer/",
            "redirect_uri": f"{redirect_base}/simkl/callback",
            "show_redirect_uri": True,
            "show_code_fallback": True,
            "show_connect_btn": True,
            "help_steps": [
                "Open Simkl Developer Settings and click New App.",
                "Copy the Redirect URI shown below and paste it into Redirect URI.",
                "Copy Client ID & Client Secret, click Save, then click Connect Account.",
            ],
            "connected": simkl_connected,
            "initial_badge": _initial_verify_badge(
                simkl_connected or bool(settings.SIMKL_CLIENT_ID.strip() and settings.SIMKL_CLIENT_SECRET.strip()),
                label="Connected" if simkl_connected else "Credentials Saved",
            ),
            "supports_password_grant": False,
            "env_fields": [
                {"key": "SIMKL_CLIENT_ID", "label": "Simkl Client ID", "value": settings.SIMKL_CLIENT_ID, "secret": False},
                {"key": "SIMKL_CLIENT_SECRET", "label": "Simkl Client Secret", "value": settings.SIMKL_CLIENT_SECRET, "secret": True},
            ],
        },
        {
            "key": "kitsu",
            "name": "Kitsu",
            "subtitle": "Direct Email + Password Login (no API app needed)",
            "kind": "oauth",
            "categories": "anime-manga",
            "requirement": "Optional",
            "help_url": "https://kitsu.io",
            "show_redirect_uri": False,
            "show_code_fallback": False,
            "show_connect_btn": False,
            "help_steps": [
                "Enter your Kitsu account email and password below.",
                "Click Login & Connect Kitsu — OmniWatch signs in via https://kitsu.io/api/oauth/token.",
                "No Client ID, Client Secret, or redirect URL is required.",
            ],
            "connected": kitsu_connected,
            "initial_badge": _initial_verify_badge(
                kitsu_connected or bool(settings.KITSU_USERNAME.strip()),
                label="Connected" if kitsu_connected else "Credentials Saved",
            ),
            "supports_password_grant": True,
            "username_label": "Kitsu Email",
            "username_placeholder": "you@example.com",
            "username": settings.KITSU_USERNAME,
            "env_fields": [],
        },
        {
            "key": "mangadex",
            "name": "MangaDex",
            "subtitle": "Personal Client + Password Grant",
            "kind": "oauth",
            "categories": "anime-manga",
            "requirement": "Optional",
            "help_url": "https://mangadex.org/settings",
            "show_redirect_uri": False,
            "show_code_fallback": False,
            "show_connect_btn": False,
            "help_steps": [
                "Open MangaDex Settings → API Clients and create a Personal Client.",
                "Paste your Personal Client ID & Client Secret above and click Save.",
                "Enter your MangaDex Username & Password below and click Login & Connect.",
            ],
            "connected": mangadex_connected,
            "initial_badge": _initial_verify_badge(
                mangadex_connected or bool(settings.MANGADEX_CLIENT_ID.strip()),
                label="Connected" if mangadex_connected else "Credentials Saved",
            ),
            "supports_password_grant": True,
            "username_label": "MangaDex Username",
            "username_placeholder": "MangaDex username",
            "username": settings.MANGADEX_USERNAME,
            "env_fields": [
                {"key": "MANGADEX_CLIENT_ID", "label": "MangaDex Personal Client ID", "value": settings.MANGADEX_CLIENT_ID, "secret": False},
                {"key": "MANGADEX_CLIENT_SECRET", "label": "MangaDex Personal Client Secret", "value": settings.MANGADEX_CLIENT_SECRET, "secret": True},
            ],
        },
    ]

    browser_cards = [_build_browser_card(request, key) for key in BROWSER_TARGETS]

    return {
        "core_fields": core_fields,
        "core_service_cards": core_service_cards,
        "obsidian_fields": obsidian_fields,
        "obsidian_badge": obsidian_badge,
        "cookies_exists": cookies_exists,
        "cookies_bytes": cookies_bytes,
        "cookies_preview": cookies_preview,
        "direct_status": direct_status,
        "direct_badges": direct_badges,
        "nuvio_profiles": nuvio_profiles,
        "oauth_cards": oauth_cards,
        "browser_cards": browser_cards,
        "browser_detected_executable": find_browser_executable() or "",
        "settings": settings,
    }


@router.get("/health")
async def health() -> JSONResponse:
    return JSONResponse(
        {
            "status": "ok",
            "phase": 6,
            "targets_count": len(ALL_TARGETS),
            "telegram_enabled": bool(settings.TELEGRAM_BOT_TOKEN.strip()),
        }
    )


@router.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    repo = _get_repo(request)
    batches = await repo.list_pending_batches(status="pending")
    queue_ctx = await _approval_queue_context(repo)
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "active_page": "capture",
            "batches": batches,
            "gemini_missing": not bool(settings.GEMINI_API_KEY.strip()),
            **queue_ctx,
        },
    )


@router.post("/ingest", response_class=HTMLResponse)
async def ingest(
    request: Request,
    input_text: str = Form(default=""),
    screenshot: UploadFile | None = File(default=None),
) -> HTMLResponse:
    repo = _get_repo(request)
    analyzer = _get_analyzer(request)

    raw_text = input_text.strip()
    image_paths: list[Path] = []
    if screenshot and screenshot.filename:
        content_bytes = await screenshot.read()
        if content_bytes:
            saved_img = await asyncio.to_thread(
                save_uploaded_image, screenshot.filename, content_bytes
            )
            image_paths.append(saved_img)

    if not raw_text and not image_paths:
        return HTMLResponse(
            '<div class="rounded-xl border border-amber-800 bg-amber-950/50 p-4 text-xs text-amber-200">'
            "Please paste a URL, text note, or attach a screenshot."
            "</div>"
        )

    custom_resolver = getattr(request.app.state, "resolver", None)
    try:
        batch = await ingest_submission(
            repo=repo,
            analyzer=analyzer,
            raw_text=raw_text,
            image_paths=image_paths,
            resolver=custom_resolver,
        )
    except Exception as exc:
        logger.warning("Extraction failed: %s", exc)
        safe_exc = html.escape(str(exc))
        return HTMLResponse(
            f'<div class="rounded-xl border border-rose-800 bg-rose-950/50 p-4 text-xs text-rose-200">'
            f"AI extraction unavailable: {safe_exc}"
            f"</div>"
        )

    queue_ctx = await _approval_queue_context(repo)
    return templates.TemplateResponse(
        request,
        "partials/approval_card.html",
        {"batch": batch, **queue_ctx},
    )


@router.post("/queue/item/{item_id}/toggle", response_class=HTMLResponse)
async def toggle_item(request: Request, item_id: int) -> HTMLResponse:
    repo = _get_repo(request)
    item = await repo.toggle_item_selection(item_id)
    if not item:
        return HTMLResponse("")
    batch = await repo.get_batch(int(item["batch_id"]))
    queue_ctx = await _approval_queue_context(repo)
    return templates.TemplateResponse(
        request,
        "partials/approval_card.html",
        {"batch": batch, **queue_ctx},
    )


@router.post("/queue/item/{item_id}/type", response_class=HTMLResponse)
async def update_item_type(
    request: Request,
    item_id: int,
    media_type: str = Form(...),
) -> HTMLResponse:
    repo = _get_repo(request)
    item = await repo.update_item_media_type(item_id, media_type)
    if not item:
        return HTMLResponse("")
    try:
        resolved = await resolve_media_item(
            title=item["title"],
            media_type=media_type,  # type: ignore[arg-type]
            year=item.get("year"),
            author_or_director=item.get("author_or_director"),
            repo=repo,
        )
        await repo.update_item_resolved(item_id, resolved.model_dump_json())
    except Exception as exc:
        logger.debug("Re-resolution on type change failed for item %s: %s", item_id, exc)
    batch = await repo.get_batch(int(item["batch_id"]))
    queue_ctx = await _approval_queue_context(repo)
    return templates.TemplateResponse(
        request,
        "partials/approval_card.html",
        {"batch": batch, **queue_ctx},
    )


@router.post("/queue/item/{item_id}/list", response_class=HTMLResponse)
async def update_item_list(
    request: Request,
    item_id: int,
    target_list: str = Form(default=""),
) -> HTMLResponse:
    repo = _get_repo(request)
    item = await repo.update_item_target_list(item_id, target_list)
    if not item:
        return HTMLResponse("")
    batch = await repo.get_batch(int(item["batch_id"]))
    queue_ctx = await _approval_queue_context(repo)
    return templates.TemplateResponse(
        request,
        "partials/approval_card.html",
        {"batch": batch, **queue_ctx},
    )


@router.post("/queue/item/{item_id}/targets", response_class=HTMLResponse)
async def update_item_targets_override(
    request: Request,
    item_id: int,
    targets: list[str] = Form(default=[]),
    override_active: str = Form(default="1"),
) -> HTMLResponse:
    repo = _get_repo(request)
    next_targets: list[str] | None = None if override_active == "clear" else targets
    item = await repo.update_item_targets(item_id, next_targets)
    if not item:
        return HTMLResponse("")
    batch = await repo.get_batch(int(item["batch_id"]))
    queue_ctx = await _approval_queue_context(repo)
    return templates.TemplateResponse(
        request,
        "partials/approval_card.html",
        {"batch": batch, **queue_ctx},
    )


@router.delete("/queue/item/{item_id}", response_class=HTMLResponse)
async def drop_item(request: Request, item_id: int) -> HTMLResponse:
    repo = _get_repo(request)
    batch_id = await repo.drop_pending_item(item_id)
    if batch_id is None:
        return HTMLResponse("")
    batch = await repo.get_batch(batch_id)
    queue_ctx = await _approval_queue_context(repo)
    return templates.TemplateResponse(
        request,
        "partials/approval_card.html",
        {"batch": batch, **queue_ctx},
    )


@router.post("/queue/batch/{batch_id}/approve", response_class=HTMLResponse)
async def approve_batch(request: Request, batch_id: int) -> HTMLResponse:
    repo = _get_repo(request)
    approved = await repo.approve_batch(batch_id)
    dispatcher = _get_dispatcher(request, repo)
    results = await dispatcher.dispatch_batch(approved)
    synced_count = sum(1 for r in results if r.status == "synced")
    retry_count = sum(1 for r in results if r.status == "pending_retry")
    sync_summary = ""
    if results:
        sync_summary = f" Synced: {synced_count}, Pending retry: {retry_count}."
    return HTMLResponse(
        f'<div class="rounded-xl border border-emerald-800/70 bg-emerald-950/40 px-4 py-3 text-xs text-emerald-300">'
        f"Approved {len(approved)} item(s) into Creator Consensus Library.{sync_summary}"
        f"</div>"
    )


@router.post("/queue/batch/{batch_id}/dismiss", response_class=HTMLResponse)
async def dismiss_batch(request: Request, batch_id: int) -> HTMLResponse:
    repo = _get_repo(request)
    await repo.dismiss_batch(batch_id)
    return HTMLResponse("")


@router.get("/library", response_class=HTMLResponse)
async def library_page(
    request: Request,
    q: str = "",
    media_type: str = "all",
) -> HTMLResponse:
    repo = _get_repo(request)
    items = await repo.list_ledger_items(q=q, media_type=media_type)
    return templates.TemplateResponse(
        request,
        "library.html",
        {"active_page": "library", "items": items, "q": q, "media_type": media_type},
    )


@router.get("/library/search", response_class=HTMLResponse)
async def library_search(
    request: Request,
    q: str = "",
    media_type: str = "all",
) -> HTMLResponse:
    repo = _get_repo(request)
    items = await repo.list_ledger_items(q=q, media_type=media_type)
    return templates.TemplateResponse(
        request,
        "partials/library_grid.html",
        {"items": items},
    )


@router.get("/audit", response_class=HTMLResponse)
async def audit_page(request: Request) -> HTMLResponse:
    repo = _get_repo(request)
    ctx = await _build_audit_context(repo)
    return templates.TemplateResponse(
        request,
        "audit.html",
        {"active_page": "audit", **ctx},
    )


@router.get("/audit/table", response_class=HTMLResponse)
async def audit_table(request: Request) -> HTMLResponse:
    repo = _get_repo(request)
    ctx = await _build_audit_context(repo)
    return templates.TemplateResponse(
        request,
        "partials/audit_table.html",
        ctx,
    )


@router.post("/audit/retry/{log_id}", response_class=HTMLResponse)
async def audit_retry_one(request: Request, log_id: int) -> HTMLResponse:
    repo = _get_repo(request)
    dispatcher = _get_dispatcher(request, repo)
    await dispatcher.retry_log(log_id)
    ctx = await _build_audit_context(repo)
    return templates.TemplateResponse(request, "partials/audit_table.html", ctx)


@router.post("/audit/retry-all", response_class=HTMLResponse)
async def audit_retry_all(request: Request) -> HTMLResponse:
    repo = _get_repo(request)
    dispatcher = _get_dispatcher(request, repo)
    await dispatcher.retry_all_pending()
    ctx = await _build_audit_context(repo)
    return templates.TemplateResponse(request, "partials/audit_table.html", ctx)


@router.post("/audit/retry-target/{target}", response_class=HTMLResponse)
async def audit_retry_target(request: Request, target: str) -> HTMLResponse:
    repo = _get_repo(request)
    dispatcher = _get_dispatcher(request, repo)
    await dispatcher.retry_target_pending(target)
    ctx = await _build_audit_context(repo)
    return templates.TemplateResponse(request, "partials/audit_table.html", ctx)


@router.post("/audit/login/{target}", response_class=HTMLResponse)
async def audit_trigger_login(request: Request, target: str) -> HTMLResponse:
    key = target.strip().lower()
    if key not in BROWSER_TARGETS:
        return HTMLResponse(
            '<span class="text-rose-400">Unknown browser target.</span>',
            status_code=404,
        )

    outcome, detail = await _launch_browser_login(request, key)
    name = TARGET_METADATA[key]["name"]
    if outcome == "error":
        safe_detail = html.escape(detail or "Browser launch failed.")
        return HTMLResponse(
            f'<span class="rounded-full bg-rose-500/20 px-2 py-0.5 text-[11px] font-medium text-rose-300">'
            f"Launch failed for {name}: {safe_detail}"
            f"</span>"
        )
    if outcome == "already_open":
        return HTMLResponse(
            f'<span class="text-indigo-300">Login window already open for {name}.</span>'
        )
    return HTMLResponse(
        f'<span class="text-indigo-300">Login window opened for {name}. Refresh after signing in.</span>'
    )


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request) -> HTMLResponse:
    repo = _get_repo(request)
    enabled_targets = await repo.get_enabled_targets()
    obsidian_settings = await repo.get_obsidian_settings()
    custom_lists = await repo.get_all_custom_lists()
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "active_page": "settings",
            "target_metadata": TARGET_METADATA,
            "enabled_targets": enabled_targets,
            "obsidian_settings": obsidian_settings,
            "custom_lists": custom_lists,
            "settings": settings,
        },
    )


@router.post("/settings/targets", response_class=HTMLResponse)
async def save_target_settings(
    request: Request,
    targets: list[str] = Form(default=[]),
) -> HTMLResponse:
    repo = _get_repo(request)
    saved = await repo.set_enabled_targets(targets)
    return HTMLResponse(f"Saved {len(saved)} enabled target(s).")


@router.post("/settings/obsidian", response_class=HTMLResponse)
async def save_obsidian_settings(
    request: Request,
    obsidian_inbox_enabled: bool = Form(default=False),
    obsidian_split_by_folder: bool = Form(default=False),
    mirror_to_omniwatch_list: bool = Form(default=False),
) -> HTMLResponse:
    repo = _get_repo(request)
    await repo.set_obsidian_settings(
        obsidian_inbox_enabled=obsidian_inbox_enabled,
        obsidian_split_by_folder=obsidian_split_by_folder,
        mirror_to_omniwatch_list=mirror_to_omniwatch_list,
    )
    return HTMLResponse("Saved Obsidian & mirroring settings.")


@router.post("/settings/lists/refresh", response_class=HTMLResponse)
async def refresh_custom_lists(request: Request) -> HTMLResponse:
    repo = _get_repo(request)
    sources = (
        ("Trakt", fetch_trakt_custom_lists),
        ("AniList", fetch_anilist_custom_lists),
        ("Hardcover", fetch_hardcover_custom_lists),
        ("Goodreads", fetch_goodreads_shelves),
        ("Grouvee", fetch_grouvee_shelves),
    )

    async def _fetch_one(label: str, fn: Any) -> str:
        try:
            items = await fn(repo=repo)
            return f"{label}: {len(items)}"
        except Exception as exc:
            logger.debug("Custom list refresh failed for %s: %s", label, exc)
            return f"{label}: error"

    counts = await asyncio.gather(*(_fetch_one(label, fn) for label, fn in sources))
    return HTMLResponse("Refreshed custom lists (" + ", ".join(counts) + ").")


# --- Connections & Setup Hub (/connections) ---


@router.get("/connections", response_class=HTMLResponse)
async def connections_page(
    request: Request,
    connected: str = Query(default=""),
    error: str = Query(default=""),
) -> HTMLResponse:
    repo = _get_repo(request)
    ctx = await _build_connections_context(request, repo)
    banner_message = ""
    if connected:
        banner_message = f"Connected {connected.upper()} account successfully."
    elif error:
        banner_message = f"Connection notice: {error}"
    return templates.TemplateResponse(
        request,
        "connections.html",
        {"active_page": "connections", "banner_message": banner_message, **ctx},
    )


@router.post("/connections/env", response_class=HTMLResponse)
async def save_connections_env(request: Request) -> HTMLResponse:
    repo = _get_repo(request)
    form = await request.form()
    updates: dict[str, str] = {}
    for key, val in form.multi_items():
        if key not in Settings.model_fields:
            continue
        str_val = str(val).strip()
        if key in {"OMNIROUTE_ENABLED", "AUTO_OPEN_BROWSER", "MIRROR_TO_OMNIWATCH_LIST", "COMIC_ISBN_CROSS_SYNC"}:
            str_val = "true" if str_val.lower() in {"true", "1", "yes", "on"} else "false"
        updates[key] = str_val

    if not updates:
        return HTMLResponse("No valid settings provided.", headers=_toast_headers("No settings updated.", "error"))

    update_env_values(
        updates,
        env_path=_get_env_path(request),
        example_path=_get_env_example_path(request),
    )
    if "HARDCOVER_API_TOKEN" in updates:
        await repo.set_setting("hardcover_api_token", updates["HARDCOVER_API_TOKEN"])

    if "BROWSER_EXECUTABLE_PATH" in updates:
        active_executable = find_browser_executable() or "Patchright Bundled Chromium (fallback)"
        status_html = (
            '<span id="browser-env-active" class="text-[11px] text-slate-400">'
            f'Active: <code class="text-indigo-300">{html.escape(active_executable)}</code></span>'
        )
        msg = "Saved browser executable path."
        return HTMLResponse(status_html, headers=_toast_headers(msg, "success"))

    verify_key = (
        request.query_params.get("verify")
        or str(form.get("_verify_service") or "")
    ).strip().lower()
    if verify_key in VERIFIABLE_SERVICES:
        async with _verify_http_client(request) as http:
            result = await verify_service(verify_key, repo=repo, client=http)
        toast_kind = "error" if result["status"] == "invalid" else "success"
        toast_msg = f"Saved {verify_key}: {result['detail']}"
        return templates.TemplateResponse(
            request,
            "partials/verify_badge.html",
            {"service": verify_key, "result": result, "oob": False},
            headers=_toast_headers(toast_msg, toast_kind),
        )

    msg = f"Saved {len(updates)} setting(s) to .env & reloaded."
    return HTMLResponse(msg, headers=_toast_headers(msg, "success"))


@router.post("/connections/verify/{service}", response_class=HTMLResponse)
async def connections_verify_service(request: Request, service: str):
    key = service.strip().lower()
    if key not in VERIFIABLE_SERVICES:
        return JSONResponse({"error": f"Unknown verifiable service: {service}"}, status_code=404)

    repo = _get_repo(request)
    async with _verify_http_client(request) as http:
        result = await verify_service(key, repo=repo, client=http)

    wants_json = (
        "application/json" in (request.headers.get("accept") or "").lower()
        or request.query_params.get("format") == "json"
    )
    if wants_json:
        return JSONResponse({"service": key, **result})

    return templates.TemplateResponse(
        request,
        "partials/verify_badge.html",
        {"service": key, "result": result, "oob": False},
    )


@router.post("/connections/verify-all", response_class=HTMLResponse)
async def connections_verify_all(request: Request):
    repo = _get_repo(request)
    async with _verify_http_client(request) as http:
        results = await verify_all_services(repo=repo, client=http)

    wants_json = (
        "application/json" in (request.headers.get("accept") or "").lower()
        or request.query_params.get("format") == "json"
    )
    if wants_json:
        return JSONResponse({"results": results})

    verified_count = sum(1 for r in results.values() if r["status"] == "verified")
    invalid_count = sum(1 for r in results.values() if r["status"] == "invalid")
    unconfigured_count = sum(1 for r in results.values() if r["status"] == "unconfigured")
    return templates.TemplateResponse(
        request,
        "partials/verify_all_result.html",
        {
            "results": results,
            "verified_count": verified_count,
            "invalid_count": invalid_count,
            "unconfigured_count": unconfigured_count,
        },
    )


@router.post("/connections/cookies", response_class=HTMLResponse)
async def save_cookies_txt(
    request: Request,
    cookies_file: UploadFile | None = File(default=None),
    cookies_text: str = Form(default=""),
) -> HTMLResponse:
    content = ""
    if cookies_file and cookies_file.filename:
        raw_bytes = await cookies_file.read()
        if raw_bytes:
            content = raw_bytes.decode("utf-8", errors="replace")
    if not content and cookies_text:
        content = cookies_text

    target_path = Path(settings.COOKIES_FILE)

    def _persist_cookies() -> tuple[int, list[str]]:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(content, encoding="utf-8")
        synced = sync_sessions_from_cookies_txt(content, sessions_dir=settings.SESSIONS_DIR)
        return target_path.stat().st_size, synced

    byte_count, synced_targets = await asyncio.to_thread(_persist_cookies)
    msg = f"Saved cookies.txt ({byte_count} bytes)"
    if synced_targets:
        msg += f" & synced sessions: {', '.join(synced_targets)}"
    return HTMLResponse(msg, headers=_toast_headers(msg, "success"))


@router.post("/connections/login/{provider}", response_class=HTMLResponse)
async def connections_direct_login(
    request: Request,
    provider: str,
    email: str = Form(default=""),
    username: str = Form(default=""),
    password: str = Form(default=""),
    auth_key: str = Form(default=""),
    access_token: str = Form(default=""),
    api_url: str = Form(default=""),
    profile_id: str = Form(default=""),
    list_id: str = Form(default=""),
) -> HTMLResponse:
    key = provider.strip().lower()
    repo = _get_repo(request)
    env_path = _get_env_path(request)
    example_path = _get_env_example_path(request)

    if key == "stremio":
        badge_id = "verify-badge-stremio"
        resolved_key = auth_key.strip()
        if not resolved_key:
            if not email.strip() or not password:
                return HTMLResponse(
                    f'<span id="{badge_id}" class="rounded-full bg-rose-500/20 px-2.5 py-0.5 text-[11px] font-semibold text-rose-300">Email &amp; password required</span>',
                    status_code=400,
                )
            async with _auth_http_client(request) as http:
                resp = await http.post(
                    "https://api.strem.io/api/login",
                    json={"email": email.strip(), "password": password, "facebook": False},
                )
                resp.raise_for_status()
                body = resp.json()
                if body.get("error"):
                    err_msg = html.escape(str(body["error"]))
                    return HTMLResponse(
                        f'<span id="{badge_id}" class="rounded-full bg-rose-500/20 px-2.5 py-0.5 text-[11px] font-semibold text-rose-300">{err_msg}</span>',
                        status_code=400,
                    )
                resolved_key = str(((body.get("result")) or {}).get("authKey") or "").strip()
        if not resolved_key:
            return HTMLResponse(
                f'<span id="{badge_id}" class="rounded-full bg-rose-500/20 px-2.5 py-0.5 text-[11px] font-semibold text-rose-300">No authKey returned</span>',
                status_code=400,
            )
        await repo.set_setting("stremio_auth_key", resolved_key)
        update_env_values({"STREMIO_AUTH_KEY": resolved_key}, env_path=env_path, example_path=example_path)
        return HTMLResponse(
            f'<span id="{badge_id}" class="rounded-full bg-emerald-500/20 px-2.5 py-0.5 text-[11px] font-semibold text-emerald-300">Connected</span>',
            headers=_toast_headers("Stremio connected & synced to .env."),
        )

    if key == "nuvio":
        badge_id = "verify-badge-nuvio"
        try:
            await perform_nuvio_login(
                request,
                email=email,
                password=password,
                access_token=access_token,
                api_url=api_url,
                profile_id=profile_id,
            )
        except Exception as exc:
            safe_err = html.escape(str(exc))
            return HTMLResponse(
                f'<span id="{badge_id}" class="rounded-full bg-rose-500/20 px-2.5 py-0.5 text-[11px] font-semibold text-rose-300">{safe_err}</span>',
                status_code=400,
            )
        return HTMLResponse(
            f'<span id="{badge_id}" class="rounded-full bg-emerald-500/20 px-2.5 py-0.5 text-[11px] font-semibold text-emerald-300">Connected</span>',
            headers=_toast_headers("Nuvio connected & synced to .env."),
        )

    if key == "mangaupdates":
        badge_id = "verify-badge-mangaupdates"
        user = (username.strip() or settings.MANGAUPDATES_USERNAME).strip()
        pwd = password or settings.MANGAUPDATES_PASSWORD
        if not user or not pwd:
            return HTMLResponse(
                f'<span id="{badge_id}" class="rounded-full bg-rose-500/20 px-2.5 py-0.5 text-[11px] font-semibold text-rose-300">Username &amp; password required</span>',
                status_code=400,
            )
        async with _auth_http_client(request) as http:
            resp = await http.put(
                "https://api.mangaupdates.com/v1/account/login",
                json={"username": user, "password": pwd},
            )
            resp.raise_for_status()
            data = resp.json()
            session_tok = str(((data.get("context")) or {}).get("session_token") or "").strip()
        if not session_tok:
            return HTMLResponse(
                f'<span id="{badge_id}" class="rounded-full bg-rose-500/20 px-2.5 py-0.5 text-[11px] font-semibold text-rose-300">No session token returned</span>',
                status_code=400,
            )
        await repo.set_setting("mangaupdates_session_token", session_tok)
        env_updates = {"MANGAUPDATES_USERNAME": user, "MANGAUPDATES_PASSWORD": pwd}
        if list_id.strip().isdigit():
            env_updates["MANGAUPDATES_LIST_ID"] = list_id.strip()
        update_env_values(env_updates, env_path=env_path, example_path=example_path)
        return HTMLResponse(
            f'<span id="{badge_id}" class="rounded-full bg-emerald-500/20 px-2.5 py-0.5 text-[11px] font-semibold text-emerald-300">Connected</span>',
            headers=_toast_headers("MangaUpdates connected & synced to .env."),
        )

    return HTMLResponse("Unknown provider", status_code=404)


@router.post("/connections/browser/{target}/login", response_class=HTMLResponse)
async def connections_browser_login(request: Request, target: str) -> HTMLResponse:
    key = target.strip().lower()
    if key not in BROWSER_TARGETS:
        return HTMLResponse('<div class="text-rose-400">Unknown browser target.</div>', status_code=404)

    outcome, _ = await _launch_browser_login(request, key)
    card = _build_browser_card(request, key, already_open=(outcome == "already_open"))
    return templates.TemplateResponse(
        request,
        "partials/connection_card.html",
        {"card": card},
    )


@router.get("/connections/browser/{target}/status", response_class=HTMLResponse)
async def connections_browser_status(request: Request, target: str) -> HTMLResponse:
    key = target.strip().lower()
    if key not in BROWSER_TARGETS:
        return HTMLResponse('<div class="text-rose-400">Unknown browser target.</div>', status_code=404)
    card = _build_browser_card(request, key)
    return templates.TemplateResponse(
        request,
        "partials/connection_card.html",
        {"card": card},
    )


@router.post("/connections/browser/{target}/clear", response_class=HTMLResponse)
async def connections_browser_clear(request: Request, target: str) -> HTMLResponse:
    key = target.strip().lower()
    if key not in BROWSER_TARGETS:
        return HTMLResponse('<div class="text-rose-400">Unknown browser target.</div>', status_code=404)
    clear_browser_session(key, sessions_dir=settings.SESSIONS_DIR)
    card = _build_browser_card(request, key)
    name = TARGET_METADATA[key]["name"]
    return templates.TemplateResponse(
        request,
        "partials/connection_card.html",
        {"card": card},
        headers=_toast_headers(f"Cleared {name} session."),
    )
