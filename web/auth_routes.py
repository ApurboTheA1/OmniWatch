from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import base64
import hashlib
import html
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
import httpx

from config import settings, update_env_values
from db.repository import Repository
from sync.nuvio import (
    DEFAULT_NUVIO_API_URL,
    fetch_nuvio_profiles,
    login_nuvio,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

OAUTH_PROVIDERS: tuple[str, ...] = (
    "trakt",
    "mal",
    "anilist",
    "simkl",
    "kitsu",
    "mangadex",
)

TRAKT_AUTH_URL = "https://auth.trakt.tv/oauth/authorize"
TRAKT_TOKEN_URL = "https://auth.trakt.tv/oauth/token"
TRAKT_DEVICE_CODE_URL = "https://auth.trakt.tv/oauth/device/code"
TRAKT_DEVICE_TOKEN_URL = "https://auth.trakt.tv/oauth/device/token"

MAL_AUTH_URL = "https://myanimelist.net/v1/oauth2/authorize"
MAL_TOKEN_URL = "https://myanimelist.net/v1/oauth2/token"

ANILIST_AUTH_URL = "https://anilist.co/api/v2/oauth/authorize"
ANILIST_TOKEN_URL = "https://anilist.co/api/v2/oauth/token"
ANILIST_GRAPHQL_URL = "https://graphql.anilist.co"

SIMKL_AUTH_URL = "https://simkl.com/oauth2/authorize"
SIMKL_TOKEN_URL = "https://api.simkl.com/oauth2/token"

KITSU_AUTH_URL = "https://kitsu.io/api/oauth/authorize"
KITSU_TOKEN_URL = "https://kitsu.io/api/oauth/token"
KITSU_SELF_URL = "https://kitsu.io/api/edge/users?filter[self]=true"

MANGADEX_AUTH_URL = "https://auth.mangadex.org/realms/mangadex/protocol/openid-connect/auth"
MANGADEX_TOKEN_URL = "https://auth.mangadex.org/realms/mangadex/protocol/openid-connect/token"


def _get_repo(request: Request) -> Repository:
    repo = getattr(request.app.state, "repo", None)
    return repo if isinstance(repo, Repository) else Repository()


def _get_env_path(request: Request) -> str:
    return str(getattr(request.app.state, "env_path", ".env"))


def _get_env_example_path(request: Request) -> str:
    return str(getattr(request.app.state, "env_example_path", ".env.example"))


@asynccontextmanager
async def _http_client(request: Request) -> AsyncIterator[httpx.AsyncClient]:
    injected = getattr(request.app.state, "auth_http_client", None)
    if injected is not None:
        yield injected
        return
    async with httpx.AsyncClient(timeout=20.0) as client:
        yield client


def _default_redirect_uri(request: Request, provider: str) -> str:
    try:
        return str(request.url_for("oauth_callback", provider=provider))
    except Exception:
        return f"http://{settings.WEB_HOST}:{settings.WEB_PORT}/auth/{provider}/callback"


def _parse_code_and_state(raw_value: str) -> tuple[str, str]:
    raw = (raw_value or "").strip()
    if not raw:
        return "", ""
    if raw.startswith("http"):
        qs = parse_qs(urlparse(raw).query)
        code = (qs.get("code") or [""])[0].strip()
        state = (qs.get("state") or [""])[0].strip()
        return code, state
    return raw, ""


async def _store_oauth_state(
    repo: Repository,
    provider: str,
    state: str,
    payload: dict[str, str],
) -> None:
    await repo.set_setting(f"oauth_state:{provider}:{state}", json.dumps(payload))
    await repo.set_setting(f"oauth_latest:{provider}", json.dumps(payload))


async def _load_oauth_state(
    repo: Repository,
    provider: str,
    state: str,
) -> dict[str, str]:
    raw = ""
    if state:
        raw = (await repo.get_setting(f"oauth_state:{provider}:{state}", "") or "").strip()
    if not raw:
        raw = (await repo.get_setting(f"oauth_latest:{provider}", "") or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


@router.get("/{provider}/start")
async def oauth_start(
    request: Request,
    provider: str,
    redirect_uri: str = Query(default=""),
    mode: str = Query(default="redirect"),
):
    """Initiate OAuth2 / PKCE authorization flow for a supported provider."""
    key = provider.strip().lower()
    if key not in OAUTH_PROVIDERS:
        return JSONResponse({"error": f"Unknown OAuth provider: {provider}"}, status_code=404)

    repo = _get_repo(request)
    state = secrets.token_urlsafe(16)
    callback_uri = redirect_uri.strip() or _default_redirect_uri(request, key)
    state_payload: dict[str, str] = {"redirect_uri": callback_uri, "state": state}

    auth_url = ""
    if key == "trakt":
        cid = settings.TRAKT_CLIENT_ID.strip()
        if not cid:
            return HTMLResponse(
                '<span class="text-rose-400">Set TRAKT_CLIENT_ID first on Connections.</span>',
                status_code=400,
            )
        verifier = secrets.token_urlsafe(64)[:128]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state_payload["code_verifier"] = verifier
        auth_url = f"{TRAKT_AUTH_URL}?{urlencode({'response_type': 'code', 'client_id': cid, 'redirect_uri': callback_uri, 'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256'})}"
    elif key == "mal":
        cid = settings.MAL_CLIENT_ID.strip()
        if not cid:
            return HTMLResponse(
                '<span class="text-rose-400">Set MAL_CLIENT_ID first on Connections.</span>',
                status_code=400,
            )
        verifier = secrets.token_urlsafe(64)[:128]
        state_payload["code_verifier"] = verifier
        auth_url = f"{MAL_AUTH_URL}?{urlencode({'response_type': 'code', 'client_id': cid, 'code_challenge': verifier, 'code_challenge_method': 'plain', 'state': state, 'redirect_uri': callback_uri})}"
    elif key == "anilist":
        cid = settings.ANILIST_CLIENT_ID.strip()
        if not cid:
            return HTMLResponse(
                '<span class="text-rose-400">Set ANILIST_CLIENT_ID first on Connections.</span>',
                status_code=400,
            )
        auth_url = f"{ANILIST_AUTH_URL}?{urlencode({'client_id': cid, 'redirect_uri': callback_uri, 'response_type': 'code', 'state': state})}"
    elif key == "simkl":
        cid = settings.SIMKL_CLIENT_ID.strip()
        if not cid:
            return HTMLResponse(
                '<span class="text-rose-400">Set SIMKL_CLIENT_ID first on Connections.</span>',
                status_code=400,
            )
        verifier = secrets.token_urlsafe(64)[:128]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state_payload["code_verifier"] = verifier
        auth_url = f"{SIMKL_AUTH_URL}?{urlencode({'response_type': 'code', 'client_id': cid, 'redirect_uri': callback_uri, 'state': state, 'scope': 'media:read media:write', 'code_challenge': challenge, 'code_challenge_method': 'S256'})}"
    elif key == "kitsu":
        params = {"response_type": "code", "redirect_uri": callback_uri, "state": state}
        auth_url = f"{KITSU_AUTH_URL}?{urlencode(params)}"
    elif key == "mangadex":
        cid = settings.MANGADEX_CLIENT_ID.strip()
        if not cid:
            return HTMLResponse(
                '<span class="text-rose-400">Set MANGADEX_CLIENT_ID first on Connections.</span>',
                status_code=400,
            )
        verifier = secrets.token_urlsafe(64)[:128]
        state_payload["code_verifier"] = verifier
        auth_url = f"{MANGADEX_AUTH_URL}?{urlencode({'response_type': 'code', 'client_id': cid, 'redirect_uri': callback_uri, 'state': state, 'code_challenge': verifier, 'code_challenge_method': 'plain'})}"

    await _store_oauth_state(repo, key, state, state_payload)
    if mode == "json":
        return JSONResponse({"provider": key, "auth_url": auth_url, "state": state})
    return RedirectResponse(url=auth_url, status_code=302)


async def _exchange_provider_callback(
    request: Request,
    provider: str,
    *,
    code: str = "",
    state: str = "",
    redirect_uri: str = "",
    username: str = "",
    password: str = "",
    direct_token: str = "",
) -> dict[str, str]:
    key = provider.strip().lower()
    repo = _get_repo(request)
    saved_state = await _load_oauth_state(repo, key, state)
    effective_redirect = redirect_uri.strip() or saved_state.get("redirect_uri") or _default_redirect_uri(request, key)

    async with _http_client(request) as http:
        if key == "trakt":
            cid = settings.TRAKT_CLIENT_ID.strip()
            csec = settings.TRAKT_CLIENT_SECRET.strip()
            if not cid:
                raise ValueError("TRAKT_CLIENT_ID is required.")
            payload = {
                "code": code,
                "client_id": cid,
                "redirect_uri": effective_redirect,
                "grant_type": "authorization_code",
            }
            if saved_state.get("code_verifier"):
                payload["code_verifier"] = saved_state["code_verifier"]
            if csec:
                payload["client_secret"] = csec
            resp = await http.post(
                TRAKT_TOKEN_URL,
                json=payload,
            )
            resp.raise_for_status()
            tokens = resp.json()
            access = str(tokens.get("access_token") or "").strip()
            refresh = str(tokens.get("refresh_token") or "").strip()
            if not access:
                raise ValueError("Trakt did not return an access_token.")
            await repo.set_setting("trakt_access_token", access)
            if refresh:
                await repo.set_setting("trakt_refresh_token", refresh)
            return {"status": "connected", "detail": "Trakt connected"}

        if key == "mal":
            cid = settings.MAL_CLIENT_ID.strip()
            if not cid:
                raise ValueError("MAL_CLIENT_ID is required.")
            verifier = saved_state.get("code_verifier", "")
            if not verifier:
                raise ValueError("Missing PKCE code_verifier. Start OAuth flow again.")
            payload: dict[str, str] = {
                "client_id": cid,
                "code": code,
                "code_verifier": verifier,
                "grant_type": "authorization_code",
                "redirect_uri": effective_redirect,
            }
            if settings.MAL_CLIENT_SECRET.strip():
                payload["client_secret"] = settings.MAL_CLIENT_SECRET.strip()
            resp = await http.post(MAL_TOKEN_URL, data=payload)
            resp.raise_for_status()
            tokens = resp.json()
            access = str(tokens.get("access_token") or "").strip()
            refresh = str(tokens.get("refresh_token") or "").strip()
            if not access:
                raise ValueError("MAL did not return an access_token.")
            await repo.set_setting("mal_access_token", access)
            if refresh:
                await repo.set_setting("mal_refresh_token", refresh)
            return {"status": "connected", "detail": "MyAnimeList connected"}

        if key == "anilist":
            access = direct_token.strip()
            if not access:
                cid = settings.ANILIST_CLIENT_ID.strip()
                csec = settings.ANILIST_CLIENT_SECRET.strip()
                if not cid or not csec:
                    raise ValueError("ANILIST_CLIENT_ID and ANILIST_CLIENT_SECRET are required.")
                resp = await http.post(
                    ANILIST_TOKEN_URL,
                    json={
                        "grant_type": "authorization_code",
                        "client_id": cid,
                        "client_secret": csec,
                        "redirect_uri": effective_redirect,
                        "code": code,
                    },
                )
                resp.raise_for_status()
                access = str(resp.json().get("access_token") or "").strip()
            if not access:
                raise ValueError("AniList did not return an access_token.")
            await repo.set_setting("anilist_access_token", access)
            try:
                v_resp = await http.post(
                    ANILIST_GRAPHQL_URL,
                    headers={"Authorization": f"Bearer {access}"},
                    json={"query": "query { Viewer { id name } }"},
                )
                if v_resp.status_code == 200:
                    viewer = ((v_resp.json().get("data") or {}).get("Viewer")) or {}
                    uname = str(viewer.get("name") or "").strip()
                    if uname:
                        await repo.set_setting("anilist_username", uname)
            except Exception as exc:
                logger.debug("AniList viewer lookup skipped: %s", exc)
            return {"status": "connected", "detail": "AniList connected"}

        if key == "simkl":
            access = direct_token.strip()
            if not access:
                cid = settings.SIMKL_CLIENT_ID.strip()
                csec = settings.SIMKL_CLIENT_SECRET.strip()
                if not cid or not csec:
                    raise ValueError("SIMKL_CLIENT_ID and SIMKL_CLIENT_SECRET are required.")
                simkl_payload: dict[str, str] = {
                    "code": code,
                    "client_id": cid,
                    "client_secret": csec,
                    "redirect_uri": effective_redirect,
                    "grant_type": "authorization_code",
                }
                if saved_state.get("code_verifier"):
                    simkl_payload["code_verifier"] = saved_state["code_verifier"]
                resp = await http.post(
                    SIMKL_TOKEN_URL,
                    json=simkl_payload,
                )
                resp.raise_for_status()
                access = str(resp.json().get("access_token") or "").strip()
            if not access:
                raise ValueError("Simkl did not return an access_token.")
            await repo.set_setting("simkl_access_token", access)
            return {"status": "connected", "detail": "Simkl connected"}

        if key == "kitsu":
            access = direct_token.strip()
            refresh = ""
            if not access:
                if code:
                    resp = await http.post(
                        KITSU_TOKEN_URL,
                        data={
                            "grant_type": "authorization_code",
                            "code": code,
                            "redirect_uri": effective_redirect,
                        },
                    )
                else:
                    user = (username or settings.KITSU_USERNAME).strip()
                    pwd = password
                    if not user or not pwd:
                        raise ValueError("Kitsu username/password or authorization code required.")
                    resp = await http.post(
                        KITSU_TOKEN_URL,
                        data={"grant_type": "password", "username": user, "password": pwd},
                    )
                resp.raise_for_status()
                tokens = resp.json()
                access = str(tokens.get("access_token") or "").strip()
                refresh = str(tokens.get("refresh_token") or "").strip()
            if not access:
                raise ValueError("Kitsu did not return an access_token.")
            await repo.set_setting("kitsu_access_token", access)
            if refresh:
                await repo.set_setting("kitsu_refresh_token", refresh)
            if username.strip():
                update_env_values(
                    {"KITSU_USERNAME": username.strip()},
                    env_path=_get_env_path(request),
                    example_path=_get_env_example_path(request),
                )
            try:
                u_resp = await http.get(
                    KITSU_SELF_URL,
                    headers={
                        "Authorization": f"Bearer {access}",
                        "Accept": "application/vnd.api+json",
                    },
                )
                if u_resp.status_code == 200:
                    users = u_resp.json().get("data") or []
                    if users and users[0].get("id"):
                        await repo.set_setting("kitsu_user_id", str(users[0]["id"]))
            except Exception as exc:
                logger.debug("Kitsu user lookup skipped: %s", exc)
            return {"status": "connected", "detail": "Kitsu connected"}

        if key == "mangadex":
            access = direct_token.strip()
            refresh = ""
            expires_in = 900
            if not access:
                cid = settings.MANGADEX_CLIENT_ID.strip()
                csec = settings.MANGADEX_CLIENT_SECRET.strip()
                if not cid:
                    raise ValueError("MANGADEX_CLIENT_ID is required.")
                form_data: dict[str, str] = {"client_id": cid}
                if csec:
                    form_data["client_secret"] = csec
                if code:
                    form_data.update(
                        {
                            "grant_type": "authorization_code",
                            "code": code,
                            "redirect_uri": effective_redirect,
                        }
                    )
                    if saved_state.get("code_verifier"):
                        form_data["code_verifier"] = saved_state["code_verifier"]
                else:
                    user = (username or settings.MANGADEX_USERNAME).strip()
                    pwd = password or settings.MANGADEX_PASSWORD
                    if not user or not pwd:
                        raise ValueError("MangaDex username/password or authorization code required.")
                    form_data.update(
                        {
                            "grant_type": "password",
                            "username": user,
                            "password": pwd,
                        }
                    )
                resp = await http.post(MANGADEX_TOKEN_URL, data=form_data)
                resp.raise_for_status()
                tokens = resp.json()
                access = str(tokens.get("access_token") or "").strip()
                refresh = str(tokens.get("refresh_token") or "").strip()
                expires_in = int(tokens.get("expires_in") or 900)
            if not access:
                raise ValueError("MangaDex did not return an access_token.")
            await repo.set_setting("mangadex_access_token", access)
            await repo.set_setting("mangadex_token_expires_at", str(int(time.time()) + expires_in))
            if refresh:
                await repo.set_setting("mangadex_refresh_token", refresh)
            if username.strip():
                update_env_values(
                    {"MANGADEX_USERNAME": username.strip()},
                    env_path=_get_env_path(request),
                    example_path=_get_env_example_path(request),
                )
            return {"status": "connected", "detail": "MangaDex connected"}

    raise ValueError(f"Unsupported provider: {provider}")


def _trakt_device_poller(interval: int, message: str) -> str:
    safe_message = html.escape(message)
    return (
        '<div id="trakt-device-poller" '
        'class="mt-2 rounded-lg border border-slate-800 bg-slate-950/70 px-3 py-2 text-xs text-slate-300" '
        'hx-get="/auth/trakt/device/poll" hx-trigger="every '
        f'{interval}s" hx-target="this" hx-swap="outerHTML">'
        f'{safe_message}</div>'
    )


@router.post("/trakt/device/start", response_class=HTMLResponse)
async def trakt_device_start(request: Request) -> HTMLResponse:
    """Request a Trakt device code and display its activation instructions."""
    client_id = settings.TRAKT_CLIENT_ID.strip()
    if not client_id:
        return HTMLResponse(
            '<div id="trakt-device-status" class="text-xs text-rose-300">Set TRAKT_CLIENT_ID first.</div>',
            status_code=400,
        )

    try:
        async with _http_client(request) as http:
            response = await http.post(TRAKT_DEVICE_CODE_URL, json={"client_id": client_id})
            response.raise_for_status()
            payload = response.json()
        device_code = str(payload.get("device_code") or "").strip()
        user_code = str(payload.get("user_code") or "").strip()
        if not device_code or not user_code:
            raise ValueError("Trakt did not return a device_code and user_code.")
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Trakt device authorization could not start: %s", exc)
        return HTMLResponse(
            '<div id="trakt-device-status" class="text-xs text-rose-300">Could not start Trakt device authorization.</div>',
            status_code=502,
        )

    try:
        interval = max(1, int(payload.get("interval") or 5))
    except (TypeError, ValueError):
        interval = 5

    repo = _get_repo(request)
    await repo.set_setting("trakt_device_code", device_code)
    await repo.set_setting("trakt_device_interval", str(interval))

    verification_url = str(payload.get("verification_url") or "https://auth.trakt.tv/activate").strip()
    if urlparse(verification_url).scheme != "https":
        verification_url = "https://auth.trakt.tv/activate"

    content = (
        '<div id="trakt-device-status" class="mt-2 space-y-2 rounded-xl border border-slate-800 bg-slate-950/70 p-3">'
        '<p class="text-xs text-slate-300">Enter this code at '
        f'<a href="{html.escape(verification_url, quote=True)}" target="_blank" rel="noopener noreferrer" '
        'class="font-semibold text-indigo-300 underline">Trakt activation</a>: '
        f'<strong class="font-mono text-white">{html.escape(user_code)}</strong></p>'
        f'{_trakt_device_poller(interval, "Waiting for Trakt authorization...")}'
        '</div>'
    )
    return HTMLResponse(content)


@router.get("/trakt/device/poll", response_class=HTMLResponse)
async def trakt_device_poll(request: Request) -> HTMLResponse:
    """Poll Trakt until the user completes device authorization."""
    repo = _get_repo(request)
    device_code = (await repo.get_setting("trakt_device_code", "") or "").strip()
    if not device_code:
        return HTMLResponse(
            '<div id="trakt-device-poller" class="text-xs text-rose-300">No active Trakt device login.</div>'
        )

    try:
        interval = max(1, int(await repo.get_setting("trakt_device_interval", "5") or "5"))
    except ValueError:
        interval = 5

    payload = {
        "code": device_code,
        "client_id": settings.TRAKT_CLIENT_ID.strip(),
    }
    client_secret = settings.TRAKT_CLIENT_SECRET.strip()
    if client_secret:
        payload["client_secret"] = client_secret

    try:
        async with _http_client(request) as http:
            response = await http.post(TRAKT_DEVICE_TOKEN_URL, json=payload)
    except httpx.HTTPError as exc:
        logger.warning("Trakt device token poll failed: %s", exc)
        return HTMLResponse(
            '<div id="trakt-device-poller" class="text-xs text-rose-300">Could not poll Trakt authorization.</div>'
        )

    if response.status_code == 400:
        return HTMLResponse(_trakt_device_poller(interval, "Waiting for Trakt authorization..."))
    if response.status_code != 200:
        logger.warning("Trakt device token poll returned HTTP %s", response.status_code)
        return HTMLResponse(
            '<div id="trakt-device-poller" class="text-xs text-rose-300">Trakt authorization failed.</div>'
        )

    try:
        tokens = response.json()
        access_token = str(tokens.get("access_token") or "").strip()
        if not access_token:
            raise ValueError("Trakt did not return an access_token.")
    except (ValueError, TypeError) as exc:
        logger.warning("Trakt device token response was invalid: %s", exc)
        return HTMLResponse(
            '<div id="trakt-device-poller" class="text-xs text-rose-300">Trakt returned an invalid token response.</div>'
        )

    await repo.set_setting("trakt_access_token", access_token)
    refresh_token = str(tokens.get("refresh_token") or "").strip()
    if refresh_token:
        await repo.set_setting("trakt_refresh_token", refresh_token)
    await repo.set_setting("trakt_device_code", "")
    return HTMLResponse(
        _trakt_device_poller(interval, "Trakt account connected.")
        + '<span id="verify-badge-trakt" hx-swap-oob="outerHTML" '
        'class="inline-flex items-center gap-1 rounded-full bg-emerald-500/20 px-2.5 py-0.5 text-[11px] font-semibold text-emerald-300">'
        '✓ Verified</span>'
    )


@router.get("/{provider}/callback", name="oauth_callback")
async def oauth_callback_get(
    request: Request,
    provider: str,
    code: str = Query(default=""),
    state: str = Query(default=""),
    redirect_uri: str = Query(default=""),
    error: str = Query(default=""),
    error_description: str = Query(default=""),
):
    """Handle OAuth2 / PKCE redirect callback and persist tokens in SQLite."""
    key = provider.strip().lower()
    if key not in OAUTH_PROVIDERS:
        return JSONResponse({"error": f"Unknown OAuth provider: {provider}"}, status_code=404)
    if error.strip():
        detail = error_description.strip() or error.strip()
        logger.warning("OAuth provider %s returned error: %s (%s)", key, error, detail)
        return RedirectResponse(
            url=f"/connections?{urlencode({'error': f'{key}: {detail}'})}",
            status_code=303,
        )
    if not code.strip():
        return RedirectResponse(url=f"/connections?error={key}_missing_code", status_code=303)

    try:
        await _exchange_provider_callback(
            request,
            key,
            code=code.strip(),
            state=state.strip(),
            redirect_uri=redirect_uri.strip(),
        )
    except Exception as exc:
        logger.warning("OAuth callback failed for %s: %s", key, exc)
        safe_exc = html.escape(str(exc))
        return HTMLResponse(
            f'<div class="p-6 text-sm text-rose-300">OAuth exchange failed for {html.escape(key)}: {safe_exc}</div>',
            status_code=400,
        )
    return RedirectResponse(url=f"/connections?connected={key}", status_code=303)


@router.post("/{provider}/callback", response_class=HTMLResponse)
async def oauth_callback_post(
    request: Request,
    provider: str,
    code_or_url: str = Form(default=""),
    code: str = Form(default=""),
    state: str = Form(default=""),
    redirect_uri: str = Form(default=""),
    username: str = Form(default=""),
    password: str = Form(default=""),
    direct_token: str = Form(default=""),
) -> HTMLResponse:
    """Handle manual redirect-URL / authorization-code paste or credential exchange from /connections."""
    key = provider.strip().lower()
    if key not in OAUTH_PROVIDERS:
        return HTMLResponse('<span class="text-rose-400">Unknown provider.</span>', status_code=404)

    parsed_code, parsed_state = _parse_code_and_state(code_or_url or code)
    final_state = state.strip() or parsed_state

    try:
        res = await _exchange_provider_callback(
            request,
            key,
            code=parsed_code,
            state=final_state,
            redirect_uri=redirect_uri.strip(),
            username=username.strip(),
            password=password,
            direct_token=direct_token.strip(),
        )
    except Exception as exc:
        safe_exc = html.escape(str(exc))
        return HTMLResponse(
            f'<span class="text-xs text-rose-400">{html.escape(key)} auth failed: {safe_exc}</span>',
            status_code=400,
        )

    return HTMLResponse(
        f'<span>{html.escape(res["detail"])}</span>'
        f'<span id="verify-badge-{html.escape(key)}" hx-swap-oob="outerHTML:#verify-badge-{html.escape(key)}" '
        'class="inline-flex items-center gap-1 rounded-full bg-emerald-500/20 px-2.5 py-0.5 text-[11px] font-semibold text-emerald-300">'
        '✓ Verified</span>'
    )


async def perform_nuvio_login(
    request: Request,
    *,
    email: str = "",
    password: str = "",
    access_token: str = "",
    api_url: str = "",
    profile_id: str = "",
) -> tuple[str, str]:
    """Authenticate Nuvio via Supabase /auth/v1/token?grant_type=password or direct token and persist."""
    repo = _get_repo(request)
    env_path = _get_env_path(request)
    example_path = _get_env_example_path(request)

    base_url = (api_url.strip() or settings.NUVIO_API_URL or DEFAULT_NUVIO_API_URL).rstrip("/")
    prof = profile_id.strip() or settings.NUVIO_PROFILE_ID or "default"
    resolved_tok = access_token.strip()
    refresh_tok = ""
    if not resolved_tok:
        if not email.strip() or not password:
            raise ValueError("Email & password required")
        async with _http_client(request) as http:
            resolved_tok, refresh_tok, used_base = await login_nuvio(
                http,
                email=email.strip(),
                password=password,
                api_url=base_url,
            )
            base_url = used_base

    if not resolved_tok:
        raise ValueError("No token returned")

    await repo.set_setting("nuvio_access_token", resolved_tok)
    if refresh_tok:
        await repo.set_setting("nuvio_refresh_token", refresh_tok)
    await repo.set_setting("nuvio_profile_id", prof)
    async with _http_client(request) as http:
        try:
            profiles = await fetch_nuvio_profiles(http, resolved_tok, api_url=base_url)
        except Exception as exc:
            logger.warning("Nuvio profile discovery failed after login: %s", exc)
        else:
            await repo.set_setting("nuvio_profiles_json", json.dumps(profiles))
    update_env_values(
        {
            "NUVIO_API_URL": base_url,
            "NUVIO_API_TOKEN": resolved_tok,
            "NUVIO_PROFILE_ID": prof,
        },
        env_path=env_path,
        example_path=example_path,
    )
    return resolved_tok, prof


@router.post("/nuvio/login", response_class=HTMLResponse)
async def nuvio_login_route(
    request: Request,
    email: str = Form(default=""),
    password: str = Form(default=""),
    access_token: str = Form(default=""),
    api_url: str = Form(default=""),
    profile_id: str = Form(default=""),
) -> HTMLResponse:
    """Direct Supabase login route for Nuvio Cloud Sync."""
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
        headers={"HX-Trigger": json.dumps({"showToast": {"message": "Nuvio connected & synced to .env.", "type": "success"}})},
    )
