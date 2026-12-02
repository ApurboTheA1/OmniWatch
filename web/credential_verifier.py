from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
from pathlib import Path
import tempfile
from typing import Any

import httpx

from config import settings
from db.repository import Repository
from sync.nuvio import (
    NUVIO_PUBLIC_API_KEY,
    nuvio_request_with_fallback,
    refresh_nuvio_token,
)

logger = logging.getLogger(__name__)

VERIFIER_TIMEOUT_SECONDS = 8.0
USER_AGENT = "OmniWatch/1.0"

VERIFIABLE_SERVICES: tuple[str, ...] = (
    "gemini",
    "ollama",
    "omniroute",
    "tmdb",
    "igdb",
    "metron",
    "comicvine",
    "telegram",
    "hardcover",
    "stremio",
    "nuvio",
    "mangaupdates",
    "trakt",
    "mal",
    "anilist",
    "simkl",
    "kitsu",
    "mangadex",
    "obsidian",
)


def _res(ok: bool, status: str, detail: str) -> dict[str, Any]:
    return {"ok": ok, "status": status, "detail": detail}


def _short_http_error(resp: httpx.Response) -> str:
    msg = ""
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or "")
            elif isinstance(err, str):
                msg = err
            if not msg:
                msg = str(data.get("message") or data.get("detail") or data.get("status_message") or "")
    except Exception:
        msg = ""
    msg = " ".join(msg.split()).strip()
    if msg:
        if len(msg) > 80:
            msg = msg[:77] + "..."
        return f"HTTP {resp.status_code} ({msg})"
    return f"HTTP {resp.status_code}"


@asynccontextmanager
async def _client_ctx(client: httpx.AsyncClient | None) -> AsyncIterator[httpx.AsyncClient]:
    if client is not None:
        yield client
        return
    async with httpx.AsyncClient(timeout=VERIFIER_TIMEOUT_SECONDS) as owned:
        yield owned


async def _get_setting(repo: Repository | None, key: str) -> str:
    if repo is None:
        return ""
    return str(await repo.get_setting(key, "") or "").strip()


def _check_dir_writable(dir_path: Path) -> str | None:
    if not dir_path.exists() or not dir_path.is_dir():
        return f"Directory missing: {dir_path}"
    try:
        with tempfile.NamedTemporaryFile(
            dir=str(dir_path),
            prefix=".omniwatch_check_",
            delete=True,
        ):
            pass
    except OSError as exc:
        return f"Not writable ({exc.strerror or exc})"
    return None


def _verify_obsidian() -> dict[str, Any]:
    media_root_raw = settings.OBSIDIAN_MEDIA_ROOT.strip()
    inbox_file_raw = settings.OBSIDIAN_INBOX_FILE.strip()
    if not media_root_raw and not inbox_file_raw:
        return _res(False, "unconfigured", "Obsidian paths not set")

    checks: list[tuple[str, Path]] = []
    if media_root_raw:
        checks.append(("OBSIDIAN_MEDIA_ROOT", Path(media_root_raw)))
    if inbox_file_raw:
        checks.append(("OBSIDIAN_INBOX_FILE parent", Path(inbox_file_raw).parent))

    for label, path in checks:
        err = _check_dir_writable(path)
        if err:
            return _res(False, "invalid", f"{label}: {err}")

    return _res(True, "verified", "Vault paths writable")


async def _verify_gemini(http: httpx.AsyncClient) -> dict[str, Any]:
    key = settings.GEMINI_API_KEY.strip()
    if not key:
        return _res(False, "unconfigured", "GEMINI_API_KEY not set")
    resp = await http.get(
        "https://generativelanguage.googleapis.com/v1beta/models",
        params={"key": key, "pageSize": 1},
    )
    if resp.status_code >= 400:
        return _res(False, "invalid", _short_http_error(resp))
    return _res(True, "verified", "API key valid")


async def _verify_ollama(http: httpx.AsyncClient) -> dict[str, Any]:
    base = settings.OLLAMA_BASE_URL.strip().rstrip("/")
    if not base:
        return _res(False, "unconfigured", "OLLAMA_BASE_URL not set")
    resp = await http.get(f"{base}/models")
    if resp.status_code >= 400:
        return _res(False, "invalid", _short_http_error(resp))
    try:
        data = resp.json()
        models = data.get("data") or data.get("models") or []
        return _res(True, "verified", f"{len(models)} model(s)")
    except Exception:
        return _res(True, "verified", "Reachable")


async def _verify_omniroute(http: httpx.AsyncClient) -> dict[str, Any]:
    base = settings.OMNIROUTE_BASE_URL.strip().rstrip("/")
    key = settings.OMNIROUTE_API_KEY.strip()
    if not key and not settings.OMNIROUTE_ENABLED:
        return _res(False, "unconfigured", "OmniRoute disabled / key not set")
    if not base:
        return _res(False, "unconfigured", "OMNIROUTE_BASE_URL not set")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    resp = await http.get(f"{base}/models", headers=headers)
    if resp.status_code >= 400:
        return _res(False, "invalid", _short_http_error(resp))
    return _res(True, "verified", "Proxy reachable")


async def _verify_tmdb(http: httpx.AsyncClient) -> dict[str, Any]:
    token = settings.TMDB_API_KEY.strip()
    if not token:
        return _res(False, "unconfigured", "TMDB_API_KEY not set")
    headers = {"Accept": "application/json"}
    params: dict[str, str] = {}
    if token.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {token}"
    else:
        params["api_key"] = token
    resp = await http.get(
        "https://api.themoviedb.org/3/authentication",
        headers=headers,
        params=params,
    )
    if resp.status_code >= 400:
        return _res(False, "invalid", _short_http_error(resp))
    try:
        body = resp.json()
        if body.get("success") is False:
            return _res(False, "invalid", str(body.get("status_message") or "Auth failed"))
    except Exception:
        pass
    return _res(True, "verified", "TMDB key valid")


async def _verify_igdb(http: httpx.AsyncClient) -> dict[str, Any]:
    cid = settings.IGDB_CLIENT_ID.strip()
    csec = settings.IGDB_CLIENT_SECRET.strip()
    if not cid and not csec:
        return _res(False, "unconfigured", "IGDB credentials not set")
    if not cid or not csec:
        return _res(False, "invalid", "Missing IGDB client ID or secret")
    resp = await http.post(
        "https://id.twitch.tv/oauth2/token",
        data={
            "client_id": cid,
            "client_secret": csec,
            "grant_type": "client_credentials",
        },
    )
    if resp.status_code >= 400:
        return _res(False, "invalid", _short_http_error(resp))
    try:
        token = str(resp.json().get("access_token") or "").strip()
        if not token:
            return _res(False, "invalid", "No access_token returned")
    except Exception:
        return _res(False, "invalid", "Unexpected Twitch response")
    return _res(True, "verified", "Twitch OAuth valid")


async def _verify_metron(http: httpx.AsyncClient) -> dict[str, Any]:
    user = settings.METRON_USERNAME.strip()
    pwd = settings.METRON_PASSWORD
    if not user and not pwd:
        return _res(False, "unconfigured", "Metron credentials not set")
    if not user or not pwd:
        return _res(False, "invalid", "Missing Metron username or password")
    resp = await http.get(
        "https://metron.cloud/api/issue/",
        params={"limit": 1},
        auth=(user, pwd),
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    if resp.status_code >= 400:
        return _res(False, "invalid", _short_http_error(resp))
    return _res(True, "verified", f"@{user}")


async def _verify_comicvine(http: httpx.AsyncClient) -> dict[str, Any]:
    key = settings.COMICVINE_API_KEY.strip()
    if not key:
        return _res(False, "unconfigured", "COMICVINE_API_KEY not set")
    resp = await http.get(
        "https://comicvine.gamespot.com/api/types/",
        params={"api_key": key, "format": "json"},
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    if resp.status_code >= 400:
        return _res(False, "invalid", _short_http_error(resp))
    try:
        data = resp.json()
        sc = data.get("status_code")
        if sc is not None and sc != 1:
            return _res(False, "invalid", str(data.get("error") or f"Status {sc}"))
    except Exception:
        pass
    return _res(True, "verified", "API key valid")


async def _verify_telegram(http: httpx.AsyncClient) -> dict[str, Any]:
    token = settings.TELEGRAM_BOT_TOKEN.strip()
    if not token:
        return _res(False, "unconfigured", "TELEGRAM_BOT_TOKEN not set")
    resp = await http.get(f"https://api.telegram.org/bot{token}/getMe")
    if resp.status_code >= 400:
        return _res(False, "invalid", _short_http_error(resp))
    try:
        data = resp.json()
        if not data.get("ok"):
            return _res(False, "invalid", str(data.get("description") or "Invalid bot token"))
        username = str((data.get("result") or {}).get("username") or "").strip()
        return _res(True, "verified", f"@{username}" if username else "Bot token valid")
    except Exception:
        return _res(False, "invalid", "Unexpected Telegram response")


async def _verify_hardcover(http: httpx.AsyncClient, repo: Repository | None) -> dict[str, Any]:
    token = (await _get_setting(repo, "hardcover_api_token")) or settings.HARDCOVER_API_TOKEN.strip()
    if not token:
        return _res(False, "unconfigured", "HARDCOVER_API_TOKEN not set")
    resp = await http.post(
        "https://api.hardcover.app/v1/graphql",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        json={"query": "{ me { id username } }"},
    )
    if resp.status_code >= 400:
        return _res(False, "invalid", _short_http_error(resp))
    try:
        body = resp.json()
    except Exception:
        return _res(False, "invalid", "Invalid JSON response")
    if body.get("errors"):
        msg = str((body["errors"][0] or {}).get("message") or "GraphQL error")
        return _res(False, "invalid", msg[:80])
    me = (body.get("data") or {}).get("me")
    if isinstance(me, list):
        me = me[0] if me else None
    if not isinstance(me, dict) or not me.get("id"):
        return _res(False, "invalid", "Unauthorized token")
    uname = str(me.get("username") or "").strip()
    return _res(True, "verified", f"@{uname}" if uname else "Token valid")


async def _verify_stremio(http: httpx.AsyncClient, repo: Repository | None) -> dict[str, Any]:
    auth_key = (await _get_setting(repo, "stremio_auth_key")) or settings.STREMIO_AUTH_KEY.strip()
    if not auth_key:
        return _res(False, "unconfigured", "Stremio authKey not set")
    resp = await http.post("https://api.strem.io/api/getUser", json={"authKey": auth_key})
    if resp.status_code >= 400:
        return _res(False, "invalid", _short_http_error(resp))
    try:
        body = resp.json()
    except Exception:
        return _res(False, "invalid", "Invalid Stremio response")
    if body.get("error"):
        err = body["error"]
        msg = str(err.get("message") if isinstance(err, dict) else err)
        return _res(False, "invalid", msg[:80])
    result = body.get("result") or {}
    if not result:
        return _res(False, "invalid", "Invalid authKey")
    email = str(result.get("email") or "").strip()
    return _res(True, "verified", email or "Auth key valid")


async def _verify_nuvio(http: httpx.AsyncClient, repo: Repository | None) -> dict[str, Any]:
    token = (await _get_setting(repo, "nuvio_access_token")) or settings.NUVIO_API_TOKEN.strip()
    if not token:
        return _res(False, "unconfigured", "Nuvio token not set")
    resp, used_base = await nuvio_request_with_fallback(
        http,
        "GET",
        "/auth/v1/user",
        api_url=settings.NUVIO_API_URL,
        headers={"Authorization": f"Bearer {token}", "apikey": NUVIO_PUBLIC_API_KEY},
    )
    if resp.status_code == 401 and repo is not None:
        refreshed_token = await refresh_nuvio_token(http, repo=repo, api_url=used_base)
        if refreshed_token:
            resp, _ = await nuvio_request_with_fallback(
                http,
                "GET",
                "/auth/v1/user",
                api_url=used_base,
                headers={
                    "Authorization": f"Bearer {refreshed_token}",
                    "apikey": NUVIO_PUBLIC_API_KEY,
                },
            )
    if resp.status_code >= 400:
        return _res(False, "invalid", _short_http_error(resp))
    try:
        data = resp.json()
        user = data.get("user") if isinstance(data.get("user"), dict) else data
        uname = str(user.get("username") or user.get("email") or "").strip()
        return _res(True, "verified", f"@{uname}" if uname and "@" not in uname else (uname or "Token valid"))
    except Exception:
        return _res(True, "verified", "Token valid")


async def _verify_mangaupdates(http: httpx.AsyncClient, repo: Repository | None) -> dict[str, Any]:
    token = await _get_setting(repo, "mangaupdates_session_token")
    if token:
        resp = await http.get(
            "https://api.mangaupdates.com/v1/account/profile",
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code >= 400:
            return _res(False, "invalid", _short_http_error(resp))
        try:
            uname = str(resp.json().get("username") or "").strip()
            return _res(True, "verified", f"@{uname}" if uname else "Session valid")
        except Exception:
            return _res(True, "verified", "Session valid")

    user = settings.MANGAUPDATES_USERNAME.strip()
    pwd = settings.MANGAUPDATES_PASSWORD
    if not user and not pwd:
        return _res(False, "unconfigured", "MangaUpdates credentials not set")
    if not user or not pwd:
        return _res(False, "invalid", "Missing username or password")
    resp = await http.put(
        "https://api.mangaupdates.com/v1/account/login",
        json={"username": user, "password": pwd},
    )
    if resp.status_code >= 400:
        return _res(False, "invalid", _short_http_error(resp))
    return _res(True, "verified", f"@{user}")


async def _verify_trakt(http: httpx.AsyncClient, repo: Repository | None) -> dict[str, Any]:
    cid = settings.TRAKT_CLIENT_ID.strip()
    token = await _get_setting(repo, "trakt_access_token")
    if token:
        if not cid:
            return _res(False, "invalid", "TRAKT_CLIENT_ID missing")
        resp = await http.get(
            "https://api.trakt.tv/users/settings",
            headers={
                "Authorization": f"Bearer {token}",
                "trakt-api-version": "2",
                "trakt-api-key": cid,
            },
        )
        if resp.status_code >= 400:
            return _res(False, "invalid", _short_http_error(resp))
        try:
            uname = str(((resp.json().get("user")) or {}).get("username") or "").strip()
            return _res(True, "verified", f"@{uname}" if uname else "OAuth valid")
        except Exception:
            return _res(True, "verified", "OAuth valid")

    if not cid:
        return _res(False, "unconfigured", "Trakt client credentials not set")
    return _res(True, "configured", "Client ID saved — click Connect Account")


async def _verify_mal(http: httpx.AsyncClient, repo: Repository | None) -> dict[str, Any]:
    cid = settings.MAL_CLIENT_ID.strip()
    token = await _get_setting(repo, "mal_access_token")
    if token:
        resp = await http.get(
            "https://api.myanimelist.net/v2/users/@me",
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code >= 400:
            return _res(False, "invalid", _short_http_error(resp))
        try:
            uname = str(resp.json().get("name") or "").strip()
            return _res(True, "verified", f"@{uname}" if uname else "OAuth valid")
        except Exception:
            return _res(True, "verified", "OAuth valid")

    if not cid:
        return _res(False, "unconfigured", "MAL_CLIENT_ID not set")
    return _res(True, "configured", "Client ID saved — click Connect Account")


async def _verify_anilist(http: httpx.AsyncClient, repo: Repository | None) -> dict[str, Any]:
    cid = settings.ANILIST_CLIENT_ID.strip()
    csec = settings.ANILIST_CLIENT_SECRET.strip()
    token = await _get_setting(repo, "anilist_access_token")
    if token:
        resp = await http.post(
            "https://graphql.anilist.co",
            headers={"Authorization": f"Bearer {token}"},
            json={"query": "query { Viewer { id name } }"},
        )
        if resp.status_code >= 400:
            return _res(False, "invalid", _short_http_error(resp))
        try:
            viewer = ((resp.json().get("data")) or {}).get("Viewer") or {}
            uname = str(viewer.get("name") or "").strip()
            if not viewer:
                return _res(False, "invalid", "Unauthorized AniList token")
            return _res(True, "verified", f"@{uname}" if uname else "OAuth valid")
        except Exception:
            return _res(True, "verified", "OAuth valid")

    if not cid and not csec:
        return _res(False, "unconfigured", "AniList client credentials not set")
    if not cid or not csec:
        return _res(False, "invalid", "Missing AniList client ID or secret")
    return _res(True, "configured", "Client ID saved — click Connect Account")


async def _verify_simkl(http: httpx.AsyncClient, repo: Repository | None) -> dict[str, Any]:
    cid = settings.SIMKL_CLIENT_ID.strip()
    csec = settings.SIMKL_CLIENT_SECRET.strip()
    token = await _get_setting(repo, "simkl_access_token")
    if token:
        if not cid:
            return _res(False, "invalid", "SIMKL_CLIENT_ID missing")
        resp = await http.get(
            "https://api.simkl.com/users/settings",
            headers={
                "Authorization": f"Bearer {token}",
                "simkl-api-key": cid,
            },
        )
        if resp.status_code >= 400:
            return _res(False, "invalid", _short_http_error(resp))
        try:
            uname = str(((resp.json().get("user")) or {}).get("name") or "").strip()
            return _res(True, "verified", f"@{uname}" if uname else "OAuth valid")
        except Exception:
            return _res(True, "verified", "OAuth valid")

    if not cid and not csec:
        return _res(False, "unconfigured", "Simkl client credentials not set")
    if not cid or not csec:
        return _res(False, "invalid", "Missing Simkl client ID or secret")
    return _res(True, "configured", "Client ID saved — click Connect Account")


async def _verify_kitsu(http: httpx.AsyncClient, repo: Repository | None) -> dict[str, Any]:
    token = await _get_setting(repo, "kitsu_access_token")
    if token:
        resp = await http.get(
            "https://kitsu.io/api/edge/users",
            params={"filter[self]": "true"},
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.api+json",
            },
        )
        if resp.status_code >= 400:
            return _res(False, "invalid", _short_http_error(resp))
        try:
            users = resp.json().get("data") or []
            if not users:
                return _res(False, "invalid", "Kitsu user not found")
            attrs = users[0].get("attributes") or {}
            uname = str(attrs.get("slug") or attrs.get("name") or "").strip()
            return _res(True, "verified", f"@{uname}" if uname else "OAuth valid")
        except Exception:
            return _res(True, "verified", "OAuth valid")

    if not settings.KITSU_USERNAME.strip():
        return _res(False, "unconfigured", "Kitsu username / token not set")
    return _res(True, "verified", "Username saved (exchange password)")


async def _verify_mangadex(http: httpx.AsyncClient, repo: Repository | None) -> dict[str, Any]:
    cid = settings.MANGADEX_CLIENT_ID.strip()
    token = await _get_setting(repo, "mangadex_access_token")
    if token:
        resp = await http.get(
            "https://api.mangadex.org/user/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code >= 400:
            return _res(False, "invalid", _short_http_error(resp))
        try:
            attrs = (resp.json().get("data") or {}).get("attributes") or {}
            uname = str(attrs.get("username") or "").strip()
            return _res(True, "verified", f"@{uname}" if uname else "OAuth valid")
        except Exception:
            return _res(True, "verified", "OAuth valid")

    if not cid:
        return _res(False, "unconfigured", "MANGADEX_CLIENT_ID not set")
    return _res(True, "configured", "Client ID saved — click Connect Account")


async def verify_service(
    service: str,
    *,
    repo: Repository | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Perform a lightweight read-only credential check for `service`."""
    key = service.strip().lower()
    if key not in VERIFIABLE_SERVICES:
        return _res(False, "invalid", f"Unknown service: {service}")

    if key == "obsidian":
        return _verify_obsidian()

    try:
        async with _client_ctx(client) as http:
            if key == "gemini":
                return await _verify_gemini(http)
            if key == "ollama":
                return await _verify_ollama(http)
            if key == "omniroute":
                return await _verify_omniroute(http)
            if key == "tmdb":
                return await _verify_tmdb(http)
            if key == "igdb":
                return await _verify_igdb(http)
            if key == "metron":
                return await _verify_metron(http)
            if key == "comicvine":
                return await _verify_comicvine(http)
            if key == "telegram":
                return await _verify_telegram(http)
            if key == "hardcover":
                return await _verify_hardcover(http, repo)
            if key == "stremio":
                return await _verify_stremio(http, repo)
            if key == "nuvio":
                return await _verify_nuvio(http, repo)
            if key == "mangaupdates":
                return await _verify_mangaupdates(http, repo)
            if key == "trakt":
                return await _verify_trakt(http, repo)
            if key == "mal":
                return await _verify_mal(http, repo)
            if key == "anilist":
                return await _verify_anilist(http, repo)
            if key == "simkl":
                return await _verify_simkl(http, repo)
            if key == "kitsu":
                return await _verify_kitsu(http, repo)
            if key == "mangadex":
                return await _verify_mangadex(http, repo)
    except httpx.TimeoutException:
        return _res(False, "invalid", "Timed out (8s)")
    except httpx.RequestError as exc:
        return _res(False, "invalid", f"Unreachable ({type(exc).__name__})")
    except Exception as exc:
        logger.debug("Unexpected error verifying %s: %s", key, exc)
        return _res(False, "invalid", str(exc)[:80] or "Verification error")

    return _res(False, "invalid", f"Unsupported service: {service}")


async def verify_all_services(
    *,
    repo: Repository | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, dict[str, Any]]:
    """Verify all supported services concurrently using a shared AsyncClient."""
    async with _client_ctx(client) as http:
        tasks = [verify_service(svc, repo=repo, client=http) for svc in VERIFIABLE_SERVICES]
        results = await asyncio.gather(*tasks)
    return dict(zip(VERIFIABLE_SERVICES, results))
