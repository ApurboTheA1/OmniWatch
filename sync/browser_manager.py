from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
import csv
import io
import json
import logging
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from patchright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright
import websockets

from config import BROWSER_TARGETS, settings
from db.repository import Repository
from resolvers.comics import classify_comic_edition
from sync.models import SyncTargetResult

logger = logging.getLogger(__name__)

LOGIN_URLS: dict[str, str] = {
    "letterboxd": "https://letterboxd.com/sign-in/",
    "goodreads": "https://www.goodreads.com/user/sign_in",
    "storygraph": "https://app.thestorygraph.com/users/sign_in",
    "fable": "https://fable.co/login",
    "seekuel": "https://seekquel.app/auth/login",
    "grouvee": "https://www.grouvee.com/accounts/login/",
    "backloggd": "https://backloggd.com/users/sign_in/",
    "comick": "https://comick.dev/user/login",
    "leagueofcomicgeeks": "https://leagueofcomicgeeks.com/login",
}

BROWSER_TARGET_DOMAINS: dict[str, tuple[str, ...]] = {
    "letterboxd": ("letterboxd.com",),
    "goodreads": ("goodreads.com",),
    "storygraph": ("thestorygraph.com",),
    "fable": ("fable.co", "makeitfable.com"),
    "seekuel": ("seekquel.app", "seekuel.app", "seekuel.com"),
    "grouvee": ("grouvee.com",),
    "backloggd": ("backloggd.com",),
    "comick": ("comick.dev", "comick.io"),
    "leagueofcomicgeeks": ("leagueofcomicgeeks.com",),
}

LOGIN_PATH_FRAGMENTS: tuple[str, ...] = (
    "/login",
    "/signin",
    "/sign-in",
    "/sign_in",
    "/users/sign_in",
    "/accounts/login",
    "/account/login",
    "/ap/signin",
    "/auth/login",
)

WINDOWS_BRAVE_CANDIDATE_PATHS: tuple[str, ...] = (
    r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
    r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
    r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe",
)

WINDOWS_CHROME_CANDIDATE_PATHS: tuple[str, ...] = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
)

WINDOWS_EDGE_CANDIDATE_PATHS: tuple[str, ...] = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

WINDOWS_BROWSER_CANDIDATE_PATHS: tuple[str, ...] = (
    *WINDOWS_BRAVE_CANDIDATE_PATHS,
    *WINDOWS_CHROME_CANDIDATE_PATHS,
    *WINDOWS_EDGE_CANDIDATE_PATHS,
)

CHROMIUM_BIN_NAMES: tuple[str, ...] = (
    "brave",
    "chrome",
    "msedge",
    "chromium",
    "vivaldi",
    "opera",
    "arc",
    "thorium",
)

DEFAULT_CDP_PORT = 9222
CLEAN_CHROMIUM_ARGS: tuple[str, ...] = ("--no-first-run",)

_CSV_LOCKS_GUARD = threading.Lock()
_CSV_LOCKS: dict[Path, threading.Lock] = {}


def _get_csv_lock(path: Path) -> threading.Lock:
    resolved = path.resolve()
    with _CSV_LOCKS_GUARD:
        lock = _CSV_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _CSV_LOCKS[resolved] = lock
        return lock


def pick_free_cdp_port() -> int:
    """Pick a free ephemeral local TCP port for Brave/Chrome/Edge CDP."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def read_login_stderr(proc: Any) -> str:
    """Read captured stderr output from a spawned login browser process if available."""
    if proc is None:
        return ""
    stderr_path = getattr(proc, "_omni_stderr_path", None)
    if stderr_path is not None:
        try:
            p = Path(stderr_path)
            if p.exists():
                text = p.read_text(encoding="utf-8", errors="replace")
                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                if lines:
                    summary = " | ".join(lines[-3:])
                    return summary[:300] + ("..." if len(summary) > 300 else "")
        except OSError:
            pass
    return ""


def _expand_env_path(raw: str, env_map: Mapping[str, str]) -> Path:
    cleaned = raw.strip().strip('"').strip("'")
    expanded = re.sub(
        r"%([^%]+)%",
        lambda m: env_map.get(m.group(1), m.group(0)),
        cleaned,
    )
    return Path(expanded).expanduser()


def _extract_executable_from_command(raw_cmd: str, env_map: Mapping[str, str]) -> Path | None:
    cmd = (raw_cmd or "").strip()
    if not cmd:
        return None
    if cmd.startswith('"'):
        end = cmd.find('"', 1)
        if end > 1:
            return _expand_env_path(cmd[1:end], env_map)
    exe_match = re.match(r"^(.*?\.exe)\b", cmd, flags=re.IGNORECASE)
    if exe_match:
        return _expand_env_path(exe_match.group(1), env_map)
    try:
        tokens = shlex.split(cmd, posix=False)
        if tokens:
            return _expand_env_path(tokens[0], env_map)
    except ValueError:
        pass
    return None


def _is_chromium_executable(exe_path: Path) -> bool:
    stem = exe_path.stem.lower()
    return any(tok in stem for tok in CHROMIUM_BIN_NAMES)


def detect_default_browser_executable(
    *,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Detect the OS default Chromium-based browser (e.g. Brave, Chrome, Edge) via system settings."""
    plat = (platform_name if platform_name is not None else sys.platform).lower()
    env_map = env if env is not None else os.environ

    if plat.startswith("win"):
        try:
            import winreg
        except ImportError:
            return None

        prog_ids: list[str] = []
        for scheme in ("https", "http"):
            subkey = rf"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\{scheme}\UserChoice"
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
                    prog_id, _ = winreg.QueryValueEx(key, "ProgId")
                    if isinstance(prog_id, str) and prog_id.strip():
                        prog_ids.append(prog_id.strip())
            except OSError:
                continue

        command_roots: list[tuple[Any, str]] = []
        for prog_id in prog_ids:
            command_roots.append((winreg.HKEY_CURRENT_USER, rf"Software\Classes\{prog_id}\shell\open\command"))
            command_roots.append((winreg.HKEY_CLASSES_ROOT, rf"{prog_id}\shell\open\command"))
        command_roots.append((winreg.HKEY_CLASSES_ROOT, r"https\shell\open\command"))

        for hive, cmd_key in command_roots:
            try:
                with winreg.OpenKey(hive, cmd_key) as key:
                    raw_cmd, _ = winreg.QueryValueEx(key, "")
            except OSError:
                continue
            if not isinstance(raw_cmd, str):
                continue
            candidate = _extract_executable_from_command(raw_cmd, env_map)
            if candidate is not None and _is_chromium_executable(candidate) and candidate.is_file():
                return str(candidate)
        return None

    if plat.startswith("linux"):
        import shutil

        try:
            res = subprocess.run(
                ["xdg-settings", "get", "default-web-browser"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            desktop = (res.stdout or "").strip().lower()
            desktop_map = (
                ("brave", ("brave-browser", "brave")),
                ("google-chrome", ("google-chrome", "google-chrome-stable")),
                ("chromium", ("chromium", "chromium-browser")),
                ("microsoft-edge", ("microsoft-edge", "microsoft-edge-stable")),
                ("vivaldi", ("vivaldi", "vivaldi-stable")),
            )
            for needle, binaries in desktop_map:
                if needle in desktop:
                    for b in binaries:
                        found = shutil.which(b)
                        if found:
                            return found
        except Exception:
            pass

    return None


def find_browser_executable(
    configured_path: str | None = None,
    *,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve custom browser binary, OS default browser (Brave/Chrome/Edge), or fallback installs."""
    plat = (platform_name if platform_name is not None else sys.platform).lower()
    env_map = env if env is not None else os.environ

    override = (settings.BROWSER_EXECUTABLE_PATH if configured_path is None else configured_path).strip()
    if override:
        candidate = _expand_env_path(override, env_map)
        if candidate.is_file():
            return str(candidate)
        logger.warning(
            "Configured BROWSER_EXECUTABLE_PATH not found at %s; falling back to default browser detection.",
            candidate,
        )

    if env is None:
        default_exe = detect_default_browser_executable(platform_name=plat, env=env_map)
        if default_exe:
            return default_exe

    if plat.startswith("win"):
        for template in WINDOWS_BROWSER_CANDIDATE_PATHS:
            if "%LOCALAPPDATA%" in template and not env_map.get("LOCALAPPDATA", "").strip():
                continue
            candidate = _expand_env_path(template, env_map)
            if candidate.is_file():
                return str(candidate)

    return None


def build_chromium_launch_kwargs(
    *,
    headless: bool,
    executable_path: str | None = None,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build Patchright chromium.launch kwargs using real Brave/Chrome/Edge and clean args."""
    plat = (platform_name if platform_name is not None else sys.platform).lower()
    kwargs: dict[str, Any] = {
        "headless": headless,
        "args": list(CLEAN_CHROMIUM_ARGS),
    }
    exe = find_browser_executable(executable_path, platform_name=plat, env=env)
    if exe:
        kwargs["executable_path"] = exe
    return kwargs


def build_login_browser_command(
    app_name: str,
    *,
    executable_path: str | None = None,
    sessions_dir: str | Path | None = None,
    login_url: str | None = None,
    cdp_port: int | None = None,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[list[str], Path, Path]:
    """Build the native default browser CLI command for CDP-attached manual login."""
    key = app_name.strip().lower()
    if key not in BROWSER_TARGETS:
        raise ValueError(f"Unknown browser target: {app_name}")

    exe = find_browser_executable(executable_path, platform_name=platform_name, env=env)
    if not exe:
        raise RuntimeError(
            "No Brave, Google Chrome, or Microsoft Edge executable found. "
            "Install a Chromium browser or set BROWSER_EXECUTABLE_PATH in Connections."
        )

    port = int(cdp_port) if (cdp_port is not None and cdp_port > 0) else pick_free_cdp_port()
    state_path = session_file_path(key, sessions_dir=sessions_dir)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    profile_dir = (state_path.parent / "login_profile").resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    resolved_profile_dir = str(Path(profile_dir).resolve())
    target_url = login_url or LOGIN_URLS[key]

    cmd = [
        exe,
        f"--user-data-dir={resolved_profile_dir}",
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
        target_url,
    ]
    return cmd, state_path, profile_dir


_NON_AUTH_COOKIE_PREFIXES: tuple[str, ...] = (
    "cf_",
    "__cf",
    "_ga",
    "_gid",
    "_gat",
    "_dd_",
    "_pubcid",
    "_lr_",
    "_nitro",
    "nitro-",
    "ncmp.",
    "_cc_id",
    "panoramaid",
    "cto_",
    "ads_",
    "supermodel.user.device.",
    "utm_",
)

_NON_AUTH_COOKIE_EXACT: frozenset[str] = frozenset(
    {
        "csrftoken",
        "csrf_token",
        "xsrf-token",
        "com.xk72.webparts.csrf",
        "has_js",
        "bunny_shield",
        "membership_alert",
        "geoipcountryset",
        "usemobilesite",
        "grouvee_landing",
        "locale",
        "csm-hit",
        "logged_out_browsing_page_count",
        "blocking_sign_in_interstitial",
        "sq_seasonal_palette",
    }
)

_TARGET_PRELOGIN_COOKIES: dict[str, frozenset[str]] = {
    "goodreads": frozenset(
        {
            "ccsid",
            "_session_id2",
            "session-id",
            "session-id-time",
            "session-token",
            "sst-main",
            "ubid-main",
            "lc-main",
            "id_pk",
            "id_pkel",
        }
    ),
}

_EXPLICIT_AUTH_COOKIES: dict[str, frozenset[str]] = {
    "letterboxd": frozenset(
        {
            "letterboxd.user",
            "letterboxd.user.current",
            "letterboxd.signed.in.as",
        }
    ),
    "seekuel": frozenset({"auth_token"}),
    "grouvee": frozenset({"sessionid"}),
}

_SESSION_HTTP_CHECK_URLS: dict[str, str] = {
    "backloggd": "https://backloggd.com/users/edit/",
    "goodreads": "https://www.goodreads.com/user/edit",
    "fable": "https://fable.co/",
}

_AUTH_FLOW_PATH_FRAGMENTS: tuple[str, ...] = (
    "/sign_up",
    "/signup",
    "/register",
    "/registration",
    "/recovery",
    "/forgot",
    "/reset-password",
    "/forgot-password",
    "/verify-email",
    "/challenge",
    "/ap/",
)

_THIRD_PARTY_AUTH_HOSTS: tuple[str, ...] = (
    "accounts.google.com",
    "appleid.apple.com",
    "github.com",
    "discord.com",
)

_CHALLENGE_OR_ERROR_TITLES: tuple[str, ...] = (
    "just a moment",
    "attention required",
    "checking your browser",
    "couldn't be found",
    "page not found",
    "access restricted",
)


def _domain_matches(cookie_domain: str, target_domains: tuple[str, ...]) -> bool:
    host = (cookie_domain or "").strip().lstrip(".").lower()
    if not host:
        return False
    return any(host == dom or host.endswith(f".{dom}") for dom in target_domains)


def _cookie_not_expired(entry: Mapping[str, Any], *, now_ts: float | None = None) -> bool:
    raw_exp = entry.get("expires")
    if raw_exp is None:
        return True
    try:
        exp = float(raw_exp)
    except (TypeError, ValueError):
        return True
    if exp <= 0:
        return True
    now = time.time() if now_ts is None else now_ts
    return exp > now


def _is_non_auth_cookie(app_name: str, cookie_name: str) -> bool:
    low = (cookie_name or "").strip().lower()
    if not low:
        return True
    if low in _NON_AUTH_COOKIE_EXACT or low.startswith(_NON_AUTH_COOKIE_PREFIXES):
        return True
    target_prelogin = _TARGET_PRELOGIN_COOKIES.get(app_name.strip().lower())
    return bool(target_prelogin and low in target_prelogin)


def filter_authenticated_cookies(
    app_name: str,
    state_data: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Return target-scoped, unexpired, non-noise cookies that represent an active session."""
    key = app_name.strip().lower()
    domains = BROWSER_TARGET_DOMAINS.get(key)
    if not domains:
        return []

    now_ts = time.time()
    scoped: list[dict[str, Any]] = []
    for raw in state_data.get("cookies") or []:
        if not isinstance(raw, Mapping):
            continue
        name = str(raw.get("name") or "").strip()
        value = str(raw.get("value") or "")
        domain = str(raw.get("domain") or "")
        if not name or not value or not _domain_matches(domain, domains):
            continue
        if not _cookie_not_expired(raw, now_ts=now_ts):
            continue
        scoped.append(dict(raw))

    explicit = _EXPLICIT_AUTH_COOKIES.get(key)
    if explicit is not None:
        return [c for c in scoped if str(c.get("name") or "").strip().lower() in explicit]
    return [c for c in scoped if not _is_non_auth_cookie(key, str(c.get("name") or ""))]


def _has_origin_auth_token(app_name: str, state_data: Mapping[str, Any]) -> bool:
    key = app_name.strip().lower()
    domains = BROWSER_TARGET_DOMAINS.get(key, ())
    for origin_entry in state_data.get("origins") or []:
        if not isinstance(origin_entry, Mapping):
            continue
        host = (urlparse(str(origin_entry.get("origin") or "")).hostname or "").lower()
        if not _domain_matches(host, domains):
            continue
        for item in origin_entry.get("localStorage") or []:
            if not isinstance(item, Mapping):
                continue
            name = str(item.get("name") or "").strip().lower()
            is_auth_entry = any(marker in name for marker in ("auth", "token", "session", "jwt", "access"))
            if is_auth_entry and str(item.get("value") or "").strip():
                return True
    return False


def is_authenticated_storage_state(
    app_name: str,
    source: Path | Mapping[str, Any],
    *,
    require_cookies: bool = True,
) -> bool:
    """Return True when saved storage_state holds genuine target auth state rather than noise/foreign cookies."""
    key = app_name.strip().lower()
    if key not in BROWSER_TARGET_DOMAINS:
        return False

    if isinstance(source, Path):
        if not source.exists():
            return False
        try:
            data = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
    else:
        data = source

    if not isinstance(data, Mapping):
        return False

    raw_cookies = data.get("cookies") or []
    raw_origins = data.get("origins") or []
    if not raw_cookies and not raw_origins:
        return not require_cookies

    if filter_authenticated_cookies(key, data):
        return True
    return _has_origin_auth_token(key, data)


def clear_browser_session(
    app_name: str,
    *,
    sessions_dir: str | Path | None = None,
) -> bool:
    """Remove saved storage_state for `app_name` and return True if a file existed."""
    path = session_file_path(app_name, sessions_dir=sessions_dir)
    if not path.exists():
        return False
    path.unlink(missing_ok=True)
    return True


def _is_login_or_challenge_tab(url: str, *, title: str = "") -> bool:
    raw_url = (url or "").strip()
    if not raw_url:
        return True
    low_url = raw_url.lower()
    if low_url.startswith(("about:", "chrome:", "brave:", "edge:")):
        return True
    if is_login_redirect(raw_url, title=title):
        return True

    parsed = urlparse(low_url)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if _domain_matches(host, _THIRD_PARTY_AUTH_HOSTS):
        return True
    if host.endswith("amazon.com") and "/ap/" in path:
        return True
    if any(frag in path for frag in _AUTH_FLOW_PATH_FRAGMENTS):
        return True

    title_low = (title or "").strip().lower()
    return any(tok in title_low for tok in _CHALLENGE_OR_ERROR_TITLES)


async def verify_browser_session_http(app_name: str, cookies: list[dict[str, Any]]) -> bool:
    """Fast HTTP redirect sanity-check for sites whose guest session cookies look identical to auth cookies."""
    key = app_name.strip().lower()
    probe_url = _SESSION_HTTP_CHECK_URLS.get(key)
    if not probe_url or not cookies:
        return True

    jar = httpx.Cookies()
    for c in cookies:
        name = str(c.get("name") or "")
        if not name:
            continue
        jar.set(name, str(c.get("value") or ""), domain=str(c.get("domain") or ""), path=str(c.get("path") or "/"))

    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    try:
        async with httpx.AsyncClient(
            cookies=jar,
            follow_redirects=False,
            timeout=4.0,
            headers={"User-Agent": ua},
        ) as client:
            resp = await client.get(probe_url)
    except Exception:
        return True

    if resp.status_code == 401:
        return False
    if resp.status_code in (301, 302, 303, 307, 308):
        loc = str(resp.headers.get("location") or "")
        if is_login_redirect(loc):
            return False
    return True


def cdp_cookies_to_storage_state(
    cdp_cookies: list[dict[str, Any]],
    *,
    domains: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Convert raw Chromium CDP Storage.getCookies items into Playwright storage_state schema."""
    now_ts = time.time()
    converted: list[dict[str, Any]] = []
    for raw in cdp_cookies:
        name = str(raw.get("name") or "")
        if not name:
            continue
        domain = str(raw.get("domain") or "")
        if domains is not None and not _domain_matches(domain, domains):
            continue
        raw_expires = raw.get("expires")
        if raw.get("session") or raw_expires is None:
            expires: float | int = -1
        else:
            try:
                exp_f = float(raw_expires)
                expires = -1 if exp_f <= 0 else exp_f
            except (TypeError, ValueError):
                expires = -1
        if expires > 0 and expires <= now_ts:
            continue

        same_site = str(raw.get("sameSite") or "Lax")
        if same_site not in ("Strict", "Lax", "None"):
            same_site = "Lax"

        entry: dict[str, Any] = {
            "name": name,
            "value": str(raw.get("value") or ""),
            "domain": domain,
            "path": str(raw.get("path") or "/"),
            "expires": expires,
            "httpOnly": bool(raw.get("httpOnly", False)),
            "secure": bool(raw.get("secure", False)),
            "sameSite": same_site,
        }
        pk = raw.get("partitionKey")
        if isinstance(pk, str) and pk:
            entry["partitionKey"] = pk
        elif isinstance(pk, dict) and pk.get("topLevelSite"):
            entry["partitionKey"] = str(pk["topLevelSite"])
            if "hasCrossSiteAncestor" in pk:
                entry["_crHasCrossSiteAncestor"] = bool(pk["hasCrossSiteAncestor"])
        converted.append(entry)
    return {"cookies": converted, "origins": []}


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, target)


async def _cdp_call(
    ws: Any,
    req_id: int,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"id": req_id, "method": method, "params": params or {}}
    if session_id:
        payload["sessionId"] = session_id
    await ws.send(json.dumps(payload))
    while True:
        raw_msg = await ws.recv()
        if isinstance(raw_msg, bytes):
            raw_msg = raw_msg.decode("utf-8", errors="replace")
        payload = json.loads(raw_msg)
        if payload.get("id") == req_id:
            return payload


def parse_netscape_cookies(cookies_text: str) -> list[dict[str, Any]]:
    """Parse a Netscape cookies.txt string (preserving #HttpOnly_ entries) into Playwright cookies."""
    parsed: list[dict[str, Any]] = []
    for raw_line in cookies_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        http_only = False
        if line.startswith("#HttpOnly_"):
            http_only = True
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _, path, secure_raw, expires_raw, name, value = parts[:7]
        if not name or not domain:
            continue
        try:
            exp_val = float(expires_raw)
            expires: float | int = -1 if exp_val <= 0 else exp_val
        except ValueError:
            expires = -1
        parsed.append(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path or "/",
                "expires": expires,
                "httpOnly": http_only,
                "secure": secure_raw.strip().upper() == "TRUE",
                "sameSite": "Lax",
            }
        )
    return parsed


def sync_sessions_from_cookies_txt(
    cookies_text: str,
    *,
    sessions_dir: str | Path | None = None,
) -> list[str]:
    """Populate Playwright <target>_state.json files when cookies.txt includes supported target domains."""
    all_cookies = parse_netscape_cookies(cookies_text)
    if not all_cookies:
        return []

    root = Path(sessions_dir or settings.SESSIONS_DIR)
    root.mkdir(parents=True, exist_ok=True)
    updated_targets: list[str] = []

    for target, domains in BROWSER_TARGET_DOMAINS.items():
        matched = [c for c in all_cookies if _domain_matches(c["domain"], domains)]
        if not matched:
            continue
        state_path = session_file_path(target, sessions_dir=root)
        existing_origins: list[Any] = []
        existing_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        if state_path.exists():
            try:
                prev = json.loads(state_path.read_text(encoding="utf-8"))
                existing_origins = list(prev.get("origins") or [])
                for c in prev.get("cookies") or []:
                    key = (str(c.get("name") or ""), str(c.get("domain") or ""), str(c.get("path") or "/"))
                    existing_by_key[key] = c
            except (OSError, json.JSONDecodeError):
                pass
        for c in matched:
            key = (c["name"], c["domain"], c["path"])
            existing_by_key[key] = c
        payload = {"cookies": list(existing_by_key.values()), "origins": existing_origins}
        _atomic_write_text(state_path, json.dumps(payload))
        updated_targets.append(target)

    return updated_targets


_CDP_PORT_FILENAME = "omniwatch_cdp_port"


def _read_login_cdp_ports(profile_dir: Path) -> list[int]:
    ports: list[int] = []
    for fname in (_CDP_PORT_FILENAME, "DevToolsActivePort"):
        candidate = profile_dir / fname
        if not candidate.is_file():
            continue
        try:
            lines = candidate.read_text(encoding="utf-8", errors="ignore").splitlines()
            port = int(lines[0].strip())
        except (OSError, IndexError, ValueError):
            continue
        if port > 0 and port not in ports:
            ports.append(port)
    return ports


async def try_open_tab_in_existing_login_browser(
    app_name: str,
    *,
    sessions_dir: str | Path | None = None,
    login_url: str | None = None,
) -> tuple[int, Path, str] | None:
    """If the shared login_profile browser is already open and reachable via CDP, open a tab there."""
    key = app_name.strip().lower()
    if key not in BROWSER_TARGETS:
        raise ValueError(f"Unknown browser target: {app_name}")

    state_path = session_file_path(key, sessions_dir=sessions_dir)
    profile_dir = state_path.parent / "login_profile"
    ports = _read_login_cdp_ports(profile_dir)
    if not ports:
        return None

    target_url = login_url or LOGIN_URLS[key]
    for port in ports:
        try:
            async with httpx.AsyncClient(timeout=0.8) as client:
                resp = await client.get(f"http://127.0.0.1:{port}/json/version")
                if resp.status_code != 200:
                    continue
                ws_url = str(resp.json().get("webSocketDebuggerUrl") or "").strip()
            if not ws_url:
                continue
            async with websockets.connect(ws_url, open_timeout=2.0) as ws:
                res = await _cdp_call(ws, 1, "Target.createTarget", {"url": target_url})
            target_id = str((res.get("result") or {}).get("targetId") or "").strip()
            return port, state_path, target_id
        except Exception:
            continue
    return None


def has_text_selector(tag: str, text: str) -> str:
    """Build a Playwright :has-text selector that safely escapes single quotes."""
    if "'" not in text:
        return f"{tag}:has-text('{text}')"
    return f"{tag}:has-text({json.dumps(text)})"


class SessionExpiredError(RuntimeError):
    """Raised when a target browser session is missing or redirected to a login page."""


class SessionMissingError(SessionExpiredError):
    """Raised when a target storage_state JSON file does not exist."""


def is_login_redirect(url: str, *, title: str = "", body_text: str = "") -> bool:
    """Detect whether the current page URL or content indicates an expired login redirect."""
    parsed = urlparse((url or "").strip().lower())
    path = parsed.path or ""
    if any(frag in path for frag in LOGIN_PATH_FRAGMENTS):
        return True

    title_low = (title or "").strip().lower()
    if any(tok in title_low for tok in ("sign in", "log in", "login")):
        body_low = (body_text or "").strip().lower()
        if not body_low or any(tok in body_low for tok in ("password", "sign in", "log in")):
            return True

    return False


def session_file_path(app_name: str, sessions_dir: str | Path | None = None) -> Path:
    """Return the isolated storage_state JSON path for a browser target."""
    root = Path(sessions_dir or settings.SESSIONS_DIR)
    return root / f"{app_name.strip().lower()}_state.json"


def load_session_cookies(
    app_name: str,
    *,
    sessions_dir: str | Path | None = None,
    domain_contains: str | None = None,
) -> dict[str, str]:
    """Read cookies from a Playwright storage_state JSON file into a flat name->value dict."""
    path = session_file_path(app_name, sessions_dir=sessions_dir)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    cookies: dict[str, str] = {}
    for entry in raw.get("cookies") or []:
        name = str(entry.get("name") or "").strip()
        value = str(entry.get("value") or "")
        domain = str(entry.get("domain") or "").lower()
        if not name:
            continue
        if domain_contains and domain_contains.lower() not in domain:
            continue
        cookies[name] = value
    return cookies


class BrowserManager:
    """Shared headless Chromium pool with isolated per-app storage_state and Semaphore(2)."""

    def __init__(
        self,
        *,
        max_concurrent_contexts: int = 2,
        sessions_dir: str | Path | None = None,
        browser_factory: Callable[[], Awaitable[Any]] | None = None,
        executable_path: str | None = None,
    ) -> None:
        self._semaphore = asyncio.Semaphore(max_concurrent_contexts)
        self._launch_lock = asyncio.Lock()
        self._sessions_dir = Path(sessions_dir) if sessions_dir is not None else None
        self._browser_factory = browser_factory
        self._executable_path = executable_path
        self._playwright: Playwright | None = None
        self._browser: Browser | Any | None = None
        self._owns_browser = True

    def session_path(self, app_name: str) -> Path:
        return session_file_path(app_name, sessions_dir=self._sessions_dir)

    def has_session(self, app_name: str) -> bool:
        return self.session_path(app_name).exists()

    async def _ensure_browser(self) -> Any:
        """Lazily launch or reuse the single shared headless Chromium instance."""
        if self._browser is not None:
            is_connected = getattr(self._browser, "is_connected", None)
            if not callable(is_connected) or is_connected():
                return self._browser

        async with self._launch_lock:
            if self._browser is not None:
                is_connected = getattr(self._browser, "is_connected", None)
                if not callable(is_connected) or is_connected():
                    return self._browser

            if self._browser_factory is not None:
                self._browser = await self._browser_factory()
                self._owns_browser = True
                return self._browser

            self._playwright = await async_playwright().start()
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "args": list(CLEAN_CHROMIUM_ARGS),
            }
            configured_executable = (self._executable_path or settings.BROWSER_EXECUTABLE_PATH).strip()
            if configured_executable:
                launch_kwargs["executable_path"] = str(_expand_env_path(configured_executable, os.environ))
            self._browser = await self._playwright.chromium.launch(**launch_kwargs)
            self._owns_browser = True
            return self._browser

    @asynccontextmanager
    async def context(
        self,
        app_name: str,
        *,
        require_session: bool = True,
    ) -> AsyncIterator[BrowserContext | Any]:
        """Acquire an isolated BrowserContext for `app_name` bounded by Semaphore(2)."""
        state_path = self.session_path(app_name)
        if require_session and not state_path.exists():
            raise SessionMissingError(
                f"No saved session for '{app_name}' at {state_path}. Run login_session.py --app {app_name}."
            )

        async with self._semaphore:
            browser = await self._ensure_browser()
            ctx_kwargs: dict[str, Any] = {
                "viewport": {"width": 1280, "height": 860},
            }
            if state_path.exists():
                ctx_kwargs["storage_state"] = str(state_path)

            ctx = await browser.new_context(**ctx_kwargs)
            set_timeout = getattr(ctx, "set_default_timeout", None)
            if callable(set_timeout):
                set_timeout(15000)
            set_nav_timeout = getattr(ctx, "set_default_navigation_timeout", None)
            if callable(set_nav_timeout):
                set_nav_timeout(20000)
            try:
                yield ctx
            finally:
                try:
                    await ctx.close()
                except Exception as exc:
                    logger.debug("Error closing browser context for %s: %s", app_name, exc)

    @asynccontextmanager
    async def page(
        self,
        app_name: str,
        *,
        require_session: bool = True,
    ) -> AsyncIterator[Page | Any]:
        """Open a single page in an isolated BrowserContext for `app_name`."""
        async with self.context(app_name, require_session=require_session) as ctx:
            pg = await ctx.new_page()
            try:
                yield pg
            finally:
                try:
                    await pg.close()
                except Exception as exc:
                    logger.debug("Error closing page for %s: %s", app_name, exc)

    async def assert_authenticated(self, page: Page | Any, app_name: str) -> None:
        """Raise SessionExpiredError if Playwright landed on a login/sign-in page."""
        url = str(getattr(page, "url", "") or "")
        title = ""
        try:
            title_fn = getattr(page, "title", None)
            if callable(title_fn):
                title = str(await title_fn() or "")
        except Exception:
            pass

        if is_login_redirect(url, title=title):
            raise SessionExpiredError(
                f"Session expired for '{app_name}' (redirected to {url}). Re-login via /audit or login_session.py."
            )

    def spawn_login_browser(
        self,
        app_name: str,
        *,
        login_url: str | None = None,
        cdp_port: int | None = None,
    ) -> tuple[subprocess.Popen[Any], Path, Path]:
        """Launch the user's native default browser via subprocess.Popen with CDP enabled."""
        key = app_name.strip().lower()
        port = int(cdp_port) if (cdp_port is not None and cdp_port > 0) else pick_free_cdp_port()
        cmd, state_path, profile_dir = build_login_browser_command(
            app_name,
            executable_path=self._executable_path,
            sessions_dir=self._sessions_dir,
            login_url=login_url,
            cdp_port=port,
        )
        stderr_path = state_path.parent / f"{key}_login.stderr.log"
        stderr_file = stderr_path.open("wb")
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": stderr_file,
        }
        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 1  # SW_SHOWNORMAL
            popen_kwargs["startupinfo"] = startupinfo
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        finally:
            try:
                stderr_file.close()
            except OSError:
                pass
        try:
            proc._omni_cdp_port = port  # type: ignore[attr-defined]
            proc._omni_stderr_path = stderr_path  # type: ignore[attr-defined]
        except Exception:
            pass
        return proc, state_path, profile_dir

    async def attach_cdp_login(
        self,
        app_name: str,
        *,
        proc: Any = None,
        state_path: Path | None = None,
        cdp_port: int | None = None,
        timeout_seconds: int = 300,
        snapshot_interval: float = 1.5,
        cdp_connect_timeout: float = 15.0,
        cdp_poll_interval: float = 0.3,
        wait_for_enter: bool = False,
        reused_existing: bool = False,
        tracked_target_id: str = "",
    ) -> Path:
        """Poll /json/version and read target-scoped auth cookies via browser CDP without flickering."""
        key = app_name.strip().lower()
        target_domains = BROWSER_TARGET_DOMAINS.get(key)
        if target_domains is None:
            raise ValueError(f"Unknown browser target: {app_name}")

        resolved_state_path = state_path or self.session_path(key)
        resolved_state_path.parent.mkdir(parents=True, exist_ok=True)
        port = (
            int(cdp_port)
            if (cdp_port is not None and cdp_port > 0)
            else int(getattr(proc, "_omni_cdp_port", 0) or DEFAULT_CDP_PORT)
        )
        cdp_url = f"http://127.0.0.1:{port}"
        version_url = f"{cdp_url}/json/version"

        loop = asyncio.get_running_loop()
        connect_deadline = loop.time() + cdp_connect_timeout
        proc_handoff = reused_existing
        last_reason = "no response"
        ws_url = ""
        ready = False

        async with httpx.AsyncClient(timeout=1.5) as probe_client:
            while loop.time() < connect_deadline:
                if proc is not None and callable(getattr(proc, "poll", None)):
                    rc = proc.poll()
                    if rc not in (None, 0):
                        stderr_msg = read_login_stderr(proc)
                        suffix = f": {stderr_msg}" if stderr_msg else "."
                        raise RuntimeError(
                            f"Browser exited before CDP became ready (exit code {rc}){suffix}"
                        )
                    if rc == 0 and not proc_handoff:
                        proc_handoff = True
                        connect_deadline = min(connect_deadline, loop.time() + 1.5)

                probe_ports = [port]
                if proc_handoff:
                    for existing_port in _read_login_cdp_ports(resolved_state_path.parent / "login_profile"):
                        if existing_port not in probe_ports:
                            probe_ports.append(existing_port)

                for probe_port in probe_ports:
                    probe_url = f"http://127.0.0.1:{probe_port}/json/version"
                    try:
                        resp = await probe_client.get(probe_url)
                        if resp.status_code == 200:
                            data = resp.json() if resp.content else {}
                            ws_url = str(data.get("webSocketDebuggerUrl") or "").strip()
                            version_url = probe_url
                            port = probe_port
                            ready = True
                            break
                        last_reason = f"HTTP {resp.status_code}"
                    except Exception as exc:
                        last_reason = str(exc) or type(exc).__name__
                if ready:
                    break

                await asyncio.sleep(cdp_poll_interval)

        if not ready:
            stderr_msg = read_login_stderr(proc)
            extra = f" | stderr: {stderr_msg}" if stderr_msg else ""
            raise RuntimeError(
                f"Browser CDP endpoint {version_url} not ready within {cdp_connect_timeout:.0f}s ({last_reason}){extra}"
            )

        if not ws_url:
            raise RuntimeError(f"Browser CDP endpoint {version_url} did not advertise webSocketDebuggerUrl.")

        try:
            await asyncio.to_thread(
                _atomic_write_text,
                resolved_state_path.parent / "login_profile" / _CDP_PORT_FILENAME,
                str(port),
            )
        except OSError:
            pass

        req_id = 1
        last_written = ""
        last_rejected = ""
        saw_relevant_tabs = False
        saw_authenticated_page = False
        saw_tracked_tab = False
        explicit_auth_only = key in _EXPLICIT_AUTH_COOKIES
        auto_tracked_target = False
        localstorage_sessions: dict[str, str] = {}

        try:
            async with websockets.connect(ws_url, open_timeout=5.0, max_size=16 * 1024 * 1024) as ws:
                async def _check_targets() -> tuple[bool, bool, list[Mapping[str, Any]]]:
                    """Return (targets_ok, tracked_tab_closed, matching_pages)."""
                    nonlocal req_id, saw_relevant_tabs, saw_authenticated_page, saw_tracked_tab
                    nonlocal tracked_target_id, auto_tracked_target
                    req_id += 1
                    try:
                        t_res = await _cdp_call(ws, req_id, "Target.getTargets")
                    except Exception:
                        return False, False, []
                    if t_res.get("error"):
                        return False, False, []
                    target_infos = (t_res.get("result") or {}).get("targetInfos")
                    if not isinstance(target_infos, list):
                        return False, False, []

                    pages = [t for t in target_infos if isinstance(t, Mapping) and t.get("type") == "page"]
                    matching_domain_pages = [
                        t for t in pages
                        if _domain_matches(urlparse(str(t.get("url") or "")).hostname or "", target_domains)
                    ]
                    if tracked_target_id:
                        tracked = [t for t in pages if str(t.get("targetId") or "") == tracked_target_id]
                        if tracked_target_id and not auto_tracked_target:
                            tracked.extend(
                                t for t in pages
                                if str(t.get("openerId") or "") == tracked_target_id and t not in tracked
                            )
                        if tracked:
                            saw_tracked_tab = True
                        elif saw_tracked_tab:
                            return True, True, matching_domain_pages
                        relevant = tracked
                    else:
                        relevant = [
                            t
                            for t in pages
                            if _domain_matches(
                                urlparse(str(t.get("url") or "")).hostname or "",
                                target_domains,
                            )
                        ]
                        if relevant and not reused_existing:
                            tracked_target_id = str(relevant[0].get("targetId") or "")
                            auto_tracked_target = bool(tracked_target_id)
                            if auto_tracked_target:
                                relevant = [relevant[0]]
                                saw_tracked_tab = True

                    if relevant:
                        saw_relevant_tabs = True
                        for tab in relevant:
                            tab_url = str(tab.get("url") or "")
                            tab_title = str(tab.get("title") or "")
                            tab_host = (urlparse(tab_url).hostname or "").lower()
                            if _domain_matches(tab_host, target_domains) and not _is_login_or_challenge_tab(
                                tab_url,
                                title=tab_title,
                            ):
                                saw_authenticated_page = True
                                break
                    return True, False, matching_domain_pages

                async def _snapshot_local_storage(
                    pages: list[Mapping[str, Any]],
                ) -> list[dict[str, Any]]:
                    nonlocal req_id
                    origins: dict[str, dict[str, str]] = {}
                    for page in pages:
                        page_url = str(page.get("url") or "")
                        parsed_url = urlparse(page_url)
                        if not _domain_matches(parsed_url.hostname or "", target_domains):
                            continue
                        target_id = str(page.get("targetId") or "")
                        origin = f"{parsed_url.scheme}://{parsed_url.netloc}"
                        if not target_id or not parsed_url.scheme or not parsed_url.netloc:
                            continue
                        try:
                            session_id = localstorage_sessions.get(target_id)
                            if not session_id:
                                req_id += 1
                                attached = await _cdp_call(
                                    ws,
                                    req_id,
                                    "Target.attachToTarget",
                                    {"targetId": target_id, "flatten": True},
                                )
                                session_id = str((attached.get("result") or {}).get("sessionId") or "")
                                if not session_id:
                                    continue
                                localstorage_sessions[target_id] = session_id
                            req_id += 1
                            evaluated = await _cdp_call(
                                ws,
                                req_id,
                                "Runtime.evaluate",
                                {
                                    "expression": "Object.entries(window.localStorage).map(([name, value]) => ({name, value}))",
                                    "returnByValue": True,
                                },
                                session_id=session_id,
                            )
                        except Exception as exc:
                            logger.warning(
                                "CDP localStorage snapshot failed for %s target %s: %s",
                                key,
                                target_id,
                                exc,
                            )
                            continue
                        value = ((evaluated.get("result") or {}).get("result") or {}).get("value")
                        if not isinstance(value, list):
                            continue
                        target_storage = origins.setdefault(origin, {})
                        for item in value:
                            if not isinstance(item, Mapping) or item.get("name") is None or item.get("value") is None:
                                continue
                            target_storage[str(item["name"])] = str(item["value"])
                    return [
                        {
                            "origin": origin,
                            "localStorage": [
                                {"name": name, "value": value}
                                for name, value in storage.items()
                            ],
                        }
                        for origin, storage in origins.items()
                    ]

                async def _snapshot_cookies(*, require_page_left_login: bool = True) -> bool:
                    nonlocal req_id, last_written, last_rejected
                    targets_ok, tab_closed, matching_pages = await _check_targets()
                    req_id += 1
                    res = await _cdp_call(ws, req_id, "Storage.getCookies")
                    cdp_cookies = (res.get("result") or {}).get("cookies") or []
                    state_payload = cdp_cookies_to_storage_state(cdp_cookies, domains=target_domains)
                    state_payload["origins"] = await _snapshot_local_storage(matching_pages)
                    if not is_authenticated_storage_state(key, state_payload, require_cookies=True):
                        return tab_closed

                    if (
                        require_page_left_login
                        and targets_ok
                        and not explicit_auth_only
                        and saw_relevant_tabs
                        and not saw_authenticated_page
                    ):
                        return tab_closed

                    serialized = json.dumps(state_payload)
                    if serialized == last_written or serialized == last_rejected:
                        return tab_closed

                    if not await verify_browser_session_http(key, state_payload["cookies"]):
                        last_rejected = serialized
                        return tab_closed

                    await asyncio.to_thread(_atomic_write_text, resolved_state_path, serialized)
                    last_written = serialized
                    return tab_closed

                if wait_for_enter:
                    await asyncio.to_thread(
                        input,
                        f"Complete login for '{key}' in the browser window, then press Enter to save session...",
                    )
                    await _snapshot_cookies(require_page_left_login=False)
                    return resolved_state_path

                deadline = loop.time() + timeout_seconds
                while loop.time() < deadline:
                    if (
                        not proc_handoff
                        and proc is not None
                        and callable(getattr(proc, "poll", None))
                        and proc.poll() is not None
                    ):
                        break
                    try:
                        tab_closed = await _snapshot_cookies()
                        if tab_closed:
                            break
                    except Exception as exc:
                        logger.debug("CDP Storage.getCookies loop stopped for %s: %s", key, exc)
                        break
                    await asyncio.sleep(snapshot_interval)
        except Exception as exc:
            if not last_written:
                raise RuntimeError(f"Could not read cookies via CDP at {ws_url}: {exc}") from exc
            logger.debug("CDP login WebSocket closed for %s: %s", key, exc)

        return resolved_state_path

    async def run_headed_login(
        self,
        app_name: str,
        *,
        login_url: str | None = None,
        timeout_seconds: int = 300,
        wait_for_enter: bool = False,
        cdp_port: int | None = None,
    ) -> Path:
        """Spawn the user's default browser (or reuse open login window) and capture cookies over CDP."""
        reused = await try_open_tab_in_existing_login_browser(
            app_name,
            sessions_dir=self._sessions_dir,
            login_url=login_url,
        )
        if reused is not None:
            existing_port, state_path, tracked_target_id = reused
            return await self.attach_cdp_login(
                app_name,
                proc=None,
                state_path=state_path,
                cdp_port=existing_port,
                timeout_seconds=timeout_seconds,
                wait_for_enter=wait_for_enter,
                reused_existing=True,
                tracked_target_id=tracked_target_id,
            )

        port = int(cdp_port) if (cdp_port is not None and cdp_port > 0) else pick_free_cdp_port()
        proc, state_path, _ = self.spawn_login_browser(
            app_name,
            login_url=login_url,
            cdp_port=port,
        )
        return await self.attach_cdp_login(
            app_name,
            proc=proc,
            state_path=state_path,
            cdp_port=port,
            timeout_seconds=timeout_seconds,
            wait_for_enter=wait_for_enter,
        )

    async def close(self) -> None:
        """Close the shared Chromium browser and Playwright driver if started."""
        async with self._launch_lock:
            if self._browser is not None and self._owns_browser:
                try:
                    await self._browser.close()
                except Exception as exc:
                    logger.debug("Error closing shared browser: %s", exc)
            self._browser = None

            if self._playwright is not None:
                try:
                    await self._playwright.stop()
                except Exception as exc:
                    logger.debug("Error stopping Playwright: %s", exc)
            self._playwright = None


_default_browser_manager: BrowserManager | None = None


def get_browser_manager() -> BrowserManager:
    """Return the process-wide shared BrowserManager instance."""
    global _default_browser_manager
    if _default_browser_manager is None:
        _default_browser_manager = BrowserManager()
    return _default_browser_manager


BrowserSessionManager = BrowserManager


async def resolve_mirror_flag(
    repo: Repository | None,
    mirror_to_omniwatch: bool | None,
) -> bool:
    """Resolve whether to mirror items into an OmniWatch list/tag/shelf."""
    if mirror_to_omniwatch is not None:
        return mirror_to_omniwatch
    if repo is not None:
        obs = await repo.get_obsidian_settings()
        return obs["mirror_to_omniwatch_list"]
    return settings.MIRROR_TO_OMNIWATCH_LIST


async def preflight_browser_target(
    target: str,
    item: dict[str, Any],
    *,
    supported_media: set[str],
    repo: Repository | None = None,
    allow_isbn_comic: bool = False,
) -> SyncTargetResult | None:
    """Check feature flag and supported media_type; returns skipped SyncTargetResult or None to proceed."""
    title = str(item.get("title") or "")
    media_type = str(item.get("media_type") or "").lower()
    if repo is not None and not await repo.is_target_enabled(target):
        return SyncTargetResult(
            target=target,
            status="skipped",
            detail="Target disabled",
            item_title=title,
            media_type=media_type,
        )
    ext = item.get("external_ids") or {}
    has_isbn = bool(ext.get("isbn_13") or ext.get("isbn13"))
    is_collected_comic = (
        media_type == "comic"
        and has_isbn
        and classify_comic_edition(
            title,
            external_ids=ext,
            explicit_edition=item.get("edition_type"),
        )
        == "collected_edition"
    )
    is_isbn_comic = allow_isbn_comic and is_collected_comic
    if media_type not in supported_media and not is_isbn_comic:
        return SyncTargetResult(
            target=target,
            status="skipped",
            detail=f"Unsupported media_type={media_type}",
            item_title=title,
            media_type=media_type,
        )
    return None


def _write_csv_row_sync(
    csv_path: Path,
    fieldnames: list[str],
    row: dict[str, Any],
    dedupe_key: str | None = None,
) -> Path:
    lock = _get_csv_lock(csv_path)
    with lock:
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        existing_rows: list[dict[str, str]] = []
        if csv_path.exists():
            with csv_path.open("r", encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                existing_rows = list(reader)

        if dedupe_key:
            new_val = str(row.get(dedupe_key) or "").strip().lower()
            if new_val and any(str(r.get(dedupe_key) or "").strip().lower() == new_val for r in existing_rows):
                return csv_path

        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fieldnames)
        if not csv_path.exists() or csv_path.stat().st_size == 0:
            writer.writeheader()
        writer.writerow({k: "" if row.get(k) is None else str(row.get(k)) for k in fieldnames})

        with csv_path.open("a", encoding="utf-8", newline="") as f:
            f.write(buf.getvalue())
        return csv_path


async def append_csv_fallback(
    filename: str,
    fieldnames: list[str],
    row: dict[str, Any],
    *,
    fallbacks_dir: str | Path | None = None,
    dedupe_key: str | None = "Title",
) -> Path:
    """Append an item row to a target's CSV fallback file without blocking the event loop."""
    root = Path(fallbacks_dir or settings.FALLBACKS_DIR)
    csv_path = root / filename
    return await asyncio.to_thread(_write_csv_row_sync, csv_path, fieldnames, row, dedupe_key)


async def click_first_visible(page: Any, selectors: tuple[str, ...], *, timeout: int = 5000) -> bool:
    """Click the first matching element from a tuple of candidate CSS/Playwright selectors."""
    for sel in selectors:
        loc = page.locator(sel).first
        try:
            if await loc.count() > 0:
                await loc.click(timeout=timeout)
                return True
        except Exception:
            continue
    return False
