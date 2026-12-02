from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field

SyncStatus = Literal["synced", "skipped", "pending_retry"]


class SyncTargetResult(BaseModel):
    """Outcome of syncing one approved media item to a single destination."""

    target: str
    status: SyncStatus
    detail: str = ""
    item_title: str = ""
    media_type: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


def format_hook_note(item: dict[str, Any], *, max_length: int = 500) -> str:
    """Build a concise creator + AI hook attribution note for list comments/notes."""
    hooks = item.get("hooks") or []
    creators = item.get("creators") or []
    hook = str(item.get("hook") or (hooks[-1] if hooks else "")).strip()
    creator = str(item.get("creator") or (creators[-1] if creators else "")).strip()

    parts: list[str] = []
    if creator:
        parts.append(f"Recommended by {creator}")
    if hook:
        parts.append(hook)
    note = " — ".join(parts) if parts else "Added via OmniWatch"
    if len(note) > max_length:
        return note[: max_length - 3].rstrip() + "..."
    return note
