from __future__ import annotations

import json
import re
from typing import Any

from config import ALL_TARGETS, settings
from db.database import get_db


def make_canonical_key(media_type: str, title: str, year: int | None = None) -> str:
    """Build a normalized canonical key for Creator Consensus deduplication."""
    slug = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    if year:
        return f"{media_type.lower()}:{slug}:{year}"
    return f"{media_type.lower()}:{slug}"


class Repository:
    """Async SQLite repository for OmniWatch state, queues, ledger, and settings."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path or settings.DB_PATH

    # --- URL Cache ---

    async def get_cached_url(self, normalized_url: str) -> dict[str, Any] | None:
        async with get_db(self.db_path) as db:
            cur = await db.execute(
                "SELECT * FROM url_cache WHERE normalized_url = ?",
                (normalized_url,),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def save_cached_url(
        self,
        normalized_url: str,
        platform: str,
        raw_url: str,
        title: str | None = None,
        creator: str | None = None,
        extracted_json: str | None = None,
    ) -> None:
        async with get_db(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO url_cache (normalized_url, platform, raw_url, title, creator, extracted_json)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(normalized_url) DO UPDATE SET
                    title = COALESCE(excluded.title, url_cache.title),
                    creator = COALESCE(excluded.creator, url_cache.creator),
                    extracted_json = COALESCE(excluded.extracted_json, url_cache.extracted_json)
                """,
                (normalized_url, platform, raw_url, title, creator, extracted_json),
            )
            await db.commit()

    # --- Pending Queue ---

    async def create_pending_batch(
        self,
        *,
        source_url: str | None,
        normalized_url: str | None,
        platform: str,
        creator: str | None,
        raw_input: str | None,
        ai_backend: str | None,
        items: list[dict[str, Any]],
    ) -> int:
        async with get_db(self.db_path) as db:
            cur = await db.execute(
                """
                INSERT INTO pending_batches (source_url, normalized_url, platform, creator, raw_input, ai_backend)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (source_url, normalized_url, platform, creator, raw_input, ai_backend),
            )
            batch_id = int(cur.lastrowid)
            for item in items:
                resolved_val = item.get("resolved_json")
                if resolved_val is None and item.get("resolved") is not None:
                    resolved_val = (
                        item["resolved"]
                        if isinstance(item["resolved"], str)
                        else json.dumps(item["resolved"])
                    )
                overrides_val = item.get("target_overrides_json")
                if overrides_val is None and item.get("target_overrides") is not None:
                    overrides_val = json.dumps(list(item["target_overrides"]))
                await db.execute(
                    """
                    INSERT INTO pending_items
                        (batch_id, title, media_type, year, author_or_director, hook, confidence, selected, target_list, target_overrides_json, resolved_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        batch_id,
                        item["title"],
                        item["media_type"],
                        item.get("year"),
                        item.get("author_or_director"),
                        item.get("hook"),
                        float(item.get("confidence", 0.9)),
                        1 if item.get("selected", True) else 0,
                        item.get("target_list"),
                        overrides_val,
                        resolved_val,
                    ),
                )
            await db.commit()
            return batch_id

    @staticmethod
    def _decode_pending_item(row: dict[str, Any]) -> dict[str, Any]:
        raw_resolved = row.get("resolved_json")
        if raw_resolved:
            try:
                row["resolved"] = json.loads(raw_resolved)
            except json.JSONDecodeError:
                row["resolved"] = None
        else:
            row["resolved"] = None

        raw_overrides = row.get("target_overrides_json")
        if raw_overrides is not None:
            try:
                parsed = json.loads(raw_overrides)
                row["target_overrides"] = (
                    [str(t).strip().lower() for t in parsed if str(t).strip() in ALL_TARGETS]
                    if isinstance(parsed, list)
                    else None
                )
            except json.JSONDecodeError:
                row["target_overrides"] = None
        else:
            row["target_overrides"] = None
        return row

    async def list_pending_batches(self, status: str = "pending") -> list[dict[str, Any]]:
        async with get_db(self.db_path) as db:
            cur = await db.execute(
                "SELECT * FROM pending_batches WHERE status = ? ORDER BY id DESC",
                (status,),
            )
            batches = [dict(r) for r in await cur.fetchall()]
            if not batches:
                return []
            batch_ids = [int(b["id"]) for b in batches]
            placeholders = ",".join("?" for _ in batch_ids)
            icur = await db.execute(
                f"SELECT * FROM pending_items WHERE batch_id IN ({placeholders}) AND status != 'dropped' ORDER BY id ASC",
                batch_ids,
            )
            by_batch: dict[int, list[dict[str, Any]]] = {bid: [] for bid in batch_ids}
            for row in await icur.fetchall():
                decoded = self._decode_pending_item(dict(row))
                by_batch.setdefault(int(decoded["batch_id"]), []).append(decoded)
            for batch in batches:
                batch["items"] = by_batch.get(int(batch["id"]), [])
            return batches

    async def get_batch(self, batch_id: int) -> dict[str, Any] | None:
        async with get_db(self.db_path) as db:
            cur = await db.execute("SELECT * FROM pending_batches WHERE id = ?", (batch_id,))
            row = await cur.fetchone()
            if not row:
                return None
            batch = dict(row)
            icur = await db.execute(
                "SELECT * FROM pending_items WHERE batch_id = ? AND status != 'dropped' ORDER BY id ASC",
                (batch_id,),
            )
            batch["items"] = [self._decode_pending_item(dict(r)) for r in await icur.fetchall()]
            return batch

    async def toggle_item_selection(self, item_id: int) -> dict[str, Any] | None:
        async with get_db(self.db_path) as db:
            await db.execute(
                "UPDATE pending_items SET selected = CASE WHEN selected = 1 THEN 0 ELSE 1 END WHERE id = ?",
                (item_id,),
            )
            await db.commit()
            cur = await db.execute("SELECT * FROM pending_items WHERE id = ?", (item_id,))
            row = await cur.fetchone()
            return self._decode_pending_item(dict(row)) if row else None

    async def update_item_media_type(
        self,
        item_id: int,
        media_type: str,
        resolved_json: str | None = None,
    ) -> dict[str, Any] | None:
        async with get_db(self.db_path) as db:
            if resolved_json is not None:
                await db.execute(
                    "UPDATE pending_items SET media_type = ?, resolved_json = ? WHERE id = ?",
                    (media_type, resolved_json, item_id),
                )
            else:
                await db.execute(
                    "UPDATE pending_items SET media_type = ? WHERE id = ?",
                    (media_type, item_id),
                )
            await db.commit()
            cur = await db.execute("SELECT * FROM pending_items WHERE id = ?", (item_id,))
            row = await cur.fetchone()
            return self._decode_pending_item(dict(row)) if row else None

    async def update_item_resolved(self, item_id: int, resolved_json: str) -> dict[str, Any] | None:
        async with get_db(self.db_path) as db:
            await db.execute(
                "UPDATE pending_items SET resolved_json = ? WHERE id = ?",
                (resolved_json, item_id),
            )
            await db.commit()
            cur = await db.execute("SELECT * FROM pending_items WHERE id = ?", (item_id,))
            row = await cur.fetchone()
            return self._decode_pending_item(dict(row)) if row else None

    async def update_item_target_list(self, item_id: int, target_list: str | None) -> dict[str, Any] | None:
        cleaned = target_list.strip() if target_list and target_list.strip() else None
        async with get_db(self.db_path) as db:
            await db.execute(
                "UPDATE pending_items SET target_list = ? WHERE id = ?",
                (cleaned, item_id),
            )
            await db.commit()
            cur = await db.execute("SELECT * FROM pending_items WHERE id = ?", (item_id,))
            row = await cur.fetchone()
            return self._decode_pending_item(dict(row)) if row else None

    async def update_item_targets(
        self,
        item_id: int,
        targets: list[str] | None,
    ) -> dict[str, Any] | None:
        """Persist per-item target overrides on a pending_items row."""
        overrides_json: str | None
        if targets is None:
            overrides_json = None
        else:
            valid = sorted({t.strip().lower() for t in targets if t.strip().lower() in ALL_TARGETS})
            overrides_json = json.dumps(valid)
        async with get_db(self.db_path) as db:
            await db.execute(
                "UPDATE pending_items SET target_overrides_json = ? WHERE id = ?",
                (overrides_json, item_id),
            )
            await db.commit()
            cur = await db.execute("SELECT * FROM pending_items WHERE id = ?", (item_id,))
            row = await cur.fetchone()
            return self._decode_pending_item(dict(row)) if row else None

    async def drop_pending_item(self, item_id: int) -> int | None:
        async with get_db(self.db_path) as db:
            cur = await db.execute("SELECT batch_id FROM pending_items WHERE id = ?", (item_id,))
            row = await cur.fetchone()
            if not row:
                return None
            batch_id = int(row["batch_id"])
            await db.execute(
                "UPDATE pending_items SET status = 'dropped', selected = 0 WHERE id = ?",
                (item_id,),
            )
            await db.commit()
            return batch_id

    async def dismiss_batch(self, batch_id: int) -> None:
        async with get_db(self.db_path) as db:
            await db.execute(
                "UPDATE pending_batches SET status = 'dismissed' WHERE id = ?",
                (batch_id,),
            )
            await db.commit()

    async def approve_batch(self, batch_id: int) -> list[dict[str, Any]]:
        """Approve selected items in a pending batch and upsert them into media_ledger (idempotent)."""
        batch = await self.get_batch(batch_id)
        if not batch or batch.get("status") != "pending":
            return []

        approved_items: list[dict[str, Any]] = []
        creator = batch.get("creator") or batch.get("platform") or "Manual"
        source_url = batch.get("normalized_url") or batch.get("source_url")

        async with get_db(self.db_path) as db:
            for item in batch["items"]:
                if not item["selected"] or item["status"] != "pending":
                    continue
                resolved = item.get("resolved") or {}
                ledger_item = await self._upsert_ledger_tx(
                    db,
                    title=resolved.get("canonical_title") or item["title"],
                    media_type=item["media_type"],
                    year=resolved.get("year") or item.get("year"),
                    author_or_director=resolved.get("author_or_director") or item.get("author_or_director"),
                    poster_url=resolved.get("poster_url"),
                    external_ids=resolved.get("external_ids") or {},
                    creator=creator,
                    hook=item.get("hook"),
                    genres=resolved.get("genres") or [],
                    source_url=source_url,
                )
                await db.execute(
                    "UPDATE pending_items SET status = 'approved' WHERE id = ?",
                    (item["id"],),
                )
                ledger_item["target_list"] = item.get("target_list")
                ledger_item["target_overrides"] = item.get("target_overrides")
                ledger_item["hook"] = item.get("hook")
                ledger_item["creator"] = creator
                ledger_item["source_url"] = source_url
                ledger_item["anime_format"] = resolved.get("anime_format")
                ledger_item["edition_type"] = resolved.get("edition_type")
                ledger_item["alternate_titles"] = resolved.get("alternate_titles") or []
                ledger_item["genres"] = resolved.get("genres") or []
                ledger_item["watch_providers"] = resolved.get("watch_providers") or []
                approved_items.append(ledger_item)

            await db.execute(
                "UPDATE pending_batches SET status = 'approved' WHERE id = ?",
                (batch_id,),
            )
            await db.commit()

        return approved_items

    @staticmethod
    def _normalize_ext_ids(ext_ids: dict[str, Any] | None) -> dict[str, Any]:
        merged = dict(ext_ids or {})
        if merged.get("mangaupdates_id") and not merged.get("mu_series_id"):
            merged["mu_series_id"] = merged["mangaupdates_id"]
        elif merged.get("mu_series_id") and not merged.get("mangaupdates_id"):
            merged["mangaupdates_id"] = merged["mu_series_id"]
        if merged.get("isbn_13") and not merged.get("isbn13"):
            merged["isbn13"] = merged["isbn_13"]
        elif merged.get("isbn13") and not merged.get("isbn_13"):
            merged["isbn_13"] = merged["isbn13"]
        return merged

    async def _upsert_media_items_tx(
        self,
        db: Any,
        *,
        canonical_key: str,
        title: str,
        media_type: str,
        year: int | None,
        ext_ids: dict[str, Any],
        edition_type: str | None = None,
    ) -> None:
        norm = self._normalize_ext_ids(ext_ids)
        cur = await db.execute(
            "SELECT * FROM media_items WHERE canonical_key = ?",
            (canonical_key,),
        )
        existing = await cur.fetchone()
        if existing:
            row = dict(existing)
            extra = json.loads(row.get("extra_ids_json") or "{}")
            extra.update(norm)
            await db.execute(
                """
                UPDATE media_items SET
                    title = COALESCE(?, title),
                    year = COALESCE(?, year),
                    imdb_id = COALESCE(?, imdb_id),
                    tmdb_id = COALESCE(?, tmdb_id),
                    mal_id = COALESCE(?, mal_id),
                    anilist_id = COALESCE(?, anilist_id),
                    kitsu_id = COALESCE(?, kitsu_id),
                    mu_series_id = COALESCE(?, mu_series_id),
                    mangadex_id = COALESCE(?, mangadex_id),
                    cv_id = COALESCE(?, cv_id),
                    metron_id = COALESCE(?, metron_id),
                    isbn13 = COALESCE(?, isbn13),
                    edition_type = COALESCE(?, edition_type),
                    extra_ids_json = ?,
                    updated_at = datetime('now')
                WHERE canonical_key = ?
                """,
                (
                    title or None,
                    year,
                    norm.get("imdb_id"),
                    norm.get("tmdb_id"),
                    norm.get("mal_id"),
                    norm.get("anilist_id"),
                    norm.get("kitsu_id"),
                    norm.get("mu_series_id"),
                    norm.get("mangadex_id"),
                    norm.get("cv_id"),
                    norm.get("metron_id"),
                    norm.get("isbn13"),
                    edition_type or norm.get("edition_type"),
                    json.dumps(extra),
                    canonical_key,
                ),
            )
            return

        await db.execute(
            """
            INSERT INTO media_items (
                canonical_key, title, media_type, year,
                imdb_id, tmdb_id, mal_id, anilist_id, kitsu_id,
                mu_series_id, mangadex_id, cv_id, metron_id, isbn13,
                edition_type, extra_ids_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                canonical_key,
                title,
                media_type,
                year,
                norm.get("imdb_id"),
                norm.get("tmdb_id"),
                norm.get("mal_id"),
                norm.get("anilist_id"),
                norm.get("kitsu_id"),
                norm.get("mu_series_id"),
                norm.get("mangadex_id"),
                norm.get("cv_id"),
                norm.get("metron_id"),
                norm.get("isbn13"),
                edition_type or norm.get("edition_type"),
                json.dumps(norm),
            ),
        )

    async def get_media_item_ids(
        self,
        *,
        canonical_key: str | None = None,
        title: str | None = None,
        media_type: str | None = None,
        year: int | None = None,
        ledger_id: int | None = None,
    ) -> dict[str, Any]:
        """Fetch bridged cross-platform IDs from media_items and media_ledger."""
        keys_to_try: list[str] = []
        if canonical_key:
            keys_to_try.append(canonical_key)
        if title and media_type:
            keys_to_try.append(make_canonical_key(media_type, title, year))
            if year is not None:
                keys_to_try.append(make_canonical_key(media_type, title, None))

        merged: dict[str, Any] = {}
        async with get_db(self.db_path) as db:
            if ledger_id is not None:
                cur = await db.execute(
                    "SELECT canonical_key, external_ids_json FROM media_ledger WHERE id = ?",
                    (ledger_id,),
                )
                lrow = await cur.fetchone()
                if lrow:
                    if lrow["canonical_key"] not in keys_to_try:
                        keys_to_try.insert(0, lrow["canonical_key"])
                    merged.update(json.loads(lrow["external_ids_json"] or "{}"))

            for key in keys_to_try:
                cur = await db.execute(
                    "SELECT * FROM media_items WHERE canonical_key = ?",
                    (key,),
                )
                row = await cur.fetchone()
                if row:
                    r = dict(row)
                    merged.update(json.loads(r.get("extra_ids_json") or "{}"))
                    for col in (
                        "imdb_id",
                        "tmdb_id",
                        "mal_id",
                        "anilist_id",
                        "kitsu_id",
                        "mu_series_id",
                        "mangadex_id",
                        "cv_id",
                        "metron_id",
                        "isbn13",
                    ):
                        if r.get(col) is not None and col not in merged:
                            merged[col] = r[col]
                    break
        return self._normalize_ext_ids(merged)

    async def upsert_media_item_ids(
        self,
        *,
        external_ids: dict[str, Any],
        canonical_key: str | None = None,
        title: str | None = None,
        media_type: str | None = None,
        year: int | None = None,
        ledger_id: int | None = None,
        edition_type: str | None = None,
    ) -> dict[str, Any]:
        """Persist cross-platform IDs in SQLite media_items and sync media_ledger if present."""
        norm = self._normalize_ext_ids(external_ids)
        key = canonical_key
        if not key and title and media_type:
            key = make_canonical_key(media_type, title, year)

        async with get_db(self.db_path) as db:
            if ledger_id is not None:
                cur = await db.execute(
                    "SELECT id, canonical_key, title, media_type, year, external_ids_json FROM media_ledger WHERE id = ?",
                    (ledger_id,),
                )
                lrow = await cur.fetchone()
                if lrow:
                    key = key or lrow["canonical_key"]
                    title = title or lrow["title"]
                    media_type = media_type or lrow["media_type"]
                    year = year if year is not None else lrow["year"]
                    existing_ext = json.loads(lrow["external_ids_json"] or "{}")
                    existing_ext.update(norm)
                    norm = self._normalize_ext_ids(existing_ext)
                    await db.execute(
                        "UPDATE media_ledger SET external_ids_json = ?, last_seen_at = datetime('now') WHERE id = ?",
                        (json.dumps(norm), ledger_id),
                    )
            elif key:
                cur = await db.execute(
                    "SELECT id, external_ids_json FROM media_ledger WHERE canonical_key = ?",
                    (key,),
                )
                lrow = await cur.fetchone()
                if lrow:
                    existing_ext = json.loads(lrow["external_ids_json"] or "{}")
                    existing_ext.update(norm)
                    norm = self._normalize_ext_ids(existing_ext)
                    await db.execute(
                        "UPDATE media_ledger SET external_ids_json = ?, last_seen_at = datetime('now') WHERE id = ?",
                        (json.dumps(norm), lrow["id"]),
                    )

            if key and title and media_type:
                await self._upsert_media_items_tx(
                    db,
                    canonical_key=key,
                    title=title,
                    media_type=media_type,
                    year=year,
                    ext_ids=norm,
                    edition_type=edition_type,
                )
            await db.commit()
        return norm

    async def get_target_latest_logs(self) -> dict[str, dict[str, Any]]:
        """Return the most recent sync_logs row per target for audit badges."""
        async with get_db(self.db_path) as db:
            cur = await db.execute(
                """
                SELECT s.*
                FROM sync_logs s
                INNER JOIN (
                    SELECT target, MAX(id) AS max_id
                    FROM sync_logs
                    GROUP BY target
                ) latest ON s.id = latest.max_id
                """
            )
            return {row["target"]: dict(row) for row in await cur.fetchall()}

    # --- Media Ledger (Creator Consensus) ---

    async def _upsert_ledger_tx(
        self,
        db: Any,
        *,
        title: str,
        media_type: str,
        year: int | None = None,
        author_or_director: str | None = None,
        poster_url: str | None = None,
        external_ids: dict[str, Any] | None = None,
        creator: str | None = None,
        hook: str | None = None,
        genres: list[str] | None = None,
        source_url: str | None = None,
    ) -> dict[str, Any]:
        canonical_key = make_canonical_key(media_type, title, year)
        norm_input_ids = self._normalize_ext_ids(external_ids)
        clean_genres = [str(g).strip() for g in (genres or []) if str(g).strip()]
        cur = await db.execute(
            "SELECT * FROM media_ledger WHERE canonical_key = ?",
            (canonical_key,),
        )
        existing = await cur.fetchone()

        if existing:
            row = dict(existing)
            creators = json.loads(row["creators_json"])
            hooks = json.loads(row["hooks_json"])
            existing_genres = json.loads(row.get("genres_json") or "[]")
            urls = json.loads(row["source_urls_json"])
            ext_ids = json.loads(row["external_ids_json"])

            if creator and creator not in creators:
                creators.append(creator)
            if hook and hook not in hooks:
                hooks.append(hook)
            for g in clean_genres:
                if g.lower() not in {eg.lower() for eg in existing_genres}:
                    existing_genres.append(g)
            if source_url and source_url not in urls:
                urls.append(source_url)
            if norm_input_ids:
                ext_ids.update(norm_input_ids)
            ext_ids = self._normalize_ext_ids(ext_ids)

            new_count = row["recommendation_count"] + 1
            await db.execute(
                """
                UPDATE media_ledger SET
                    recommendation_count = ?,
                    creators_json = ?,
                    hooks_json = ?,
                    genres_json = ?,
                    source_urls_json = ?,
                    external_ids_json = ?,
                    poster_url = COALESCE(?, poster_url),
                    author_or_director = COALESCE(?, author_or_director),
                    last_seen_at = datetime('now')
                WHERE id = ?
                """,
                (
                    new_count,
                    json.dumps(creators),
                    json.dumps(hooks),
                    json.dumps(existing_genres),
                    json.dumps(urls),
                    json.dumps(ext_ids),
                    poster_url,
                    author_or_director,
                    row["id"],
                ),
            )
            await self._upsert_media_items_tx(
                db,
                canonical_key=canonical_key,
                title=title,
                media_type=media_type,
                year=year,
                ext_ids=ext_ids,
            )
            cur2 = await db.execute("SELECT * FROM media_ledger WHERE id = ?", (row["id"],))
            return self._decode_ledger_row(dict(await cur2.fetchone()))

        creators = [creator] if creator else []
        hooks = [hook] if hook else []
        urls = [source_url] if source_url else []
        ext_ids = norm_input_ids

        cur_ins = await db.execute(
            """
            INSERT INTO media_ledger
                (canonical_key, title, media_type, year, author_or_director, poster_url,
                 external_ids_json, recommendation_count, creators_json, hooks_json, genres_json, source_urls_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            """,
            (
                canonical_key,
                title,
                media_type,
                year,
                author_or_director,
                poster_url,
                json.dumps(ext_ids),
                json.dumps(creators),
                json.dumps(hooks),
                json.dumps(clean_genres),
                json.dumps(urls),
            ),
        )
        await self._upsert_media_items_tx(
            db,
            canonical_key=canonical_key,
            title=title,
            media_type=media_type,
            year=year,
            ext_ids=ext_ids,
        )
        new_id = int(cur_ins.lastrowid)
        cur2 = await db.execute("SELECT * FROM media_ledger WHERE id = ?", (new_id,))
        return self._decode_ledger_row(dict(await cur2.fetchone()))

    @staticmethod
    def _decode_ledger_row(row: dict[str, Any]) -> dict[str, Any]:
        row["creators"] = json.loads(row.get("creators_json") or "[]")
        row["hooks"] = json.loads(row.get("hooks_json") or "[]")
        row["genres"] = json.loads(row.get("genres_json") or "[]")
        row["source_urls"] = json.loads(row.get("source_urls_json") or "[]")
        row["external_ids"] = json.loads(row.get("external_ids_json") or "{}")
        return row

    async def upsert_ledger_item(self, **kwargs: Any) -> dict[str, Any]:
        async with get_db(self.db_path) as db:
            item = await self._upsert_ledger_tx(db, **kwargs)
            await db.commit()
            return item

    async def get_ledger_item(self, ledger_id: int) -> dict[str, Any] | None:
        async with get_db(self.db_path) as db:
            cur = await db.execute("SELECT * FROM media_ledger WHERE id = ?", (ledger_id,))
            row = await cur.fetchone()
            return self._decode_ledger_row(dict(row)) if row else None

    async def list_ledger_items(
        self,
        *,
        q: str = "",
        media_type: str = "",
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM media_ledger WHERE 1=1"
        params: list[Any] = []
        if media_type and media_type != "all":
            query += " AND media_type = ?"
            params.append(media_type)
        if q.strip():
            synonym_map: dict[str, tuple[str, ...]] = {
                "film": ("film", "movie"),
                "films": ("film", "movie"),
                "movies": ("movie",),
                "novel": ("novel", "book"),
                "novels": ("novel", "book"),
                "books": ("book",),
                "show": ("show", "tv"),
                "shows": ("show", "tv"),
                "series": ("series", "tv"),
                "games": ("game",),
                "comics": ("comic",),
                "short": ("short", "novella", "quick", "brief", "fast"),
                "detective": ("detective", "mystery", "crime", "noir", "whodunit"),
                "scifi": ("sci-fi", "science fiction", "scifi"),
                "sci-fi": ("sci-fi", "science fiction", "scifi"),
            }
            for tok in q.strip().lower().split():
                variants = synonym_map.get(tok, (tok,))
                token_clauses: list[str] = []
                for variant in variants:
                    like_v = f"%{variant}%"
                    token_clauses.append(
                        "("
                        "LOWER(title) LIKE ? "
                        "OR LOWER(COALESCE(author_or_director, '')) LIKE ? "
                        "OR LOWER(COALESCE(hooks_json, '[]')) LIKE ? "
                        "OR LOWER(COALESCE(genres_json, '[]')) LIKE ? "
                        "OR LOWER(COALESCE(creators_json, '[]')) LIKE ? "
                        "OR LOWER(media_type) LIKE ?"
                        ")"
                    )
                    params.extend([like_v, like_v, like_v, like_v, like_v, like_v])
                query += " AND (" + " OR ".join(token_clauses) + ")"
        query += " ORDER BY recommendation_count DESC, last_seen_at DESC, id DESC"

        async with get_db(self.db_path) as db:
            cur = await db.execute(query, params)
            rows = await cur.fetchall()
            return [self._decode_ledger_row(dict(r)) for r in rows]

    # --- Sync Logs & Audit ---

    async def record_sync_log(
        self,
        *,
        ledger_id: int | None,
        title: str,
        media_type: str,
        target: str,
        status: str,
        detail: str | None = None,
    ) -> int:
        async with get_db(self.db_path) as db:
            cur = await db.execute(
                """
                INSERT INTO sync_logs (ledger_id, title, media_type, target, status, detail)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ledger_id, title, media_type, target, status, detail),
            )
            await db.commit()
            return int(cur.lastrowid)

    async def list_sync_logs(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        query = "SELECT * FROM sync_logs"
        params: list[Any] = []
        if status:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        async with get_db(self.db_path) as db:
            cur = await db.execute(query, params)
            return [dict(r) for r in await cur.fetchall()]

    async def get_sync_log(self, log_id: int) -> dict[str, Any] | None:
        async with get_db(self.db_path) as db:
            cur = await db.execute("SELECT * FROM sync_logs WHERE id = ?", (log_id,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def update_sync_log_status(
        self,
        log_id: int,
        *,
        status: str,
        detail: str | None = None,
        increment_retry: bool = False,
    ) -> dict[str, Any] | None:
        async with get_db(self.db_path) as db:
            if increment_retry:
                await db.execute(
                    """
                    UPDATE sync_logs SET
                        status = ?,
                        detail = ?,
                        retry_count = retry_count + 1,
                        updated_at = datetime('now')
                    WHERE id = ?
                    """,
                    (status, detail, log_id),
                )
            else:
                await db.execute(
                    """
                    UPDATE sync_logs SET
                        status = ?,
                        detail = ?,
                        updated_at = datetime('now')
                    WHERE id = ?
                    """,
                    (status, detail, log_id),
                )
            await db.commit()
            cur = await db.execute("SELECT * FROM sync_logs WHERE id = ?", (log_id,))
            row = await cur.fetchone()
            return dict(row) if row else None

    # --- App Settings & Feature Flags ---

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        async with get_db(self.db_path) as db:
            cur = await db.execute("SELECT value FROM app_settings WHERE key = ?", (key,))
            row = await cur.fetchone()
            return row["value"] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        async with get_db(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, datetime('now'))
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = datetime('now')
                """,
                (key, value),
            )
            await db.commit()

    async def get_enabled_targets(self) -> set[str]:
        raw = await self.get_setting("enabled_targets")
        if raw is None:
            return set(settings.enabled_targets_set)
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return {t for t in parsed if t in ALL_TARGETS}
        except json.JSONDecodeError:
            pass
        return {t.strip().lower() for t in raw.split(",") if t.strip() in ALL_TARGETS}

    async def set_enabled_targets(self, targets: list[str]) -> set[str]:
        valid = sorted({t.strip().lower() for t in targets if t.strip().lower() in ALL_TARGETS})
        await self.set_setting("enabled_targets", json.dumps(valid))
        return set(valid)

    async def is_target_enabled(self, target_name: str) -> bool:
        enabled = await self.get_enabled_targets()
        return target_name.strip().lower() in enabled

    async def get_obsidian_settings(self) -> dict[str, bool]:
        keys = (
            "obsidian_inbox_enabled",
            "obsidian_split_by_folder",
            "mirror_to_omniwatch_list",
        )
        async with get_db(self.db_path) as db:
            cur = await db.execute(
                "SELECT key, value FROM app_settings WHERE key IN (?, ?, ?)",
                keys,
            )
            found = {str(r["key"]): str(r["value"]) for r in await cur.fetchall()}
        inbox_raw = found.get("obsidian_inbox_enabled")
        split_raw = found.get("obsidian_split_by_folder")
        mirror_raw = found.get("mirror_to_omniwatch_list")
        return {
            "obsidian_inbox_enabled": (
                inbox_raw == "true" if inbox_raw is not None else settings.OBSIDIAN_INBOX_ENABLED
            ),
            "obsidian_split_by_folder": (
                split_raw == "true" if split_raw is not None else settings.OBSIDIAN_SPLIT_BY_FOLDER
            ),
            "mirror_to_omniwatch_list": (
                mirror_raw == "true" if mirror_raw is not None else settings.MIRROR_TO_OMNIWATCH_LIST
            ),
        }

    async def set_obsidian_settings(
        self,
        *,
        obsidian_inbox_enabled: bool,
        obsidian_split_by_folder: bool,
        mirror_to_omniwatch_list: bool,
    ) -> None:
        pairs = [
            ("obsidian_inbox_enabled", "true" if obsidian_inbox_enabled else "false"),
            ("obsidian_split_by_folder", "true" if obsidian_split_by_folder else "false"),
            ("mirror_to_omniwatch_list", "true" if mirror_to_omniwatch_list else "false"),
        ]
        async with get_db(self.db_path) as db:
            await db.executemany(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, datetime('now'))
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = datetime('now')
                """,
                pairs,
            )
            await db.commit()

    async def get_custom_lists(self, target: str) -> list[dict[str, str]]:
        raw = await self.get_setting(f"custom_lists:{target.strip().lower()}")
        if not raw:
            return []
        try:
            data = json.loads(raw)
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            return []

    async def save_custom_lists(self, target: str, lists: list[dict[str, str]]) -> None:
        await self.set_setting(f"custom_lists:{target.strip().lower()}", json.dumps(lists))

    async def get_all_custom_lists(self) -> dict[str, list[dict[str, str]]]:
        wanted = {"trakt", "anilist", "hardcover", "goodreads", "grouvee"}
        result: dict[str, list[dict[str, str]]] = {}
        async with get_db(self.db_path) as db:
            cur = await db.execute(
                "SELECT key, value FROM app_settings WHERE key LIKE 'custom_lists:%'"
            )
            for row in await cur.fetchall():
                target = str(row["key"]).split(":", 1)[1].strip().lower()
                if target not in wanted:
                    continue
                try:
                    data = json.loads(row["value"])
                    if isinstance(data, list) and data:
                        result[target] = data
                except json.JSONDecodeError:
                    continue
        return result
