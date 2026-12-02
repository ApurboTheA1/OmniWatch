from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field

MediaType = Literal["movie", "tv", "anime", "manga", "book", "game", "comic"]


class ExtractedItem(BaseModel):
    """Single media recommendation extracted by AI."""

    title: str = Field(..., min_length=1, description="Canonical title of the media item.")
    media_type: MediaType = Field(
        ...,
        description="One of: movie, tv, anime, manga, book, game, comic.",
    )
    year: int | None = Field(default=None, description="Release/publication year if known.")
    author_or_director: str | None = Field(
        default=None,
        description="Author, director, studio, or developer if mentioned or known.",
    )
    hook: str = Field(
        default="",
        description="Concise 1-sentence reason why the creator recommended this item.",
    )
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)


class ExtractionPayload(BaseModel):
    """Structured output schema requested from AI models."""

    creator: str | None = Field(
        default=None,
        description="Creator or channel handle if identifiable.",
    )
    items: list[ExtractedItem] = Field(default_factory=list)


class ExtractionResult(ExtractionPayload):
    """Extraction result enriched with the backend name that produced it."""

    backend_used: str = "unknown"
