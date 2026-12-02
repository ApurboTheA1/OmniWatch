from __future__ import annotations

from urllib.parse import unquote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from db.repository import Repository

router = APIRouter(prefix="/stremio", tags=["stremio"])

STREMIO_CORS_HEADERS: dict[str, str] = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
}

STREMIO_MANIFEST: dict[str, object] = {
    "id": "org.omniwatch.addon",
    "version": "1.0.0",
    "name": "OmniWatch Recommendations",
    "description": "Creator Consensus media recommendations synced from OmniWatch.",
    "resources": ["catalog"],
    "types": ["movie", "series", "anime"],
    "idPrefixes": ["tt", "tmdb:", "omniwatch:"],
    "catalogs": [
        {
            "type": "movie",
            "id": "omniwatch-movies",
            "name": "OmniWatch Movies",
            "extra": [{"name": "search", "isRequired": False}],
        },
        {
            "type": "series",
            "id": "omniwatch-series",
            "name": "OmniWatch TV Shows",
            "extra": [{"name": "search", "isRequired": False}],
        },
        {
            "type": "anime",
            "id": "omniwatch-anime",
            "name": "OmniWatch Anime",
            "extra": [{"name": "search", "isRequired": False}],
        },
    ],
}

_STREMIO_TO_LEDGER_TYPE: dict[str, str] = {
    "movie": "movie",
    "series": "tv",
    "anime": "anime",
}


def _get_repo(request: Request) -> Repository:
    repo = getattr(request.app.state, "repo", None)
    return repo if isinstance(repo, Repository) else Repository()


def _parse_extra_search(extra: str) -> str:
    cleaned = unquote(extra).removesuffix(".json")
    for part in cleaned.split("&"):
        if part.startswith("search="):
            return part[len("search=") :].strip()
    return ""


def _build_stremio_meta(item: dict[str, object], stremio_type: str) -> dict[str, object]:
    ext = item.get("external_ids")
    ext_dict = ext if isinstance(ext, dict) else {}
    imdb_id = str(ext_dict.get("imdb_id") or "").strip()
    tmdb_id = ext_dict.get("tmdb_id")
    if imdb_id.startswith("tt"):
        meta_id = imdb_id
    elif tmdb_id:
        meta_id = f"tmdb:{tmdb_id}"
    else:
        meta_id = f"omniwatch:{item['id']}"

    creators = item.get("creators") if isinstance(item.get("creators"), list) else []
    hooks = item.get("hooks") if isinstance(item.get("hooks"), list) else []
    rec_count = item.get("recommendation_count") or 1
    year = item.get("year")
    raw_genres = item.get("genres") or ext_dict.get("genres") or []
    genres = [str(g).strip() for g in raw_genres if str(g).strip()] if isinstance(raw_genres, list) else []

    desc_parts: list[str] = []
    if year:
        desc_parts.append(f"Year: {year}")
    if genres:
        desc_parts.append("Genres: " + ", ".join(genres))
    rec_line = f"Recommended {rec_count}x"
    if creators:
        rec_line += " by " + ", ".join(str(c) for c in creators)
    desc_parts.append(rec_line)
    if hooks:
        desc_parts.append(str(hooks[-1]))

    meta: dict[str, object] = {
        "id": meta_id,
        "type": stremio_type,
        "name": str(item.get("title") or "Untitled"),
        "description": " — ".join(desc_parts),
    }
    if item.get("poster_url"):
        meta["poster"] = str(item["poster_url"])
    if year:
        meta["releaseInfo"] = str(year)
    if genres:
        meta["genres"] = genres
    return meta


@router.get("/manifest.json")
async def stremio_manifest() -> JSONResponse:
    """Return Stremio v3 addon manifest for OmniWatch."""
    return JSONResponse(STREMIO_MANIFEST, headers=STREMIO_CORS_HEADERS)


@router.get("/catalog/{media_type}/{catalog_id}.json")
async def stremio_catalog(
    request: Request,
    media_type: str,
    catalog_id: str,
    search: str = "",
) -> JSONResponse:
    """Serve Stremio v3 catalog items from the OmniWatch SQLite ledger."""
    _ = catalog_id
    repo = _get_repo(request)
    stremio_type = media_type.strip().lower()
    ledger_type = _STREMIO_TO_LEDGER_TYPE.get(stremio_type)
    if ledger_type is None:
        return JSONResponse({"metas": []}, headers=STREMIO_CORS_HEADERS)

    rows = await repo.list_ledger_items(q=search, media_type=ledger_type)
    metas = [_build_stremio_meta(row, stremio_type) for row in rows]
    return JSONResponse({"metas": metas}, headers=STREMIO_CORS_HEADERS)


@router.get("/catalog/{media_type}/{catalog_id}/{extra}.json")
async def stremio_catalog_extra(
    request: Request,
    media_type: str,
    catalog_id: str,
    extra: str,
) -> JSONResponse:
    """Serve Stremio v3 catalog items with path-encoded extra parameters (e.g. search=...)."""
    search_q = _parse_extra_search(extra)
    return await stremio_catalog(
        request=request,
        media_type=media_type,
        catalog_id=catalog_id,
        search=search_q,
    )
