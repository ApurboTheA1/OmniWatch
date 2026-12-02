from __future__ import annotations

from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from config import ALL_TARGETS, TARGET_METADATA

MEDIA_TYPES_ORDER: tuple[str, ...] = ("movie", "tv", "anime", "manga", "book", "game", "comic")


def next_media_type(current: str) -> str:
    """Cycle to the next media type in MEDIA_TYPES_ORDER."""
    cur = current.strip().lower()
    if cur not in MEDIA_TYPES_ORDER:
        return MEDIA_TYPES_ORDER[0]
    idx = MEDIA_TYPES_ORDER.index(cur)
    return MEDIA_TYPES_ORDER[(idx + 1) % len(MEDIA_TYPES_ORDER)]


def _truncate(text: str, limit: int = 22) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def build_batch_keyboard(
    batch: dict[str, Any],
    custom_lists: dict[str, list[dict[str, str]]] | None = None,
) -> InlineKeyboardMarkup:
    """Build inline controls for an extracted pending batch."""
    batch_id = int(batch["id"])
    items = batch.get("items") or []
    rows: list[list[InlineKeyboardButton]] = []
    has_lists = any((custom_lists or {}).values())

    for item in items:
        item_id = int(item["id"])
        resolved = item.get("resolved") or {}
        display_title = str(resolved.get("canonical_title") or item.get("title") or "Untitled")
        icon = "✅" if item.get("selected", 1) else "⬜"
        mtype = str(item.get("media_type") or "movie")

        row = [
            InlineKeyboardButton(
                f"{icon} {_truncate(display_title, 20)}",
                callback_data=f"it:{batch_id}:{item_id}",
            ),
            InlineKeyboardButton(
                f"[{mtype}]",
                callback_data=f"im:{batch_id}:{item_id}",
            ),
            InlineKeyboardButton(
                "🗑",
                callback_data=f"id:{batch_id}:{item_id}",
            ),
        ]
        if has_lists or item.get("target_list"):
            list_label = _truncate(str(item.get("target_list") or "List"), 12)
            row.append(
                InlineKeyboardButton(
                    f"📋 {list_label}",
                    callback_data=f"il:{batch_id}:{item_id}",
                )
            )
        rows.append(row)

    rows.append(
        [
            InlineKeyboardButton("✅ Approve Selected", callback_data=f"ba:{batch_id}"),
            InlineKeyboardButton("❌ Dismiss", callback_data=f"bd:{batch_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def flatten_custom_lists(
    custom_lists: dict[str, list[dict[str, str]]],
) -> list[tuple[str, str]]:
    """Flatten cached custom lists into (target, list_name) tuples."""
    options: list[tuple[str, str]] = []
    for target_name, entries in custom_lists.items():
        for entry in entries:
            name = str(entry.get("name") or "").strip()
            if name:
                options.append((target_name, name))
    return options


def build_list_picker_keyboard(
    batch_id: int,
    item_id: int,
    custom_lists: dict[str, list[dict[str, str]]],
) -> InlineKeyboardMarkup:
    """Build inline list selector buttons for a single pending item."""
    options = flatten_custom_lists(custom_lists)
    rows: list[list[InlineKeyboardButton]] = []
    for idx, (target_name, list_name) in enumerate(options[:16]):
        rows.append(
            [
                InlineKeyboardButton(
                    f"{target_name}: {_truncate(list_name, 28)}",
                    callback_data=f"ils:{batch_id}:{item_id}:{idx}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("Clear List", callback_data=f"ilc:{batch_id}:{item_id}"),
            InlineKeyboardButton("⬅ Back", callback_data=f"ilb:{batch_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_targets_keyboard(enabled_targets: set[str]) -> InlineKeyboardMarkup:
    """Build 2-column inline toggle buttons for all sync targets."""
    rows: list[list[InlineKeyboardButton]] = []
    pair: list[InlineKeyboardButton] = []
    for key in ALL_TARGETS:
        icon = "✅" if key in enabled_targets else "❌"
        label = TARGET_METADATA[key]["name"]
        pair.append(InlineKeyboardButton(f"{icon} {label}", callback_data=f"tt:{key}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    return InlineKeyboardMarkup(rows)


def build_quiet_keyboard(quiet_enabled: bool, pending_count: int) -> InlineKeyboardMarkup:
    """Build inline controls for Quiet Batch Mode."""
    toggle_label = "🔔 Turn Quiet Mode OFF" if quiet_enabled else "🤫 Turn Quiet Mode ON"
    buttons = [[InlineKeyboardButton(toggle_label, callback_data="qt:toggle")]]
    if pending_count > 0:
        buttons.append(
            [
                InlineKeyboardButton(
                    f"📬 Flush {pending_count} Queued Batch(es) Now",
                    callback_data="qt:flush",
                )
            ]
        )
    return InlineKeyboardMarkup(buttons)


def build_digest_keyboard(batches: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    """Build inline controls for a Quiet Batch Mode digest."""
    rows: list[list[InlineKeyboardButton]] = []
    batch_ids = [str(int(b["id"])) for b in batches if b.get("id") is not None]
    joined_ids = ",".join(batch_ids)
    if len(batches) > 1 and len(f"da:{joined_ids}") <= 64:
        rows.append(
            [
                InlineKeyboardButton(
                    f"✅ Approve All ({len(batches)})",
                    callback_data=f"da:{joined_ids}",
                )
            ]
        )
    for b in batches:
        bid = int(b["id"])
        rows.append(
            [
                InlineKeyboardButton(f"✅ Approve #{bid}", callback_data=f"ba:{bid}"),
                InlineKeyboardButton(f"🗑 Dismiss #{bid}", callback_data=f"bd:{bid}"),
            ]
        )
    return InlineKeyboardMarkup(rows)


def build_audit_keyboard(pending_retry_count: int) -> InlineKeyboardMarkup | None:
    """Build retry action keyboard when pending retries exist."""
    if pending_retry_count <= 0:
        return None
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"🔄 Retry All Pending ({pending_retry_count})",
                    callback_data="ar:all",
                )
            ]
        ]
    )
