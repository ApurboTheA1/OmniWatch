from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
import httpx
import pytest

from ai.schemas import ExtractedItem, ExtractionResult
from config import (
    ALL_TARGETS,
    BROWSER_TARGETS,
    bootstrap_env_file,
    reload_settings,
    settings,
    update_env_values,
)
from db.database import init_db
from db.repository import Repository
from main import create_app
from resolvers import (
    ResolvedMetadata,
    classify_comic_edition,
    get_bridged_ids,
    is_manga_synonym_match,
    persist_bridged_ids,
    reset_comic_rate_limits,
    resolve_comic,
    resolve_jikan,
)
from sync import (
    BrowserManager,
    SyncDispatcher,
    sync_comick_item,
    sync_mangadex_item,
    sync_nuvio_item,
    sync_stremio_item,
)
from sync.nuvio import fetch_nuvio_profiles, login_nuvio
from sync.trakt import refresh_trakt_token
from web.credential_verifier import verify_service


def _json_response(
    payload: object,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return httpx.Response(status_code=status_code, json=payload, headers=headers)


def test_env_bootstrapper_and_live_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    example = tmp_path / ".env.example"
    env_file = tmp_path / ".env"
    example.write_text(
        "GEMINI_API_KEY=\nWATCH_REGION=BD\nNEW_PHASE65_KEY=default_val\n",
        encoding="utf-8",
    )

    # 1. Creates .env from .env.example if missing
    created = bootstrap_env_file(env_path=env_file, example_path=example)
    assert created.exists()
    assert "WATCH_REGION=BD" in env_file.read_text(encoding="utf-8")

    # 2. Appends new keys without overwriting existing values
    env_file.write_text("GEMINI_API_KEY=keep-my-secret\nWATCH_REGION=US\n", encoding="utf-8")
    bootstrap_env_file(env_path=env_file, example_path=example)
    text = env_file.read_text(encoding="utf-8")
    assert "GEMINI_API_KEY=keep-my-secret" in text
    assert "WATCH_REGION=US" in text
    assert "NEW_PHASE65_KEY=default_val" in text

    # 3. update_env_values + reload_settings updates active settings in place
    orig_region = settings.WATCH_REGION
    orig_gemini = settings.GEMINI_API_KEY
    try:
        monkeypatch.delenv("WATCH_REGION", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        update_env_values(
            {"GEMINI_API_KEY": "hot-reloaded-key", "WATCH_REGION": "JP"},
            env_path=env_file,
            example_path=example,
        )
        assert settings.GEMINI_API_KEY == "hot-reloaded-key"
        assert settings.WATCH_REGION == "JP"
    finally:
        monkeypatch.setattr(settings, "WATCH_REGION", orig_region)
        monkeypatch.setattr(settings, "GEMINI_API_KEY", orig_gemini)
        reload_settings(env_path=tmp_path / "nonexistent.env")


def test_connections_hub_env_cookies_direct_logins_oauth_and_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = str(tmp_path / "conn_hub.db")
    env_path = tmp_path / ".env"
    example_path = Path(".env.example")
    cookies_path = tmp_path / "cookies.txt"
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    orig_cookies = settings.COOKIES_FILE
    orig_sessions = settings.SESSIONS_DIR
    orig_gemini = settings.GEMINI_API_KEY
    orig_trakt_id = settings.TRAKT_CLIENT_ID
    orig_trakt_sec = settings.TRAKT_CLIENT_SECRET
    orig_mal_id = settings.MAL_CLIENT_ID
    orig_anilist_id = settings.ANILIST_CLIENT_ID
    orig_anilist_sec = settings.ANILIST_CLIENT_SECRET
    orig_simkl_id = settings.SIMKL_CLIENT_ID
    orig_simkl_sec = settings.SIMKL_CLIENT_SECRET
    orig_md_id = settings.MANGADEX_CLIENT_ID

    import os
    orig_environ = dict(os.environ)

    monkeypatch.setattr(settings, "COOKIES_FILE", str(cookies_path))
    monkeypatch.setattr(settings, "SESSIONS_DIR", str(sessions_dir))
    monkeypatch.setattr(settings, "NUVIO_API_URL", "https://api.nuvio.tv")

    oauth_calls: list[tuple[str, str]] = []
    device_poll_calls = [0]

    def auth_handler(request: httpx.Request) -> httpx.Response:
        oauth_calls.append((request.url.host, request.url.path))
        host = request.url.host
        path = request.url.path
        if host == "api.strem.io" and path == "/api/login":
            return _json_response({"result": {"authKey": "stremio-live-key-99"}})
        if host == "api.nuvio.tv" and path == "/auth/v1/token":
            assert request.headers.get("apikey") == "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"
            assert request.headers.get("content-type") == "application/json"
            if request.url.params.get("grant_type") == "password":
                return _json_response(
                    {"access_token": "nuvio-supa-tok-88", "refresh_token": "nuvio-refresh-88"}
                )
            if request.url.params.get("grant_type") == "refresh_token":
                return _json_response(
                    {"access_token": "nuvio-supa-tok-89", "refresh_token": "nuvio-refresh-89"}
                )
        if host == "api.nuvio.tv" and path == "/rest/v1/rpc/sync_pull_profiles":
            assert request.headers.get("authorization") == "Bearer nuvio-supa-tok-88"
            assert json.loads(request.content) == {}
            return _json_response(
                [
                    {"profile_index": 1, "name": "Main"},
                    {"profile_index": 2, "name": "Kids"},
                    {"profile_index": 8, "name": "Ignored"},
                ]
            )
        if host == "api.mangaupdates.com" and path == "/v1/account/login":
            return _json_response({"context": {"session_token": "mu-sess-77"}})
        if host == "auth.trakt.tv" and path == "/oauth/device/code":
            payload = json.loads(request.content)
            assert payload == {"client_id": "trakt-cid"}
            return _json_response(
                {
                    "device_code": "trakt-device-secret",
                    "user_code": "ABCD1234",
                    "verification_url": "https://auth.trakt.tv/activate",
                    "interval": 1,
                }
            )
        if host == "auth.trakt.tv" and path == "/oauth/device/token":
            payload = json.loads(request.content)
            assert payload == {"code": "trakt-device-secret", "client_id": "trakt-cid"}
            device_poll_calls[0] += 1
            if device_poll_calls[0] == 1:
                return _json_response({"error": "authorization_pending"}, status_code=400)
            return _json_response(
                {"access_token": "trakt-device-access", "refresh_token": "trakt-device-refresh"}
            )
        if host == "auth.trakt.tv" and path == "/oauth/token":
            trakt_payload = json.loads(request.content)
            assert "client_secret" not in trakt_payload
            assert trakt_payload["code_verifier"]
            return _json_response({"access_token": "trakt-acc", "refresh_token": "trakt-ref"})
        if host == "api.trakt.tv" and path == "/users/settings":
            return _json_response({"user": {"username": "pkce-user"}})
        if host == "myanimelist.net" and path == "/v1/oauth2/token":
            body = request.content.decode("utf-8")
            assert "code_verifier=" in body
            return _json_response({"access_token": "mal-acc", "refresh_token": "mal-ref"})
        if host == "anilist.co" and path == "/api/v2/oauth/token":
            return _json_response({"access_token": "anilist-acc"})
        if host == "graphql.anilist.co":
            return _json_response({"data": {"Viewer": {"id": 1, "name": "otaku_tester"}}})
        if host == "api.simkl.com" and path == "/oauth2/token":
            return _json_response({"access_token": "simkl-acc"})
        if host == "kitsu.io" and path == "/api/oauth/token":
            return _json_response({"access_token": "kitsu-acc", "refresh_token": "kitsu-ref"})
        if host == "kitsu.io" and path == "/api/edge/users":
            return _json_response({"data": [{"id": "42"}]})
        if host == "auth.mangadex.org" and path.endswith("/token"):
            return _json_response(
                {"access_token": "md-acc", "refresh_token": "md-ref", "expires_in": 900}
            )
        return _json_response({}, status_code=404)

    app = create_app(db_path=db_path, env_path=env_path, env_example_path=example_path)
    app.state.auth_http_client = httpx.AsyncClient(transport=httpx.MockTransport(auth_handler))
    app.state.verify_http_client = app.state.auth_http_client

    spawned_apps: list[str] = []

    class _FakeProc:
        returncode: int | None = None

    async def fake_spawner(app_name: str) -> _FakeProc:
        spawned_apps.append(app_name)
        return _FakeProc()

    app.state.login_spawner = fake_spawner

    try:
        with TestClient(app) as client:
            # Startup bootstrapped .env from .env.example
            assert env_path.exists()

            # Navbar & Connections page render
            home = client.get("/")
            assert home.status_code == 200
            assert 'href="/connections"' in home.text

            conn = client.get("/connections")
            assert conn.status_code == 200
            assert "Connections &amp; Setup Hub" in conn.text
            assert "Quick Start Guide (2 Steps to Begin)" in conn.text
            assert "How to get this (30 sec)" in conn.text
            assert "Open Site ↗" in conn.text
            assert "Open Nuvio ↗" in conn.text
            assert "Advanced (Custom API URL / Direct Bearer Token)" in conn.text
            assert "Trakt Client Secret (optional for PKCE apps)" in conn.text
            assert "Connect via Device Code" in conn.text
            assert "Nuvio API URL" in conn.text
            assert "Profile Slot" in conn.text
            assert "Nuvio Account Email" in conn.text
            assert "Direct Bearer Token" in conn.text
            assert "visibilitychange" in conn.text
            assert "htmx.ajax('POST', '/connections/verify/' + provider" in conn.text
            assert "1 = Reading List" in conn.text
            assert "Target Shelf" in conn.text
            assert "http://127.0.0.1:8000/auth/trakt/callback" in conn.text
            assert "http://127.0.0.1:8000/auth/mal/callback" in conn.text
            assert "http://127.0.0.1:8000/auth/anilist/callback" in conn.text
            assert "http://127.0.0.1:8000/auth/simkl/callback" in conn.text
            assert 'id="oauth-code-kitsu"' not in conn.text
            assert 'id="oauth-code-mangadex"' not in conn.text
            assert "GEMINI_API_KEY" in conn.text
            assert "OBSIDIAN_SUBFOLDER_COMIC" in conn.text
            for bt in BROWSER_TARGETS:
                assert bt in conn.text

            # Save Core AI, Scraping paths & OAuth client IDs -> updates .env & settings in place
            env_resp = client.post(
                "/connections/env",
                data={
                    "GEMINI_API_KEY": "gem-ui-secret",
                    "COOKIES_FILE": str(cookies_path),
                    "SESSIONS_DIR": str(sessions_dir),
                    "OBSIDIAN_SUBFOLDER_COMIC": "ComicsVault",
                    "TRAKT_CLIENT_ID": "trakt-cid",
                    "TRAKT_CLIENT_SECRET": "",
                    "MAL_CLIENT_ID": "mal-cid",
                    "ANILIST_CLIENT_ID": "ani-cid",
                    "ANILIST_CLIENT_SECRET": "ani-csec",
                    "SIMKL_CLIENT_ID": "simkl-cid",
                    "SIMKL_CLIENT_SECRET": "simkl-csec",
                    "MANGADEX_CLIENT_ID": "md-cid",
                },
            )
            assert env_resp.status_code == 200
            assert settings.GEMINI_API_KEY == "gem-ui-secret"
            assert settings.OBSIDIAN_SUBFOLDER_COMIC == "ComicsVault"
            assert "GEMINI_API_KEY=gem-ui-secret" in env_path.read_text(encoding="utf-8")
            trakt_configured = client.post("/connections/verify/trakt")
            assert trakt_configured.status_code == 200
            assert "Client ID saved — click Connect Account" in trakt_configured.text
            assert "✓ Verified" not in trakt_configured.text

            # Device login polls while pending, then stores tokens and swaps the badge.
            device_start = client.post("/auth/trakt/device/start")
            assert device_start.status_code == 200
            assert "ABCD1234" in device_start.text
            assert 'href="https://auth.trakt.tv/activate"' in device_start.text
            assert 'hx-trigger="every 1s"' in device_start.text
            pending_poll = client.get("/auth/trakt/device/poll")
            assert pending_poll.status_code == 200
            assert "Waiting for Trakt authorization..." in pending_poll.text
            assert 'hx-trigger="every 1s"' in pending_poll.text
            completed_poll = client.get("/auth/trakt/device/poll")
            assert completed_poll.status_code == 200
            assert "Trakt account connected." in completed_poll.text
            assert 'id="verify-badge-trakt" hx-swap-oob="outerHTML"' in completed_poll.text
            assert "✓ Verified" in completed_poll.text
            assert asyncio.run(app.state.repo.get_setting("trakt_access_token")) == "trakt-device-access"
            assert asyncio.run(app.state.repo.get_setting("trakt_refresh_token")) == "trakt-device-refresh"

            # cookies.txt upload/paste
            ck_resp = client.post(
                "/connections/cookies",
                data={"cookies_text": "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tFALSE\t0\ta\tb\n"},
            )
            assert ck_resp.status_code == 200
            assert cookies_path.exists()
            assert ".example.com" in cookies_path.read_text(encoding="utf-8")

            # Direct credential-to-token logins (Stremio, Nuvio, MangaUpdates)
            st = client.post(
                "/connections/login/stremio",
                data={"email": "user@example.com", "password": "pw"},
            )
            assert st.status_code == 200
            assert "Connected" in st.text

            nv = client.post(
                "/connections/login/nuvio",
                data={"email": "user@example.com", "password": "pw", "profile_id": "living-room"},
            )
            assert nv.status_code == 200
            assert "Connected" in nv.text
            assert "NUVIO_API_TOKEN=nuvio-supa-tok-88" in env_path.read_text(encoding="utf-8")
            conn = client.get("/connections")
            assert "2 — Kids" in conn.text

            mu = client.post(
                "/connections/login/mangaupdates",
                data={"username": "mu_user", "password": "pw", "list_id": "2"},
            )
            assert mu.status_code == 200
            assert "Connected" in mu.text

            # OAuth2 / PKCE start + callback routes for all 6 providers
            for prov in ("trakt", "mal", "anilist", "simkl", "kitsu", "mangadex"):
                start = client.get(f"/auth/{prov}/start", follow_redirects=False)
                assert start.status_code == 302
                loc = start.headers["location"]
                assert "state=" in loc
                if prov in {"mal", "mangadex"}:
                    assert "code_challenge=" in loc
                if prov == "trakt":
                    assert urlparse(loc).netloc == "auth.trakt.tv"
                    assert "code_challenge_method=S256" in loc
                    query = parse_qs(urlparse(loc).query)
                    stored_state = asyncio.run(
                        app.state.repo.get_setting(
                            f"oauth_state:trakt:{query['state'][0]}",
                            "",
                        )
                    )
                    verifier = json.loads(stored_state)["code_verifier"]
                    expected_challenge = (
                        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                        .rstrip(b"=")
                        .decode()
                    )
                    assert query["code_challenge"] == [expected_challenge]

                cb = client.post(
                    f"/auth/{prov}/callback",
                    data={"code_or_url": f"http://127.0.0.1:8000/auth/{prov}/callback?code=authcode-{prov}"},
                )
                assert cb.status_code == 200
                assert "connected" in cb.text.lower()
                assert f'hx-swap-oob="outerHTML:#verify-badge-{prov}"' in cb.text

            trakt_verify = client.post("/connections/verify/trakt")
            assert trakt_verify.status_code == 200
            assert "✓ Verified" in trakt_verify.text

            async def _verify_tokens() -> None:
                repo = app.state.repo
                assert await repo.get_setting("stremio_auth_key") == "stremio-live-key-99"
                assert await repo.get_setting("nuvio_access_token") == "nuvio-supa-tok-88"
                assert await repo.get_setting("nuvio_refresh_token") == "nuvio-refresh-88"
                assert json.loads(await repo.get_setting("nuvio_profiles_json", "[]")) == [
                    {"profile_index": 1, "name": "Main"},
                    {"profile_index": 2, "name": "Kids"},
                ]
                assert await repo.get_setting("nuvio_profile_id") == "living-room"
                assert await repo.get_setting("mangaupdates_session_token") == "mu-sess-77"
                assert await repo.get_setting("trakt_access_token") == "trakt-acc"
                assert await repo.get_setting("mal_access_token") == "mal-acc"
                assert await repo.get_setting("anilist_access_token") == "anilist-acc"
                assert await repo.get_setting("anilist_username") == "otaku_tester"
                assert await repo.get_setting("simkl_access_token") == "simkl-acc"
                assert await repo.get_setting("kitsu_access_token") == "kitsu-acc"
                assert await repo.get_setting("mangadex_access_token") == "md-acc"
                assert await repo.get_setting("mangadex_refresh_token") == "md-ref"

            asyncio.run(_verify_tokens())

            # Browser login spawn & auto-refresh to Session Active
            login_resp = client.post("/connections/browser/comick/login")
            assert login_resp.status_code == 200
            assert spawned_apps == ["comick"]
            assert "hx-trigger" in login_resp.text

            (sessions_dir / "comick_state.json").write_text(
                json.dumps(
                    {
                        "cookies": [
                            {
                                "name": "better-auth.session_token",
                                "value": "comick-tok",
                                "domain": ".comick.dev",
                                "path": "/",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            status_resp = client.get("/connections/browser/comick/status")
            assert status_resp.status_code == 200
            assert "Session Active" in status_resp.text
            assert 'hx-trigger="every 2s"' not in status_resp.text
    finally:
        asyncio.run(app.state.auth_http_client.aclose())
        os.environ.clear()
        os.environ.update(orig_environ)
        reload_settings(env_path=tmp_path / "nonexistent.env")
        monkeypatch.setattr(settings, "COOKIES_FILE", orig_cookies)
        monkeypatch.setattr(settings, "SESSIONS_DIR", orig_sessions)
        monkeypatch.setattr(settings, "GEMINI_API_KEY", orig_gemini)
        monkeypatch.setattr(settings, "TRAKT_CLIENT_ID", orig_trakt_id)
        monkeypatch.setattr(settings, "TRAKT_CLIENT_SECRET", orig_trakt_sec)
        monkeypatch.setattr(settings, "MAL_CLIENT_ID", orig_mal_id)
        monkeypatch.setattr(settings, "ANILIST_CLIENT_ID", orig_anilist_id)
        monkeypatch.setattr(settings, "ANILIST_CLIENT_SECRET", orig_anilist_sec)
        monkeypatch.setattr(settings, "SIMKL_CLIENT_ID", orig_simkl_id)
        monkeypatch.setattr(settings, "SIMKL_CLIENT_SECRET", orig_simkl_sec)
        monkeypatch.setattr(settings, "MANGADEX_CLIENT_ID", orig_md_id)


@pytest.mark.asyncio
async def test_trakt_token_refresh_without_client_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "TRAKT_CLIENT_ID", "trakt-pkce-client")
    monkeypatch.setattr(settings, "TRAKT_CLIENT_SECRET", "")
    await init_db(str(tmp_path / "trakt_pkce.db"))
    repo = Repository(str(tmp_path / "trakt_pkce.db"))
    await repo.set_setting("trakt_refresh_token", "trakt-refresh")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/oauth/token"
        payload = json.loads(request.content)
        assert payload["client_id"] == "trakt-pkce-client"
        assert payload["refresh_token"] == "trakt-refresh"
        assert "client_secret" not in payload
        return _json_response({"access_token": "trakt-new-access", "refresh_token": "trakt-new-refresh"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await refresh_trakt_token(repo, client=client) == "trakt-new-access"
    assert await repo.get_setting("trakt_access_token") == "trakt-new-access"
    assert await repo.get_setting("trakt_refresh_token") == "trakt-new-refresh"


@pytest.mark.asyncio
async def test_nuvio_v13_refresh_profiles_and_login_error_parsing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "NUVIO_API_URL", "https://api.nuvio.tv")
    db_path = str(tmp_path / "nuvio_refresh.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["nuvio"])
    await repo.set_setting("nuvio_access_token", "expired-sync")
    await repo.set_setting("nuvio_refresh_token", "refresh-sync")

    env_updates: list[dict[str, str]] = []
    monkeypatch.setattr("sync.nuvio.update_env_values", lambda updates: env_updates.append(updates))
    refresh_tokens = {
        "refresh-sync": ("fresh-sync", "rotated-sync"),
        "refresh-verify": ("fresh-verify", "rotated-verify"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "api.nuvio.tv" and path == "/auth/v1/token":
            assert request.url.params.get("grant_type") == "refresh_token"
            assert request.headers.get("apikey") == "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"
            body = json.loads(request.content)
            assert body["refresh_token"] in refresh_tokens
            access, rotated = refresh_tokens[body["refresh_token"]]
            return _json_response({"access_token": access, "refresh_token": rotated})
        if host == "api.nuvio.tv" and path == "/rest/v1/rpc/sync_push_library_items":
            token = request.headers.get("authorization")
            if token == "Bearer expired-sync":
                return _json_response({"message": "expired"}, status_code=401)
            assert token == "Bearer fresh-sync"
            return _json_response({"ok": True})
        if host == "api.nuvio.tv" and path == "/auth/v1/user":
            token = request.headers.get("authorization")
            if token == "Bearer expired-verify":
                return _json_response({"message": "expired"}, status_code=401)
            assert token == "Bearer fresh-verify"
            return _json_response({"id": "nu-1", "email": "reader@nuvio.tv"})
        if host == "api.nuvio.tv" and path == "/rest/v1/rpc/sync_pull_profiles":
            assert request.headers.get("authorization") == "Bearer profile-token"
            assert json.loads(request.content) == {}
            return _json_response(
                [
                    {"profile_index": 1, "name": "Main"},
                    {"profile_index": 6, "name": "Travel"},
                    {"profile_index": 7, "name": "Invalid"},
                ]
            )
        return _json_response({"error": "unexpected"}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        synced = await sync_nuvio_item(
            {
                "title": "Nuvio Item",
                "media_type": "movie",
                "external_ids": {"imdb_id": "tt101010"},
            },
            repo=repo,
            client=client,
        )
        assert synced.status == "synced"
        assert await repo.get_setting("nuvio_access_token") == "fresh-sync"
        assert await repo.get_setting("nuvio_refresh_token") == "rotated-sync"
        assert env_updates[-1] == {"NUVIO_API_TOKEN": "fresh-sync"}

        assert await fetch_nuvio_profiles(
            client,
            "profile-token",
            api_url="https://api.nuvio.tv",
        ) == [
            {"profile_index": 1, "name": "Main"},
            {"profile_index": 6, "name": "Travel"},
        ]

        await repo.set_setting("nuvio_access_token", "expired-verify")
        await repo.set_setting("nuvio_refresh_token", "refresh-verify")
        result = await verify_service("nuvio", repo=repo, client=client)
        assert result["status"] == "verified"
        assert result["detail"] == "reader@nuvio.tv"
        assert await repo.get_setting("nuvio_access_token") == "fresh-verify"
        assert await repo.get_setting("nuvio_refresh_token") == "rotated-verify"
        assert env_updates[-1] == {"NUVIO_API_TOKEN": "fresh-verify"}

    def bad_login_handler(request: httpx.Request) -> httpx.Response:
        return _json_response({"error_description": "Invalid login credentials"}, status_code=400)

    with pytest.raises(ValueError, match="Nuvio login failed: Invalid login credentials"):
        async with httpx.AsyncClient(transport=httpx.MockTransport(bad_login_handler)) as client:
            await login_nuvio(
                client,
                email="wrong@example.com",
                password="bad",
                api_url="https://api.nuvio.tv",
            )


@pytest.mark.asyncio
async def test_id_bridge_tmdb_to_imdb_nuvio_incremental_and_stremio_catalog_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-test-key")
    monkeypatch.setattr(settings, "NUVIO_API_URL", "https://api.nuvio.tv")
    monkeypatch.setattr(settings, "NUVIO_PROFILE_ID", "3")
    db_path = str(tmp_path / "id_bridge.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["stremio", "nuvio"])
    await repo.set_setting("stremio_auth_key", "st-key")
    await repo.set_setting("nuvio_access_token", "nv-tok")

    # Persist cross-platform IDs directly into media_items via id_bridge
    saved_ids = await persist_bridged_ids(
        repo,
        {"tmdb_id": 693134, "mu_series_id": 151801, "isbn13": "9781779501127"},
        title="Dune: Part Two",
        media_type="movie",
        year=2024,
    )
    assert saved_ids["mangaupdates_id"] == 151801
    assert saved_ids["isbn_13"] == "9781779501127"

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT tmdb_id, mu_series_id, isbn13 FROM media_items WHERE title = 'Dune: Part Two'"
        ).fetchone()
        assert row == (693134, 151801, "9781779501127")

    ledger_item = await repo.upsert_ledger_item(
        title="Inception",
        media_type="movie",
        year=2010,
        poster_url="https://image.tmdb.org/t/p/w500/inception.jpg",
        external_ids={"tmdb_id": 27205, "genres": ["Sci-Fi", "Action"]},
        creator="@nolan_fan",
        hook="Mind-bending dream heist.",
    )

    seen_requests: list[tuple[str, str, dict[str, Any], dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        seen_requests.append((request.url.host, request.url.path, body, dict(request.headers)))
        if request.url.host == "api.themoviedb.org" and request.url.path == "/3/movie/27205/external_ids":
            return _json_response({"imdb_id": "tt1375666"})
        if request.url.host == "api.strem.io" and request.url.path == "/api/datastorePut":
            assert body["changes"][0]["_id"] == "tt1375666"
            return _json_response({"result": {"success": True}})
        if request.url.host == "api.nuvio.tv" and request.url.path == "/rest/v1/rpc/sync_push_library_items":
            assert request.headers.get("apikey") == "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"
            assert body["p_profile_id"] == 3
            assert body["p_items"][0]["content_id"] == "tt1375666"
            assert request.headers.get("x-nuvio-profile") == "3"
            return _json_response({"ok": True})
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        st_res = await sync_stremio_item(ledger_item, repo=repo, client=client)
        # Second target (nuvio) should reuse persisted imdb_id without calling TMDB external_ids again!
        nv_res = await sync_nuvio_item(ledger_item, repo=repo, client=client)

    assert st_res.status == "synced"
    assert nv_res.status == "synced"
    tmdb_calls = [r for r in seen_requests if r[0] == "api.themoviedb.org"]
    assert len(tmdb_calls) == 1

    bridged_after = await get_bridged_ids(repo, ledger_id=ledger_item["id"])
    assert bridged_after["imdb_id"] == "tt1375666"

    # Verify Stremio catalog endpoint description includes year, genres, creator, hook, poster
    app = create_app(db_path=db_path)
    with TestClient(app) as web_client:
        cat = web_client.get("/stremio/catalog/movie/omniwatch-movies.json")
        assert cat.status_code == 200
        meta = cat.json()["metas"][0]
        assert meta["id"] == "tt1375666"
        assert meta["poster"] == "https://image.tmdb.org/t/p/w500/inception.jpg"
        assert meta["releaseInfo"] == "2010"
        assert meta["genres"] == ["Sci-Fi", "Action"]
        assert "2010" in meta["description"]
        assert "Sci-Fi, Action" in meta["description"]
        assert "@nolan_fan" in meta["description"]
        assert "Mind-bending dream heist." in meta["description"]


@pytest.mark.asyncio
async def test_manga_synonym_matcher_and_mangadex_token_rotation(tmp_path: Path) -> None:
    assert is_manga_synonym_match(
        "Sōsō no Frieren",
        ["Sousou no Frieren", "Frieren: Beyond Journey's End"],
    )
    assert is_manga_synonym_match("Kimi no Na wa.", "Your Name.") is False
    assert is_manga_synonym_match("Shingeki no Kyojin", ["Attack on Titan", "Shingeki no Kyojin"])

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / "comick_state.json").write_text('{"cookies": []}', encoding="utf-8")

    db_path = str(tmp_path / "manga_upgrades.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["mangadex", "comick"])

    # Store expired MangaDex access token + valid refresh token to verify proactive rotation
    monkeypatch_client_id = "md-client"
    from config import settings as cfg

    orig_md_cid = cfg.MANGADEX_CLIENT_ID
    cfg.MANGADEX_CLIENT_ID = monkeypatch_client_id
    try:
        await repo.set_setting("mangadex_access_token", "expired-tok")
        await repo.set_setting("mangadex_refresh_token", "refresh-tok-1")
        await repo.set_setting("mangadex_token_expires_at", str(int(time.time()) - 100))

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.jikan.moe" and request.url.path == "/v4/manga":
                return _json_response(
                    {
                        "data": [
                            {
                                "mal_id": 999,
                                "title": "Wrong Spin-off",
                                "members": 500000,
                            },
                            {
                                "mal_id": 126287,
                                "title": "Sousou no Frieren",
                                "title_english": "Frieren: Beyond Journey's End",
                                "title_synonyms": ["Sōsō no Frieren"],
                                "members": 120000,
                            },
                        ]
                    }
                )
            if request.url.host == "auth.mangadex.org" and request.url.path.endswith("/token"):
                assert "refresh_token=refresh-tok-1" in request.content.decode("utf-8")
                return _json_response(
                    {
                        "access_token": "rotated-tok-2",
                        "refresh_token": "refresh-tok-2",
                        "expires_in": 900,
                    }
                )
            if request.url.host == "api.mangadex.org" and request.url.path == "/manga":
                return _json_response(
                    {
                        "data": [
                            {
                                "id": "wrong-uuid",
                                "attributes": {"title": {"en": "Frieren Anthology"}},
                            },
                            {
                                "id": "b0b721ff-c388-4486-aa0f-c2b0bb321512",
                                "attributes": {
                                    "title": {"ja-ro": "Sousou no Frieren"},
                                    "altTitles": [{"en": "Frieren: Beyond Journey's End"}],
                                },
                            },
                        ]
                    }
                )
            if request.url.host == "api.mangadex.org" and request.url.path.endswith("/status"):
                assert request.headers.get("Authorization") == "Bearer rotated-tok-2"
                assert "b0b721ff-c388-4486-aa0f-c2b0bb321512" in request.url.path
                return _json_response({"result": "ok"})
            return _json_response({}, status_code=404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            jikan_res = await resolve_jikan(
                "Frieren: Beyond Journey's End",
                media_type="manga",
                client=client,
            )
            assert jikan_res is not None
            assert jikan_res.external_ids["mal_id"] == 126287
            assert "Sousou no Frieren" in jikan_res.alternate_titles

            md_res = await sync_mangadex_item(
                {
                    "title": "Frieren: Beyond Journey's End",
                    "media_type": "manga",
                    "alternate_titles": ["Sousou no Frieren"],
                    "external_ids": {},
                },
                repo=repo,
                client=client,
            )
        assert md_res.status == "synced"
        assert md_res.extra["mangadex_id"] == "b0b721ff-c388-4486-aa0f-c2b0bb321512"
        assert await repo.get_setting("mangadex_access_token") == "rotated-tok-2"
        assert await repo.get_setting("mangadex_refresh_token") == "refresh-tok-2"
    finally:
        cfg.MANGADEX_CLIENT_ID = orig_md_cid


@pytest.mark.asyncio
async def test_comic_edition_detection_cross_sync_gating_and_rate_limit_backoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_comic_rate_limits()
    assert classify_comic_edition("Absolute Batman #1") == "single_issue"
    assert classify_comic_edition("Saga") == "series"
    assert classify_comic_edition("Saga Compendium One", external_ids={"isbn13": "9781534313460"}) == "collected_edition"
    assert classify_comic_edition("Watchmen", external_ids={"isbn_13": "9781779501127"}) == "collected_edition"

    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    cv_attempts = 0
    metron_attempts = 0

    def rate_handler(request: httpx.Request) -> httpx.Response:
        nonlocal cv_attempts, metron_attempts
        if request.url.host == "metron.cloud" and request.url.path == "/api/series/":
            metron_attempts += 1
            if metron_attempts == 1:
                return _json_response(
                    {"detail": "burst"},
                    status_code=429,
                    headers={"X-RateLimit-Burst-Remaining": "0", "X-RateLimit-Burst-Reset": "2"},
                )
            return _json_response({"results": []})
        if request.url.host == "comicvine.gamespot.com" and request.url.path == "/api/search/":
            cv_attempts += 1
            if cv_attempts < 3:
                return _json_response(
                    {"error": "rate limit"},
                    status_code=429,
                    headers={"Retry-After": "1"} if cv_attempts == 1 else {},
                )
            return _json_response(
                {
                    "results": [
                        {
                            "id": 43825,
                            "name": "Saga Vol. 1 TPB",
                            "start_year": "2012",
                            "isbn": "9781607066019",
                            "publisher": {"name": "Image Comics"},
                        }
                    ]
                }
            )
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(rate_handler)) as client:
        res = await resolve_comic(
            "Saga Vol. 1 TPB",
            comicvine_api_key="cv-key",
            client=client,
        )
    assert res is not None
    assert res.edition_type == "collected_edition"
    assert res.external_ids["isbn13"] == "9781607066019"
    assert metron_attempts == 2
    assert cv_attempts == 3
    assert sleep_delays == [2.0, 1.0, 2.0]

    # Verify dispatcher only cross-syncs collected_edition comics with isbn13 to book trackers
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / "leagueofcomicgeeks_state.json").write_text('{"cookies": []}', encoding="utf-8")
    monkeypatch.setattr(settings, "HARDCOVER_API_TOKEN", "hc-tok")

    db_path = str(tmp_path / "comic_gating.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["leagueofcomicgeeks", "hardcover"])

    class _FakeLoc:
        @property
        def first(self) -> _FakeLoc:
            return self

        async def count(self) -> int:
            return 1

        async def click(self, timeout: int = 5000) -> None:
            _ = timeout

    class _FakePg:
        url = "https://leagueofcomicgeeks.com/comic/1/test"

        async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
            _ = url, wait_until

        async def wait_for_load_state(self, state: str = "domcontentloaded") -> None:
            _ = state

        async def title(self) -> str:
            return "Comic"

        def locator(self, selector: str) -> _FakeLoc:
            _ = selector
            return _FakeLoc()

        async def close(self) -> None:
            pass

    class _FakeCtx:
        async def new_page(self) -> _FakePg:
            return _FakePg()

        async def close(self) -> None:
            pass

    class _FakeBr:
        def is_connected(self) -> bool:
            return True

        async def new_context(self, **kwargs: Any) -> _FakeCtx:
            _ = kwargs
            return _FakeCtx()

        async def close(self) -> None:
            pass

    async def _br_factory() -> _FakeBr:
        return _FakeBr()

    mgr = BrowserManager(sessions_dir=sessions_dir, browser_factory=_br_factory)

    def hc_handler(request: httpx.Request) -> httpx.Response:
        q = json.loads(request.content.decode("utf-8"))["query"]
        if "search(" in q:
            return _json_response({"data": {"search": {"results": {"hits": [{"document": {"id": 10}}]}}}})
        if "insert_user_book" in q:
            return _json_response({"data": {"insert_user_book": {"id": 20, "error": None}}})
        if "lists {" in q:
            return _json_response({"data": {"me": {"id": 1, "lists": [{"id": 7, "name": "OmniWatch"}]}}})
        if "insert_list_book" in q:
            return _json_response({"data": {"insert_list_book": {"id": 30, "error": None}}})
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(hc_handler)) as client:
        dispatcher = SyncDispatcher(repo, client=client, browser_manager=mgr)

        # single_issue must NOT cross-sync to hardcover even if isbn_13 somehow exists
        issue_results = await dispatcher.dispatch_item(
            {
                "title": "Absolute Batman #1",
                "media_type": "comic",
                "edition_type": "single_issue",
                "external_ids": {"isbn_13": "9781111111111"},
            }
        )
        assert {r.target: r.status for r in issue_results} == {"leagueofcomicgeeks": "synced"}

        # series must NOT cross-sync to hardcover
        series_results = await dispatcher.dispatch_item(
            {
                "title": "Saga",
                "media_type": "comic",
                "edition_type": "series",
                "external_ids": {"isbn_13": "9782222222222"},
            }
        )
        assert {r.target: r.status for r in series_results} == {"leagueofcomicgeeks": "synced"}

        # collected_edition WITH isbn13 DOES cross-sync to hardcover
        collected_results = await dispatcher.dispatch_item(
            {
                "title": "Watchmen Deluxe Edition",
                "media_type": "comic",
                "edition_type": "collected_edition",
                "external_ids": {"isbn13": "9781779501127"},
            }
        )
        assert {r.target: r.status for r in collected_results} == {
            "leagueofcomicgeeks": "synced",
            "hardcover": "synced",
        }


def test_approval_card_target_overrides_and_audit_granular_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "OBSIDIAN_INBOX_FILE", str(tmp_path / "Inbox.md"))
    monkeypatch.setattr(settings, "OBSIDIAN_MEDIA_ROOT", str(tmp_path / "Media"))
    monkeypatch.setattr(settings, "HARDCOVER_API_TOKEN", "")

    class _StubAnalyzer:
        async def analyze(self, **kwargs: object) -> ExtractionResult:
            return ExtractionResult(
                creator="@book_nerd",
                backend_used="gemini",
                items=[
                    ExtractedItem(
                        title="Dune",
                        media_type="book",
                        year=1965,
                        author_or_director="Frank Herbert",
                        hook="Classic desert sci-fi.",
                    )
                ],
            )

    async def _stub_resolver(items: list[dict[str, Any]], repo: Repository) -> list[ResolvedMetadata]:
        _ = repo
        return [
            ResolvedMetadata(
                canonical_title=str(it["title"]),
                media_type="book",
                year=it.get("year"),
                author_or_director=it.get("author_or_director"),
            )
            for it in items
        ]

    db_path = str(tmp_path / "ui_upgrades.db")
    app = create_app(db_path=db_path, env_path=tmp_path / ".env")
    app.state.analyzer = _StubAnalyzer()
    app.state.resolver = _stub_resolver

    with TestClient(app) as client:
        # Enable obsidian and hardcover
        client.post("/settings/targets", data={"targets": ["obsidian", "hardcover"]})

        # 1. Ingest -> renders Target Overrides checkboxes on approval card
        ingest_resp = client.post("/ingest", data={"input_text": "Read Dune by Frank Herbert"})
        assert ingest_resp.status_code == 200
        assert "Target Overrides" in ingest_resp.text
        assert "Approve &amp; Sync" in ingest_resp.text

        # 2. Override item #1 to ONLY sync to obsidian (exclude hardcover)
        override_resp = client.post(
            "/queue/item/1/targets",
            data={"override_active": "1", "targets": ["obsidian"]},
        )
        assert override_resp.status_code == 200
        assert "1 selected" in override_resp.text

        approve_resp = client.post("/queue/batch/1/approve")
        assert approve_resp.status_code == 200
        assert "Synced: 1, Pending retry: 0" in approve_resp.text

        # 3. Ingest batch #2 WITHOUT overriding -> hardcover fails -> Pending Retry on /audit
        client.post("/ingest", data={"input_text": "Read Dune Messiah"})
        approve2 = client.post("/queue/batch/2/approve")
        assert "Pending retry: 1" in approve2.text

        audit = client.get("/audit")
        assert audit.status_code == 200
        assert "Synced" in audit.text
        assert "Skipped" in audit.text
        assert "Pending Retry" in audit.text
        assert "Retry Target" in audit.text
        assert "Retry All Pending" in audit.text

        # Now configure Hardcover token & mock GraphQL on dispatcher, then test single-target retry
        def hc_handler(request: httpx.Request) -> httpx.Response:
            q = json.loads(request.content.decode("utf-8"))["query"]
            if "search(" in q:
                return _json_response({"data": {"search": {"results": {"hits": [{"document": {"id": 99}}]}}}})
            if "insert_user_book" in q:
                return _json_response({"data": {"insert_user_book": {"id": 100, "error": None}}})
            if "lists {" in q:
                return _json_response({"data": {"me": {"id": 1, "lists": [{"id": 7, "name": "OmniWatch"}]}}})
            if "insert_list_book" in q:
                return _json_response({"data": {"insert_list_book": {"id": 101, "error": None}}})
            return _json_response({}, status_code=404)

        monkeypatch.setattr(settings, "HARDCOVER_API_TOKEN", "hc-fixed-tok")
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(hc_handler))
        app.state.dispatcher = SyncDispatcher(app.state.repo, client=http_client)
        try:
            retry_target_resp = client.post("/audit/retry-target/hardcover")
            assert retry_target_resp.status_code == 200
            assert "Pending Retry" not in retry_target_resp.text
            assert "Retry Target" not in retry_target_resp.text
        finally:
            asyncio.run(http_client.aclose())


@pytest.mark.asyncio
async def test_nuvio_fallback_and_release_ui_banners_and_tooltips(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "NUVIO_API_URL", "https://api.nuvio.tv")
    db_path = str(tmp_path / "release_ui.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["nuvio"])
    await repo.set_setting("nuvio_access_token", "nv-tok")

    attempted_hosts: list[str] = []

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        attempted_hosts.append(request.url.host)
        if request.url.host == "api.nuvio.tv":
            return _json_response({"error": "upstream down"}, status_code=503)
        if request.url.host == "api.nuvioapp.space" and request.url.path == "/rest/v1/rpc/sync_push_library_items":
            assert request.headers.get("apikey") == "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"
            return _json_response({"ok": True})
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fallback_handler)) as client:
        res = await sync_nuvio_item(
            {
                "title": "Inception",
                "media_type": "movie",
                "external_ids": {"imdb_id": "tt1375666"},
            },
            repo=repo,
            client=client,
        )
    assert res.status == "synced"
    assert attempted_hosts == ["api.nuvio.tv", "api.nuvioapp.space"]

    orig_gemini = settings.GEMINI_API_KEY
    try:
        app = create_app(db_path=db_path, env_path=tmp_path / ".env")
        with TestClient(app) as client:
            monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
            home_missing = client.get("/")
            assert home_missing.status_code == 200
            assert "First-Run Setup: Add Your AI Key to Start" in home_missing.text
            assert 'href="/connections"' in home_missing.text
            assert "Creator Consensus" in home_missing.text

            monkeypatch.setattr(settings, "GEMINI_API_KEY", "AIza-present")
            home_ready = client.get("/")
            assert home_ready.status_code == 200
            assert "First-Run Setup: Add Your AI Key to Start" not in home_ready.text

            lib_page = client.get("/library")
            assert lib_page.status_code == 200
            assert "Recommended Nx" in lib_page.text

            settings_page = client.get("/settings")
            assert settings_page.status_code == 200
            assert "Mirror to OmniWatch Custom List" in settings_page.text
            assert "Dual-Mode Obsidian" in settings_page.text

            audit_page = client.get("/audit")
            assert audit_page.status_code == 200
            assert "Synced:" in audit_page.text
            assert "Pending Retry:" in audit_page.text
            assert "Skipped:" in audit_page.text
    finally:
        monkeypatch.setattr(settings, "GEMINI_API_KEY", orig_gemini)
