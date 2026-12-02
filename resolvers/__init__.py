from __future__ import annotations

import asyncio
from typing import Any

import httpx

from ai.schemas import MediaType
from db.repository import Repository
from resolvers.anilist import resolve_anilist
from resolvers.books import resolve_book
from resolvers.comics import classify_comic_edition, reset_comic_rate_limits, resolve_comic
from resolvers.deduplicator import Deduplicator
from resolvers.id_bridge import (
    ensure_imdb_id,
    get_bridged_ids,
    merge_external_ids,
    normalize_external_ids,
    persist_bridged_ids,
    resolve_imdb_from_tmdb,
)
from resolvers.igdb import resolve_igdb
from resolvers.jikan import resolve_jikan
from resolvers.mangaupdates import resolve_mangaupdates
from resolvers.models import DuplicateCheckResult, ResolvedMetadata
from resolvers.synonyms import (
    is_manga_synonym_match,
    normalize_manga_title,
    pick_best_manga_match,
    score_manga_title_match,
)
from resolvers.tmdb import resolve_tmdb


def _merge_metadata(
    primary: ResolvedMetadata | None,
    secondary: ResolvedMetadata | None,
    *,
    fallback_title: str,
    media_type: MediaType,
    year: int | None,
    author_or_director: str | None,
) -> ResolvedMetadata:
    if primary is None and secondary is None:
        return ResolvedMetadata(
            canonical_title=fallback_title,
            media_type=media_type,
            year=year,
            author_or_director=author_or_director,
        )
    if primary is None:
        assert secondary is not None
        return secondary
    if secondary is None:
        return primary

    merged_ids = merge_external_ids(secondary.external_ids, primary.external_ids)
    merged_sources = list(dict.fromkeys([*primary.sources, *secondary.sources]))
    merged_providers = list(dict.fromkeys([*primary.watch_providers, *secondary.watch_providers]))
    merged_alts = list(dict.fromkeys([*primary.alternate_titles, *secondary.alternate_titles]))
    merged_genres = list(dict.fromkeys([*primary.genres, *secondary.genres]))
    return ResolvedMetadata(
        canonical_title=primary.canonical_title or secondary.canonical_title or fallback_title,
        media_type=primary.media_type,
        year=primary.year or secondary.year or year,
        author_or_director=primary.author_or_director or secondary.author_or_director or author_or_director,
        poster_url=primary.poster_url or secondary.poster_url,
        external_ids=merged_ids,
        watch_providers=merged_providers,
        alternate_titles=merged_alts,
        genres=merged_genres,
        anime_format=primary.anime_format or secondary.anime_format,
        edition_type=primary.edition_type or secondary.edition_type,
        overview=primary.overview or secondary.overview,
        sources=merged_sources,
    )


async def resolve_media_item(
    *,
    title: str,
    media_type: MediaType,
    year: int | None = None,
    author_or_director: str | None = None,
    repo: Repository | None = None,
    deduplicator: Deduplicator | None = None,
    client: httpx.AsyncClient | None = None,
    check_duplicates: bool = True,
) -> ResolvedMetadata:
    """Resolve canonical metadata, poster URL, external IDs, and duplicate status for one item."""
    resolved: ResolvedMetadata

    if media_type in {"movie", "tv"}:
        tmdb_res = await resolve_tmdb(
            title,
            media_type=media_type,
            year=year,
            author_or_director=author_or_director,
            client=client,
        )
        resolved = _merge_metadata(
            tmdb_res,
            None,
            fallback_title=title,
            media_type=media_type,
            year=year,
            author_or_director=author_or_director,
        )
    elif media_type == "anime":
        jikan_res, anilist_res = await asyncio.gather(
            resolve_jikan(
                title,
                media_type="anime",
                year=year,
                author_or_director=author_or_director,
                client=client,
            ),
            resolve_anilist(
                title,
                media_type="anime",
                year=year,
                author_or_director=author_or_director,
                client=client,
            ),
        )
        resolved = _merge_metadata(
            jikan_res,
            anilist_res,
            fallback_title=title,
            media_type="anime",
            year=year,
            author_or_director=author_or_director,
        )
        # Enrich anime films with TMDB watch providers / poster if classified as movie
        if resolved.anime_format == "movie":
            tmdb_movie = await resolve_tmdb(
                resolved.canonical_title,
                media_type="movie",
                year=resolved.year,
                author_or_director=resolved.author_or_director,
                client=client,
            )
            if tmdb_movie:
                resolved = _merge_metadata(
                    resolved,
                    tmdb_movie,
                    fallback_title=title,
                    media_type="anime",
                    year=year,
                    author_or_director=author_or_director,
                )
    elif media_type == "manga":
        jikan_res, anilist_res = await asyncio.gather(
            resolve_jikan(
                title,
                media_type="manga",
                year=year,
                author_or_director=author_or_director,
                client=client,
            ),
            resolve_anilist(
                title,
                media_type="manga",
                year=year,
                author_or_director=author_or_director,
                client=client,
            ),
        )
        resolved = _merge_metadata(
            jikan_res,
            anilist_res,
            fallback_title=title,
            media_type="manga",
            year=year,
            author_or_director=author_or_director,
        )
        # Fallback to MangaUpdates for Korean manhwa/webtoons or missing Jikan/AniList matches
        if not resolved.external_ids:
            mu_res = await resolve_mangaupdates(
                title,
                year=year,
                author_or_director=author_or_director,
                client=client,
            )
            resolved = _merge_metadata(
                resolved if resolved.sources else None,
                mu_res,
                fallback_title=title,
                media_type="manga",
                year=year,
                author_or_director=author_or_director,
            )
    elif media_type == "book":
        book_res = await resolve_book(
            title,
            year=year,
            author_or_director=author_or_director,
            client=client,
        )
        resolved = _merge_metadata(
            book_res,
            None,
            fallback_title=title,
            media_type="book",
            year=year,
            author_or_director=author_or_director,
        )
    elif media_type == "game":
        igdb_res = await resolve_igdb(
            title,
            year=year,
            author_or_director=author_or_director,
            client=client,
        )
        resolved = _merge_metadata(
            igdb_res,
            None,
            fallback_title=title,
            media_type="game",
            year=year,
            author_or_director=author_or_director,
        )
    elif media_type == "comic":
        comic_res = await resolve_comic(
            title,
            year=year,
            author_or_director=author_or_director,
            client=client,
        )
        resolved = _merge_metadata(
            comic_res,
            None,
            fallback_title=title,
            media_type="comic",
            year=year,
            author_or_director=author_or_director,
        )
    else:
        resolved = ResolvedMetadata(
            canonical_title=title,
            media_type=media_type,
            year=year,
            author_or_director=author_or_director,
        )

    if repo is not None and resolved.external_ids:
        bridged = await get_bridged_ids(
            repo,
            title=resolved.canonical_title,
            media_type=resolved.media_type,
            year=resolved.year,
            seed_ids=resolved.external_ids,
        )
        resolved.external_ids = await persist_bridged_ids(
            repo,
            bridged,
            title=resolved.canonical_title,
            media_type=resolved.media_type,
            year=resolved.year,
            edition_type=resolved.edition_type,
        )
    elif resolved.external_ids:
        resolved.external_ids = normalize_external_ids(resolved.external_ids)

    if check_duplicates:
        dedup = deduplicator or Deduplicator(repo=repo, client=client)
        resolved.duplicate = await dedup.check(
            title=resolved.canonical_title,
            media_type=resolved.media_type,
            year=resolved.year,
            external_ids=resolved.external_ids,
        )

    return resolved


async def resolve_batch_items(
    items: list[dict[str, Any]],
    *,
    repo: Repository | None = None,
    client: httpx.AsyncClient | None = None,
    check_duplicates: bool = True,
) -> list[ResolvedMetadata]:
    """Resolve and deduplicate a list of extracted item dicts concurrently."""
    if not items:
        return []

    async def _run_batch(http: httpx.AsyncClient | None) -> list[ResolvedMetadata]:
        dedup = Deduplicator(repo=repo, client=http)

        async def _one(item: dict[str, Any]) -> ResolvedMetadata:
            return await resolve_media_item(
                title=item["title"],
                media_type=item["media_type"],
                year=item.get("year"),
                author_or_director=item.get("author_or_director"),
                repo=repo,
                deduplicator=dedup,
                client=http,
                check_duplicates=check_duplicates,
            )

        return list(await asyncio.gather(*(_one(it) for it in items)))

    if client is not None:
        return await _run_batch(client)
    async with httpx.AsyncClient(timeout=12.0) as shared_client:
        return await _run_batch(shared_client)


__all__ = [
    "Deduplicator",
    "DuplicateCheckResult",
    "ResolvedMetadata",
    "classify_comic_edition",
    "ensure_imdb_id",
    "get_bridged_ids",
    "is_manga_synonym_match",
    "merge_external_ids",
    "normalize_external_ids",
    "normalize_manga_title",
    "persist_bridged_ids",
    "pick_best_manga_match",
    "reset_comic_rate_limits",
    "resolve_anilist",
    "resolve_batch_items",
    "resolve_book",
    "resolve_comic",
    "resolve_igdb",
    "resolve_imdb_from_tmdb",
    "resolve_jikan",
    "resolve_mangaupdates",
    "resolve_media_item",
    "resolve_tmdb",
    "score_manga_title_match",
]
