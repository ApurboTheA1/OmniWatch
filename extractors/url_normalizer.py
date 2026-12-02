from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "igsh",
        "igshid",
        "si",
        "s",
        "t",
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "ref_url",
        "feature",
        "pp",
        "_t",
        "_r",
        "is_from_webapp",
        "sender_device",
        "mibextid",
    }
)


@dataclass(frozen=True, slots=True)
class NormalizedURL:
    raw_url: str
    normalized_url: str
    platform: str


def _host_matches(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == d or host.endswith(f".{d}") for d in domains)


def detect_platform(url: str) -> str:
    """Detect social media platform from URL hostname."""
    host = (urlparse(url).hostname or "").lower()
    if _host_matches(host, ("youtube.com", "youtu.be")):
        return "youtube"
    if _host_matches(host, ("instagram.com",)):
        return "instagram"
    if _host_matches(host, ("tiktok.com",)):
        return "tiktok"
    if _host_matches(host, ("twitter.com", "x.com", "t.co")):
        return "twitter"
    if _host_matches(host, ("facebook.com", "fb.watch", "fb.com")):
        return "facebook"
    return "web"


def normalize_url(raw_url: str) -> NormalizedURL:
    """Strip tracking query parameters and canonicalize social media URLs."""
    cleaned = raw_url.strip()
    parsed = urlparse(cleaned)
    platform = detect_platform(cleaned)

    scheme = parsed.scheme.lower() or "https"
    netloc = parsed.netloc.lower()
    path = parsed.path

    # Canonicalize youtu.be/<id> -> https://www.youtube.com/watch?v=<id>
    if netloc in ("youtu.be", "www.youtu.be") and path.strip("/"):
        video_id = path.strip("/").split("/")[0]
        return NormalizedURL(
            raw_url=raw_url,
            normalized_url=f"https://www.youtube.com/watch?v={video_id}",
            platform="youtube",
        )

    # Filter out tracking query parameters
    query_dict = parse_qs(parsed.query, keep_blank_values=False)
    filtered_params: dict[str, list[str]] = {}
    for key, values in query_dict.items():
        k_lower = key.lower()
        if k_lower in TRACKING_PARAMS or k_lower.startswith("utm_"):
            continue
        filtered_params[key] = values

    # Normalize trailing slashes on non-root paths for social platforms
    if path != "/" and path.endswith("/") and platform in {"instagram", "tiktok", "twitter"}:
        path = path.rstrip("/")

    new_query = urlencode(filtered_params, doseq=True)
    normalized = urlunparse((scheme, netloc, path, "", new_query, ""))

    return NormalizedURL(
        raw_url=raw_url,
        normalized_url=normalized,
        platform=platform,
    )
