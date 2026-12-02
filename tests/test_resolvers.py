from __future__ import annotations

import json
from pathlib import Path
import tempfile

from fastapi.testclient import TestClient
import httpx
import pytest

from ai.schemas import ExtractedItem, ExtractionResult
from db.database import init_db
from db.repository import Repository
from main import create_app
from resolvers import (
    Deduplicator,
    ResolvedMetadata,
    resolve_anilist,
    resolve_book,
    resolve_igdb,
    resolve_jikan,
    resolve_mangaupdates,
    resolve_media_item,
    resolve_imdb_from_tmdb,
    resolve_tmdb,
)
from resolvers.igdb import clear_igdb_token_cache


def _json_response(payload: object, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code=status_code, json=payload)


@pytest.mark.asyncio
async def test_tmdb_movie_and_tv_with_watch_providers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/3/search/movie":
            return _json_response(
                {
                    "results": [
                        {
                            "id": 693134,
                            "title": "Dune: Part Two",
                            "release_date": "2024-02-27",
                            "poster_path": "/dune2.jpg",
                            "overview": "Paul Atreides unites with the Fremen.",
                            "popularity": 950.0,
                        }
                    ]
                }
            )
        if path == "/3/movie/693134/watch/providers":
            return _json_response(
                {
                    "results": {
                        "BD": {
                            "flatrate": [{"provider_name": "Max"}],
                            "rent": [{"provider_name": "Apple TV"}],
                        }
                    }
                }
            )
        if path == "/3/movie/693134/external_ids":
            return _json_response({"imdb_id": "tt15239678"})
        if path == "/3/search/tv":
            return _json_response(
                {
                    "results": [
                        {
                            "id": 95396,
                            "name": "Severance",
                            "first_air_date": "2022-02-18",
                            "poster_path": "/severance.jpg",
                            "popularity": 400.0,
                        }
                    ]
                }
            )
        if path == "/3/tv/95396/watch/providers":
            return _json_response(
                {"results": {"BD": {"flatrate": [{"provider_name": "Apple TV+"}]}}}
            )
        if path == "/3/tv/95396/external_ids":
            return _json_response({"imdb_id": "tt11280740", "tvdb_id": 371980})
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        movie = await resolve_tmdb(
            "Dune: Part Two",
            media_type="movie",
            year=2024,
            api_key="test-tmdb-key",
            watch_region="BD",
            client=client,
        )
        assert movie is not None
        assert movie.canonical_title == "Dune: Part Two"
        assert movie.year == 2024
        assert movie.poster_url == "https://image.tmdb.org/t/p/w500/dune2.jpg"
        assert movie.external_ids == {"tmdb_id": 693134, "imdb_id": "tt15239678"}
        assert movie.watch_providers == ["Max", "Apple TV"]

        tv = await resolve_tmdb(
            "Severance",
            media_type="tv",
            api_key="test-tmdb-key",
            watch_region="BD",
            client=client,
        )
        assert tv is not None
        assert tv.media_type == "tv"
        assert tv.external_ids["tmdb_id"] == 95396
        assert tv.external_ids["tvdb_id"] == 371980
        assert tv.watch_providers == ["Apple TV+"]

        missing_key = await resolve_tmdb("Dune", api_key="", client=client)
        assert missing_key is None


@pytest.mark.asyncio
async def test_tmdb_v4_bearer_auth_in_resolver_and_id_bridge() -> None:
    bearer = "eyJtmdb-v4-token"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == f"Bearer {bearer}"
        assert request.headers.get("accept") == "application/json"
        assert "api_key" not in request.url.params
        if request.url.path == "/3/search/movie":
            return _json_response(
                {
                    "results": [
                        {
                            "id": 101,
                            "title": "Bearer Movie",
                            "release_date": "2024-01-01",
                            "poster_path": None,
                            "popularity": 10,
                        }
                    ]
                }
            )
        if request.url.path in {
            "/3/movie/101/watch/providers",
            "/3/movie/101/external_ids",
        }:
            return _json_response(
                {"results": {"BD": {"flatrate": []}}}
                if request.url.path.endswith("watch/providers")
                else {"imdb_id": "tt101"}
            )
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        resolved = await resolve_tmdb("Bearer Movie", api_key=bearer, client=client)
        assert resolved is not None
        assert resolved.external_ids["tmdb_id"] == 101
        assert await resolve_imdb_from_tmdb(101, api_key=bearer, client=client) == "tt101"


@pytest.mark.asyncio
async def test_jikan_and_anilist_classification() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.jikan.moe" and request.url.path == "/v4/anime":
            return _json_response(
                {
                    "data": [
                        {
                            "mal_id": 32281,
                            "title": "Kimi no Na wa.",
                            "title_english": "Your Name.",
                            "type": "Movie",
                            "year": 2016,
                            "members": 2700000,
                            "images": {
                                "jpg": {"large_image_url": "https://cdn.myanimelist.net/yourname.jpg"}
                            },
                            "studios": [{"name": "CoMix Wave Films"}],
                        }
                    ]
                }
            )
        if request.url.host == "api.jikan.moe" and request.url.path == "/v4/manga":
            return _json_response(
                {
                    "data": [
                        {
                            "mal_id": 2,
                            "title": "Berserk",
                            "title_english": "Berserk",
                            "type": "Manga",
                            "published": {"prop": {"from": {"year": 1989}}},
                            "members": 700000,
                            "images": {
                                "jpg": {"large_image_url": "https://cdn.myanimelist.net/berserk.jpg"}
                            },
                            "authors": [{"name": "Miura, Kentarou"}],
                        }
                    ]
                }
            )
        if request.url.host == "graphql.anilist.co":
            body = json.loads(request.content.decode("utf-8"))
            media_type = body["variables"]["type"]
            if media_type == "ANIME":
                return _json_response(
                    {
                        "data": {
                            "Page": {
                                "media": [
                                    {
                                        "id": 21519,
                                        "idMal": 32281,
                                        "format": "MOVIE",
                                        "seasonYear": 2016,
                                        "title": {"romaji": "Kimi no Na wa.", "english": "Your Name."},
                                        "coverImage": {"extraLarge": "https://s4.anilist.co/yourname.jpg"},
                                        "studios": {"nodes": [{"name": "CoMix Wave Films"}]},
                                    }
                                ]
                            }
                        }
                    }
                )
            return _json_response(
                {
                    "data": {
                        "Page": {
                            "media": [
                                {
                                    "id": 30002,
                                    "idMal": 2,
                                    "format": "MANGA",
                                    "startDate": {"year": 1989},
                                    "title": {"romaji": "Berserk", "english": "Berserk"},
                                    "coverImage": {"extraLarge": "https://s4.anilist.co/berserk.jpg"},
                                }
                            ]
                        }
                    }
                }
            )
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        anime_j = await resolve_jikan("Your Name.", media_type="anime", client=client)
        assert anime_j is not None
        assert anime_j.external_ids["mal_id"] == 32281
        assert anime_j.anime_format == "movie"
        assert anime_j.author_or_director == "CoMix Wave Films"

        manga_j = await resolve_jikan("Berserk", media_type="manga", client=client)
        assert manga_j is not None
        assert manga_j.external_ids["mal_id"] == 2
        assert manga_j.year == 1989

        anime_a = await resolve_anilist("Your Name.", media_type="anime", client=client)
        assert anime_a is not None
        assert anime_a.external_ids["anilist_id"] == 21519
        assert anime_a.external_ids["mal_id"] == 32281
        assert anime_a.anime_format == "movie"


@pytest.mark.asyncio
async def test_mangaupdates_fallback_for_manhwa() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.jikan.moe":
            return _json_response({"data": []})
        if request.url.host == "graphql.anilist.co":
            return _json_response({"data": {"Page": {"media": []}}})
        if request.url.host == "api.mangaupdates.com":
            return _json_response(
                {
                    "results": [
                        {
                            "record": {
                                "series_id": 151801,
                                "title": "Solo Leveling",
                                "year": "2018",
                                "type": "Manhwa",
                                "image": {
                                    "url": {"original": "https://cdn.mangaupdates.com/solo.jpg"}
                                },
                                "authors": [{"name": "Chugong"}],
                            }
                        }
                    ]
                }
            )
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        direct = await resolve_mangaupdates("Solo Leveling", client=client)
        assert direct is not None
        assert direct.external_ids["mangaupdates_id"] == 151801
        assert direct.year == 2018

        resolved = await resolve_media_item(
            title="Solo Leveling",
            media_type="manga",
            client=client,
            check_duplicates=False,
        )
        assert resolved.external_ids["mangaupdates_id"] == 151801
        assert resolved.poster_url == "https://cdn.mangaupdates.com/solo.jpg"
        assert "mangaupdates" in resolved.sources


@pytest.mark.asyncio
async def test_books_google_and_open_library_merge() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.googleapis.com":
            return _json_response(
                {
                    "items": [
                        {
                            "id": "gb_hail_mary",
                            "volumeInfo": {
                                "title": "Project Hail Mary",
                                "authors": ["Andy Weir"],
                                "publishedDate": "2021-05-04",
                                "imageLinks": {
                                    "thumbnail": "http://books.google.com/cover.jpg"
                                },
                            },
                        }
                    ]
                }
            )
        if request.url.host == "openlibrary.org":
            return _json_response(
                {
                    "docs": [
                        {
                            "key": "/works/OL24334730W",
                            "title": "Project Hail Mary",
                            "author_name": ["Andy Weir"],
                            "first_publish_year": 2021,
                            "isbn": ["9780593135204", "0593135202"],
                            "cover_i": 10958382,
                        }
                    ]
                }
            )
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        book = await resolve_book(
            "Project Hail Mary",
            author_or_director="Andy Weir",
            client=client,
        )
        assert book is not None
        assert book.canonical_title == "Project Hail Mary"
        assert book.external_ids["google_books_id"] == "gb_hail_mary"
        assert book.external_ids["open_library_key"] == "/works/OL24334730W"
        assert book.external_ids["isbn_13"] == "9780593135204"
        assert book.poster_url == "https://books.google.com/cover.jpg"
        assert book.sources == ["google_books", "open_library"]


@pytest.mark.asyncio
async def test_igdb_twitch_oauth_and_cover_upgrade() -> None:
    clear_igdb_token_cache()
    token_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        if request.url.host == "id.twitch.tv":
            token_calls += 1
            return _json_response({"access_token": "twitch_tok_123", "expires_in": 3600})
        if request.url.host == "api.igdb.com":
            assert request.headers.get("Client-ID") == "igdb-cid"
            assert request.headers.get("Authorization") == "Bearer twitch_tok_123"
            return _json_response(
                [
                    {
                        "id": 119133,
                        "name": "Elden Ring",
                        "first_release_date": 1645747200,  # 2022-02-25 UTC
                        "cover": {"url": "//images.igdb.com/igdb/image/upload/t_thumb/co4jni.jpg"},
                        "involved_companies": [
                            {"developer": False, "company": {"name": "Bandai Namco"}},
                            {"developer": True, "company": {"name": "FromSoftware"}},
                        ],
                    }
                ]
            )
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        game = await resolve_igdb(
            "Elden Ring",
            client_id="igdb-cid",
            client_secret="igdb-csec",
            client=client,
        )
        assert game is not None
        assert game.external_ids["igdb_id"] == 119133
        assert game.year == 2022
        assert game.author_or_director == "FromSoftware"
        assert game.poster_url == "https://images.igdb.com/igdb/image/upload/t_cover_big/co4jni.jpg"

        # Second call reuses cached Twitch token
        await resolve_igdb(
            "Elden Ring",
            client_id="igdb-cid",
            client_secret="igdb-csec",
            client=client,
        )
        assert token_calls == 1

        no_creds = await resolve_igdb("Elden Ring", client_id="", client_secret="", client=client)
        assert no_creds is None


@pytest.mark.asyncio
async def test_deduplicator_local_ledger_and_live_libraries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config import settings

    monkeypatch.setattr(settings, "TRAKT_CLIENT_ID", "trakt-cid")
    db_path = str(tmp_path / "dedup.db")
    await init_db(db_path)
    repo = Repository(db_path)

    await repo.upsert_ledger_item(
        title="Dune: Part Two",
        media_type="movie",
        year=2024,
        external_ids={"tmdb_id": 693134},
        creator="@cinephile",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.trakt.tv" and "watchlist/movies" in request.url.path:
            return _json_response(
                [{"movie": {"title": "Dune: Part Two", "ids": {"tmdb": 693134, "imdb": "tt15239678"}}}]
            )
        if request.url.host == "api.trakt.tv" and "watched/movies" in request.url.path:
            return _json_response([])
        if request.url.host == "api.myanimelist.net":
            return _json_response(
                {"data": [{"node": {"id": 52991, "title": "Sousou no Frieren"}}]}
            )
        if request.url.host == "graphql.anilist.co":
            body = json.loads(request.content.decode("utf-8"))
            if "Viewer" in body["query"]:
                return _json_response({"data": {"Viewer": {"id": 1, "name": "otaku"}}})
            return _json_response(
                {
                    "data": {
                        "MediaListCollection": {
                            "lists": [
                                {
                                    "entries": [
                                        {
                                            "status": "PLANNING",
                                            "media": {
                                                "id": 154587,
                                                "idMal": 52991,
                                                "title": {"romaji": "Sousou no Frieren", "english": "Frieren"},
                                            },
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                }
            )
        return _json_response({}, status_code=404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        dedup = Deduplicator(
            repo=repo,
            client=client,
            tokens={
                "trakt_access_token": "tok-trakt",
                "mal_access_token": "tok-mal",
                "anilist_access_token": "tok-anilist",
            },
        )
        movie_dup = await dedup.check(
            title="Dune: Part Two",
            media_type="movie",
            year=2024,
            external_ids={"tmdb_id": 693134},
        )
        assert movie_dup.is_duplicate is True
        assert movie_dup.in_local_ledger is True
        assert movie_dup.local_recommendation_count == 1
        assert "trakt" in movie_dup.live_matches

        anime_dup = await dedup.check(
            title="Frieren",
            media_type="anime",
            external_ids={"mal_id": 52991, "anilist_id": 154587},
        )
        assert anime_dup.is_duplicate is True
        assert anime_dup.in_local_ledger is False
        assert set(anime_dup.live_matches) == {"mal", "anilist"}

        fresh = await dedup.check(title="Brand New Film", media_type="movie", year=2025)
        assert fresh.is_duplicate is False


def test_web_ingest_and_library_render_resolved_posters_and_duplicates() -> None:
    class StubAnalyzer:
        async def analyze(self, **kwargs: object) -> ExtractionResult:
            return ExtractionResult(
                creator="@film_nerd",
                backend_used="gemini",
                items=[
                    ExtractedItem(
                        title="Dune: Part Two",
                        media_type="movie",
                        year=2024,
                        author_or_director="Denis Villeneuve",
                        hook="Must-watch sci-fi epic.",
                    )
                ],
            )

    async def stub_resolver(items: list[dict[str, object]], repo: Repository) -> list[ResolvedMetadata]:
        dedup = Deduplicator(repo=repo)
        out: list[ResolvedMetadata] = []
        for it in items:
            dup = await dedup.check(
                title=str(it["title"]),
                media_type=str(it["media_type"]),
                year=it.get("year"),  # type: ignore[arg-type]
                external_ids={"tmdb_id": 693134},
            )
            out.append(
                ResolvedMetadata(
                    canonical_title="Dune: Part Two",
                    media_type="movie",
                    year=2024,
                    author_or_director="Denis Villeneuve",
                    poster_url="https://image.tmdb.org/t/p/w500/dune2.jpg",
                    external_ids={"tmdb_id": 693134},
                    watch_providers=["Max"],
                    sources=["tmdb"],
                    duplicate=dup,
                )
            )
        return out

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = str(Path(tmpdir) / "phase2_web.db")
        app = create_app(db_path=db_path)
        app.state.analyzer = StubAnalyzer()
        app.state.resolver = stub_resolver

        with TestClient(app) as client:
            r1 = client.post("/ingest", data={"input_text": "Watch Dune Part Two"})
            assert r1.status_code == 200
            assert "https://image.tmdb.org/t/p/w500/dune2.jpg" in r1.text
            assert "Max" in r1.text
            assert "Already Saved" not in r1.text

            approve = client.post("/queue/batch/1/approve")
            assert approve.status_code == 200

            lib = client.get("/library")
            assert lib.status_code == 200
            assert "https://image.tmdb.org/t/p/w500/dune2.jpg" in lib.text

            # Second ingest detects local ledger duplicate
            r2 = client.post("/ingest", data={"input_text": "Watch Dune Part Two again"})
            assert r2.status_code == 200
            assert "Already Saved (1x)" in r2.text
