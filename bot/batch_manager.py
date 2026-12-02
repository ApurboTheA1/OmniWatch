from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Any

from db.repository import Repository

logger = logging.getLogger(__name__)

DigestCallback = Callable[[int, list[dict[str, Any]]], Awaitable[None]]


class BatchManager:
    """Shared Quiet Batch Mode queue and debounced digest scheduler for Telegram."""

    def __init__(self, repo: Repository, *, debounce_seconds: float = 60.0) -> None:
        self.repo = repo
        self.debounce_seconds = debounce_seconds
        self._queues: dict[int, list[dict[str, Any]]] = {}
        self._timers: dict[int, asyncio.Task[None]] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    def _get_lock(self, chat_id: int) -> asyncio.Lock:
        lock = self._locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[chat_id] = lock
        return lock

    async def is_quiet_mode(self, chat_id: int) -> bool:
        val = await self.repo.get_setting(f"telegram_quiet_mode:{chat_id}", "false")
        return val == "true"

    async def set_quiet_mode(self, chat_id: int, enabled: bool) -> bool:
        await self.repo.set_setting(
            f"telegram_quiet_mode:{chat_id}",
            "true" if enabled else "false",
        )
        return enabled

    async def toggle_quiet_mode(self, chat_id: int) -> bool:
        current = await self.is_quiet_mode(chat_id)
        return await self.set_quiet_mode(chat_id, not current)

    def pending_count(self, chat_id: int) -> int:
        return len(self._queues.get(chat_id, []))

    async def enqueue_batch(
        self,
        chat_id: int,
        batch: dict[str, Any],
        send_digest_cb: DigestCallback,
    ) -> int:
        """Queue a pending batch for chat_id and reset the debounced digest timer."""
        async with self._get_lock(chat_id):
            queue = self._queues.setdefault(chat_id, [])
            batch_id = batch.get("id")
            if batch_id is None or all(b.get("id") != batch_id for b in queue):
                queue.append(batch)

            existing_task = self._timers.pop(chat_id, None)
            if existing_task is not None and not existing_task.done():
                existing_task.cancel()

            async def _debounced_flush() -> None:
                try:
                    await asyncio.sleep(self.debounce_seconds)
                    await self.flush(chat_id, send_digest_cb)
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    logger.warning("Quiet batch digest flush failed for chat %s: %s", chat_id, exc)

            self._timers[chat_id] = asyncio.create_task(_debounced_flush())
            return len(queue)

    async def flush(
        self,
        chat_id: int,
        send_digest_cb: DigestCallback,
    ) -> list[dict[str, Any]]:
        """Flush all queued batches for chat_id and invoke send_digest_cb if non-empty."""
        current_task = asyncio.current_task()
        async with self._get_lock(chat_id):
            timer = self._timers.pop(chat_id, None)
            if timer is not None and timer is not current_task and not timer.done():
                timer.cancel()
            batches = self._queues.pop(chat_id, [])

        if batches:
            await send_digest_cb(chat_id, batches)
        return batches

    async def shutdown(self) -> None:
        """Cancel all pending debounce timer tasks cleanly."""
        tasks = list(self._timers.values())
        self._timers.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
