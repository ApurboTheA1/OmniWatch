from __future__ import annotations

from collections.abc import Callable
from difflib import SequenceMatcher
import re
import unicodedata
from typing import Any, TypeVar

T = TypeVar("T")

_FORMAT_SUFFIX_RE = re.compile(
    r"\s*\((?:manga|manhwa|manhua|webtoon|light novel|novel|official|colored)\)\s*$",
    re.IGNORECASE,
)
_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)
_MULTI_SPACE_RE = re.compile(r"\s+")


def normalize_manga_title(title: str) -> str:
    """Normalize Romanized, English, or alternate manga titles for comparison."""
    text = unicodedata.normalize("NFKD", str(title or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = _FORMAT_SUFFIX_RE.sub("", text).strip().lower()
    text = text.replace("&", " and ")
    text = _PUNCT_RE.sub(" ", text)
    return _MULTI_SPACE_RE.sub(" ", text).strip()


def romanization_variants(norm_title: str) -> set[str]:
    """Generate common Hepburn/Kunrei/Korean romanization spelling equivalents."""
    variants = {norm_title}
    if not norm_title:
        return variants

    subs = (
        ("ou", "o"),
        ("oo", "o"),
        ("uu", "u"),
        ("wo", "o"),
        ("si", "shi"),
        ("ti", "chi"),
        ("tu", "tsu"),
        ("hu", "fu"),
    )
    current = {norm_title}
    for src, dst in subs:
        expanded: set[str] = set()
        for val in current:
            expanded.add(val)
            if src in val:
                expanded.add(val.replace(src, dst))
            if dst in val:
                expanded.add(val.replace(dst, src))
        current = expanded
        if len(current) > 32:
            break
    variants.update(current)
    return variants


def extract_title_candidates(source: Any) -> list[str]:
    """Flatten nested title strings, dicts, and synonym arrays into unique candidate strings."""
    collected: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                collected.append(cleaned)
        elif isinstance(val, (list, tuple, set)):
            for item in val:
                _add(item)
        elif isinstance(val, dict):
            for k in (
                "title",
                "title_english",
                "title_japanese",
                "english",
                "romaji",
                "native",
                "en",
                "ja-ro",
                "ko-ro",
                "ja",
                "ko",
            ):
                if k in val:
                    _add(val[k])
            for k, v in val.items():
                if k not in {
                    "title",
                    "title_english",
                    "title_japanese",
                    "english",
                    "romaji",
                    "native",
                    "en",
                    "ja-ro",
                    "ko-ro",
                    "ja",
                    "ko",
                }:
                    _add(v)

    _add(source)
    return collected


def score_manga_title_match(
    query_titles: str | list[str],
    candidate_titles: Any,
) -> float:
    """Compute similarity score in [0.0, 1.0] across Romanized, English, and alternate titles."""
    queries = extract_title_candidates(query_titles)
    candidates = extract_title_candidates(candidate_titles)
    if not queries or not candidates:
        return 0.0

    best = 0.0
    for q_raw in queries:
        q_norm = normalize_manga_title(q_raw)
        if not q_norm:
            continue
        q_variants = romanization_variants(q_norm)
        for c_raw in candidates:
            c_norm = normalize_manga_title(c_raw)
            if not c_norm:
                continue
            if q_norm == c_norm:
                return 1.0
            c_variants = romanization_variants(c_norm)
            if q_variants & c_variants:
                best = max(best, 0.96)
                continue
            ratio = SequenceMatcher(None, q_norm, c_norm).ratio()
            best = max(best, ratio)
    return best


def is_manga_synonym_match(
    query_titles: str | list[str],
    candidate_titles: Any,
    *,
    threshold: float = 0.84,
) -> bool:
    """Return True if any Romanized/English/alternate title matches above threshold."""
    return score_manga_title_match(query_titles, candidate_titles) >= threshold


def pick_best_manga_match(
    query_titles: str | list[str],
    entries: list[T],
    title_extractor: Callable[[T], Any],
    *,
    year: int | None = None,
    year_extractor: Callable[[T], int | None] | None = None,
    popularity_extractor: Callable[[T], int | float] | None = None,
) -> T | None:
    """Select the highest-scoring manga/anime candidate using synonym similarity, year, and popularity."""
    if not entries:
        return None

    def _key(entry: T) -> tuple[int, float, int, float]:
        sim = score_manga_title_match(query_titles, title_extractor(entry))
        exact_tier = 2 if sim >= 0.96 else (1 if sim >= 0.84 else 0)
        y_match = 0
        if year is not None and year_extractor is not None:
            y_match = 1 if year_extractor(entry) == year else 0
        pop = float(popularity_extractor(entry)) if popularity_extractor is not None else 0.0
        return (exact_tier, round(sim, 4), y_match, pop)

    return max(entries, key=_key)
