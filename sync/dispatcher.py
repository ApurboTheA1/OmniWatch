from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Any

import httpx

from config import BROWSER_TARGETS, settings
from db.repository import Repository
from resolvers.comics import classify_comic_edition
from resolvers.id_bridge import get_bridged_ids
from sync.anilist import sync_anilist_item
from sync.backloggd import sync_backloggd_item
from sync.browser_manager import BrowserManager
from sync.comick import sync_comick_item
from sync.fable import sync_fable_item
from sync.goodreads import sync_goodreads_item
from sync.grouvee import sync_grouvee_item
from sync.hardcover import sync_hardcover_item
from sync.kitsu import sync_kitsu_item
from sync.leagueofcomicgeeks import sync_leagueofcomicgeeks_item
from sync.letterboxd import sync_letterboxd_item
from sync.mal import sync_mal_item
from sync.mangadex import sync_mangadex_item
from sync.mangaupdates import sync_mangaupdates_item
from sync.models import SyncTargetResult
from sync.nuvio import sync_nuvio_item
from sync.obsidian import sync_obsidian_item
from sync.seekuel import sync_seekuel_item
from sync.simkl import sync_simkl_item
from sync.storygraph import sync_storygraph_item
from sync.stremio import sync_stremio_item
from sync.trakt import sync_trakt_item

logger = logging.getLogger(__name__)

TargetRunner = Callable[..., Awaitable[SyncTargetResult]]

BOOK_CROSS_SYNC_TARGETS: tuple[str, ...] = (
    "hardcover",
    "goodreads",
    "storygraph",
    "fable",
    "seekuel",
)

TARGET_MEDIA_MAP: dict[str, set[str]] = {
    "trakt": {"movie", "tv", "anime"},
    "mal": {"anime", "manga"},
    "anilist": {"anime", "manga"},
    "letterboxd": {"movie", "anime"},
    "stremio": {"movie", "tv", "anime"},
    "nuvio": {"movie", "tv", "anime"},
    "simkl": {"movie", "tv", "anime"},
    "kitsu": {"anime", "manga"},
    "mangaupdates": {"manga"},
    "mangadex": {"manga"},
    "comick": {"manga"},
    "leagueofcomicgeeks": {"comic"},
    "hardcover": {"book"},
    "goodreads": {"book"},
    "storygraph": {"book"},
    "fable": {"book"},
    "seekuel": {"book"},
    "grouvee": {"game"},
    "backloggd": {"game"},
    "obsidian": {"movie", "tv", "anime", "manga", "book", "game", "comic"},
}

TARGET_DISPATCH_ORDER: tuple[str, ...] = (
    "trakt",
    "mal",
    "anilist",
    "stremio",
    "nuvio",
    "simkl",
    "kitsu",
    "mangaupdates",
    "mangadex",
    "hardcover",
    "obsidian",
    *BROWSER_TARGETS,
)


def _is_target_supported_for_item(target: str, item: dict[str, Any]) -> bool:
    media_type = str(item.get("media_type") or "").lower()
    supported = TARGET_MEDIA_MAP.get(target)
    if supported is None:
        return True
    if media_type in supported:
        return True
    ext = item.get("external_ids") or {}
    has_isbn = bool(ext.get("isbn_13") or ext.get("isbn13"))
    if (
        media_type == "comic"
        and settings.COMIC_ISBN_CROSS_SYNC
        and target in BOOK_CROSS_SYNC_TARGETS
        and has_isbn
        and classify_comic_edition(
            str(item.get("title") or ""),
            external_ids=ext,
            explicit_edition=item.get("edition_type"),
        )
        == "collected_edition"
    ):
        return True
    return False


async def _run_target(
    target: str,
    item: dict[str, Any],
    *,
    repo: Repository,
    client: httpx.AsyncClient | None = None,
    browser_manager: BrowserManager | None = None,
) -> SyncTargetResult:
    if target == "trakt":
        return await sync_trakt_item(item, repo=repo, client=client)
    if target == "mal":
        return await sync_mal_item(item, repo=repo, client=client)
    if target == "anilist":
        return await sync_anilist_item(item, repo=repo, client=client)
    if target == "stremio":
        return await sync_stremio_item(item, repo=repo, client=client)
    if target == "nuvio":
        return await sync_nuvio_item(item, repo=repo, client=client)
    if target == "simkl":
        return await sync_simkl_item(item, repo=repo, client=client)
    if target == "kitsu":
        return await sync_kitsu_item(item, repo=repo, client=client)
    if target == "mangaupdates":
        return await sync_mangaupdates_item(item, repo=repo, client=client)
    if target == "mangadex":
        return await sync_mangadex_item(item, repo=repo, client=client)
    if target == "hardcover":
        return await sync_hardcover_item(item, repo=repo, client=client)
    if target == "obsidian":
        return await sync_obsidian_item(item, repo=repo)
    if target == "letterboxd":
        return await sync_letterboxd_item(item, repo=repo, browser_manager=browser_manager)
    if target == "goodreads":
        return await sync_goodreads_item(item, repo=repo, browser_manager=browser_manager)
    if target == "storygraph":
        return await sync_storygraph_item(item, repo=repo, browser_manager=browser_manager)
    if target == "fable":
        return await sync_fable_item(item, repo=repo, browser_manager=browser_manager)
    if target == "seekuel":
        return await sync_seekuel_item(item, repo=repo, browser_manager=browser_manager)
    if target == "grouvee":
        return await sync_grouvee_item(
            item, repo=repo, browser_manager=browser_manager, client=client
        )
    if target == "backloggd":
        return await sync_backloggd_item(item, repo=repo, browser_manager=browser_manager)
    if target == "comick":
        return await sync_comick_item(item, repo=repo, browser_manager=browser_manager)
    if target == "leagueofcomicgeeks":
        return await sync_leagueofcomicgeeks_item(
            item, repo=repo, browser_manager=browser_manager
        )
    return SyncTargetResult(
        target=target,
        status="skipped",
        detail="Unknown target",
        item_title=str(item.get("title") or ""),
        media_type=str(item.get("media_type") or ""),
    )


class SyncDispatcher:
    """Dispatches approved media items across enabled targets with failure isolation."""

    def __init__(
        self,
        repo: Repository,
        *,
        client: httpx.AsyncClient | None = None,
        browser_manager: BrowserManager | None = None,
        custom_runners: dict[str, TargetRunner] | None = None,
    ) -> None:
        self.repo = repo
        self.client = client
        self.browser_manager = browser_manager
        self.custom_runners = dict(custom_runners or {})

    async def _sync_one_target(
        self,
        target: str,
        item: dict[str, Any],
        *,
        record_log: bool = True,
        client_override: httpx.AsyncClient | None = None,
        skip_enabled_check: bool = False,
    ) -> SyncTargetResult:
        title = str(item.get("title") or "")
        media_type = str(item.get("media_type") or "").lower()
        ledger_id = int(item["id"]) if item.get("id") is not None else None

        if not skip_enabled_check and not await self.repo.is_target_enabled(target):
            return SyncTargetResult(
                target=target,
                status="skipped",
                detail="Target disabled",
                item_title=title,
                media_type=media_type,
            )

        if not _is_target_supported_for_item(target, item):
            return SyncTargetResult(
                target=target,
                status="skipped",
                detail=f"Unsupported media_type={media_type}",
                item_title=title,
                media_type=media_type,
            )

        isolated_item = {**item, "external_ids": dict(item.get("external_ids") or {})}
        dispatch_item = (
            {**isolated_item, "media_type": "book"}
            if (media_type == "comic" and target in BOOK_CROSS_SYNC_TARGETS)
            else isolated_item
        )
        http_client = client_override if client_override is not None else self.client

        try:
            runner = self.custom_runners.get(target)
            if runner is not None:
                result = await runner(dispatch_item, repo=self.repo, client=http_client)
            else:
                result = await _run_target(
                    target,
                    dispatch_item,
                    repo=self.repo,
                    client=self.client if target == "grouvee" else http_client,
                    browser_manager=self.browser_manager,
                )
        except Exception as exc:
            logger.warning("Sync failed for %s -> %s: %s", title, target, exc)
            if record_log:
                await self.repo.record_sync_log(
                    ledger_id=ledger_id,
                    title=title,
                    media_type=media_type,
                    target=target,
                    status="pending_retry",
                    detail=str(exc),
                )
            return SyncTargetResult(
                target=target,
                status="pending_retry",
                detail=str(exc),
                item_title=title,
                media_type=media_type,
            )

        if result.status in {"synced", "pending_retry"} and record_log:
            await self.repo.record_sync_log(
                ledger_id=ledger_id,
                title=title,
                media_type=media_type,
                target=target,
                status=result.status,
                detail=result.detail,
            )
        return result

    async def dispatch_item(
        self,
        item: dict[str, Any],
        *,
        _shared_client: httpx.AsyncClient | None = None,
    ) -> list[SyncTargetResult]:
        """Fan out a single approved item across all enabled targets with per-target isolation."""
        enabled = await self.repo.get_enabled_targets()
        overrides = item.get("target_overrides")
        if overrides is not None:
            override_set = {str(t).strip().lower() for t in overrides}
            enabled = enabled & override_set

        bridged = await get_bridged_ids(
            self.repo,
            title=str(item.get("title") or "") or None,
            media_type=str(item.get("media_type") or "").lower() or None,
            year=item.get("year"),
            ledger_id=int(item["id"]) if item.get("id") is not None else None,
            seed_ids=item.get("external_ids") or {},
        )
        if bridged:
            item["external_ids"] = bridged

        ordered_targets = [t for t in TARGET_DISPATCH_ORDER if t in enabled]
        # Skip targets that don't support this media_type without logging pending_retry
        applicable: list[str] = [
            t for t in ordered_targets if _is_target_supported_for_item(t, item)
        ]

        if not applicable:
            return []

        if _shared_client is not None or self.client is not None:
            active_client = _shared_client if _shared_client is not None else self.client
            results = await asyncio.gather(
                *(
                    self._sync_one_target(
                        t, item, client_override=active_client, skip_enabled_check=True
                    )
                    for t in applicable
                )
            )
            return list(results)

        async with httpx.AsyncClient(timeout=15.0) as shared_client:
            results = await asyncio.gather(
                *(
                    self._sync_one_target(
                        t, item, client_override=shared_client, skip_enabled_check=True
                    )
                    for t in applicable
                )
            )
            return list(results)

    async def dispatch_batch(self, items: list[dict[str, Any]]) -> list[SyncTargetResult]:
        """Dispatch a list of approved items concurrently over a shared HTTP client pool."""
        if not items:
            return []
        if self.client is not None:
            per_item = await asyncio.gather(
                *(self.dispatch_item(it, _shared_client=self.client) for it in items)
            )
        else:
            async with httpx.AsyncClient(timeout=15.0) as shared_client:
                per_item = await asyncio.gather(
                    *(self.dispatch_item(it, _shared_client=shared_client) for it in items)
                )
        flattened: list[SyncTargetResult] = []
        for group in per_item:
            flattened.extend(group)
        return flattened

    async def retry_log(
        self,
        log_id: int,
        *,
        _shared_client: httpx.AsyncClient | None = None,
    ) -> SyncTargetResult | None:
        """Retry a single pending_retry sync_logs row."""
        log = await self.repo.get_sync_log(log_id)
        if not log:
            return None

        target = str(log["target"])
        ledger_id = log.get("ledger_id")
        item: dict[str, Any] | None = None
        if ledger_id is not None:
            item = await self.repo.get_ledger_item(int(ledger_id))
        if item is None:
            item = {
                "id": ledger_id,
                "title": log["title"],
                "media_type": log["media_type"],
                "external_ids": {},
            }

        res = await self._sync_one_target(
            target, item, record_log=False, client_override=_shared_client
        )
        if res.status == "synced":
            await self.repo.update_sync_log_status(
                log_id, status="synced", detail=res.detail, increment_retry=False
            )
        elif res.status == "pending_retry":
            await self.repo.update_sync_log_status(
                log_id, status="pending_retry", detail=res.detail, increment_retry=True
            )
        else:
            await self.repo.update_sync_log_status(
                log_id, status="skipped", detail=res.detail, increment_retry=False
            )
        return res

    async def _retry_rows(self, rows: list[dict[str, Any]]) -> list[SyncTargetResult]:
        if not rows:
            return []
        sem = asyncio.Semaphore(5)

        async def _run_row(row: dict[str, Any], http: httpx.AsyncClient | None) -> SyncTargetResult | None:
            async with sem:
                return await self.retry_log(int(row["id"]), _shared_client=http)

        if self.client is not None:
            raw = await asyncio.gather(*(_run_row(r, self.client) for r in rows))
        else:
            async with httpx.AsyncClient(timeout=15.0) as shared_client:
                raw = await asyncio.gather(*(_run_row(r, shared_client) for r in rows))
        return [res for res in raw if res is not None]

    async def retry_all_pending(self) -> list[SyncTargetResult]:
        """Retry all pending_retry entries in sync_logs."""
        pending = await self.repo.list_sync_logs(status="pending_retry", limit=100)
        return await self._retry_rows(pending)

    async def retry_target_pending(self, target: str) -> list[SyncTargetResult]:
        """Retry all pending_retry entries in sync_logs for a single target."""
        clean_target = target.strip().lower()
        pending = await self.repo.list_sync_logs(status="pending_retry", limit=100)
        matching = [r for r in pending if str(r.get("target") or "").lower() == clean_target]
        return await self._retry_rows(matching)
