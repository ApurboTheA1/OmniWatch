from __future__ import annotations

import json
from pathlib import Path
import tempfile
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest
import yaml

from ai.schemas import ExtractedItem
from bot.keyboards import next_media_type
from config import ALL_TARGETS, BROWSER_TARGETS, settings
from db.database import init_db
from db.repository import Repository
from main import create_app
from resolvers import resolve_comic, resolve_media_item
from sync import (
    BrowserManager,
    SyncDispatcher,
    sync_comick_item,
    sync_kitsu_item,
    sync_leagueofcomicgeeks_item,
    sync_mangadex_item,
    sync_mangaupdates_item,
    sync_nuvio_item,
    sync_obsidian_item,
    sync_simkl_item,
    sync_stremio_item,
)


def _json_response(payload: object, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code=status_code, json=payload)


def _write_state_file(sessions_dir: Path, app_name: str) -> Path:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / f"{app_name}_state.json"
    path.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")
    return path


class _FakeLocator:
    def __init__(self, page: _FakePage, selector: str) -> None:
        self._page = page
        self._selector = selector

    @property
    def first(self) -> _FakeLocator:
        return self

    async def count(self) -> int:
        return len(self._page.elements.get(self._selector) or [])

    async def click(self, timeout: int = 5000) -> None:
        _ = timeout
        self._page.clicks.append(self._selector)
        nav = self._page.click_urls.get(self._selector)
        if nav:
            self._page.url = nav


class _FakePage:
    def __init__(
        self,
        *,
        url: str = "https://example.com/",
        title: str = "Example",
        elements: dict[str, list[str]] | None = None,
        click_urls: dict[str, str] | None = None,
        goto_urls: dict[str, str] | None = None,
    ) -> None:
        self.url = url
        self._title = title
        self.elements = elements or {}
        self.click_urls = click_urls or {}
        self.goto_urls = goto_urls or {}
        self.clicks: list[str] = []

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        _ = wait_until
        for prefix, target in self.goto_urls.items():
            if url.startswith(prefix):
                self.url = target
                return
        self.url = url

    async def wait_for_load_state(self, state: str = "domcontentloaded") -> None:
        _ = state

    async def title(self) -> str:
        return self._title

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    async def close(self) -> None:
        pass


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self._page = page

    async def new_page(self) -> _FakePage:
        return self._page

    async def close(self) -> None:
        pass


class _FakeBrowser:
    def __init__(self, page_factory: Any) -> None:
        self._page_factory = page_factory
        self.closed = False

    def is_connected(self) -> bool:
        return not self.closed

    async def new_context(self, **kwargs: Any) -> _FakeContext:
        return _FakeContext(self._page_factory(kwargs))

    async def close(self) -> None:
        self.closed = True


async def _async_val(val: Any) -> Any:
    return val


def test_phase6_config_schemas_and_env_example() -> None:
    assert len(ALL_TARGETS) == 20
    for target in (
        "stremio",
        "nuvio",
        "simkl",
        "kitsu",
        "mangaupdates",
        "mangadex",
        "comick",
        "leagueofcomicgeeks",
    ):
        assert target in ALL_TARGETS
    assert "comick" in BROWSER_TARGETS
    assert "leagueofcomicgeeks" in BROWSER_TARGETS

    comic_item = ExtractedItem(
        title="Absolute Batman",
        media_type="comic",
        year=2024,
        author_or_director="Scott Snyder",
        hook="Bold Dark Knight reimagining.",
    )
    assert comic_item.media_type == "comic"
    assert next_media_type("game") == "comic"
    assert next_media_type("comic") == "movie"

    env_text = Path(".env.example").read_text(encoding="utf-8")
    assert "OBSIDIAN_SUBFOLDER_COMIC=Comics" in env_text
    assert "METRON_USERNAME=" in env_text
    assert "COMICVINE_API_KEY=" in env_text
    assert "SIMKL_CLIENT_ID=" in env_text
    assert "MANGADEX_CLIENT_ID=" in env_text
    assert "NUVIO_API_URL=" in env_text
    assert "leagueofcomicgeeks" in env_text


@pytest.mark.asyncio
async def test_comic_resolver_metron_primary_and_comicvine_fallback() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "metron.cloud" and request.url.path == "/api/issue/":
            return _json_response(
                {
                    "results": [
                        {
                            "id": 91042,
                            "number": "1",
                            "cover_date": "2024-10-09",
                            "cv_id": 1054321,
                            "image": "https://static.metron.cloud/media/issue/ab1.jpg",
                            "series": {
                                "id": 8801,
                                "name": "Absolute Batman",
                                "year_began": 2024,
                                "cv_id": 160111,
                            },
                            "publisher": {"name": "DC Comics"},
                        }
                    ]
                }
            )
        if request.url.host == "metron.cloud" and request.url.path == "/api/series/":
            return _json_response({"results": []})
        if request.url.host == "comicvine.gamespot.com" and request.url.path == "/api/search/":
            return _json_response(
                {
                    "results": [
                        {
                            "id": 43825,
                            "name": "Saga",
                            "start_year": "2012",
                            "publisher": {"name": "Image Comics"},
                            "image": {"super_url": "https://comicvine.gamespot.com/a/saga.jpg"},
                            "deck": "Space opera epic.",
                        }
                    ]
                }
            )
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        metron_res = await resolve_comic("Absolute Batman #1", client=client)
        assert metron_res is not None
        assert metron_res.media_type == "comic"
        assert metron_res.canonical_title == "Absolute Batman #1"
        assert metron_res.year == 2024
        assert metron_res.external_ids["metron_issue_id"] == 91042
        assert metron_res.external_ids["metron_series_id"] == 8801
        assert metron_res.external_ids["cv_id"] == 1054321
        assert metron_res.sources == ["metron"]

        cv_res = await resolve_media_item(
            title="Saga",
            media_type="comic",
            client=client,
            check_duplicates=False,
        )
        # Without COMICVINE_API_KEY, fallback returns None -> fallback metadata
        assert cv_res.canonical_title == "Saga"

        direct_cv = await resolve_comic("Saga", comicvine_api_key="cv-test-key", client=client)
        assert direct_cv is not None
        assert direct_cv.external_ids["cv_id"] == 43825
        assert direct_cv.author_or_director == "Image Comics"
        assert direct_cv.poster_url == "https://comicvine.gamespot.com/a/saga.jpg"
        assert direct_cv.sources == ["comicvine"]


@pytest.mark.asyncio
async def test_stremio_nuvio_and_simkl_sync_connectors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SIMKL_CLIENT_ID", "simkl-cid")
    monkeypatch.setattr(settings, "NUVIO_API_URL", "https://api.nuvio.tv")
    db_path = str(tmp_path / "screen_phase6.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["stremio", "nuvio", "simkl"])
    await repo.set_setting("stremio_auth_key", "stremio-key-123")
    await repo.set_setting("nuvio_access_token", "nuvio-tok-456")
    await repo.set_setting("simkl_access_token", "simkl-tok-789")

    calls: list[tuple[str, str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        calls.append((request.url.host, request.url.path, body))
        if request.url.host == "api.strem.io" and request.url.path == "/api/datastorePut":
            assert body["collection"] == "libraryItem"
            assert body["changes"][0]["_id"] == "tt15239678"
            assert body["changes"][0]["type"] == "movie"
            return _json_response({"result": {"success": True}})
        if request.url.host == "api.nuvio.tv" and request.url.path == "/rest/v1/rpc/sync_push_library_items":
            assert request.headers.get("apikey") == "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"
            assert request.headers.get("authorization") == "Bearer nuvio-tok-456"
            assert body["p_profile_id"] == 1
            assert body["p_items"][0]["content_id"] == "tt15239678"
            assert body["p_items"][0]["content_type"] == "movie"
            return _json_response({"ok": True})
        if request.url.host == "api.simkl.com" and request.url.path == "/sync/add-to-list":
            assert request.headers.get("simkl-api-key") == "simkl-cid"
            assert body["movies"][0]["to"] == "plantowatch"
            assert body["movies"][0]["ids"]["imdb"] == "tt15239678"
            return _json_response({"added": {"movies": [{"title": "Dune: Part Two"}]}})
        return _json_response({}, status_code=404)

    item = {
        "title": "Dune: Part Two",
        "media_type": "movie",
        "year": 2024,
        "poster_url": "https://image.tmdb.org/t/p/w500/dune2.jpg",
        "external_ids": {"imdb_id": "tt15239678", "tmdb_id": 693134},
        "creator": "@cinephile",
        "hook": "Epic sci-fi sequel.",
    }

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        st_res = await sync_stremio_item(item, repo=repo, client=client)
        nv_res = await sync_nuvio_item(item, repo=repo, client=client)
        sk_res = await sync_simkl_item(item, repo=repo, client=client)

    assert st_res.status == "synced"
    assert nv_res.status == "synced"
    assert sk_res.status == "synced"
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_kitsu_mangaupdates_mangadex_and_comick_connectors(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    _write_state_file(sessions_dir, "comick")

    db_path = str(tmp_path / "manga_phase6.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["kitsu", "mangaupdates", "mangadex", "comick"])
    await repo.set_setting("kitsu_access_token", "kitsu-tok")
    await repo.set_setting("mangaupdates_session_token", "mu-tok")
    await repo.set_setting("mangadex_access_token", "md-tok")

    recorded_statuses: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        if host == "kitsu.io" and path == "/api/edge/users":
            return _json_response({"data": [{"id": "77"}]})
        if host == "kitsu.io" and path == "/api/edge/mappings":
            return _json_response({"included": [{"id": "44123"}]})
        if host == "kitsu.io" and path == "/api/edge/library-entries":
            body = json.loads(request.content.decode("utf-8"))
            assert body["data"]["attributes"]["status"] == "planned"
            recorded_statuses.append("kitsu:planned")
            return _json_response({"data": {"id": "901"}}, status_code=201)
        if host == "api.mangaupdates.com" and path == "/v1/series/search":
            return _json_response({"results": [{"record": {"series_id": 151801, "title": "Solo Leveling"}}]})
        if host == "api.mangaupdates.com" and path == "/v1/lists/series":
            body = json.loads(request.content.decode("utf-8"))
            assert body[0]["series"]["id"] == 151801
            recorded_statuses.append("mangaupdates:151801")
            return _json_response({"status": "success"})
        if host == "api.mangadex.org" and path == "/manga":
            return _json_response({"data": [{"id": "32d76d19-8a05-4db0-9fc2-e0b0648fe9d0", "attributes": {"title": {"en": "Solo Leveling"}}}]})
        if host == "api.mangadex.org" and path.endswith("/status"):
            body = json.loads(request.content.decode("utf-8"))
            assert body["status"] == "plan_to_read"
            recorded_statuses.append("mangadex:plan_to_read")
            return _json_response({"result": "ok"})
        return _json_response({}, status_code=404)

    comick_page = _FakePage(
        elements={
            "a[href*='/comic/']": ["Solo Leveling"],
            "button:has-text('Plan to Read')": ["Plan to Read"],
        },
        click_urls={"a[href*='/comic/']": "https://comick.dev/comic/solo-leveling"},
    )
    mgr = BrowserManager(
        sessions_dir=sessions_dir,
        browser_factory=lambda: _async_val(_FakeBrowser(lambda _: comick_page)),
    )

    manga_item = {
        "title": "Solo Leveling",
        "media_type": "manga",
        "external_ids": {"mal_id": 121496},
        "creator": "@manhwa_rec",
        "hook": "Top-tier necromancer power fantasy.",
    }

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        kt_res = await sync_kitsu_item(manga_item, repo=repo, client=client)
        mu_res = await sync_mangaupdates_item(manga_item, repo=repo, client=client)
        md_res = await sync_mangadex_item(manga_item, repo=repo, client=client)
    ck_res = await sync_comick_item(manga_item, repo=repo, browser_manager=mgr)

    assert kt_res.status == "synced"
    assert mu_res.status == "synced"
    assert md_res.status == "synced"
    assert ck_res.status == "synced"
    assert recorded_statuses == ["kitsu:planned", "mangaupdates:151801", "mangadex:plan_to_read"]


@pytest.mark.asyncio
async def test_comic_obsidian_and_dispatcher_isolation_with_isbn_cross_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox_file = tmp_path / "Vault" / "OmniWatch Inbox.md"
    media_root = tmp_path / "Vault" / "Media"
    sessions_dir = tmp_path / "sessions"
    _write_state_file(sessions_dir, "leagueofcomicgeeks")

    monkeypatch.setattr(settings, "OBSIDIAN_INBOX_FILE", str(inbox_file))
    monkeypatch.setattr(settings, "OBSIDIAN_MEDIA_ROOT", str(media_root))
    monkeypatch.setattr(settings, "OBSIDIAN_SUBFOLDER_COMIC", "Comics")
    monkeypatch.setattr(settings, "HARDCOVER_API_TOKEN", "hc-secret")

    # Pre-populate a user-authored Comics note to verify non-destructive merge
    comic_note = media_root / "Comics" / "Watchmen.md"
    comic_note.parent.mkdir(parents=True, exist_ok=True)
    comic_note.write_text(
        "---\n"
        "title: Watchmen\n"
        "my_rating: 10\n"
        "---\n\n"
        "# Watchmen\n\n"
        "## Personal Notes\n"
        "Keep this user text intact.\n",
        encoding="utf-8",
    )

    db_path = str(tmp_path / "comic_dispatch.db")
    await init_db(db_path)
    repo = Repository(db_path)
    # Enable comic target, obsidian, hardcover (cross-sync), and goodreads (missing session -> fails isolated);
    # keep storygraph/fable/seekuel disabled -> must NOT record pending_retry.
    await repo.set_enabled_targets(["leagueofcomicgeeks", "obsidian", "hardcover", "goodreads"])

    locg_page = _FakePage(
        elements={
            "a[href*='/comic/']": ["Watchmen"],
            "button:has-text('Wish List')": ["Wish List"],
        },
        click_urls={"a[href*='/comic/']": "https://leagueofcomicgeeks.com/comic/123/watchmen"},
    )
    mgr = BrowserManager(
        sessions_dir=sessions_dir,
        browser_factory=lambda: _async_val(_FakeBrowser(lambda _: locg_page)),
    )

    def hc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        q = body["query"]
        if "search(" in q:
            return _json_response({"data": {"search": {"results": {"hits": [{"document": {"id": 555}}]}}}})
        if "insert_user_book" in q:
            return _json_response({"data": {"insert_user_book": {"id": 88, "error": None}}})
        if "lists {" in q:
            return _json_response({"data": {"me": {"id": 1, "lists": [{"id": 7, "name": "OmniWatch"}]}}})
        if "insert_list_book" in q:
            return _json_response({"data": {"insert_list_book": {"id": 99, "error": None}}})
        return _json_response({}, status_code=404)

    item = await repo.upsert_ledger_item(
        title="Watchmen",
        media_type="comic",
        year=1987,
        author_or_director="Alan Moore",
        external_ids={"metron_series_id": 42, "isbn_13": "9781779501127"},
        creator="@comics_club",
        hook="Landmark deconstruction of superhero fiction.",
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(hc_handler)) as client:
        dispatcher = SyncDispatcher(repo, client=client, browser_manager=mgr)
        results = await dispatcher.dispatch_item(item)

    by_target = {r.target: r for r in results}
    assert by_target["leagueofcomicgeeks"].status == "synced"
    assert by_target["obsidian"].status == "synced"
    assert by_target["hardcover"].status == "synced"
    assert by_target["goodreads"].status == "pending_retry"
    assert "storygraph" not in by_target
    assert "fable" not in by_target
    assert "seekuel" not in by_target

    merged = comic_note.read_text(encoding="utf-8")
    assert "Keep this user text intact." in merged
    assert "## Creator Recommendations" in merged
    assert "@comics_club" in merged
    fm = yaml.safe_load(merged.split("---\n", 2)[1])
    assert fm["my_rating"] == 10
    assert "comic" in fm["tags"]


def test_stremio_addon_endpoints_and_phase6_web_ui() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        db_path = str(tmp_path / "web_phase6.db")
        app = create_app(db_path=db_path)

        with TestClient(app) as client:
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json()["phase"] == 6
            assert health.json()["targets_count"] == 20

            # Populate ledger items for Stremio catalog + Comics library filter
            import asyncio

            async def _seed() -> None:
                await app.state.repo.upsert_ledger_item(
                    title="Dune: Part Two",
                    media_type="movie",
                    year=2024,
                    poster_url="https://image.tmdb.org/t/p/w500/dune2.jpg",
                    external_ids={"imdb_id": "tt15239678", "tmdb_id": 693134},
                    creator="@film_bro",
                    hook="Massive theatrical sci-fi.",
                )
                await app.state.repo.upsert_ledger_item(
                    title="Absolute Batman",
                    media_type="comic",
                    year=2024,
                    author_or_director="Scott Snyder",
                    external_ids={"metron_series_id": 8801},
                    creator="@comic_pull",
                    hook="Fresh Elseworlds take.",
                )

            asyncio.run(_seed())

            manifest = client.get("/stremio/manifest.json")
            assert manifest.status_code == 200
            assert manifest.headers.get("access-control-allow-origin") == "*"
            m_data = manifest.json()
            assert m_data["id"] == "org.omniwatch.addon"
            assert any(c["id"] == "omniwatch-movies" for c in m_data["catalogs"])

            catalog = client.get("/stremio/catalog/movie/omniwatch-movies.json")
            assert catalog.status_code == 200
            metas = catalog.json()["metas"]
            assert len(metas) == 1
            assert metas[0]["id"] == "tt15239678"
            assert metas[0]["name"] == "Dune: Part Two"

            settings_page = client.get("/settings")
            assert settings_page.status_code == 200
            assert "20 Destinations" in settings_page.text
            assert "Stremio" in settings_page.text
            assert "League of Comic Geeks" in settings_page.text

            audit_page = client.get("/audit")
            assert audit_page.status_code == 200
            assert "Monitor all 20 sync targets" in audit_page.text
            assert "ComicK" in audit_page.text

            lib_comics = client.get("/library/search", params={"media_type": "comic"})
            assert lib_comics.status_code == 200
            assert "Absolute Batman" in lib_comics.text
            assert "Dune: Part Two" not in lib_comics.text
