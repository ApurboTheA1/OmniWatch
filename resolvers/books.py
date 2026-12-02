from __future__ import annotations

import logging
from typing import Any

import httpx

from resolvers.models import ResolvedMetadata

logger = logging.getLogger(__name__)

GOOGLE_BOOKS_URL = "https://www.googleapis.com/books/v1/volumes"
OPEN_LIBRARY_SEARCH_URL = "https://openlibrary.org/search.json"


def _extract_year_str(raw: str | int | None) -> int | None:
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and len(raw.strip()) >= 4 and raw.strip()[:4].isdigit():
        return int(raw.strip()[:4])
    return None


def _pick_google_book(
    items: list[dict[str, Any]],
    title: str,
    author: str | None,
) -> dict[str, Any] | None:
    if not items:
        return None
    target_title = title.strip().lower()
    target_author = (author or "").strip().lower()

    def score(item: dict[str, Any]) -> tuple[int, int, int]:
        info = item.get("volumeInfo") or {}
        cand_title = str(info.get("title") or "").strip().lower()
        exact_title = 1 if cand_title == target_title else 0
        authors = [str(a).lower() for a in (info.get("authors") or [])]
        author_match = 1 if (target_author and any(target_author in a for a in authors)) else 0
        has_isbn13 = 1 if any(
            ident.get("type") == "ISBN_13"
            for ident in (info.get("industryIdentifiers") or [])
        ) else 0
        return (exact_title, author_match, has_isbn13)

    return max(items, key=score)


async def _query_google_books(
    client: httpx.AsyncClient,
    title: str,
    author: str | None,
) -> dict[str, Any] | None:
    query = f'intitle:"{title}"' + (f' inauthor:"{author}"' if author else "")
    try:
        resp = await client.get(GOOGLE_BOOKS_URL, params={"q": query, "maxResults": 5})
        resp.raise_for_status()
        items = resp.json().get("items") or []
        if not items and author:
            resp = await client.get(GOOGLE_BOOKS_URL, params={"q": title, "maxResults": 5})
            resp.raise_for_status()
            items = resp.json().get("items") or []
    except Exception as exc:
        logger.debug("Google Books lookup failed for '%s': %s", title, exc)
        return None

    best = _pick_google_book(items, title, author)
    if not best:
        return None

    info = best.get("volumeInfo") or {}
    identifiers = info.get("industryIdentifiers") or []
    isbn_13 = next(
        (i.get("identifier") for i in identifiers if i.get("type") == "ISBN_13"),
        None,
    )
    isbn_10 = next(
        (i.get("identifier") for i in identifiers if i.get("type") == "ISBN_10"),
        None,
    )
    images = info.get("imageLinks") or {}
    thumb = images.get("thumbnail") or images.get("smallThumbnail")
    if isinstance(thumb, str) and thumb.startswith("http://"):
        thumb = "https://" + thumb[len("http://") :]

    authors = info.get("authors") or []
    return {
        "google_books_id": best.get("id"),
        "title": info.get("title") or title,
        "author": authors[0] if authors else author,
        "year": _extract_year_str(info.get("publishedDate")),
        "isbn_13": isbn_13,
        "isbn_10": isbn_10,
        "poster_url": thumb,
        "overview": info.get("description"),
    }


async def _query_open_library(
    client: httpx.AsyncClient,
    title: str,
    author: str | None,
) -> dict[str, Any] | None:
    params: dict[str, Any] = {"title": title, "limit": 5}
    if author:
        params["author"] = author
    try:
        resp = await client.get(OPEN_LIBRARY_SEARCH_URL, params=params)
        resp.raise_for_status()
        docs = resp.json().get("docs") or []
        if not docs and author:
            resp = await client.get(OPEN_LIBRARY_SEARCH_URL, params={"title": title, "limit": 5})
            resp.raise_for_status()
            docs = resp.json().get("docs") or []
    except Exception as exc:
        logger.debug("Open Library lookup failed for '%s': %s", title, exc)
        return None

    if not docs:
        return None

    target_title = title.strip().lower()
    best = max(
        docs,
        key=lambda d: (
            1 if str(d.get("title") or "").strip().lower() == target_title else 0,
            1 if d.get("cover_i") else 0,
            1 if d.get("isbn") else 0,
        ),
    )

    isbn_list = [str(x) for x in (best.get("isbn") or [])]
    isbn_13 = next((x for x in isbn_list if len(x) == 13 and x.isdigit()), None)
    isbn_10 = next((x for x in isbn_list if len(x) == 10), None)

    cover_url: str | None = None
    if best.get("cover_i"):
        cover_url = f"https://covers.openlibrary.org/b/id/{best['cover_i']}-L.jpg"
    elif isbn_13:
        cover_url = f"https://covers.openlibrary.org/b/isbn/{isbn_13}-L.jpg"

    author_names = best.get("author_name") or []
    return {
        "open_library_key": best.get("key"),
        "title": best.get("title") or title,
        "author": author_names[0] if author_names else author,
        "year": _extract_year_str(best.get("first_publish_year")),
        "isbn_13": isbn_13,
        "isbn_10": isbn_10,
        "poster_url": cover_url,
    }


async def resolve_book(
    title: str,
    *,
    year: int | None = None,
    author_or_director: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> ResolvedMetadata | None:
    """Resolve book ISBN-13, author, year, and cover via Google Books + Open Library."""

    async def _run(http: httpx.AsyncClient) -> ResolvedMetadata | None:
        gb = await _query_google_books(http, title, author_or_director)

        needs_ol = gb is None or not gb.get("isbn_13") or not gb.get("poster_url")
        ol = await _query_open_library(http, title, author_or_director) if needs_ol else None

        if gb is None and ol is None:
            return None

        sources: list[str] = []
        if gb is not None:
            sources.append("google_books")
        if ol is not None:
            sources.append("open_library")

        gb_data = gb or {}
        ol_data = ol or {}

        ext_ids: dict[str, Any] = {}
        if gb_data.get("google_books_id"):
            ext_ids["google_books_id"] = gb_data["google_books_id"]
        if ol_data.get("open_library_key"):
            ext_ids["open_library_key"] = ol_data["open_library_key"]
        isbn_13 = gb_data.get("isbn_13") or ol_data.get("isbn_13")
        isbn_10 = gb_data.get("isbn_10") or ol_data.get("isbn_10")
        if isbn_13:
            ext_ids["isbn_13"] = isbn_13
        if isbn_10:
            ext_ids["isbn_10"] = isbn_10

        poster_url = gb_data.get("poster_url") or ol_data.get("poster_url")
        if not poster_url and isbn_13:
            poster_url = f"https://covers.openlibrary.org/b/isbn/{isbn_13}-L.jpg"

        return ResolvedMetadata(
            canonical_title=str(gb_data.get("title") or ol_data.get("title") or title).strip(),
            media_type="book",
            year=gb_data.get("year") or ol_data.get("year") or year,
            author_or_director=gb_data.get("author") or ol_data.get("author") or author_or_director,
            poster_url=poster_url,
            external_ids=ext_ids,
            overview=gb_data.get("overview"),
            sources=sources,
        )

    try:
        if client is not None:
            return await _run(client)
        async with httpx.AsyncClient(timeout=12.0) as new_client:
            return await _run(new_client)
    except Exception as exc:
        logger.warning("Book resolution failed for '%s': %s", title, exc)
        return None
