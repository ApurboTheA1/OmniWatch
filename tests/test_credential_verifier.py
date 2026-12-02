from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

from config import reload_settings, settings
from db.database import init_db
from db.repository import Repository
from main import create_app
from web.credential_verifier import VERIFIABLE_SERVICES, verify_all_services, verify_service


def _json_response(payload: object, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code=status_code, json=payload)


@pytest.mark.asyncio
async def test_verify_all_services_valid_mocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault_root = tmp_path / "Media"
    vault_root.mkdir(parents=True, exist_ok=True)
    inbox_file = vault_root / "OmniWatch Inbox.md"

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "gem-valid")
    monkeypatch.setattr(settings, "OLLAMA_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setattr(settings, "OMNIROUTE_ENABLED", True)
    monkeypatch.setattr(settings, "OMNIROUTE_BASE_URL", "http://localhost:20128/v1")
    monkeypatch.setattr(settings, "OMNIROUTE_API_KEY", "or-valid")
    monkeypatch.setattr(settings, "TMDB_API_KEY", "eyJ-bearer-token")
    monkeypatch.setattr(settings, "IGDB_CLIENT_ID", "igdb-cid")
    monkeypatch.setattr(settings, "IGDB_CLIENT_SECRET", "igdb-sec")
    monkeypatch.setattr(settings, "METRON_USERNAME", "metron_user")
    monkeypatch.setattr(settings, "METRON_PASSWORD", "metron_pw")
    monkeypatch.setattr(settings, "COMICVINE_API_KEY", "cv-valid")
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "123:tg-valid")
    monkeypatch.setattr(settings, "HARDCOVER_API_TOKEN", "hc-valid")
    monkeypatch.setattr(settings, "STREMIO_AUTH_KEY", "stremio-valid")
    monkeypatch.setattr(settings, "NUVIO_API_URL", "https://api.nuvioapp.space")
    monkeypatch.setattr(settings, "NUVIO_API_TOKEN", "nuvio-valid")
    monkeypatch.setattr(settings, "TRAKT_CLIENT_ID", "trakt-cid")
    monkeypatch.setattr(settings, "TRAKT_CLIENT_SECRET", "trakt-sec")
    monkeypatch.setattr(settings, "MAL_CLIENT_ID", "mal-cid")
    monkeypatch.setattr(settings, "ANILIST_CLIENT_ID", "ani-cid")
    monkeypatch.setattr(settings, "ANILIST_CLIENT_SECRET", "ani-sec")
    monkeypatch.setattr(settings, "SIMKL_CLIENT_ID", "simkl-cid")
    monkeypatch.setattr(settings, "SIMKL_CLIENT_SECRET", "simkl-sec")
    monkeypatch.setattr(settings, "MANGADEX_CLIENT_ID", "md-cid")
    monkeypatch.setattr(settings, "OBSIDIAN_MEDIA_ROOT", str(vault_root))
    monkeypatch.setattr(settings, "OBSIDIAN_INBOX_FILE", str(inbox_file))

    db_path = str(tmp_path / "verify_valid.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_setting("mangaupdates_session_token", "mu-tok")
    await repo.set_setting("trakt_access_token", "trakt-tok")
    await repo.set_setting("mal_access_token", "mal-tok")
    await repo.set_setting("anilist_access_token", "ani-tok")
    await repo.set_setting("simkl_access_token", "simkl-tok")
    await repo.set_setting("kitsu_access_token", "kitsu-tok")
    await repo.set_setting("mangadex_access_token", "md-tok")

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        if host == "generativelanguage.googleapis.com" and path == "/v1beta/models":
            assert request.url.params.get("key") == "gem-valid"
            assert request.url.params.get("pageSize") == "1"
            return _json_response({"models": [{"name": "models/gemini-4-hydrogen"}]})
        if host == "localhost" and request.url.port == 11434 and path == "/v1/models":
            return _json_response({"data": [{"id": "qwen2.5:7b"}]})
        if host == "localhost" and request.url.port == 20128 and path == "/v1/models":
            assert request.headers.get("authorization") == "Bearer or-valid"
            return _json_response({"data": [{"id": "auto"}]})
        if host == "api.themoviedb.org" and path == "/3/authentication":
            assert request.headers.get("authorization") == "Bearer eyJ-bearer-token"
            return _json_response({"success": True})
        if host == "id.twitch.tv" and path == "/oauth2/token":
            body = request.content.decode("utf-8")
            assert "grant_type=client_credentials" in body
            return _json_response({"access_token": "twitch-tok"})
        if host == "metron.cloud" and path == "/api/issue/":
            expected_basic = base64.b64encode(b"metron_user:metron_pw").decode("ascii")
            assert request.headers.get("authorization") == f"Basic {expected_basic}"
            assert "OmniWatch" in (request.headers.get("user-agent") or "")
            return _json_response({"results": []})
        if host == "comicvine.gamespot.com" and path == "/api/types/":
            assert request.url.params.get("api_key") == "cv-valid"
            assert "OmniWatch" in (request.headers.get("user-agent") or "")
            return _json_response({"status_code": 1, "results": []})
        if host == "api.telegram.org" and path == "/bot123:tg-valid/getMe":
            return _json_response({"ok": True, "result": {"username": "omniwatch_bot"}})
        if host == "api.hardcover.app" and path == "/v1/graphql":
            return _json_response({"data": {"me": {"id": 7, "username": "book_lover"}}})
        if host == "api.strem.io" and path == "/api/getUser":
            return _json_response({"result": {"_id": "u1", "email": "user@stremio.example"}})
        if host == "api.nuvioapp.space" and path == "/auth/v1/user":
            assert request.headers.get("apikey") == "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"
            assert request.headers.get("authorization") == "Bearer nuvio-valid"
            return _json_response({"id": "n1", "username": "nuvio_user"})
        if host == "api.mangaupdates.com" and path == "/v1/account/profile":
            return _json_response({"username": "mu_reader"})
        if host == "api.trakt.tv" and path == "/users/settings":
            assert request.headers.get("trakt-api-key") == "trakt-cid"
            return _json_response({"user": {"username": "trakt_cinephile"}})
        if host == "api.myanimelist.net" and path == "/v2/users/@me":
            return _json_response({"name": "mal_otaku"})
        if host == "graphql.anilist.co":
            return _json_response({"data": {"Viewer": {"id": 9, "name": "ani_viewer"}}})
        if host == "api.simkl.com" and path == "/users/settings":
            assert request.headers.get("simkl-api-key") == "simkl-cid"
            return _json_response({"user": {"name": "simkl_watcher"}})
        if host == "kitsu.io" and path == "/api/edge/users":
            return _json_response({"data": [{"id": "1", "attributes": {"slug": "kitsu_fan"}}]})
        if host == "api.mangadex.org" and path == "/user/me":
            return _json_response({"data": {"attributes": {"username": "md_reader"}}})
        return _json_response({"error": "unexpected"}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results = await verify_all_services(repo=repo, client=client)

        # Also test TMDB v3 query-param mode (non-eyJ key)
        monkeypatch.setattr(settings, "TMDB_API_KEY", "v3-short-api-key")

        def tmdb_v3_handler(req: httpx.Request) -> httpx.Response:
            assert req.url.params.get("api_key") == "v3-short-api-key"
            assert "authorization" not in req.headers
            return _json_response({"success": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(tmdb_v3_handler)) as v3_client:
            v3_res = await verify_service("tmdb", client=v3_client)
            assert v3_res["ok"] is True
            assert v3_res["status"] == "verified"

    assert set(results.keys()) == set(VERIFIABLE_SERVICES)
    for svc, res in results.items():
        assert res["ok"] is True, f"{svc} failed: {res}"
        assert res["status"] == "verified", f"{svc} status={res}"

    assert results["telegram"]["detail"] == "@omniwatch_bot"
    assert results["hardcover"]["detail"] == "@book_lover"
    assert results["trakt"]["detail"] == "@trakt_cinephile"
    assert results["anilist"]["detail"] == "@ani_viewer"


@pytest.mark.asyncio
async def test_oauth_client_credentials_are_configured_until_account_is_linked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "TRAKT_CLIENT_ID", "trakt-cid")
    monkeypatch.setattr(settings, "MAL_CLIENT_ID", "mal-cid")
    monkeypatch.setattr(settings, "MAL_CLIENT_SECRET", "mal-secret")
    monkeypatch.setattr(settings, "ANILIST_CLIENT_ID", "anilist-cid")
    monkeypatch.setattr(settings, "ANILIST_CLIENT_SECRET", "anilist-secret")
    monkeypatch.setattr(settings, "SIMKL_CLIENT_ID", "simkl-cid")
    monkeypatch.setattr(settings, "SIMKL_CLIENT_SECRET", "simkl-secret")
    monkeypatch.setattr(settings, "MANGADEX_CLIENT_ID", "mangadex-cid")

    db_path = str(tmp_path / "oauth_configured.db")
    await init_db(db_path)
    repo = Repository(db_path)
    expected_detail = "Client ID saved — click Connect Account"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: _json_response({}, status_code=500))
    ) as client:
        results = {
            service: await verify_service(service, repo=repo, client=client)
            for service in ("trakt", "mal", "anilist", "simkl", "mangadex")
        }

    for service, result in results.items():
        assert result == {"ok": True, "status": "configured", "detail": expected_detail}, service


@pytest.mark.asyncio
async def test_verify_invalid_401_403_timeouts_and_unconfigured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(settings, "TMDB_API_KEY", "bad-tmdb-key")
    monkeypatch.setattr(settings, "COMICVINE_API_KEY", "bad-cv-key")
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "timeout-token")
    monkeypatch.setattr(settings, "OBSIDIAN_MEDIA_ROOT", str(tmp_path / "does_not_exist"))
    monkeypatch.setattr(settings, "OBSIDIAN_INBOX_FILE", str(tmp_path / "missing" / "Inbox.md"))

    def err_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.themoviedb.org":
            return _json_response({"status_message": "Invalid API key"}, status_code=401)
        if request.url.host == "comicvine.gamespot.com":
            return _json_response({"status_code": 100, "error": "Invalid API Key"}, status_code=200)
        if request.url.host == "api.telegram.org":
            raise httpx.ReadTimeout("timed out", request=request)
        return _json_response({"error": "Forbidden"}, status_code=403)

    async with httpx.AsyncClient(transport=httpx.MockTransport(err_handler)) as client:
        unconf = await verify_service("gemini", client=client)
        assert unconf == {"ok": False, "status": "unconfigured", "detail": "GEMINI_API_KEY not set"}

        tmdb_401 = await verify_service("tmdb", client=client)
        assert tmdb_401["ok"] is False
        assert tmdb_401["status"] == "invalid"
        assert "401" in tmdb_401["detail"]

        cv_err = await verify_service("comicvine", client=client)
        assert cv_err["ok"] is False
        assert cv_err["status"] == "invalid"
        assert "Invalid API Key" in cv_err["detail"]

        tg_timeout = await verify_service("telegram", client=client)
        assert tg_timeout["ok"] is False
        assert tg_timeout["status"] == "invalid"
        assert "timed out" in tg_timeout["detail"].lower()

        obsidian_missing = await verify_service("obsidian", client=client)
        assert obsidian_missing["ok"] is False
        assert obsidian_missing["status"] == "invalid"


def test_connections_auto_verify_on_save_manual_verify_and_verify_all_htmx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_path = tmp_path / ".env"
    example_path = Path(".env.example")
    vault_root = tmp_path / "VaultMedia"
    vault_root.mkdir(parents=True, exist_ok=True)
    inbox_file = vault_root / "Inbox.md"

    orig_environ = dict(os.environ)
    orig_tg = settings.TELEGRAM_BOT_TOKEN
    orig_tmdb = settings.TMDB_API_KEY
    orig_gem = settings.GEMINI_API_KEY
    orig_obs_root = settings.OBSIDIAN_MEDIA_ROOT
    orig_obs_inbox = settings.OBSIDIAN_INBOX_FILE

    def verify_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.telegram.org" and "/botgood-tg/getMe" in request.url.path:
            return _json_response({"ok": True, "result": {"username": "omni_helper_bot"}})
        if request.url.host == "api.themoviedb.org":
            return _json_response({"status_message": "Unauthorized"}, status_code=401)
        if request.url.host == "api.hardcover.app":
            return _json_response({"data": {"me": {"id": 1, "username": "hc_reader"}}})
        if request.url.host == "localhost":
            raise httpx.ConnectTimeout("timeout", request=request)
        return _json_response({"error": "Forbidden"}, status_code=403)

    app = create_app(
        db_path=str(tmp_path / "verify_ui.db"),
        env_path=env_path,
        env_example_path=example_path,
    )
    app.state.verify_http_client = httpx.AsyncClient(transport=httpx.MockTransport(verify_handler))

    try:
        with TestClient(app) as client:
            # 1. GET /connections shows Verify All Keys and per-card Verify buttons
            page = client.get("/connections")
            assert page.status_code == 200
            assert "Verify All Keys" in page.text
            assert "/connections/verify/gemini" in page.text
            assert "/connections/verify/obsidian" in page.text
            assert "Not Set" in page.text

            # 2. Save on a card with _verify_service auto-saves .env, reloads, and returns Verified badge
            save_tg = client.post(
                "/connections/env",
                data={
                    "_verify_service": "telegram",
                    "TELEGRAM_BOT_TOKEN": "good-tg",
                    "OBSIDIAN_MEDIA_ROOT": str(vault_root),
                    "OBSIDIAN_INBOX_FILE": str(inbox_file),
                },
            )
            assert save_tg.status_code == 200
            assert settings.TELEGRAM_BOT_TOKEN == "good-tg"
            assert "TELEGRAM_BOT_TOKEN=good-tg" in env_path.read_text(encoding="utf-8")
            assert "✓ Verified (@omni_helper_bot)" in save_tg.text
            assert 'id="verify-badge-telegram"' in save_tg.text

            # 3. Manual Verify on invalid TMDB returns red Invalid badge
            client.post("/connections/env", data={"TMDB_API_KEY": "bad-key"})
            tmdb_verify = client.post("/connections/verify/tmdb")
            assert tmdb_verify.status_code == 200
            assert "✕ Invalid:" in tmdb_verify.text
            assert "401" in tmdb_verify.text

            # 4. Manual Verify on blank Gemini returns subtle Not Set badge
            gem_verify = client.post("/connections/verify/gemini")
            assert gem_verify.status_code == 200
            assert "Not Set" in gem_verify.text

            # 5. Verify All Keys returns summary + OOB badge updates
            all_resp = client.post("/connections/verify-all")
            assert all_resp.status_code == 200
            assert "Verification Summary:" in all_resp.text
            assert 'hx-swap-oob="true"' in all_resp.text
            assert 'id="verify-badge-telegram"' in all_resp.text
            assert "✓ Verified (@omni_helper_bot)" in all_resp.text
            assert 'id="verify-badge-obsidian"' in all_resp.text

            # 6. Unknown service returns 404
            bad = client.post("/connections/verify/not_a_service")
            assert bad.status_code == 404
    finally:
        asyncio.run(app.state.verify_http_client.aclose())
        os.environ.clear()
        os.environ.update(orig_environ)
        reload_settings(env_path=tmp_path / "nonexistent.env")
        monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", orig_tg)
        monkeypatch.setattr(settings, "TMDB_API_KEY", orig_tmdb)
        monkeypatch.setattr(settings, "GEMINI_API_KEY", orig_gem)
        monkeypatch.setattr(settings, "OBSIDIAN_MEDIA_ROOT", orig_obs_root)
        monkeypatch.setattr(settings, "OBSIDIAN_INBOX_FILE", orig_obs_inbox)
