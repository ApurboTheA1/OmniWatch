from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import shutil
import uuid

from config import settings
from extractors.video_extractor import ExtractedContent

logger = logging.getLogger(__name__)


async def extract_carousel_images(url: str, platform: str) -> ExtractedContent:
    """Download carousel/post images with gallery-dl in an isolated temp folder."""
    run_dir = Path(settings.TEMP_MEDIA_DIR) / f"gdl_{uuid.uuid4().hex}"
    run_dir.mkdir(parents=True, exist_ok=True)

    cmd = ["gallery-dl", "--quiet", "-D", str(run_dir)]
    cookies_path = Path(settings.COOKIES_FILE)
    if cookies_path.exists():
        cmd.extend(["--cookies", str(cookies_path)])
    cmd.append(url)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=45.0)
    except Exception as exc:
        logger.warning("gallery-dl failed for %s: %s", url, exc)

    image_exts = {".jpg", ".jpeg", ".png", ".webp"}
    images = sorted(
        p for p in run_dir.rglob("*") if p.is_file() and p.suffix.lower() in image_exts
    )
    if not images:
        shutil.rmtree(run_dir, ignore_errors=True)

    return ExtractedContent(
        platform=platform,
        source_url=url,
        text_context=f"URL: {url}\nPlatform: {platform}",
        image_paths=images[:10],
    )


def save_uploaded_image(filename: str, content_bytes: bytes) -> Path:
    """Persist an uploaded screenshot to TEMP_MEDIA_DIR for AI vision extraction."""
    temp_dir = Path(settings.TEMP_MEDIA_DIR)
    temp_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(filename).suffix.lower() or ".png"
    target = temp_dir / f"upload_{uuid.uuid4().hex}{suffix}"
    target.write_bytes(content_bytes)
    return target
