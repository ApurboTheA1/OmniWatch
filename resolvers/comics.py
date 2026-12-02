from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Literal

import httpx

from config import settings
from resolvers.id_bridge import normalize_external_ids
from resolvers.models import ResolvedMetadata

logger = logging.getLogger(__name__)

METRON_BASE_URL = "https://metron.cloud/api"
COMICVINE_BASE_URL = "https://comicvine.gamespot.com/api"

ComicEditionType = Literal["single_issue", "series", "collected_edition"]

_ISSUE_QUERY_RE = re.compile(r"^(?P<series>.+?)\s*#\s*(?P<number>[0-9]+[a-zA-Z]?)$")
_ISSUE_TOKEN_RE = re.compile(r"(?:#\s*[0-9]+[a-zA-Z]?|\bissue\s*#?\s*[0-9]+)\b", re.IGNORECASE)
_COLLECTED_EDITION_RE = re.compile(
    r"\b(?:tpb|trade\s+paperback|omnibus|compendium|hardcover|graphic\s+novel|"
    r"deluxe\s+edition|absolute\s+edition|complete\s+collection|collected\s+edition|"
    r"library\s+edition|vol(?:ume)?\.?\s*[0-9]+|book\s+(?:one|two|three|[0-9]+)|"
    r"gn|hc)\b",
    re.IGNORECASE,
)

# Per-host Metron burst state
_metron_lock = asyncio.Lock()
_metron_burst_remaining: int | None = None
_metron_burst_reset_at: float = 0.0


def reset_comic_rate_limits() -> None:
    """Reset in-memory Metron burst rate-limit state (useful in tests)."""
    global _metron_burst_remaining, _metron_burst_reset_at
    _metron_burst_remaining = None
    _metron_burst_reset_at = 0.0


def classify_comic_edition(
    title: str,
    *,
    external_ids: dict[str, Any] | None = None,
    issue_number: str | None = None,
    format_hint: str | None = None,
    explicit_edition: str | None = None,
) -> ComicEditionType:
    """Classify a comic into 'single_issue', 'series', or 'collected_edition'."""
    if explicit_edition in {"single_issue", "series", "collected_edition"}:
        return explicit_edition  # type: ignore[return-value]

    ext = external_ids or {}
    ext_edition = ext.get("edition_type")
    if ext_edition in {"single_issue", "series", "collected_edition"}:
        return ext_edition  # type: ignore[return-value]

    hint_text = str(format_hint or "").strip()
    title_text = str(title or "").strip()
    combined = f"{title_text} {hint_text}".strip()

    if _COLLECTED_EDITION_RE.search(combined):
        return "collected_edition"

    if issue_number or ext.get("metron_issue_id") or _ISSUE_TOKEN_RE.search(title_text):
        return "single_issue"

    if ext.get("isbn_13") or ext.get("isbn13"):
        return "collected_edition"

    return "series"


def _parse_reset_delay(raw_reset: str | None, *, default: float = 1.0) -> float:
    if not raw_reset:
        return default
    try:
        val = float(raw_reset.strip())
    except ValueError:
        return default
    if val > 1_000_000_000:
        return max(0.0, min(60.0, val - time.time()))
    return max(0.0, min(60.0, val))


def _update_metron_rate_headers(headers: httpx.Headers) -> None:
    global _metron_burst_remaining, _metron_burst_reset_at
    rem_raw = headers.get("X-RateLimit-Burst-Remaining")
    reset_raw = headers.get("X-RateLimit-Burst-Reset")
    if rem_raw is not None:
        try:
            _metron_burst_remaining = int(rem_raw)
        except ValueError:
            pass
    if reset_raw is not None:
        delay = _parse_reset_delay(reset_raw, default=0.0)
        _metron_burst_reset_at = time.time() + delay


async def _metron_get(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any],
    auth: httpx.BasicAuth | None,
    headers: dict[str, str],
    max_retries: int = 2,
) -> httpx.Response:
    global _metron_burst_remaining, _metron_burst_reset_at
    for attempt in range(max_retries + 1):
        async with _metron_lock:
            now = time.time()
            if (
                _metron_burst_remaining is not None
                and _metron_burst_remaining <= 0
                and _metron_burst_reset_at > now
            ):
                wait_for = min(60.0, _metron_burst_reset_at - now)
                if wait_for > 0:
                    await asyncio.sleep(wait_for)
                _metron_burst_remaining = None

        resp = await http.get(url, params=params, auth=auth, headers=headers)
        _update_metron_rate_headers(resp.headers)

        if resp.status_code == 429 and attempt < max_retries:
            delay = _parse_reset_delay(
                resp.headers.get("Retry-After") or resp.headers.get("X-RateLimit-Burst-Reset"),
                default=float(2**attempt),
            )
            await asyncio.sleep(delay)
            async with _metron_lock:
                _metron_burst_remaining = None
                _metron_burst_reset_at = 0.0
            continue
        return resp
    return resp  # pragma: no cover


async def _comicvine_get(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any],
    headers: dict[str, str],
    max_retries: int = 3,
    base_backoff: float = 1.0,
) -> httpx.Response:
    for attempt in range(max_retries + 1):
        resp = await http.get(url, params=params, headers=headers)
        if resp.status_code == 429 and attempt < max_retries:
            retry_after = resp.headers.get("Retry-After")
            delay = _parse_reset_delay(retry_after, default=base_backoff * (2**attempt))
            if retry_after is None:
                delay = base_backoff * (2**attempt)
            await asyncio.sleep(delay)
            continue
        return resp
    return resp  # pragma: no cover


def _parse_year(raw: Any) -> int | None:
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and len(raw.strip()) >= 4 and raw.strip()[:4].isdigit():
        return int(raw.strip()[:4])
    return None


def _parse_comic_query(title: str) -> tuple[str, str | None]:
    match = _ISSUE_QUERY_RE.match(title.strip())
    if match:
        return match.group("series").strip(), match.group("number").strip()
    return title.strip(), None


def _extract_metron_record(
    rec: dict[str, Any],
    *,
    fallback_title: str,
    fallback_year: int | None,
    fallback_creator: str | None,
    is_issue: bool,
) -> ResolvedMetadata | None:
    rec_id = rec.get("id")
    if rec_id is None:
        return None

    series_obj = rec.get("series") if isinstance(rec.get("series"), dict) else {}
    publisher_obj = rec.get("publisher") if isinstance(rec.get("publisher"), dict) else {}

    if is_issue:
        series_name = str(series_obj.get("name") or "").strip()
        issue_num = str(rec.get("number") or "").strip()
        issue_title = str(rec.get("issue") or rec.get("name") or "").strip()
        if series_name and issue_num:
            canonical_title = f"{series_name} #{issue_num}"
        else:
            canonical_title = issue_title or series_name or fallback_title
        resolved_year = (
            _parse_year(rec.get("cover_date"))
            or _parse_year(rec.get("store_date"))
            or _parse_year(series_obj.get("year_began"))
            or fallback_year
        )
    else:
        canonical_title = str(rec.get("name") or rec.get("title") or fallback_title).strip()
        resolved_year = _parse_year(rec.get("year_began")) or fallback_year

    ext_ids: dict[str, Any] = {"metron_id": int(rec_id)}
    if is_issue:
        ext_ids["metron_issue_id"] = int(rec_id)
        if series_obj.get("id") is not None:
            ext_ids["metron_series_id"] = int(series_obj["id"])
    else:
        ext_ids["metron_series_id"] = int(rec_id)

    cv_id = rec.get("cv_id") or series_obj.get("cv_id")
    if cv_id is not None and str(cv_id).isdigit():
        ext_ids["cv_id"] = int(cv_id)

    isbn = str(rec.get("isbn") or "").replace("-", "").strip()
    if len(isbn) == 13 and isbn.isdigit():
        ext_ids["isbn_13"] = isbn
        ext_ids["isbn13"] = isbn

    format_hint = str(
        rec.get("format")
        or (series_obj.get("series_type") or {}).get("name")
        or rec.get("series_type")
        or ""
    ).strip()
    edition_type = classify_comic_edition(
        canonical_title,
        external_ids=ext_ids,
        issue_number=str(rec.get("number") or "").strip() if is_issue else None,
        format_hint=format_hint,
    )
    ext_ids = normalize_external_ids(ext_ids)

    credits = rec.get("credits") or []
    credit_name: str | None = None
    if isinstance(credits, list) and credits:
        first_credit = credits[0]
        if isinstance(first_credit, dict):
            creator_obj = first_credit.get("creator")
            if isinstance(creator_obj, dict):
                credit_name = creator_obj.get("name")
            else:
                credit_name = first_credit.get("name") or first_credit.get("creator")

    poster = rec.get("image")
    if isinstance(poster, dict):
        poster = poster.get("url") or poster.get("original")

    author = (
        str(credit_name).strip()
        if credit_name
        else str(publisher_obj.get("name") or "").strip() or fallback_creator
    )

    return ResolvedMetadata(
        canonical_title=canonical_title,
        media_type="comic",
        year=resolved_year,
        author_or_director=author,
        poster_url=str(poster) if poster else None,
        external_ids=ext_ids,
        edition_type=edition_type,
        overview=rec.get("desc") or rec.get("description") or None,
        sources=["metron"],
    )


async def _resolve_metron(
    http: httpx.AsyncClient,
    title: str,
    *,
    year: int | None,
    author_or_director: str | None,
    username: str,
    password: str,
) -> ResolvedMetadata | None:
    series_name, issue_num = _parse_comic_query(title)
    auth = httpx.BasicAuth(username, password) if username and password else None
    headers = {"Accept": "application/json", "User-Agent": "OmniWatch/1.0"}

    if issue_num:
        resp = await _metron_get(
            http,
            f"{METRON_BASE_URL}/issue/",
            params={"series_name": series_name, "number": issue_num},
            auth=auth,
            headers=headers,
        )
        resp.raise_for_status()
        results = resp.json().get("results") or []
        if results:
            return _extract_metron_record(
                results[0],
                fallback_title=title,
                fallback_year=year,
                fallback_creator=author_or_director,
                is_issue=True,
            )

    params: dict[str, Any] = {"name": series_name}
    if year:
        params["year_began"] = year
    resp = await _metron_get(
        http,
        f"{METRON_BASE_URL}/series/",
        params=params,
        auth=auth,
        headers=headers,
    )
    resp.raise_for_status()
    results = resp.json().get("results") or []
    if not results and year:
        resp = await _metron_get(
            http,
            f"{METRON_BASE_URL}/series/",
            params={"name": series_name},
            auth=auth,
            headers=headers,
        )
        resp.raise_for_status()
        results = resp.json().get("results") or []

    if not results:
        return None

    target_low = series_name.lower()

    def score(entry: dict[str, Any]) -> tuple[int, int]:
        cand = str(entry.get("name") or "").strip().lower()
        exact = 1 if cand == target_low else 0
        y_match = 1 if (year and _parse_year(entry.get("year_began")) == year) else 0
        return (exact, y_match)

    best = max(results, key=score)
    return _extract_metron_record(
        best,
        fallback_title=title,
        fallback_year=year,
        fallback_creator=author_or_director,
        is_issue=False,
    )


async def _resolve_comicvine(
    http: httpx.AsyncClient,
    title: str,
    *,
    year: int | None,
    author_or_director: str | None,
    api_key: str,
) -> ResolvedMetadata | None:
    if not api_key:
        return None

    resp = await _comicvine_get(
        http,
        f"{COMICVINE_BASE_URL}/search/",
        params={
            "api_key": api_key,
            "format": "json",
            "query": title,
            "resources": "volume,issue",
            "limit": 5,
        },
        headers={"User-Agent": "OmniWatch/1.0", "Accept": "application/json"},
    )
    resp.raise_for_status()
    results = resp.json().get("results") or []
    if not results:
        return None

    target_low = title.strip().lower()

    def score(entry: dict[str, Any]) -> tuple[int, int]:
        cand = str(entry.get("name") or "").strip().lower()
        exact = 1 if cand == target_low else 0
        cand_year = _parse_year(entry.get("start_year")) or _parse_year(entry.get("cover_date"))
        y_match = 1 if (year and cand_year == year) else 0
        return (exact, y_match)

    best = max(results, key=score)
    cv_id = best.get("id")
    if cv_id is None:
        return None

    image_obj = best.get("image") if isinstance(best.get("image"), dict) else {}
    poster_url = (
        image_obj.get("super_url")
        or image_obj.get("medium_url")
        or image_obj.get("small_url")
        or image_obj.get("thumb_url")
    )
    pub_obj = best.get("publisher") if isinstance(best.get("publisher"), dict) else {}
    resolved_year = (
        _parse_year(best.get("start_year"))
        or _parse_year(best.get("cover_date"))
        or year
    )
    canonical = str(best.get("name") or title).strip()
    ext_ids: dict[str, Any] = {"cv_id": int(cv_id)}
    isbn = str(best.get("isbn") or "").replace("-", "").strip()
    if len(isbn) == 13 and isbn.isdigit():
        ext_ids["isbn_13"] = isbn
        ext_ids["isbn13"] = isbn
    edition_type = classify_comic_edition(
        canonical,
        external_ids=ext_ids,
        issue_number=str(best.get("issue_number") or "").strip() or None,
        format_hint=str(best.get("resource_type") or ""),
    )

    return ResolvedMetadata(
        canonical_title=canonical,
        media_type="comic",
        year=resolved_year,
        author_or_director=str(pub_obj.get("name") or "").strip() or author_or_director,
        poster_url=str(poster_url) if poster_url else None,
        external_ids=ext_ids,
        edition_type=edition_type,
        overview=best.get("deck") or best.get("description") or None,
        sources=["comicvine"],
    )


async def resolve_comic(
    title: str,
    *,
    year: int | None = None,
    author_or_director: str | None = None,
    metron_username: str | None = None,
    metron_password: str | None = None,
    comicvine_api_key: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> ResolvedMetadata | None:
    """Resolve Western comic/graphic novel metadata via Metron primary + Comic Vine fallback."""
    m_user = (metron_username if metron_username is not None else settings.METRON_USERNAME).strip()
    m_pass = (metron_password if metron_password is not None else settings.METRON_PASSWORD).strip()
    cv_key = (comicvine_api_key if comicvine_api_key is not None else settings.COMICVINE_API_KEY).strip()

    async def _run(http: httpx.AsyncClient) -> ResolvedMetadata | None:
        metron_res: ResolvedMetadata | None = None
        try:
            metron_res = await _resolve_metron(
                http,
                title,
                year=year,
                author_or_director=author_or_director,
                username=m_user,
                password=m_pass,
            )
        except Exception as exc:
            logger.debug("Metron lookup failed for '%s': %s", title, exc)

        if metron_res is not None:
            return metron_res

        try:
            return await _resolve_comicvine(
                http,
                title,
                year=year,
                author_or_director=author_or_director,
                api_key=cv_key,
            )
        except Exception as exc:
            logger.debug("Comic Vine lookup failed for '%s': %s", title, exc)
            return None

    try:
        if client is not None:
            return await _run(client)
        async with httpx.AsyncClient(timeout=12.0) as new_client:
            return await _run(new_client)
    except Exception as exc:
        logger.warning("Comic resolution failed for '%s': %s", title, exc)
        return None
