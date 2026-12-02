from __future__ import annotations

from typing import Any
from pydantic import BaseModel, Field

from ai.schemas import MediaType


class DuplicateCheckResult(BaseModel):
    """Result of checking local SQLite ledger and live Trakt/MAL/AniList libraries."""

    is_duplicate: bool = False
    in_local_ledger: bool = False
    local_recommendation_count: int = 0
    existing_creators: list[str] = Field(default_factory=list)
    live_matches: list[str] = Field(default_factory=list)
    details: dict[str, str] = Field(default_factory=dict)

    @property
    def badge_label(self) -> str:
        parts: list[str] = []
        if self.in_local_ledger:
            parts.append(f"Ledger ({self.local_recommendation_count}x)")
        for src in self.live_matches:
            parts.append(src.upper() if src == "mal" else src.capitalize())
        return ", ".join(parts)


class ResolvedMetadata(BaseModel):
    """Canonical metadata resolved from external catalogs for a media recommendation."""

    canonical_title: str
    media_type: MediaType
    year: int | None = None
    author_or_director: str | None = None
    poster_url: str | None = None
    external_ids: dict[str, Any] = Field(default_factory=dict)
    watch_providers: list[str] = Field(default_factory=list)
    alternate_titles: list[str] = Field(default_factory=list)
    genres: list[str] = Field(default_factory=list)
    anime_format: str | None = None
    edition_type: str | None = None
    overview: str | None = None
    sources: list[str] = Field(default_factory=list)
    duplicate: DuplicateCheckResult = Field(default_factory=DuplicateCheckResult)
