from __future__ import annotations

from markupsafe import Markup

# Clean, crisp inline SVG icons for social import platforms, media types,
# AI/metadata providers, and sync trackers. All icons render at the requested
# square pixel size with aria-hidden="true" so text labels remain intact.

_ICON_PATHS: dict[str, tuple[str, str]] = {
    # --- Import / Social Platforms ---
    "instagram": (
        "#E1306C",
        '<rect x="3" y="3" width="18" height="18" rx="5" stroke="currentColor" stroke-width="2" fill="none"/>'
        '<circle cx="12" cy="12" r="4" stroke="currentColor" stroke-width="2" fill="none"/>'
        '<circle cx="17.5" cy="6.5" r="1.2" fill="currentColor"/>',
    ),
    "youtube": (
        "#FF0000",
        '<rect x="2" y="5" width="20" height="14" rx="4" fill="currentColor"/>'
        '<polygon points="10,8.5 16,12 10,15.5" fill="#ffffff"/>',
    ),
    "tiktok": (
        "#25F4EE",
        '<path d="M14 3v10.5a3.5 3.5 0 1 1-2.5-3.35V7.5A6 6 0 1 0 16.5 13V8.2a6.5 6.5 0 0 0 4 1.3V6.8a3.8 3.8 0 0 1-3.8-3.8H14z" fill="currentColor"/>',
    ),
    "x": (
        "#E2E8F0",
        '<path d="M4 4l6.5 8.5L4.3 20h2.2l5-5.8 4.2 5.8H20l-6.8-9L19.1 4h-2.2l-4.6 5.3L8.4 4H4z" fill="currentColor"/>',
    ),
    "twitter": (
        "#1DA1F2",
        '<path d="M4 4l6.5 8.5L4.3 20h2.2l5-5.8 4.2 5.8H20l-6.8-9L19.1 4h-2.2l-4.6 5.3L8.4 4H4z" fill="currentColor"/>',
    ),
    "reddit": (
        "#FF4500",
        '<circle cx="12" cy="13" r="7" fill="currentColor"/>'
        '<circle cx="9.5" cy="12.5" r="1.1" fill="#ffffff"/>'
        '<circle cx="14.5" cy="12.5" r="1.1" fill="#ffffff"/>'
        '<path d="M9.5 15.5c1.5 1 3.5 1 5 0" stroke="#ffffff" stroke-width="1.4" stroke-linecap="round" fill="none"/>'
        '<path d="M12 6l1.5-3 3 .7" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" fill="none"/>',
    ),
    "facebook": (
        "#1877F2",
        '<circle cx="12" cy="12" r="9.5" fill="currentColor"/>'
        '<path d="M13.5 19v-6h2l.3-2.3h-2.3V9.3c0-.7.2-1.1 1.2-1.1h1.2V6.1c-.2 0-1-.1-1.9-.1-1.9 0-3.1 1.1-3.1 3.2v1.5H9v2.3h1.9v6h2.6z" fill="#ffffff"/>',
    ),
    "threads": (
        "#E2E8F0",
        '<circle cx="12" cy="12" r="9" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M15.2 11.8c-.2-2.2-1.5-3.4-3.4-3.4-2 0-3.3 1.4-3.3 3.6 0 2.3 1.3 3.7 3.4 3.7 1.3 0 2.3-.5 2.9-1.4" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" fill="none"/>',
    ),
    "telegram": (
        "#26A5E4",
        '<path d="M21 4L3 11.2l6.2 2.2L17 7.8l-5.6 6.8 6.4 4.6L21 4z" fill="currentColor"/>',
    ),
    "manual": (
        "#818CF8",
        '<rect x="4" y="4" width="16" height="16" rx="3" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M8 9h8M8 12.5h8M8 16h5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>',
    ),
    "text": (
        "#818CF8",
        '<rect x="4" y="4" width="16" height="16" rx="3" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M8 9h8M8 12.5h8M8 16h5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>',
    ),
    # --- Media Types ---
    "movie": (
        "#F59E0B",
        '<rect x="3" y="5" width="18" height="14" rx="2" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M7 5v14M17 5v14M3 9.5h4M17 9.5h4M3 14.5h4M17 14.5h4" stroke="currentColor" stroke-width="1.6"/>',
    ),
    "tv": (
        "#38BDF8",
        '<rect x="3" y="6" width="18" height="12" rx="2.5" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M8 20h8M9 3l3 3 3-3" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none"/>',
    ),
    "anime": (
        "#A855F7",
        '<path d="M12 3l2.4 5.6L20 11l-5.6 2.4L12 19l-2.4-5.6L4 11l5.6-2.4L12 3z" fill="currentColor"/>',
    ),
    "manga": (
        "#EC4899",
        '<path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H11v17H6.5A2.5 2.5 0 0 0 4 22V5.5zM20 5.5A2.5 2.5 0 0 0 17.5 3H13v17h4.5a2.5 2.5 0 0 1 2.5 2V5.5z" stroke="currentColor" stroke-width="1.8" fill="none"/>',
    ),
    "book": (
        "#10B981",
        '<path d="M5 4.5A2.5 2.5 0 0 1 7.5 2H19v18H7.5A2.5 2.5 0 0 0 5 22V4.5z" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M8.5 7h7M8.5 11h5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>',
    ),
    "game": (
        "#22C55E",
        '<rect x="3" y="7" width="18" height="10" rx="5" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M7.5 10v4M5.5 12h4" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>'
        '<circle cx="15.5" cy="11" r="1" fill="currentColor"/>'
        '<circle cx="17.5" cy="13" r="1" fill="currentColor"/>',
    ),
    "comic": (
        "#F97316",
        '<path d="M4 5h16v11H9l-5 4V5z" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" fill="none"/>'
        '<path d="M9 9h6M9 12h4" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>',
    ),
    # --- Core AI & Metadata Providers ---
    "gemini": (
        "#60A5FA",
        '<path d="M12 2c.6 5.2 4.8 9.4 10 10-5.2.6-9.4 4.8-10 10-.6-5.2-4.8-9.4-10-10 5.2-.6 9.4-4.8 10-10z" fill="currentColor"/>',
    ),
    "ollama": (
        "#F8FAFC",
        '<rect x="5" y="4" width="14" height="16" rx="5" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<circle cx="9.5" cy="10.5" r="1.2" fill="currentColor"/>'
        '<circle cx="14.5" cy="10.5" r="1.2" fill="currentColor"/>'
        '<path d="M10 14.5c1.2.8 2.8.8 4 0" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" fill="none"/>',
    ),
    "omniroute": (
        "#34D399",
        '<circle cx="6" cy="12" r="2.5" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<circle cx="18" cy="6" r="2.5" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<circle cx="18" cy="18" r="2.5" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M8.5 11l7-4M8.5 13l7 4" stroke="currentColor" stroke-width="1.8"/>',
    ),
    "tmdb": (
        "#01B4E4",
        '<rect x="3" y="5" width="18" height="14" rx="3" fill="currentColor"/>'
        '<path d="M7 9.5h4M9 9.5v5M13.5 14.5v-5l2 2.5 2-2.5v5" stroke="#0B1120" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" fill="none"/>',
    ),
    "igdb": (
        "#9146FF",
        '<path d="M4 4h16v11l-4 4h-4l-2 2H8v-2H4V4z" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M10 8v4M15 8v4" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>',
    ),
    "metron": (
        "#FBBF24",
        '<path d="M12 3l8 3.5v6c0 4.5-3.4 7.7-8 9-4.6-1.3-8-4.5-8-9v-6L12 3z" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M8.5 14.5V9.5l3.5 3 3.5-3v5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" fill="none"/>',
    ),
    "comicvine": (
        "#FB7185",
        '<polygon points="12,2 14.8,8.2 21.5,8.8 16.4,13.2 18,19.8 12,16.2 6,19.8 7.6,13.2 2.5,8.8 9.2,8.2" stroke="currentColor" stroke-width="1.7" fill="none"/>',
    ),
    # --- Sync Targets (all 20) ---
    "trakt": (
        "#ED1C24",
        '<circle cx="12" cy="12" r="9.5" fill="currentColor"/>'
        '<path d="M8.5 8.5h7M12 8.5v7.5" stroke="#ffffff" stroke-width="2" stroke-linecap="round"/>',
    ),
    "mal": (
        "#2E51A2",
        '<rect x="3" y="4" width="18" height="16" rx="3.5" fill="currentColor"/>'
        '<path d="M6.5 15V9l2.5 3.5L11.5 9v6M14 15l1.8-6 1.7 6M14.6 13.2h2.3" stroke="#ffffff" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" fill="none"/>',
    ),
    "anilist": (
        "#02A9FF",
        '<rect x="3" y="4" width="18" height="16" rx="3.5" fill="#0B1622" stroke="currentColor" stroke-width="1.5"/>'
        '<path d="M7.5 16l3-8 3 8M8.5 13.5h4M15.5 8v8h2.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none"/>',
    ),
    "letterboxd": (
        "#00E054",
        '<circle cx="6.5" cy="12" r="3.2" fill="#FF8000"/>'
        '<circle cx="12" cy="12" r="3.2" fill="#00E054"/>'
        '<circle cx="17.5" cy="12" r="3.2" fill="#40BCF4"/>',
    ),
    "stremio": (
        "#8A5AAB",
        '<polygon points="12,2.5 21.5,12 12,21.5 2.5,12" fill="currentColor"/>'
        '<polygon points="10,8.5 16,12 10,15.5" fill="#ffffff"/>',
    ),
    "nuvio": (
        "#6366F1",
        '<rect x="3" y="4" width="18" height="16" rx="4" fill="currentColor"/>'
        '<path d="M8 15V9l8 6V9" stroke="#ffffff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" fill="none"/>',
    ),
    "simkl": (
        "#00B4FF",
        '<rect x="3" y="5" width="18" height="14" rx="3" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<polygon points="10,9 15.5,12 10,15" fill="currentColor"/>',
    ),
    "kitsu": (
        "#F75239",
        '<path d="M5 6l4 3h6l4-3v9.5a4.5 4.5 0 0 1-4.5 4.5h-5A4.5 4.5 0 0 1 5 15.5V6z" fill="currentColor"/>'
        '<circle cx="9.5" cy="12.5" r="1.1" fill="#ffffff"/>'
        '<circle cx="14.5" cy="12.5" r="1.1" fill="#ffffff"/>',
    ),
    "mangaupdates": (
        "#F59E0B",
        '<path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H11v17H6.5A2.5 2.5 0 0 0 4 22V5.5zM20 5.5A2.5 2.5 0 0 0 17.5 3H13v17h4.5a2.5 2.5 0 0 1 2.5 2V5.5z" stroke="currentColor" stroke-width="1.8" fill="none"/>',
    ),
    "mangadex": (
        "#FF6740",
        '<path d="M5 8l3-4 4 2.5L16 4l3 4v10l-7 3-7-3V8z" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" fill="none"/>'
        '<circle cx="9.5" cy="12" r="1.1" fill="currentColor"/>'
        '<circle cx="14.5" cy="12" r="1.1" fill="currentColor"/>',
    ),
    "comick": (
        "#38BDF8",
        '<rect x="4" y="4" width="16" height="16" rx="4" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M14.5 9a3.5 3.5 0 1 0 0 6" stroke="currentColor" stroke-width="2" stroke-linecap="round" fill="none"/>',
    ),
    "leagueofcomicgeeks": (
        "#EF4444",
        '<polygon points="13,2 5,13.5 11.5,13.5 10.5,22 19,10.5 12.5,10.5" fill="currentColor"/>',
    ),
    "hardcover": (
        "#6366F1",
        '<path d="M6 3h11a2 2 0 0 1 2 2v15a1 1 0 0 1-1 1H7a2 2 0 0 1-2-2V4a1 1 0 0 1 1-1z" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M9 7h6M9 11h6" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>',
    ),
    "goodreads": (
        "#EAB308",
        '<circle cx="12" cy="11" r="4.5" stroke="currentColor" stroke-width="2" fill="none"/>'
        '<path d="M16.5 6.5V15a4 4 0 0 1-7.5 1.9" stroke="currentColor" stroke-width="2" stroke-linecap="round" fill="none"/>',
    ),
    "storygraph": (
        "#14B8A6",
        '<rect x="4" y="4" width="16" height="16" rx="3" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M8 16v-4M12 16V8M16 16v-6" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
    ),
    "fable": (
        "#A855F7",
        '<circle cx="12" cy="12" r="9" fill="currentColor"/>'
        '<path d="M9.5 16V8h5.5M9.5 12h4.2" stroke="#ffffff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" fill="none"/>',
    ),
    "seekuel": (
        "#38BDF8",
        '<path d="M15.5 8.5c0-1.4-1.5-2.5-3.5-2.5s-3.5 1-3.5 2.4c0 1.6 1.5 2.2 3.5 2.7 2 .5 3.5 1.2 3.5 2.9 0 1.5-1.5 2.5-3.5 2.5s-3.5-1-3.5-2.5" stroke="currentColor" stroke-width="2" stroke-linecap="round" fill="none"/>',
    ),
    "grouvee": (
        "#4ADE80",
        '<rect x="3" y="7" width="18" height="10" rx="5" stroke="currentColor" stroke-width="1.8" fill="none"/>'
        '<path d="M7.5 10v4M5.5 12h4" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>'
        '<circle cx="16.5" cy="12" r="1.4" fill="currentColor"/>',
    ),
    "backloggd": (
        "#F43F5E",
        '<rect x="3" y="6" width="18" height="12" rx="3.5" fill="currentColor"/>'
        '<path d="M8 10v4M6 12h4" stroke="#ffffff" stroke-width="1.8" stroke-linecap="round"/>'
        '<circle cx="15.5" cy="11" r="1" fill="#ffffff"/>'
        '<circle cx="17.5" cy="13" r="1" fill="#ffffff"/>',
    ),
    "obsidian": (
        "#A855F7",
        '<polygon points="12,2 19,8.5 16.5,20.5 7.5,20.5 5,8.5" fill="currentColor"/>'
        '<polygon points="12,2 16.5,20.5 12,15" fill="#7E22CE"/>',
    ),
}

_DEFAULT_ICON = (
    "#94A3B8",
    '<circle cx="12" cy="12" r="8.5" stroke="currentColor" stroke-width="1.8" fill="none"/>'
    '<path d="M3.5 12h17M12 3.5a12 12 0 0 1 0 17M12 3.5a12 12 0 0 0 0 17" stroke="currentColor" stroke-width="1.4" fill="none"/>',
)


def icon_svg(key: str | None, size: int = 16, extra_class: str = "") -> Markup:
    """Return a crisp inline SVG icon for a platform, media type, provider, or tracker."""
    normalized = str(key or "").strip().lower().replace(" ", "").replace("-", "").replace("_", "")
    color, body = _ICON_PATHS.get(normalized, _DEFAULT_ICON)
    cls = f"inline-block shrink-0 {extra_class}".strip()
    return Markup(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 24 24" aria-hidden="true" class="{cls}" '
        f'style="color: {color}">{body}</svg>'
    )
