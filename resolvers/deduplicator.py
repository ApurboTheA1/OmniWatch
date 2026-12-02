from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import httpx

from config import settings
from db.repository import Repository, make_canonical_key
from resolvers.models import DuplicateCheckResult

logger = logging.getLogger(__name__)


def _normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


class Deduplicator:
    """Checks local SQLite media_ledger and live Trakt/MAL/AniList libraries for duplicates."""

    def __init__(
        self,
        repo: Repository | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        tokens: dict[str, str] | None = None,
    ) -> None:
        self.repo = repo
        self._client = client
        self._tokens = dict(tokens or {})
        self._ledger_cache: dict[str, list[dict[str, Any]]] = {}
        self._trakt_cache: dict[str, list[dict[str, Any]]] = {}
        self._mal_cache: dict[str, list[dict[str, Any]]] = {}
        self._anilist_cache: dict[str, list[dict[str, Any]]] = {}

    async def _get_token(self, key: str) -> str:
        if key in self._tokens and self._tokens[key]:
            return self._tokens[key].strip()
        if self.repo is not None:
            val = await self.repo.get_setting(key, "")
            if val:
                return val.strip()
        return ""

    async def check_local_ledger(
        self,
        *,
        title: str,
        media_type: str,
        year: int | None = None,
        external_ids: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if self.repo is None:
            return None

        target_key = make_canonical_key(media_type, title, year)
        no_year_key = make_canonical_key(media_type, title, None)
        ext = external_ids or {}

        rows = self._ledger_cache.get(media_type)
        if rows is None:
            rows = await self.repo.list_ledger_items(media_type=media_type)
            self._ledger_cache[media_type] = rows
        for row in rows:
            if row["canonical_key"] in {target_key, no_year_key}:
                return row
            if make_canonical_key(media_type, row["title"], None) == no_year_key:
                return row
            row_ext = row.get("external_ids") or {}
            for id_key in (
                "tmdb_id",
                "imdb_id",
                "mal_id",
                "anilist_id",
                "kitsu_id",
                "mu_series_id",
                "mangaupdates_id",
                "mangadex_id",
                "isbn13",
                "isbn_13",
                "igdb_id",
                "metron_id",
                "cv_id",
            ):
                if ext.get(id_key) and row_ext.get(id_key) and str(ext[id_key]) == str(row_ext[id_key]):
                    return row
        return None

    async def _fetch_trakt_entries(self, http: httpx.AsyncClient, kind: str) -> list[dict[str, Any]]:
        if kind in self._trakt_cache:
            return self._trakt_cache[kind]

        token = await self._get_token("trakt_access_token")
        client_id = settings.TRAKT_CLIENT_ID.strip()
        if not token or not client_id:
            return []

        headers = {
            "Authorization": f"Bearer {token}",
            "trakt-api-version": "2",
            "trakt-api-key": client_id,
        }
        items: list[dict[str, Any]] = []
        for endpoint in (f"https://api.trakt.tv/sync/watchlist/{kind}", f"https://api.trakt.tv/sync/watched/{kind}"):
            try:
                resp = await http.get(endpoint, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, list):
                        items.extend(data)
            except Exception as exc:
                logger.debug("Trakt live check failed (%s): %s", endpoint, exc)
        self._trakt_cache[kind] = items
        return items

    async def _check_trakt(
        self,
        http: httpx.AsyncClient,
        *,
        title: str,
        media_type: str,
        external_ids: dict[str, Any],
    ) -> bool:
        if media_type not in {"movie", "tv", "anime"}:
            return False

        kinds = ["movies"] if media_type == "movie" else ["shows", "movies"] if media_type == "anime" else ["shows"]
        norm_target = _normalize_title(title)

        for kind in kinds:
            entries = await self._fetch_trakt_entries(http, kind)
            item_key = "movie" if kind == "movies" else "show"
            for entry in entries:
                obj = entry.get(item_key) or entry
                ids = obj.get("ids") or {}
                if external_ids.get("tmdb_id") and ids.get("tmdb") == external_ids["tmdb_id"]:
                    return True
                if external_ids.get("imdb_id") and ids.get("imdb") == external_ids["imdb_id"]:
                    return True
                if _normalize_title(str(obj.get("title") or "")) == norm_target:
                    return True
        return False

    async def _fetch_mal_entries(self, http: httpx.AsyncClient, kind: str) -> list[dict[str, Any]]:
        if kind in self._mal_cache:
            return self._mal_cache[kind]

        token = await self._get_token("mal_access_token")
        if not token:
            return []

        endpoint = "animelist" if kind == "anime" else "mangalist"
        try:
            resp = await http.get(
                f"https://api.myanimelist.net/v2/users/@me/{endpoint}",
                headers={"Authorization": f"Bearer {token}"},
                params={"fields": "list_status", "limit": 200},
            )
            if resp.status_code != 200:
                return []
            data = resp.json().get("data") or []
            self._mal_cache[kind] = data
            return data
        except Exception as exc:
            logger.debug("MAL live check failed (%s): %s", kind, exc)
            return []

    async def _check_mal(
        self,
        http: httpx.AsyncClient,
        *,
        title: str,
        media_type: str,
        external_ids: dict[str, Any],
    ) -> bool:
        if media_type not in {"anime", "manga"}:
            return False
        entries = await self._fetch_mal_entries(http, media_type)
        norm_target = _normalize_title(title)
        mal_id = external_ids.get("mal_id")

        for entry in entries:
            node = entry.get("node") or {}
            if mal_id and node.get("id") == mal_id:
                return True
            if _normalize_title(str(node.get("title") or "")) == norm_target:
                return True
        return False

    async def _fetch_anilist_entries(self, http: httpx.AsyncClient, kind: str) -> list[dict[str, Any]]:
        if kind in self._anilist_cache:
            return self._anilist_cache[kind]

        token = await self._get_token("anilist_access_token")
        username = await self._get_token("anilist_username")
        if not token and not username:
            return []

        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        try:
            if token and not username:
                viewer_resp = await http.post(
                    "https://graphql.anilist.co",
                    headers=headers,
                    json={"query": "query { Viewer { id name } }"},
                )
                if viewer_resp.status_code == 200:
                    viewer = ((viewer_resp.json().get("data") or {}).get("Viewer")) or {}
                    username = str(viewer.get("name") or "")
            if not username:
                return []

            query = """
            query ($userName: String, $type: MediaType) {
              MediaListCollection(userName: $userName, type: $type) {
                lists {
                  entries {
                    status
                    media {
                      id
                      idMal
                      title { romaji english }
                    }
                  }
                }
              }
            }
            """
            resp = await http.post(
                "https://graphql.anilist.co",
                headers=headers,
                json={
                    "query": query,
                    "variables": {"userName": username, "type": kind.upper()},
                },
            )
            if resp.status_code != 200:
                return []
            lists = (((resp.json().get("data") or {}).get("MediaListCollection") or {}).get("lists")) or []
            flat: list[dict[str, Any]] = []
            for lst in lists:
                flat.extend(lst.get("entries") or [])
            self._anilist_cache[kind] = flat
            return flat
        except Exception as exc:
            logger.debug("AniList live check failed (%s): %s", kind, exc)
            return []

    async def _check_anilist(
        self,
        http: httpx.AsyncClient,
        *,
        title: str,
        media_type: str,
        external_ids: dict[str, Any],
    ) -> bool:
        if media_type not in {"anime", "manga"}:
            return False
        entries = await self._fetch_anilist_entries(http, media_type)
        norm_target = _normalize_title(title)
        anilist_id = external_ids.get("anilist_id")
        mal_id = external_ids.get("mal_id")

        for entry in entries:
            media = entry.get("media") or {}
            if anilist_id and media.get("id") == anilist_id:
                return True
            if mal_id and media.get("idMal") == mal_id:
                return True
            titles = media.get("title") or {}
            for cand in (titles.get("english"), titles.get("romaji")):
                if cand and _normalize_title(str(cand)) == norm_target:
                    return True
        return False

    async def check(
        self,
        *,
        title: str,
        media_type: str,
        year: int | None = None,
        external_ids: dict[str, Any] | None = None,
    ) -> DuplicateCheckResult:
        """Check local SQLite ledger and live Trakt/MAL/AniList libraries for existing entries."""
        ext = external_ids or {}
        ledger_match = await self.check_local_ledger(
            title=title,
            media_type=media_type,
            year=year,
            external_ids=ext,
        )

        live_matches: list[str] = []
        details: dict[str, str] = {}

        async def _run_live(http: httpx.AsyncClient) -> None:
            trakt_hit, mal_hit, anilist_hit = await asyncio.gather(
                self._check_trakt(http, title=title, media_type=media_type, external_ids=ext),
                self._check_mal(http, title=title, media_type=media_type, external_ids=ext),
                self._check_anilist(http, title=title, media_type=media_type, external_ids=ext),
            )
            if trakt_hit:
                live_matches.append("trakt")
                details["trakt"] = "Found in Trakt library"
            if mal_hit:
                live_matches.append("mal")
                details["mal"] = "Found in MyAnimeList"
            if anilist_hit:
                live_matches.append("anilist")
                details["anilist"] = "Found in AniList"

        if self._client is not None:
            await _run_live(self._client)
        else:
            async with httpx.AsyncClient(timeout=8.0) as new_client:
                await _run_live(new_client)

        in_local = ledger_match is not None
        local_count = int(ledger_match["recommendation_count"]) if ledger_match else 0
        existing_creators = list(ledger_match.get("creators") or []) if ledger_match else []
        if in_local:
            details["ledger"] = f"Already in local ledger ({local_count}x rec)"

        return DuplicateCheckResult(
            is_duplicate=in_local or bool(live_matches),
            in_local_ledger=in_local,
            local_recommendation_count=local_count,
            existing_creators=existing_creators,
            live_matches=live_matches,
            details=details,
        )
