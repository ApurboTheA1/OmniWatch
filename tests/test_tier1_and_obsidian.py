from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
from urllib.parse import parse_qs

from fastapi.testclient import TestClient
import httpx
import pytest
import yaml

from ai.schemas import ExtractedItem, ExtractionResult
from config import settings
from db.database import init_db
from db.repository import Repository
from main import create_app
from resolvers import ResolvedMetadata
from sync import (
    SyncDispatcher,
    fetch_anilist_custom_lists,
    fetch_hardcover_custom_lists,
    fetch_trakt_custom_lists,
    sync_anilist_item,
    sync_hardcover_item,
    sync_mal_item,
    sync_obsidian_item,
    sync_trakt_item,
)


def _json_response(payload: object, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code=status_code, json=payload)


@pytest.mark.asyncio
async def test_trakt_sync_watchlist_custom_list_and_mirror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "TRAKT_CLIENT_ID", "trakt-cid")
    monkeypatch.setattr(settings, "TRAKT_CLIENT_SECRET", "trakt-sec")

    db_path = str(tmp_path / "trakt.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["trakt"])
    await repo.set_setting("trakt_access_token", "expired-tok")
    await repo.set_setting("trakt_refresh_token", "ref-tok")

    calls: list[tuple[str, str, dict[str, object]]] = []
    lists_created = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal lists_created
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        calls.append((request.method, path, body))

        if path == "/oauth/token":
            return _json_response({"access_token": "fresh-tok", "refresh_token": "fresh-ref"})

        auth = request.headers.get("Authorization")
        if path == "/sync/watchlist" and auth == "Bearer expired-tok":
            return _json_response({"error": "unauthorized"}, status_code=401)
        if path == "/sync/watchlist":
            return _json_response({"added": {"movies": 1}})
        if request.method == "GET" and path == "/users/me/lists":
            if not lists_created:
                return _json_response([{"name": "Sci-Fi Vault", "ids": {"slug": "sci-fi-vault"}}])
            return _json_response(
                [
                    {"name": "Sci-Fi Vault", "ids": {"slug": "sci-fi-vault"}},
                    {"name": "OmniWatch", "ids": {"slug": "omniwatch"}},
                ]
            )
        if request.method == "POST" and path == "/users/me/lists":
            lists_created = True
            return _json_response({"name": "OmniWatch", "ids": {"slug": "omniwatch"}}, status_code=201)
        if request.method == "POST" and path.startswith("/users/me/lists/"):
            return _json_response({"added": {"movies": 1}}, status_code=201)
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetched = await fetch_trakt_custom_lists(repo=repo, access_token="fresh-tok", client=client)
        assert fetched == [{"id": "sci-fi-vault", "name": "Sci-Fi Vault", "slug": "sci-fi-vault"}]

        item = {
            "title": "Your Name.",
            "media_type": "anime",
            "anime_format": "movie",
            "year": 2016,
            "external_ids": {"tmdb_id": 372058},
            "creator": "@anime_guru",
            "hook": "Breathtaking animated romance.",
            "target_list": "Sci-Fi Vault",
        }
        res = await sync_trakt_item(item, repo=repo, mirror_to_omniwatch=True, client=client)
        assert res.status == "synced"
        assert res.extra["bucket"] == "movies"
        assert "OmniWatch" in res.extra["lists"]
        assert await repo.get_setting("trakt_access_token") == "fresh-tok"

        # Disabled target returns skipped cleanly without HTTP calls
        await repo.set_enabled_targets([])
        skipped = await sync_trakt_item(item, repo=repo, client=client)
        assert skipped.status == "skipped"


@pytest.mark.asyncio
async def test_trakt_concurrent_batch_recovers_from_mirror_list_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "TRAKT_CLIENT_ID", "trakt-concurrent-cid")
    db_path = str(tmp_path / "trakt_concurrent.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["trakt"])
    await repo.set_setting("trakt_access_token", "trakt-concurrent-token")
    await repo.set_obsidian_settings(
        obsidian_inbox_enabled=False,
        obsidian_split_by_folder=False,
        mirror_to_omniwatch_list=True,
    )

    mirror_list_exists = False
    create_calls = 0
    mirror_item_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal mirror_list_exists, create_calls, mirror_item_calls
        path = request.url.path
        if path == "/sync/watchlist":
            return _json_response({"added": {"movies": 1}})
        if request.method == "GET" and path == "/users/me/lists":
            if mirror_list_exists:
                return _json_response(
                    [{"name": "OmniWatch", "ids": {"slug": "omniwatch"}}]
                )
            return _json_response([])
        if request.method == "POST" and path == "/users/me/lists":
            create_calls += 1
            mirror_list_exists = True
            return _json_response({"error": "list was created concurrently"}, status_code=409)
        if request.method == "POST" and path == "/users/me/lists/omniwatch/items":
            mirror_item_calls += 1
            return _json_response({"added": {"movies": 1}}, status_code=201)
        return _json_response({"error": "unexpected request"}, status_code=404)

    items = [
        {
            "title": f"Concurrent Movie {index}",
            "media_type": "movie",
            "year": 2024,
            "external_ids": {"tmdb_id": index},
        }
        for index in range(1, 5)
    ]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        dispatcher = SyncDispatcher(repo, client=client)
        results = await dispatcher.dispatch_batch(items)

    assert len(results) == len(items)
    assert all(result.status == "synced" for result in results)
    assert create_calls == 1
    assert mirror_item_calls == len(items)


@pytest.mark.asyncio
async def test_trakt_mirror_list_limit_does_not_fail_watchlist_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "TRAKT_CLIENT_ID", "trakt-list-limit-cid")
    db_path = str(tmp_path / "trakt_list_limit.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["trakt"])
    await repo.set_setting("trakt_access_token", "trakt-list-limit-token")
    await repo.set_obsidian_settings(
        obsidian_inbox_enabled=False,
        obsidian_split_by_folder=False,
        mirror_to_omniwatch_list=True,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sync/watchlist":
            return _json_response({"added": {"movies": 1}})
        if request.method == "GET" and request.url.path == "/users/me/lists":
            return _json_response([])
        if request.method == "POST" and request.url.path == "/users/me/lists":
            return _json_response({"error": "custom list limit reached"}, status_code=420)
        return _json_response({"error": "unexpected request"}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await sync_trakt_item(
            {"title": "List Limit Movie", "media_type": "movie"},
            repo=repo,
            client=client,
        )

    assert result.status == "synced"
    assert result.extra["lists"] == ["watchlist"]


@pytest.mark.asyncio
async def test_mal_sync_anime_and_manga(tmp_path: Path) -> None:
    db_path = str(tmp_path / "mal.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["mal"])
    await repo.set_setting("mal_access_token", "mal-tok")

    recorded: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v2/manga":
            return _json_response({"data": [{"node": {"id": 2, "title": "Berserk"}}]})
        if request.method == "PATCH":
            form = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
            recorded.append((request.url.path, form))
            return _json_response({"status": form["status"]})
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_res = await sync_mal_item(
            {
                "title": "Frieren",
                "media_type": "anime",
                "external_ids": {"mal_id": 52991},
                "creator": "@otaku",
                "hook": "Melancholic fantasy masterpiece.",
            },
            repo=repo,
            mirror_to_omniwatch=True,
            client=client,
        )
        assert anime_res.status == "synced"

        manga_res = await sync_mal_item(
            {
                "title": "Berserk",
                "media_type": "manga",
                "external_ids": {},
                "creator": "@seinen_fan",
                "hook": "Dark fantasy pinnacle.",
                "target_list": "TopSeinen",
            },
            repo=repo,
            mirror_to_omniwatch=True,
            client=client,
        )
        assert manga_res.status == "synced"

    assert recorded[0][0] == "/v2/anime/52991/my_list_status"
    assert recorded[0][1]["status"] == "plan_to_watch"
    assert "OmniWatch" in recorded[0][1]["tags"]
    assert "Melancholic fantasy masterpiece." in recorded[0][1]["comments"]

    assert recorded[1][0] == "/v2/manga/2/my_list_status"
    assert recorded[1][1]["status"] == "plan_to_read"
    assert "TopSeinen" in recorded[1][1]["tags"]


@pytest.mark.asyncio
async def test_anilist_sync_and_custom_lists(tmp_path: Path) -> None:
    db_path = str(tmp_path / "anilist.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["anilist"])
    await repo.set_setting("anilist_access_token", "al-tok")

    mutations: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        query = body["query"]
        if "Viewer" in query:
            return _json_response(
                {
                    "data": {
                        "Viewer": {
                            "id": 9,
                            "name": "apurbo",
                            "mediaListOptions": {
                                "animeList": {"customLists": ["OmniWatch", "Weekend"]},
                                "mangaList": {"customLists": ["OmniWatch"]},
                            },
                        }
                    }
                }
            )
        if "SaveMediaListEntry" in query:
            mutations.append(body["variables"])
            return _json_response(
                {
                    "data": {
                        "SaveMediaListEntry": {
                            "id": 1001,
                            "status": "PLANNING",
                            "notes": body["variables"].get("notes"),
                            "customLists": body["variables"].get("customLists"),
                        }
                    }
                }
            )
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        lists = await fetch_anilist_custom_lists(repo=repo, client=client)
        assert [x["name"] for x in lists] == ["OmniWatch", "Weekend"]

        res = await sync_anilist_item(
            {
                "title": "Frieren",
                "media_type": "anime",
                "external_ids": {"anilist_id": 154587},
                "creator": "@anime_critic",
                "hook": "Quietly devastating.",
            },
            repo=repo,
            mirror_to_omniwatch=True,
            client=client,
        )
        assert res.status == "synced"

    assert mutations[0]["mediaId"] == 154587
    assert mutations[0]["status"] == "PLANNING"
    assert mutations[0]["customLists"] == ["OmniWatch"]
    assert "Quietly devastating." in str(mutations[0]["notes"])


@pytest.mark.asyncio
async def test_hardcover_sync_book_and_lists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "HARDCOVER_API_TOKEN", "Bearer hc-secret")
    db_path = str(tmp_path / "hardcover.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["hardcover"])

    operations: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer hc-secret"
        body = json.loads(request.content.decode("utf-8"))
        q = body["query"]
        if "search(" in q:
            operations.append("search")
            return _json_response(
                {"data": {"search": {"results": {"hits": [{"document": {"id": 777, "title": "Project Hail Mary"}}]}}}}
            )
        if "insert_user_book" in q:
            operations.append("insert_user_book")
            assert body["variables"]["object"] == {"book_id": 777, "status_id": 1}
            return _json_response({"data": {"insert_user_book": {"id": 50, "error": None, "user_book": {"id": 50, "status_id": 1}}}})
        if "lists {" in q:
            operations.append("me_lists")
            return _json_response({"data": {"me": {"id": 1, "lists": [{"id": 12, "name": "Sci-Fi", "slug": "sci-fi"}]}}})
        if "insert_list(" in q:
            operations.append("insert_list")
            return _json_response({"data": {"insert_list": {"id": 99, "list": {"id": 99, "name": "OmniWatch", "slug": "omniwatch"}}}})
        if "insert_list_book" in q:
            operations.append("insert_list_book")
            return _json_response({"data": {"insert_list_book": {"id": 555, "error": None}}})
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cached = await fetch_hardcover_custom_lists(repo=repo, client=client)
        assert cached == [{"id": "12", "name": "Sci-Fi", "slug": "sci-fi"}]

        res = await sync_hardcover_item(
            {
                "title": "Project Hail Mary",
                "media_type": "book",
                "external_ids": {"isbn_13": "9780593135204"},
                "creator": "@booktok",
                "hook": "Unputdownable survival sci-fi.",
                "target_list": "Sci-Fi",
            },
            repo=repo,
            mirror_to_omniwatch=True,
            client=client,
        )
        assert res.status == "synced"
        assert "Want to Read" in res.extra["lists"]
        assert "Sci-Fi" in res.extra["lists"]
        assert "OmniWatch" in res.extra["lists"]
        assert "insert_user_book" in operations
        assert operations.count("insert_list_book") == 2


@pytest.mark.asyncio
async def test_obsidian_dual_mode_preserves_existing_user_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox_file = tmp_path / "Vault" / "OmniWatch Inbox.md"
    media_root = tmp_path / "Vault" / "Media"
    monkeypatch.setattr(settings, "OBSIDIAN_INBOX_FILE", str(inbox_file))
    monkeypatch.setattr(settings, "OBSIDIAN_MEDIA_ROOT", str(media_root))
    monkeypatch.setattr(settings, "OBSIDIAN_SUBFOLDER_MOVIE", "Movies")

    db_path = str(tmp_path / "obsidian.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["obsidian"])
    await repo.set_obsidian_settings(
        obsidian_inbox_enabled=True,
        obsidian_split_by_folder=True,
        mirror_to_omniwatch_list=True,
    )

    # Pre-create a user-authored note that MUST NOT be overwritten
    book_note = media_root / "Books" / "Project Hail Mary.md"
    book_note.parent.mkdir(parents=True, exist_ok=True)
    book_note.write_text(
        "---\n"
        "title: Project Hail Mary\n"
        "rating: 5\n"
        "my_notes: Loved Rocky\n"
        "creators:\n"
        "  - '@first_creator'\n"
        "tags:\n"
        "  - favorites\n"
        "---\n\n"
        "# Project Hail Mary\n\n"
        "## My Thoughts\n"
        "Do not erase this paragraph!\n",
        encoding="utf-8",
    )

    res = await sync_obsidian_item(
        {
            "title": "Project Hail Mary",
            "media_type": "book",
            "year": 2021,
            "author_or_director": "Andy Weir",
            "external_ids": {"isbn_13": "9780593135204"},
            "recommendation_count": 2,
            "creators": ["@first_creator", "@second_creator"],
            "creator": "@second_creator",
            "hook": "Incredible audiobook narration.",
            "source_url": "https://youtube.com/watch?v=123",
        },
        repo=repo,
    )
    assert res.status == "synced"
    assert inbox_file.exists()
    inbox_text = inbox_file.read_text(encoding="utf-8")
    assert "[[Project Hail Mary]]" in inbox_text
    assert "@second_creator" in inbox_text

    merged_text = book_note.read_text(encoding="utf-8")
    assert "Do not erase this paragraph!" in merged_text
    assert "## Creator Recommendations" in merged_text
    assert "@second_creator" in merged_text
    assert "Incredible audiobook narration." in merged_text

    fm_raw = merged_text.split("---\n", 2)[1]
    fm = yaml.safe_load(fm_raw)
    assert fm["rating"] == 5
    assert fm["my_notes"] == "Loved Rocky"
    assert fm["recommendation_count"] == 2
    assert set(fm["creators"]) == {"@first_creator", "@second_creator"}
    assert "favorites" in fm["tags"]
    assert "omniwatch" in fm["tags"]


@pytest.mark.asyncio
async def test_dispatcher_isolates_failures_and_skips_disabled_targets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox_file = tmp_path / "Inbox.md"
    media_root = tmp_path / "Media"
    monkeypatch.setattr(settings, "OBSIDIAN_INBOX_FILE", str(inbox_file))
    monkeypatch.setattr(settings, "OBSIDIAN_MEDIA_ROOT", str(media_root))

    db_path = str(tmp_path / "disp.db")
    await init_db(db_path)
    repo = Repository(db_path)
    # trakt & obsidian enabled; mal disabled
    await repo.set_enabled_targets(["trakt", "obsidian"])
    await repo.set_setting("trakt_access_token", "bad-tok")
    monkeypatch.setattr(settings, "TRAKT_CLIENT_ID", "cid")

    trakt_should_fail = True

    def handler(request: httpx.Request) -> httpx.Response:
        if trakt_should_fail:
            return _json_response({"error": "rate_limited"}, status_code=429)
        if request.url.path == "/sync/watchlist":
            return _json_response({"added": {"shows": 1}})
        if request.method == "GET" and request.url.path == "/users/me/lists":
            return _json_response([{"name": "OmniWatch", "ids": {"slug": "omniwatch"}}])
        return _json_response({}, status_code=201)

    ledger_item = await repo.upsert_ledger_item(
        title="Severance",
        media_type="tv",
        year=2022,
        external_ids={"tmdb_id": 95396},
        creator="@tv_nerd",
        hook="Masterclass thriller.",
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        dispatcher = SyncDispatcher(repo, client=client)
        results = await dispatcher.dispatch_item(ledger_item)

        by_target = {r.target: r for r in results}
        assert by_target["trakt"].status == "pending_retry"
        assert by_target["obsidian"].status == "synced"
        assert "mal" not in by_target

        logs = await repo.list_sync_logs()
        assert len(logs) == 2
        retry_rows = [l for l in logs if l["status"] == "pending_retry"]
        assert len(retry_rows) == 1
        assert retry_rows[0]["target"] == "trakt"

        # Now Trakt recovers and retry_all_pending resolves it
        trakt_should_fail = False
        retried = await dispatcher.retry_all_pending()
        assert len(retried) == 1
        assert retried[0].status == "synced"
        assert await repo.list_sync_logs(status="pending_retry") == []


def test_web_approve_sync_and_audit_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    class StubAnalyzer:
        async def analyze(self, **kwargs: object) -> ExtractionResult:
            return ExtractionResult(
                creator="@reader",
                backend_used="gemini",
                items=[
                    ExtractedItem(
                        title="Dune",
                        media_type="book",
                        year=1965,
                        author_or_director="Frank Herbert",
                        hook="Foundational sci-fi epic.",
                    )
                ],
            )

    async def stub_resolver(items: list[dict[str, object]], repo: Repository) -> list[ResolvedMetadata]:
        return [
            ResolvedMetadata(
                canonical_title="Dune",
                media_type="book",
                year=1965,
                author_or_director="Frank Herbert",
                external_ids={"isbn_13": "9780441172719"},
                sources=["google_books"],
            )
        ]

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        monkeypatch.setattr(settings, "OBSIDIAN_INBOX_FILE", str(tmp_path / "Inbox.md"))
        monkeypatch.setattr(settings, "OBSIDIAN_MEDIA_ROOT", str(tmp_path / "Media"))
        monkeypatch.setattr(settings, "HARDCOVER_API_TOKEN", "")

        db_path = str(tmp_path / "web_phase3.db")
        app = create_app(db_path=db_path)
        app.state.analyzer = StubAnalyzer()
        app.state.resolver = stub_resolver

        with TestClient(app) as client:
            # Enable only obsidian and hardcover (hardcover has no token -> pending_retry)
            client.post("/settings/targets", data={"targets": ["obsidian", "hardcover"]})

            ingest = client.post("/ingest", data={"input_text": "Read Dune"})
            assert ingest.status_code == 200

            list_update = client.post("/queue/item/1/list", data={"target_list": "Sci-Fi Classics"})
            assert list_update.status_code == 200
            assert "Sci-Fi Classics" in list_update.text

            approve = client.post("/queue/batch/1/approve")
            assert approve.status_code == 200
            assert "Approved 1 item(s)" in approve.text
            assert "Synced: 1, Pending retry: 1" in approve.text

            assert (tmp_path / "Inbox.md").exists()
            assert (tmp_path / "Media" / "Books" / "Dune.md").exists()

            audit = client.get("/audit")
            assert audit.status_code == 200
            assert "pending_retry" in audit.text
            assert "Retry" in audit.text


@pytest.mark.asyncio
async def test_obsidian_concurrent_batch_writes_do_not_drop_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inbox_file = tmp_path / "Vault" / "OmniWatch Inbox.md"
    media_root = tmp_path / "Vault" / "Media"
    monkeypatch.setattr(settings, "OBSIDIAN_INBOX_FILE", str(inbox_file))
    monkeypatch.setattr(settings, "OBSIDIAN_MEDIA_ROOT", str(media_root))
    monkeypatch.setattr(settings, "OBSIDIAN_SUBFOLDER_MOVIE", "Movies")

    db_path = str(tmp_path / "obsidian_conc.db")
    await init_db(db_path)
    repo = Repository(db_path)
    await repo.set_enabled_targets(["obsidian"])

    titles = [f"Concurrent Movie {i}" for i in range(6)]
    await asyncio.gather(
        *(
            sync_obsidian_item(
                {"title": t, "media_type": "movie", "creator": "@batch_tester", "hook": f"Hook {t}"},
                repo=repo,
                inbox_enabled=True,
                split_by_folder=True,
            )
            for t in titles
        )
    )

    inbox_text = inbox_file.read_text(encoding="utf-8")
    for t in titles:
        assert f"[[{t}]]" in inbox_text
        assert (media_root / "Movies" / f"{t}.md").exists()
