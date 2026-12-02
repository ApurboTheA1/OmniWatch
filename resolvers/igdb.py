from __future__ import annotations

from datetime import datetime, timezone
import logging
import time
from typing import Any

import httpx

from config import settings
from resolvers.models import ResolvedMetadata

logger = logging.getLogger(__name__)

TWITCH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
IGDB_GAMES_URL = "https://api.igdb.com/v4/games"

_token_cache: dict[str, tuple[str, float]] = {}


def clear_igdb_token_cache() -> None:
    """Clear cached Twitch OAuth tokens (useful for tests)."""
    _token_cache.clear()


async def _get_twitch_token(
    client: httpx.AsyncClient,
    client_id: str,
    client_secret: str,
) -> str | None:
    cache_key = f"{client_id}:{client_secret}"
    cached = _token_cache.get(cache_key)
    now = time.monotonic()
    if cached and cached[1] > now + 60:
        return cached[0]

    resp = await client.post(
        TWITCH_TOKEN_URL,
        params={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "client_credentials",
        },
    )
    resp.raise_for_status()
    data = resp.json()
    token = data.get("access_token")
    if not token:
        return None
    expires_in = float(data.get("expires_in") or 3600)
    _token_cache[cache_key] = (token, now + expires_in)
    return str(token)


def _normalize_igdb_cover(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    url = raw_url.strip()
    if url.startswith("//"):
        url = f"https:{url}"
    return url.replace("/t_thumb/", "/t_cover_big/")


def _extract_igdb_developer(game: dict[str, Any], fallback: str | None) -> str | None:
    companies = game.get("involved_companies") or []
    for comp in companies:
        if comp.get("developer") and (comp.get("company") or {}).get("name"):
            return str(comp["company"]["name"])
    for comp in companies:
        if (comp.get("company") or {}).get("name"):
            return str(comp["company"]["name"])
    return fallback


async def resolve_igdb(
    title: str,
    *,
    year: int | None = None,
    author_or_director: str | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> ResolvedMetadata | None:
    """Resolve video game metadata and cover art via IGDB API v4 (Twitch OAuth)."""
    cid = (client_id if client_id is not None else settings.IGDB_CLIENT_ID).strip()
    csec = (client_secret if client_secret is not None else settings.IGDB_CLIENT_SECRET).strip()
    if not cid or not csec:
        return None

    safe_title = title.replace('"', '\\"')
    query = (
        f'search "{safe_title}"; '
        "fields id,name,summary,first_release_date,cover.url,"
        "involved_companies.developer,involved_companies.company.name; "
        "limit 5;"
    )

    async def _run(http: httpx.AsyncClient) -> ResolvedMetadata | None:
        token = await _get_twitch_token(http, cid, csec)
        if not token:
            return None

        resp = await http.post(
            IGDB_GAMES_URL,
            headers={
                "Client-ID": cid,
                "Authorization": f"Bearer {token}",
            },
            content=query,
        )
        resp.raise_for_status()
        games = resp.json() or []
        if not games:
            return None

        target = title.strip().lower()

        def score(entry: dict[str, Any]) -> tuple[int, int, int]:
            exact = 1 if str(entry.get("name") or "").strip().lower() == target else 0
            ts = entry.get("first_release_date")
            rel_year = (
                datetime.fromtimestamp(ts, tz=timezone.utc).year
                if isinstance(ts, (int, float))
                else None
            )
            year_match = 1 if (year and rel_year == year) else 0
            has_cover = 1 if (entry.get("cover") or {}).get("url") else 0
            return (exact, year_match, has_cover)

        best = max(games, key=score)
        ts = best.get("first_release_date")
        resolved_year = (
            datetime.fromtimestamp(ts, tz=timezone.utc).year
            if isinstance(ts, (int, float))
            else year
        )
        poster_url = _normalize_igdb_cover((best.get("cover") or {}).get("url"))

        return ResolvedMetadata(
            canonical_title=str(best.get("name") or title).strip(),
            media_type="game",
            year=resolved_year,
            author_or_director=_extract_igdb_developer(best, author_or_director),
            poster_url=poster_url,
            external_ids={"igdb_id": int(best["id"])},
            overview=best.get("summary") or None,
            sources=["igdb"],
        )

    try:
        if client is not None:
            return await _run(client)
        async with httpx.AsyncClient(timeout=12.0) as new_client:
            return await _run(new_client)
    except Exception as exc:
        logger.warning("IGDB resolution failed for '%s': %s", title, exc)
        return None
