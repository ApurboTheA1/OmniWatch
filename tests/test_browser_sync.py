from __future__ import annotations

import asyncio
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

from config import reload_settings, settings
from db.database import init_db
from db.repository import Repository
from main import create_app
from sync import (
    BrowserManager,
    SessionMissingError,
    SyncDispatcher,
    build_chromium_launch_kwargs,
    cdp_cookies_to_storage_state,
    clear_browser_session,
    fetch_goodreads_shelves,
    fetch_grouvee_shelves,
    find_browser_executable,
    has_text_selector,
    is_authenticated_storage_state,
    is_login_redirect,
    sync_backloggd_item,
    sync_fable_item,
    sync_goodreads_item,
    sync_grouvee_item,
    sync_letterboxd_item,
    sync_seekuel_item,
    sync_sessions_from_cookies_txt,
    sync_storygraph_item,
)


def _write_state_file(sessions_dir: Path, app_name: str, cookies: list[dict[str, Any]] | None = None) -> Path:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / f"{app_name}_state.json"
    path.write_text(
        json.dumps({"cookies": cookies or [], "origins": []}),
        encoding="utf-8",
    )
    return path


class _FakeLocator:
    def __init__(self, page: _FakePage, selector: str, index: int = 0) -> None:
        self._page = page
        self._selector = selector
        self._index = index

    @property
    def first(self) -> _FakeLocator:
        return self

    def nth(self, idx: int) -> _FakeLocator:
        return _FakeLocator(self._page, self._selector, idx)

    async def count(self) -> int:
        if self._selector in self._page.elements:
            return len(self._page.elements[self._selector])
        return 0

    async def click(self, timeout: int = 5000) -> None:
        _ = timeout
        self._page.clicks.append(self._selector)
        nav = self._page.click_urls.get(self._selector)
        if nav:
            self._page.url = nav

    async def inner_text(self) -> str:
        items = self._page.elements.get(self._selector) or []
        return items[self._index] if self._index < len(items) else ""

    async def fill(self, value: str) -> None:
        self._page.filled.append((self._selector, value))

    async def press(self, key: str) -> None:
        self._page.pressed.append((self._selector, key))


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
        self.visited: list[str] = []
        self.clicks: list[str] = []
        self.filled: list[tuple[str, str]] = []
        self.pressed: list[tuple[str, str]] = []
        self.closed = False

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        _ = wait_until
        self.visited.append(url)
        for prefix, redirect_to in self.goto_urls.items():
            if url.startswith(prefix):
                self.url = redirect_to
                return
        self.url = url

    async def wait_for_load_state(self, state: str = "domcontentloaded") -> None:
        _ = state

    async def title(self) -> str:
        return self._title

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    async def close(self) -> None:
        self.closed = True


class _FakeContext:
    def __init__(self, page: _FakePage, kwargs: dict[str, Any]) -> None:
        self._page = page
        self.kwargs = kwargs
        self.closed = False

    async def new_page(self) -> _FakePage:
        return self._page

    async def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(self, page_factory: Any) -> None:
        self._page_factory = page_factory
        self.contexts: list[_FakeContext] = []
        self.closed = False

    def is_connected(self) -> bool:
        return not self.closed

    async def new_context(self, **kwargs: Any) -> _FakeContext:
        ctx = _FakeContext(self._page_factory(kwargs), kwargs)
        self.contexts.append(ctx)
        return ctx

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_browser_manager_semaphore_and_storage_isolation(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    _write_state_file(sessions_dir, "letterboxd")
    _write_state_file(sessions_dir, "goodreads")

    launch_count = 0
    active_contexts = 0
    max_active_contexts = 0
    seen_storage_states: list[str] = []

    class TrackingContext(_FakeContext):
        async def close(self) -> None:
            nonlocal active_contexts
            active_contexts -= 1
            await super().close()

    class TrackingBrowser(_FakeBrowser):
        async def new_context(self, **kwargs: Any) -> TrackingContext:
            nonlocal active_contexts, max_active_contexts
            active_contexts += 1
            max_active_contexts = max(max_active_contexts, active_contexts)
            seen_storage_states.append(str(kwargs.get("storage_state") or ""))
            return TrackingContext(_FakePage(), kwargs)

    async def factory() -> TrackingBrowser:
        nonlocal launch_count
        launch_count += 1
        return TrackingBrowser(lambda _: _FakePage())

    mgr = BrowserManager(sessions_dir=sessions_dir, browser_factory=factory)

    async def worker(app_name: str) -> None:
        async with mgr.context(app_name):
            await asyncio.sleep(0.03)

    await asyncio.gather(
        worker("letterboxd"),
        worker("goodreads"),
        worker("letterboxd"),
        worker("goodreads"),
        worker("letterboxd"),
    )
    await mgr.close()

    assert launch_count == 1
    assert max_active_contexts == 2
    assert any(p.endswith("letterboxd_state.json") for p in seen_storage_states)
    assert any(p.endswith("goodreads_state.json") for p in seen_storage_states)

    with pytest.raises(SessionMissingError):
        async with mgr.context("fable"):
            pass


@pytest.mark.asyncio
async def test_browser_manager_real_headless_chromium_isolated_contexts(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "real_sessions"
    _write_state_file(
        sessions_dir,
        "letterboxd",
        cookies=[{"name": "lb_user", "value": "alice", "domain": "example.com", "path": "/"}],
    )
    _write_state_file(
        sessions_dir,
        "goodreads",
        cookies=[{"name": "gr_user", "value": "bob", "domain": "example.com", "path": "/"}],
    )

    mgr = BrowserManager(sessions_dir=sessions_dir)
    try:
        async with mgr.context("letterboxd") as ctx_a, mgr.context("goodreads") as ctx_b:
            cookies_a = {c["name"]: c["value"] for c in await ctx_a.cookies()}
            cookies_b = {c["name"]: c["value"] for c in await ctx_b.cookies()}
            assert cookies_a == {"lb_user": "alice"}
            assert cookies_b == {"gr_user": "bob"}
    finally:
        await mgr.close()


def test_login_redirect_detector() -> None:
    from sync.browser_manager import BROWSER_TARGET_DOMAINS, LOGIN_URLS

    assert LOGIN_URLS["comick"] == "https://comick.dev/user/login"
    assert LOGIN_URLS["fable"] == "https://app.makeitfable.com/login"
    assert LOGIN_URLS["seekuel"] == "https://seekuel.com/auth/login"
    assert "makeitfable.com" in BROWSER_TARGET_DOMAINS["fable"]
    assert BROWSER_TARGET_DOMAINS["seekuel"] == ("seekuel.com", "seekuel.app", "seekquel.app")

    assert is_login_redirect("https://letterboxd.com/sign-in/") is True
    assert is_login_redirect("https://www.goodreads.com/user/sign_in") is True
    assert is_login_redirect("https://app.thestorygraph.com/users/sign_in") is True
    assert is_login_redirect("https://www.grouvee.com/accounts/login/?next=/games/") is True
    assert is_login_redirect("https://app.makeitfable.com/login") is True
    assert is_login_redirect("https://seekuel.com/auth/login") is True
    assert is_login_redirect("https://comick.dev/user/login") is True
    assert is_login_redirect("https://letterboxd.com/film/dune-part-two/") is False
    assert is_login_redirect("https://example.com/home", title="Sign In", body_text="Password") is True


@pytest.mark.asyncio
async def test_letterboxd_sync_skips_episodic_and_writes_csv_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions_dir = tmp_path / "sessions"
    fallbacks_dir = tmp_path / "fallbacks"
    monkeypatch.setattr(settings, "FALLBACKS_DIR", str(fallbacks_dir))

    db_path = str(tmp_path / "lb.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["letterboxd"])

    mgr = BrowserManager(sessions_dir=sessions_dir)

    # 1. Episodic TV and episodic anime are skipped cleanly without launching browser or writing CSV
    tv_skip = await sync_letterboxd_item(
        {"title": "Severance", "media_type": "tv"},
        repo=repo,
        browser_manager=mgr,
    )
    assert tv_skip.status == "skipped"

    anime_tv_skip = await sync_letterboxd_item(
        {"title": "Frieren", "media_type": "anime", "anime_format": "tv"},
        repo=repo,
        browser_manager=mgr,
    )
    assert anime_tv_skip.status == "skipped"
    assert "episodic" in anime_tv_skip.detail.lower()

    # 2. Missing session writes Letterboxd CSV fallback + returns pending_retry
    movie_item = {
        "title": "Dune: Part Two",
        "media_type": "movie",
        "year": 2024,
        "author_or_director": "Denis Villeneuve",
        "external_ids": {"tmdb_id": 693134, "imdb_id": "tt15239678"},
        "target_list": "Sci-Fi Picks",
    }
    fallback_res = await sync_letterboxd_item(
        movie_item, repo=repo, mirror_to_omniwatch=True, browser_manager=mgr
    )
    assert fallback_res.status == "pending_retry"
    csv_file = fallbacks_dir / "letterboxd_fallback.csv"
    assert csv_file.exists()
    with csv_file.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1
    assert rows[0]["Title"] == "Dune: Part Two"
    assert rows[0]["tmdbID"] == "693134"
    assert "omniwatch" in rows[0]["Tags"]

    # 2b. Cloudflare challenge page triggers CSV fallback + clear message instead of 'Film not found'
    _write_state_file(sessions_dir, "letterboxd")
    cf_page = _FakePage(title="Just a moment...")
    cf_mgr = BrowserManager(
        sessions_dir=sessions_dir,
        browser_factory=lambda: _async_val(_FakeBrowser(lambda _: cf_page)),
    )
    cf_res = await sync_letterboxd_item(
        {"title": "Insidious", "media_type": "movie", "year": 2010},
        repo=repo,
        mirror_to_omniwatch=False,
        browser_manager=cf_mgr,
    )
    assert cf_res.status == "pending_retry"
    assert "Cloudflare" in cf_res.detail
    assert "csv_fallback" in cf_res.extra

    # 3. With valid session & Playwright page, anime film syncs cleanly
    _write_state_file(sessions_dir, "letterboxd")
    fake_page = _FakePage(
        elements={
            "ul.results li .film-title-wrapper a": ["Your Name."],
            "[data-action='watchlist']": ["Watchlist"],
            "a.add-this-film": ["Add to lists"],
            "label:has-text('OmniWatch'), li:has-text('OmniWatch')": ["OmniWatch"],
            "button:has-text('Save'), input[type='submit']": ["Save"],
            "textarea[name='notes'], textarea": [""],
        },
        click_urls={"ul.results li .film-title-wrapper a": "https://letterboxd.com/film/your-name/"},
    )
    fake_mgr = BrowserManager(
        sessions_dir=sessions_dir,
        browser_factory=lambda: _async_val(_FakeBrowser(lambda _: fake_page)),
    )
    anime_film_res = await sync_letterboxd_item(
        {
            "title": "Your Name.",
            "media_type": "anime",
            "anime_format": "movie",
            "year": 2016,
            "creator": "@anime_fan",
            "hook": "Gorgeous animation.",
        },
        repo=repo,
        mirror_to_omniwatch=True,
        browser_manager=fake_mgr,
    )
    assert anime_film_res.status == "synced"
    assert "Watchlist" in anime_film_res.extra["lists"]
    assert "OmniWatch" in anime_film_res.extra["lists"]

    # 4. Fast HTTP path syncs via /s/search/films + /film/<slug>/json/ + /add-to-watchlist/
    _write_state_file(
        sessions_dir,
        "letterboxd",
        cookies=[
            {"name": "letterboxd.user", "value": "alice", "domain": "letterboxd.com", "path": "/"},
            {"name": "cf_clearance", "value": "brave-only-cf", "domain": ".letterboxd.com", "path": "/"},
        ],
    )
    http_calls: list[tuple[str, str]] = []

    def lb_http_handler(request: httpx.Request) -> httpx.Response:
        assert "cf_clearance" not in request.headers.get("cookie", "")
        http_calls.append((request.method, request.url.path))
        if request.url.path.startswith("/s/search/films/"):
            return httpx.Response(200, text='<ul><li><a href="/film/insidious/">Insidious</a></li></ul>')
        if request.url.path == "/film/insidious/json/":
            return httpx.Response(
                200,
                json={
                    "result": True,
                    "csrf": "csrf-123",
                    "watchlistAction": "/film/insidious/add-to-watchlist/",
                },
            )
        if request.url.path == "/film/insidious/add-to-watchlist/":
            assert "__csrf=csrf-123" in request.content.decode("utf-8")
            return httpx.Response(200, json={"result": True, "filmInWatchlist": True})
        return httpx.Response(404)

    transport = httpx.MockTransport(lb_http_handler)
    orig_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        "sync.letterboxd.httpx.AsyncClient",
        lambda *a, **k: orig_async_client(transport=transport, **{kk: vv for kk, vv in k.items() if kk != "transport"}),
    )
    http_mgr = BrowserManager(sessions_dir=sessions_dir)
    http_res = await sync_letterboxd_item(
        {"title": "Insidious", "media_type": "movie", "year": 2010},
        repo=repo,
        mirror_to_omniwatch=False,
        browser_manager=http_mgr,
    )
    assert http_res.status == "synced"
    assert http_res.extra["via"] == "http"
    assert ("POST", "/film/insidious/add-to-watchlist/") in http_calls


async def _async_val(val: Any) -> Any:
    return val


@pytest.mark.asyncio
async def test_goodreads_sync_shelves_and_csv_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions_dir = tmp_path / "sessions"
    fallbacks_dir = tmp_path / "fallbacks"
    monkeypatch.setattr(settings, "FALLBACKS_DIR", str(fallbacks_dir))

    db_path = str(tmp_path / "gr.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["goodreads"])

    # Login redirect triggers CSV fallback + pending_retry
    _write_state_file(sessions_dir, "goodreads")
    login_page = _FakePage(
        goto_urls={"https://www.goodreads.com/search": "https://www.goodreads.com/user/sign_in"}
    )
    login_mgr = BrowserManager(
        sessions_dir=sessions_dir,
        browser_factory=lambda: _async_val(_FakeBrowser(lambda _: login_page)),
    )
    book_item = {
        "title": "Project Hail Mary",
        "media_type": "book",
        "author_or_director": "Andy Weir",
        "external_ids": {"isbn_13": "9780593135204"},
        "creator": "@booktok",
        "hook": "Must read sci-fi.",
        "target_list": "Sci-Fi",
    }
    res_expired = await sync_goodreads_item(
        book_item, repo=repo, mirror_to_omniwatch=True, browser_manager=login_mgr
    )
    assert res_expired.status == "pending_retry"
    gr_csv = fallbacks_dir / "goodreads_fallback.csv"
    assert gr_csv.exists()
    with gr_csv.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert rows[0]["ISBN13"] == "9780593135204"
    assert "Sci-Fi" in rows[0]["Bookshelves"]
    assert "omniwatch" in rows[0]["Bookshelves"]

    # Successful sync & shelf discovery
    ok_page = _FakePage(
        elements={
            "a.bookTitle": ["Project Hail Mary"],
            "button[aria-label*='Want to Read']": ["Want to Read"],
            "button[aria-label*='Shelve']": ["Shelve"],
            "label:has-text('Sci-Fi'), button:has-text('Sci-Fi')": ["Sci-Fi"],
            "label:has-text('omniwatch'), button:has-text('omniwatch')": ["omniwatch"],
            "#paginatedShelfList a, .userShelf a": ["to-read (12)", "Sci-Fi (5)"],
        },
        click_urls={"a.bookTitle": "https://www.goodreads.com/book/show/54493401"},
    )
    ok_mgr = BrowserManager(
        sessions_dir=sessions_dir,
        browser_factory=lambda: _async_val(_FakeBrowser(lambda _: ok_page)),
    )
    shelves = await fetch_goodreads_shelves(repo=repo, browser_manager=ok_mgr)
    assert [s["name"] for s in shelves] == ["to-read", "Sci-Fi"]

    res_ok = await sync_goodreads_item(
        book_item, repo=repo, mirror_to_omniwatch=True, browser_manager=ok_mgr
    )
    assert res_ok.status == "synced"
    assert "Want to Read" in res_ok.extra["shelves"]
    assert "Sci-Fi" in res_ok.extra["shelves"]
    assert "omniwatch" in res_ok.extra["shelves"]


@pytest.mark.asyncio
async def test_storygraph_fable_seekuel_and_backloggd_connectors(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    for app_name in ("storygraph", "fable", "seekuel", "backloggd"):
        _write_state_file(sessions_dir, app_name)

    db_path = str(tmp_path / "books_games.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["storygraph", "fable", "seekuel", "backloggd"])

    def page_for(kwargs: dict[str, Any]) -> _FakePage:
        state_name = Path(str(kwargs.get("storage_state") or "")).name
        if state_name.startswith("storygraph"):
            return _FakePage(
                elements={
                    ".book-title-author-and-series a[href*='/books/']": ["Dune"],
                    "button:has-text('to read')": ["to read"],
                    "a:has-text('Tags')": ["Tags"],
                    "input[name*='tag'], input[placeholder*='tag']": [""],
                },
                click_urls={
                    ".book-title-author-and-series a[href*='/books/']": "https://app.thestorygraph.com/books/1"
                },
            )
        if state_name.startswith("fable") or state_name.startswith("seekuel"):
            return _FakePage(
                elements={
                    "a[href*='/book/']": ["Dune"],
                    "button:has-text('Want to Read')": ["Want to Read"],
                },
                click_urls={"a[href*='/book/']": "https://app.makeitfable.com/book/dune"},
            )
        return _FakePage(
            elements={
                ".game-cover a[href*='/games/']": ["Elden Ring"],
                "[data-status='backlog']": ["Backlog"],
                "button:has-text('Add to List')": ["Add to List"],
                "label:has-text('omniwatch')": ["omniwatch"],
            },
            click_urls={".game-cover a[href*='/games/']": "https://backloggd.com/games/elden-ring/"},
        )

    mgr = BrowserManager(
        sessions_dir=sessions_dir,
        browser_factory=lambda: _async_val(_FakeBrowser(page_for)),
    )

    book = {"title": "Dune", "media_type": "book", "external_ids": {"isbn_13": "9780441172719"}}
    sg = await sync_storygraph_item(book, repo=repo, mirror_to_omniwatch=True, browser_manager=mgr)
    assert sg.status == "synced"
    assert "omniwatch" in sg.extra["tags"]

    fb = await sync_fable_item(book, repo=repo, browser_manager=mgr)
    assert fb.status == "synced"

    sk = await sync_seekuel_item(book, repo=repo, browser_manager=mgr)
    assert sk.status == "synced"

    game = {"title": "Elden Ring", "media_type": "game"}
    bg = await sync_backloggd_item(game, repo=repo, mirror_to_omniwatch=True, browser_manager=mgr)
    assert bg.status == "synced"
    assert "omniwatch" in bg.extra["lists"]

    # Wrong media type returns skipped cleanly
    wrong = await sync_backloggd_item(book, repo=repo, browser_manager=mgr)
    assert wrong.status == "skipped"


@pytest.mark.asyncio
async def test_grouvee_http_session_post_and_playwright_fallback(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    _write_state_file(
        sessions_dir,
        "grouvee",
        cookies=[
            {"name": "sessionid", "value": "gv-sess-123", "domain": ".grouvee.com", "path": "/"},
            {"name": "csrftoken", "value": "gv-csrf-456", "domain": ".grouvee.com", "path": "/"},
        ],
    )

    db_path = str(tmp_path / "grouvee.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["grouvee"])

    posted_shelves: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/shelves/":
            return httpx.Response(
                200,
                text='<a href="/shelves/10-wishlist/">Wishlist</a><a href="/shelves/22-cozy/">Cozy</a>',
            )
        if request.url.path == "/search/":
            return httpx.Response(200, text='<a href="/games/41181-hades/">Hades</a>')
        if request.url.path == "/games/add_to_shelf/":
            assert request.headers.get("X-CSRFToken") == "gv-csrf-456"
            body = request.content.decode("utf-8")
            for shelf in ("Wishlist", "Cozy", "OmniWatch"):
                if f"shelf={shelf}" in body:
                    posted_shelves.append(shelf)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    mgr = BrowserManager(sessions_dir=sessions_dir)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        shelves = await fetch_grouvee_shelves(repo=repo, browser_manager=mgr, client=client)
        assert [s["name"] for s in shelves] == ["Wishlist", "Cozy"]

        res = await sync_grouvee_item(
            {"title": "Hades", "media_type": "game", "target_list": "Cozy"},
            repo=repo,
            mirror_to_omniwatch=True,
            browser_manager=mgr,
            client=client,
        )
        assert res.status == "synced"
        assert posted_shelves == ["Wishlist", "Cozy", "OmniWatch"]


@pytest.mark.asyncio
async def test_dispatcher_isolates_browser_failures_and_skips_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "OBSIDIAN_INBOX_FILE", str(tmp_path / "Inbox.md"))
    monkeypatch.setattr(settings, "OBSIDIAN_MEDIA_ROOT", str(tmp_path / "Media"))
    monkeypatch.setattr(settings, "FALLBACKS_DIR", str(tmp_path / "fallbacks"))

    db_path = str(tmp_path / "disp_phase4.db")
    await init_db(db_path)
    repo = Repository(db_path)
    # Enable goodreads (missing session -> pending_retry + CSV) and obsidian (succeeds);
    # keep storygraph/fable/seekuel disabled -> skipped without pending_retry rows
    await repo.set_enabled_targets(["goodreads", "obsidian"])

    mgr = BrowserManager(sessions_dir=tmp_path / "sessions")
    dispatcher = SyncDispatcher(repo, browser_manager=mgr)

    item = await repo.upsert_ledger_item(
        title="The Three-Body Problem",
        media_type="book",
        year=2008,
        author_or_director="Cixin Liu",
        external_ids={"isbn_13": "9780765377067"},
        creator="@scifi_reader",
        hook="Mind-bending cosmic sociology.",
    )
    results = await dispatcher.dispatch_item(item)
    by_target = {r.target: r for r in results}

    assert by_target["goodreads"].status == "pending_retry"
    assert by_target["obsidian"].status == "synced"
    assert "storygraph" not in by_target
    assert (tmp_path / "fallbacks" / "goodreads_fallback.csv").exists()

    logs = await repo.list_sync_logs()
    assert {l["target"]: l["status"] for l in logs} == {
        "goodreads": "pending_retry",
        "obsidian": "synced",
    }


def test_audit_page_shows_browser_session_status_and_1click_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        sessions_dir = tmp_path / "sessions"
        _write_state_file(
            sessions_dir,
            "letterboxd",
            cookies=[
                {
                    "name": "letterboxd.user",
                    "value": "alice",
                    "domain": "letterboxd.com",
                    "path": "/",
                }
            ],
        )
        monkeypatch.setattr(settings, "SESSIONS_DIR", str(sessions_dir))

        triggered: list[str] = []

        async def fake_login_runner(target: str) -> None:
            triggered.append(target)

        app = create_app(db_path=str(tmp_path / "audit_phase4.db"))
        app.state.login_runner = fake_login_runner

        with TestClient(app) as client:
            audit_resp = client.get("/audit")
            assert audit_resp.status_code == 200
            assert "Session Saved" in audit_resp.text
            assert "Login Needed" in audit_resp.text
            assert "1-Click Login" in audit_resp.text
            assert "Re-login" in audit_resp.text
            assert "Phase 4" not in audit_resp.text

            login_resp = client.post("/audit/login/goodreads")
            assert login_resp.status_code == 200
            assert "Goodreads" in login_resp.text
            assert triggered == ["goodreads"]

            bad_resp = client.post("/audit/login/trakt")
            assert bad_resp.status_code == 404


def test_browser_executable_detection_priority_and_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "BROWSER_EXECUTABLE_PATH", "")

    # 1. Explicit override takes precedence (supports surrounding quotes)
    custom_exe = tmp_path / "custom-browser.exe"
    custom_exe.write_text("exe", encoding="utf-8")
    assert (
        find_browser_executable(
            f'"{custom_exe}"',
            platform_name="win32",
            env={},
        )
        == str(custom_exe)
    )

    local_app = tmp_path / "LocalAppData"
    local_chrome = local_app / "Google" / "Chrome" / "Application" / "chrome.exe"
    local_brave = local_app / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe"
    local_chrome.parent.mkdir(parents=True, exist_ok=True)
    local_brave.parent.mkdir(parents=True, exist_ok=True)
    local_chrome.write_text("chrome", encoding="utf-8")
    local_brave.write_text("brave", encoding="utf-8")

    # Simulate only %LOCALAPPDATA% installs existing (hide Program Files / Program Files (x86) installs)
    orig_is_file = Path.is_file

    def fake_is_file_no_program_files(self: Path) -> bool:
        if "Program Files" in str(self):
            return False
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_file", fake_is_file_no_program_files)

    # 2. OS default browser (e.g. Brave) takes priority over Chrome when env is None
    monkeypatch.setattr(
        "sync.browser_manager.detect_default_browser_executable",
        lambda **_: str(local_brave),
    )
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    assert (
        find_browser_executable(
            str(tmp_path / "does-not-exist.exe"),
            platform_name="win32",
        )
        == str(local_brave)
    )

    # 3. Without OS default browser, fallback prefers Brave -> Chrome -> Edge
    monkeypatch.setattr("sync.browser_manager.detect_default_browser_executable", lambda **_: None)
    detected_brave = find_browser_executable(
        "",
        platform_name="win32",
        env={"LOCALAPPDATA": str(local_app)},
    )
    assert detected_brave == str(local_brave)

    local_brave.unlink()
    detected_chrome = find_browser_executable(
        "",
        platform_name="win32",
        env={"LOCALAPPDATA": str(local_app)},
    )
    assert detected_chrome == str(local_chrome)

    # 4. Removing Chrome falls back to Microsoft Edge (x86 Program Files)
    local_chrome.unlink()
    edge_path_str = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

    def fake_is_file_edge_only(self: Path) -> bool:
        return str(self) == edge_path_str

    monkeypatch.setattr(Path, "is_file", fake_is_file_edge_only)
    assert (
        find_browser_executable(
            "",
            platform_name="win32",
            env={"LOCALAPPDATA": str(local_app)},
        )
        == edge_path_str
    )

    monkeypatch.setattr(Path, "is_file", orig_is_file)

    # 5. Non-Windows without override returns None (falls back to bundled Chromium)
    assert find_browser_executable("", platform_name="linux", env={"LOCALAPPDATA": str(local_app)}) is None

    # 6. Windows with no installed browsers returns None
    monkeypatch.setattr(Path, "is_file", fake_is_file_no_program_files)
    assert find_browser_executable("", platform_name="win32", env={"LOCALAPPDATA": str(tmp_path / "empty")}) is None


@pytest.mark.asyncio
async def test_patchright_clean_launch_args_and_cdp_login_session_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    brave_exe = tmp_path / "brave.exe"
    brave_exe.write_text("brave", encoding="utf-8")
    monkeypatch.setattr(settings, "BROWSER_EXECUTABLE_PATH", str(brave_exe))

    win_headed = build_chromium_launch_kwargs(headless=False, platform_name="win32")
    assert win_headed["headless"] is False
    assert win_headed["executable_path"] == str(brave_exe)
    assert win_headed["args"] == ["--no-first-run"]
    assert "ignore_default_args" not in win_headed

    win_headless = build_chromium_launch_kwargs(headless=True, platform_name="win32")
    assert win_headless["headless"] is True
    assert win_headless["executable_path"] == str(brave_exe)
    assert win_headless["args"] == ["--no-first-run"]
    for forbidden in (
        "--disable-gpu",
        "--disable-gpu-compositing",
        "--disable-direct-composition",
        "--use-angle=swiftshader",
        "--in-process-gpu",
    ):
        assert forbidden not in win_headless["args"]

    # Verify background sync BrowserManager._ensure_browser uses patchright.async_api with clean args
    launched_sync_kwargs: list[dict[str, Any]] = []

    class _SyncFakeBrowser:
        def is_connected(self) -> bool:
            return True

        async def new_context(self, **kwargs: Any) -> Any:
            return kwargs

        async def close(self) -> None:
            pass

    class _SyncFakeChromium:
        async def launch(self, **kwargs: Any) -> _SyncFakeBrowser:
            launched_sync_kwargs.append(kwargs)
            return _SyncFakeBrowser()

    class _SyncFakePlaywright:
        def __init__(self) -> None:
            self.chromium = _SyncFakeChromium()

        async def start(self) -> _SyncFakePlaywright:
            return self

        async def stop(self) -> None:
            pass

    monkeypatch.setattr("sync.browser_manager.async_playwright", lambda: _SyncFakePlaywright())
    sessions_dir = tmp_path / "sessions"
    _write_state_file(sessions_dir, "letterboxd", cookies=[{"name": "cf_clearance", "value": "xyz"}])
    sync_mgr = BrowserManager(sessions_dir=sessions_dir)
    browser_obj = await sync_mgr._ensure_browser()
    assert isinstance(browser_obj, _SyncFakeBrowser)
    assert launched_sync_kwargs == [
        {
            "headless": True,
            "args": ["--no-first-run"],
            "executable_path": str(brave_exe),
        }
    ]
    await sync_mgr.close()

    monkeypatch.setattr(settings, "BROWSER_EXECUTABLE_PATH", "")
    bundled_mgr = BrowserManager(sessions_dir=sessions_dir)
    await bundled_mgr._ensure_browser()
    assert launched_sync_kwargs[-1] == {"headless": True, "args": ["--no-first-run"]}
    await bundled_mgr.close()
    monkeypatch.setattr(settings, "BROWSER_EXECUTABLE_PATH", str(brave_exe))

    # Verify run_headed_login spawns real browser via subprocess.Popen, polls /json/version,
    # and snapshots cookies via raw browser-level CDP Storage.getCookies (zero Playwright tab flickering!)
    popen_calls: list[tuple[list[str], dict[str, Any]]] = []
    version_polls: list[str] = []
    ws_urls_connected: list[str] = []
    cdp_methods_called: list[str] = []

    class _FakePopen:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            popen_calls.append((cmd, kwargs))
            self.returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

    class _ProbeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _ = args, kwargs

        async def __aenter__(self) -> _ProbeAsyncClient:
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            _ = exc_type, exc, tb

        async def get(self, url: str) -> httpx.Response:
            version_polls.append(url)
            port_part = url.split(":")[2].split("/")[0]
            return httpx.Response(
                200,
                json={
                    "Browser": "Brave/158.0",
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:{port_part}/devtools/browser/test-id",
                },
            )

    class _FakeWS:
        def __init__(self, proc_ref: _FakePopen) -> None:
            self._proc = proc_ref
            self._pending: list[tuple[int, str]] = []

        async def __aenter__(self) -> _FakeWS:
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            _ = exc_type, exc, tb

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            cdp_methods_called.append(msg["method"])
            self._pending.append((msg["id"], msg["method"]))

        async def recv(self) -> str:
            req_id, method = self._pending.pop(0)
            if method == "Target.getTargets":
                return json.dumps(
                    {
                        "id": req_id,
                        "result": {
                            "targetInfos": [
                                {
                                    "targetId": "T1",
                                    "type": "page",
                                    "url": "https://letterboxd.com/",
                                    "title": "Letterboxd",
                                }
                            ]
                        },
                    }
                )
            if method == "Target.attachToTarget":
                return json.dumps({"id": req_id, "result": {"sessionId": "target-session-1"}})
            if method == "Runtime.evaluate":
                return json.dumps(
                    {
                        "id": req_id,
                        "result": {
                            "result": {
                                "type": "object",
                                "subtype": "array",
                                "value": [{"name": "session_token", "value": "local-session"}],
                            }
                        },
                    }
                )
            # Simulate user closing the browser right after the first cookie snapshot.
            self._proc.returncode = 0
            return json.dumps(
                {
                    "id": req_id,
                    "result": {
                        "cookies": [
                            {
                                "name": "letterboxd.user",
                                "value": "pass",
                                "domain": ".letterboxd.com",
                                "path": "/",
                                "session": True,
                                "expires": -1,
                                "httpOnly": True,
                                "secure": True,
                                "sameSite": "Lax",
                                "partitionKey": {
                                    "topLevelSite": "https://letterboxd.com",
                                    "hasCrossSiteAncestor": False,
                                },
                            },
                            {
                                "name": "ccsid",
                                "value": "foreign-cookie",
                                "domain": "www.goodreads.com",
                                "path": "/",
                            },
                        ]
                    },
                }
            )

    def fake_ws_connect(url: str, **kwargs: Any) -> _FakeWS:
        _ = kwargs
        ws_urls_connected.append(url)
        return _FakeWS(last_proc_holder[0])

    last_proc_holder: list[_FakePopen] = []

    def tracking_popen(cmd: list[str], **kwargs: Any) -> _FakePopen:
        proc = _FakePopen(cmd, **kwargs)
        last_proc_holder.append(proc)
        return proc

    def fail_if_playwright_used() -> Any:
        raise AssertionError("attach_cdp_login must not call async_playwright connect_over_cdp!")

    monkeypatch.setattr("sync.browser_manager.subprocess.Popen", tracking_popen)
    monkeypatch.setattr("sync.browser_manager.httpx.AsyncClient", _ProbeAsyncClient)
    monkeypatch.setattr("sync.browser_manager.websockets.connect", fake_ws_connect)
    monkeypatch.setattr("sync.browser_manager.async_playwright", fail_if_playwright_used)

    mgr = BrowserManager(sessions_dir=sessions_dir)
    saved_path = await mgr.run_headed_login("letterboxd", timeout_seconds=5, wait_for_enter=False)

    assert saved_path == sessions_dir / "letterboxd_state.json"
    assert saved_path.exists()
    saved_data = json.loads(saved_path.read_text(encoding="utf-8"))
    assert saved_data["origins"] == [
        {
            "origin": "https://letterboxd.com",
            "localStorage": [{"name": "session_token", "value": "local-session"}],
        }
    ]
    assert len(saved_data["cookies"]) == 1
    assert saved_data["cookies"][0]["name"] == "letterboxd.user"
    assert saved_data["cookies"][0]["value"] == "pass"
    assert saved_data["cookies"][0]["partitionKey"] == "https://letterboxd.com"
    assert saved_data["cookies"][0]["_crHasCrossSiteAncestor"] is False
    assert len(popen_calls) == 1
    cmd = popen_calls[0][0]
    popen_kwargs = popen_calls[0][1]
    assert "creationflags" not in popen_kwargs
    assert cmd[0] == str(brave_exe)
    resolved_profile = str((sessions_dir / "login_profile").resolve())
    assert f"--user-data-dir={resolved_profile}" in cmd
    port_flags = [arg for arg in cmd if arg.startswith("--remote-debugging-port=")]
    assert len(port_flags) == 1
    chosen_port = int(port_flags[0].split("=", 1)[1])
    assert chosen_port > 0
    assert "--remote-debugging-address=127.0.0.1" in cmd
    assert "--no-first-run" in cmd
    assert "--no-default-browser-check" in cmd
    assert cmd[-1] == "https://letterboxd.com/sign-in/"
    assert version_polls == [f"http://127.0.0.1:{chosen_port}/json/version"]
    assert ws_urls_connected == [f"ws://127.0.0.1:{chosen_port}/devtools/browser/test-id"]
    assert cdp_methods_called == [
        "Target.getTargets",
        "Storage.getCookies",
        "Target.attachToTarget",
        "Runtime.evaluate",
    ]
    assert (sessions_dir / "login_profile").is_dir()

    # Verify early browser exit reports stderr log cleanly before connecting
    stderr_file = sessions_dir / "early_exit.stderr.log"
    stderr_file.write_text("FATAL: profile locked or GPU crash\n", encoding="utf-8")

    class _ExitedProc:
        _omni_cdp_port = 9555
        _omni_stderr_path = stderr_file

        def poll(self) -> int:
            return 21

    with pytest.raises(RuntimeError, match="FATAL: profile locked or GPU crash"):
        await mgr.attach_cdp_login("letterboxd", proc=_ExitedProc(), state_path=saved_path)


def test_netscape_cookies_txt_sync_and_safe_selector_helper(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    netscape = (
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.letterboxd.com\tTRUE\t/\tTRUE\t1893456000\tlb_sess\tsecret123\n"
        ".goodreads.com\tTRUE\t/\tFALSE\t0\tubid-main\tabc456\n"
        ".unrelated.example\tTRUE\t/\tFALSE\t0\tfoo\tbar\n"
    )
    updated = sync_sessions_from_cookies_txt(netscape, sessions_dir=sessions_dir)
    assert set(updated) == {"letterboxd", "goodreads"}

    lb_state = json.loads((sessions_dir / "letterboxd_state.json").read_text(encoding="utf-8"))
    assert lb_state["cookies"][0]["name"] == "lb_sess"
    assert lb_state["cookies"][0]["httpOnly"] is True
    assert lb_state["cookies"][0]["secure"] is True

    gr_state = json.loads((sessions_dir / "goodreads_state.json").read_text(encoding="utf-8"))
    assert gr_state["cookies"][0]["name"] == "ubid-main"
    assert gr_state["cookies"][0]["expires"] == -1

    assert has_text_selector("label", "OmniWatch") == "label:has-text('OmniWatch')"
    assert has_text_selector("label", "Sci-Fi's Best") == 'label:has-text("Sci-Fi\'s Best")'
    # Verify cdp_cookies_to_storage_state ignores nameless entries
    normalized = cdp_cookies_to_storage_state([{"name": "", "value": "x"}])
    assert normalized == {"cookies": [], "origins": []}


def test_connections_single_browser_login_button_cdp_spawn_and_duplicate_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    env_path = tmp_path / ".env"
    example_path = Path(".env.example")
    orig_sessions = settings.SESSIONS_DIR
    orig_browser_exe = settings.BROWSER_EXECUTABLE_PATH
    orig_environ = dict(os.environ)
    monkeypatch.setattr(settings, "SESSIONS_DIR", str(sessions_dir))

    popen_calls: list[list[str]] = []

    class _FakeBrowserProc:
        def __init__(self, cmd: list[str]) -> None:
            self.cmd = cmd
            self.returncode: int | None = 1 if "makeitfable.com" in cmd[-1] else None

        def poll(self) -> int | None:
            return self.returncode

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeBrowserProc:
        _ = kwargs
        popen_calls.append(cmd)
        return _FakeBrowserProc(cmd)

    attach_events: dict[str, asyncio.Event] = {}

    async def fake_attach_cdp_login(
        self: BrowserManager,
        app_name: str,
        **kwargs: Any,
    ) -> Path:
        _ = kwargs
        ev = asyncio.Event()
        attach_events[app_name] = ev
        await ev.wait()
        state_path = self.session_path(app_name)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        from sync.browser_manager import BROWSER_TARGET_DOMAINS

        dom = BROWSER_TARGET_DOMAINS[app_name][0]
        cname = "letterboxd.user" if app_name == "letterboxd" else "session_tok"
        state_path.write_text(
            json.dumps({"cookies": [{"name": cname, "value": "123", "domain": f".{dom}", "path": "/"}]}),
            encoding="utf-8",
        )
        return state_path

    monkeypatch.setattr("sync.browser_manager.subprocess.Popen", fake_popen)
    monkeypatch.setattr(BrowserManager, "attach_cdp_login", fake_attach_cdp_login)

    app = create_app(
        db_path=str(tmp_path / "lock_test.db"),
        env_path=env_path,
        env_example_path=example_path,
    )
    app.state.login_startup_grace_seconds = 0.01

    try:
        with TestClient(app) as client:
            # 1. Override BROWSER_EXECUTABLE_PATH via /connections/env
            custom_exe = tmp_path / "chrome-override.exe"
            custom_exe.write_text("exe", encoding="utf-8")
            env_resp = client.post(
                "/connections/env",
                data={
                    "BROWSER_EXECUTABLE_PATH": str(custom_exe),
                    "SESSIONS_DIR": str(sessions_dir),
                },
            )
            assert env_resp.status_code == 200
            assert 'id="browser-env-active"' in env_resp.text
            assert str(custom_exe) in env_resp.text
            assert settings.BROWSER_EXECUTABLE_PATH == str(custom_exe)

            conn_page = client.get("/connections")
            assert conn_page.status_code == 200
            assert "BROWSER_EXECUTABLE_PATH" in conn_page.text
            assert str(custom_exe) in conn_page.text
            # Single clean Browser Login button per browser-tracker card (no cookie import/paste clutter)
            assert conn_page.text.count("🌐 Browser Login") == 9
            assert "Import Cookies" not in conn_page.text
            assert "Paste Cookies" not in conn_page.text

            # 2. First click on letterboxd spawns chrome via Popen with resolved login_profile + dynamic port + loopback address
            first = client.post("/connections/browser/letterboxd/login")
            assert first.status_code == 200
            assert len(popen_calls) == 1
            assert popen_calls[0][0] == str(custom_exe)
            assert f"--user-data-dir={str((sessions_dir / 'login_profile').resolve())}" in popen_calls[0]
            assert any(arg.startswith("--remote-debugging-port=") for arg in popen_calls[0])
            assert "--remote-debugging-address=127.0.0.1" in popen_calls[0]
            assert "--no-first-run" in popen_calls[0]
            assert popen_calls[0][-1] == "https://letterboxd.com/sign-in/"
            assert 'hx-get="/connections/browser/letterboxd/status"' in first.text
            assert 'hx-trigger="every 2s"' in first.text
            assert "disabled" in first.text

            # Status polling endpoint never respawns browser
            poll = client.get("/connections/browser/letterboxd/status")
            assert poll.status_code == 200
            assert len(popen_calls) == 1

            # 3. Duplicate click on letterboxd (Connections & Audit) does NOT spawn another process
            dup = client.post("/connections/browser/letterboxd/login")
            assert dup.status_code == 200
            assert "already open" in dup.text.lower()
            assert len(popen_calls) == 1

            audit_dup = client.post("/audit/login/letterboxd")
            assert audit_dup.status_code == 200
            assert "already open" in audit_dup.text.lower()
            assert len(popen_calls) == 1

            # 4. Different target (goodreads) is NOT blocked by letterboxd's per-app lock
            other = client.post("/connections/browser/goodreads/login")
            assert other.status_code == 200
            assert len(popen_calls) == 2

            # 5. Immediate launch failure renders Launch Failed badge without polling retry
            fail = client.post("/connections/browser/fable/login")
            assert fail.status_code == 200
            assert "Launch Failed" in fail.text
            assert "exit code 1" in fail.text
            assert 'hx-trigger="every 2s"' not in fail.text

            # 6. Pre-login/foreign cookies never count as Session Active, and Clear resets active cards
            (sessions_dir / "seekuel_state.json").write_text(
                json.dumps(
                    {
                        "cookies": [
                            {
                                "name": "letterboxd.user",
                                "value": "abc",
                                "domain": "letterboxd.com",
                                "path": "/",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            seekuel_status = client.get("/connections/browser/seekuel/status")
            assert seekuel_status.status_code == 200
            assert "Login Needed" in seekuel_status.text
            assert "Session Active" not in seekuel_status.text

            (sessions_dir / "comick_state.json").write_text(
                json.dumps(
                    {
                        "cookies": [
                            {
                                "name": "better-auth.session_token",
                                "value": "tok-123",
                                "domain": ".comick.dev",
                                "path": "/",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            comick_active = client.get("/connections/browser/comick/status")
            assert comick_active.status_code == 200
            assert "Session Active" in comick_active.text
            assert "Clear" in comick_active.text

            comick_cleared = client.post("/connections/browser/comick/clear")
            assert comick_cleared.status_code == 200
            assert "Login Needed" in comick_cleared.text
            assert not (sessions_dir / "comick_state.json").exists()
    finally:
        for ev in attach_events.values():
            ev.set()
        os.environ.clear()
        os.environ.update(orig_environ)
        reload_settings(env_path=tmp_path / "nonexistent.env")
        monkeypatch.setattr(settings, "SESSIONS_DIR", orig_sessions)
        monkeypatch.setattr(settings, "BROWSER_EXECUTABLE_PATH", orig_browser_exe)


@pytest.mark.asyncio
async def test_cdp_login_rejects_foreign_and_prelogin_cookies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    mgr = BrowserManager(sessions_dir=sessions_dir)

    # Foreign / pre-login / Cloudflare / ad-tech cookies must never authenticate another target
    assert (
        is_authenticated_storage_state(
            "seekuel",
            {
                "cookies": [
                    {"name": "letterboxd.user", "value": "u1", "domain": "letterboxd.com"},
                    {"name": "sq_seasonal_palette", "value": "dark", "domain": "seekquel.app"},
                ]
            },
        )
        is False
    )
    assert is_authenticated_storage_state("seekuel", {"cookies": [{"name": "auth_token", "value": "jwt", "domain": "seekquel.app"}]}) is True
    assert is_authenticated_storage_state("seekuel", {"cookies": [{"name": "auth_token", "value": "jwt", "domain": "seekuel.app"}]}) is True
    assert is_authenticated_storage_state(
        "seekuel",
        {
            "origins": [
                {
                    "origin": "https://seekuel.com",
                    "localStorage": [{"name": "auth_token", "value": "jwt"}],
                }
            ]
        },
    ) is True
    assert is_authenticated_storage_state(
        "seekuel",
        {
            "origins": [
                {
                    "origin": "https://unrelated.example",
                    "localStorage": [{"name": "auth_token", "value": "jwt"}],
                }
            ]
        },
    ) is False
    assert is_authenticated_storage_state("storygraph", {"cookies": [{"name": "cf_clearance", "value": "cf", "domain": ".thestorygraph.com"}]}) is False
    assert is_authenticated_storage_state("comick", {"cookies": [{"name": "cf_clearance", "value": "cf", "domain": ".comick.dev"}, {"name": "_ga", "value": "1", "domain": ".comick.dev"}]}) is False
    assert is_authenticated_storage_state("fable", {"cookies": [{"name": "_dd_s", "value": "1", "domain": "fable.co"}, {"name": "geoIpCountrySet", "value": "US", "domain": "fable.co"}]}) is False
    assert is_authenticated_storage_state("grouvee", {"cookies": [{"name": "csrftoken", "value": "x", "domain": "www.grouvee.com"}, {"name": "grouvee_landing", "value": "1", "domain": "www.grouvee.com"}]}) is False
    assert is_authenticated_storage_state("grouvee", {"cookies": [{"name": "sessionid", "value": "s1", "domain": "www.grouvee.com"}]}) is True
    assert is_authenticated_storage_state("goodreads", {"cookies": [{"name": "ccsid", "value": "1", "domain": "www.goodreads.com"}, {"name": "session-token", "value": "st", "domain": ".goodreads.com"}]}) is False
    assert is_authenticated_storage_state("goodreads", {"cookies": [{"name": "at-main", "value": "Atza|real", "domain": ".goodreads.com"}]}) is True

    # Verify Backloggd pre-login _backloggd_session on /users/sign_in/ is NOT written while still on login URL,
    # and reused tab closure stops attach_cdp_login cleanly.
    stage = {"url": "https://backloggd.com/users/sign_in/", "closed": False}

    class _FakeProbeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _ = args, kwargs

        async def __aenter__(self) -> _FakeProbeClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            _ = args

        async def get(self, url: str) -> httpx.Response:
            if url.endswith("/json/version"):
                return httpx.Response(
                    200,
                    json={"webSocketDebuggerUrl": "ws://127.0.0.1:9444/devtools/browser/b1"},
                )
            return httpx.Response(200, text="ok")

    class _PreloginThenCloseWS:
        def __init__(self) -> None:
            self._pending: list[tuple[int, str]] = []
            self._polls = 0

        async def __aenter__(self) -> _PreloginThenCloseWS:
            return self

        async def __aexit__(self, *args: Any) -> None:
            _ = args

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            self._pending.append((msg["id"], msg["method"]))

        async def recv(self) -> str:
            req_id, method = self._pending.pop(0)
            if method == "Target.getTargets":
                self._polls += 1
                infos = (
                    []
                    if self._polls >= 3
                    else [
                        {
                            "targetId": "TAB_BG",
                            "type": "page",
                            "url": stage["url"],
                            "title": "Backloggd",
                        }
                    ]
                )
                return json.dumps({"id": req_id, "result": {"targetInfos": infos}})
            return json.dumps(
                {
                    "id": req_id,
                    "result": {
                        "cookies": [
                            {
                                "name": "_backloggd_session",
                                "value": "prelogin-csrf-session",
                                "domain": ".backloggd.com",
                                "path": "/",
                            }
                        ]
                    },
                }
            )

    monkeypatch.setattr("sync.browser_manager.httpx.AsyncClient", _FakeProbeClient)
    monkeypatch.setattr("sync.browser_manager.websockets.connect", lambda *a, **k: _PreloginThenCloseWS())

    bg_path = sessions_dir / "backloggd_state.json"
    await mgr.attach_cdp_login(
        "backloggd",
        cdp_port=9444,
        state_path=bg_path,
        timeout_seconds=10,
        snapshot_interval=0.01,
        cdp_poll_interval=0.01,
        reused_existing=False,
    )
    assert not bg_path.exists()
    assert clear_browser_session("backloggd", sessions_dir=sessions_dir) is False

    # Verify try_open_tab_in_existing_login_browser reuses omniwatch_cdp_port even when DevToolsActivePort is missing
    from sync.browser_manager import try_open_tab_in_existing_login_browser

    class _ReuseWS:
        def __init__(self) -> None:
            self._pending: list[int] = []

        async def __aenter__(self) -> _ReuseWS:
            return self

        async def __aexit__(self, *args: Any) -> None:
            _ = args

        async def send(self, raw: str) -> None:
            self._pending.append(json.loads(raw)["id"])

        async def recv(self) -> str:
            return json.dumps({"id": self._pending.pop(0), "result": {"targetId": "TAB_REUSED"}})

    (sessions_dir / "login_profile").mkdir(parents=True, exist_ok=True)
    (sessions_dir / "login_profile" / "omniwatch_cdp_port").write_text("9444", encoding="utf-8")
    monkeypatch.setattr("sync.browser_manager.websockets.connect", lambda *a, **k: _ReuseWS())
    reused = await try_open_tab_in_existing_login_browser("fable", sessions_dir=sessions_dir)
    assert reused == (9444, sessions_dir / "fable_state.json", "TAB_REUSED")
