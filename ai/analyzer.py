from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
from pathlib import Path
import shutil
import subprocess
import sys
import uuid
from urllib.parse import urlparse

from google import genai
from google.genai import types
import httpx

from ai.schemas import ExtractionPayload, ExtractionResult
from config import settings

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are OmniWatch, an expert media recommendation extractor. "
    "Given social media captions, transcripts, comments, text notes, images, or video, "
    "extract every recommended movie, TV show, anime, manga/manhwa/manhua/webtoon/webcomic, "
    "book, video game, or Western comic/graphic novel. "
    "Classify ALL manga, manhwa (Korean), manhua (Chinese), and webtoons/webcomics as 'manga'; "
    "use 'comic' ONLY for Western comics or graphic novels (e.g., Marvel, DC, Image). "
    "Do NOT treat app search codes, promo codes, or numeric IDs (such as 'Search code: 524355') "
    "as titles; if no real title is stated or visible, omit the item. "
    "Return valid JSON matching the schema with media_type strictly in "
    "['movie', 'tv', 'anime', 'manga', 'book', 'game', 'comic']. "
    "Write a concise 1-sentence 'hook' capturing why it was recommended."
)


def _guess_mime(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "application/octet-stream"


async def _extract_keyframes(video_path: Path, max_frames: int = 6) -> list[Path]:
    """Extract up to 6 keyframes from a video using ffmpeg for vision-capable fallbacks."""
    out_dir = Path(settings.TEMP_MEDIA_DIR) / f"frames_{uuid.uuid4().hex}"
    out_dir.mkdir(parents=True, exist_ok=True)
    pattern = str(out_dir / "frame_%02d.jpg")

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-vf",
        "fps=1/5,scale=640:-1",
        "-frames:v",
        str(max_frames),
        pattern,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=30.0)
    except Exception as exc:
        logger.warning("ffmpeg keyframe extraction failed: %s", exc)
        shutil.rmtree(out_dir, ignore_errors=True)
        return []

    frames = sorted(out_dir.glob("frame_*.jpg"))[:max_frames]
    if not frames:
        shutil.rmtree(out_dir, ignore_errors=True)
    return frames


def _cleanup_media_files(
    video_path: Path | None,
    image_paths: list[Path],
    extra_dirs: list[Path] | None = None,
) -> None:
    """Delete temporary downloaded video/image files and temp subdirectories."""
    if video_path and video_path.exists():
        try:
            video_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("Failed to delete video %s: %s", video_path, exc)

    for img in image_paths:
        if img.exists():
            try:
                img.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug("Failed to delete image %s: %s", img, exc)
        # Clean up gallery-dl temp folder if empty or inside TEMP_MEDIA_DIR
        parent = img.parent
        if parent.name.startswith(("gdl_", "frames_")) and parent.exists():
            shutil.rmtree(parent, ignore_errors=True)

    for d in extra_dirs or []:
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)


def _is_daily_quota_error(exc: Exception) -> bool:
    msg = str(exc).upper()
    return "GENERATEREQUESTSPERDAY" in msg or "PERDAY" in msg


def _is_transient_gemini_error(exc: Exception) -> bool:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in (429, 500, 502, 503, 504):
        return True
    msg = str(exc).upper()
    return any(
        tok in msg
        for tok in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "HIGH DEMAND", "OVERLOADED")
    )


_ollama_launch_lock: asyncio.Lock | None = None


def _get_ollama_launch_lock() -> asyncio.Lock:
    global _ollama_launch_lock
    if _ollama_launch_lock is None:
        _ollama_launch_lock = asyncio.Lock()
    return _ollama_launch_lock


async def ensure_ollama_running(base_url: str, *, startup_timeout: float = 10.0) -> bool:
    """Start `ollama serve` on demand if `base_url` targets local port 11434 and isn't listening."""
    base = base_url.rstrip("/")
    parsed = urlparse(base)
    host = (parsed.hostname or "").lower()
    if host not in {"127.0.0.1", "localhost", "::1"} or parsed.port not in {None, 11434}:
        return False

    models_url = f"{base}/models"
    async with httpx.AsyncClient(timeout=1.0) as probe:
        try:
            resp = await probe.get(models_url)
            if resp.status_code == 200:
                return True
        except Exception:
            pass

        ollama_bin = shutil.which("ollama")
        if not ollama_bin:
            return False

        async with _get_ollama_launch_lock():
            try:
                resp = await probe.get(models_url)
                if resp.status_code == 200:
                    return True
            except Exception:
                pass

            popen_kwargs: dict[str, object] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

            try:
                subprocess.Popen([ollama_bin, "serve"], **popen_kwargs)  # type: ignore[arg-type]
            except OSError as exc:
                logger.warning("Failed to auto-start ollama serve: %s", exc)
                return False

            deadline = asyncio.get_running_loop().time() + startup_timeout
            while asyncio.get_running_loop().time() < deadline:
                try:
                    resp = await probe.get(models_url)
                    if resp.status_code == 200:
                        logger.info("Auto-started local Ollama server at %s", base)
                        return True
                except Exception:
                    pass
                await asyncio.sleep(0.4)
    return False


class MediaAnalyzer:
    """Multi-backend AI extractor: Gemini primary -> Ollama -> OmniRoute."""

    async def analyze(
        self,
        *,
        text_context: str,
        video_path: Path | None = None,
        image_paths: list[Path] | None = None,
    ) -> ExtractionResult:
        images = list(image_paths or [])
        keyframe_dirs: list[Path] = []
        errors: list[str] = []

        try:
            for backend in settings.ai_fallback_list:
                try:
                    if backend == "gemini":
                        payload = await self._run_gemini(text_context, video_path, images)
                        return ExtractionResult(**payload.model_dump(), backend_used="gemini")

                    if backend == "ollama":
                        await ensure_ollama_running(settings.OLLAMA_BASE_URL)
                        frames = images
                        if not frames and video_path and video_path.exists():
                            frames = await _extract_keyframes(video_path, max_frames=6)
                            if frames:
                                keyframe_dirs.append(frames[0].parent)
                        payload = await self._run_openai_compat(
                            base_url=settings.OLLAMA_BASE_URL,
                            api_key="ollama",
                            model=(
                                settings.OLLAMA_VISION_MODEL
                                if frames
                                else settings.OLLAMA_TEXT_MODEL
                            ),
                            text_context=text_context,
                            image_paths=frames,
                            probe_first=False,
                        )
                        return ExtractionResult(**payload.model_dump(), backend_used="ollama")

                    if backend == "omniroute":
                        if not settings.OMNIROUTE_ENABLED:
                            errors.append("omniroute: disabled")
                            continue
                        payload = await self._run_openai_compat(
                            base_url=settings.OMNIROUTE_BASE_URL,
                            api_key=settings.OMNIROUTE_API_KEY or "omniroute",
                            model=settings.OMNIROUTE_MODEL,
                            text_context=text_context,
                            image_paths=images,
                            probe_first=True,
                        )
                        return ExtractionResult(**payload.model_dump(), backend_used="omniroute")
                except Exception as exc:
                    logger.warning("AI backend '%s' failed: %s", backend, exc)
                    errors.append(f"{backend}: {exc}")

            raise RuntimeError("All AI backends failed: " + "; ".join(errors))
        finally:
            _cleanup_media_files(video_path, images, keyframe_dirs)

    async def _run_gemini(
        self,
        text_context: str,
        video_path: Path | None,
        image_paths: list[Path],
    ) -> ExtractionPayload:
        if not settings.GEMINI_API_KEY:
            raise ValueError("GEMINI_API_KEY is not configured")

        client = genai.Client(api_key=settings.GEMINI_API_KEY)
        has_media = bool((video_path and video_path.exists()) or image_paths)
        model_name = (
            settings.GEMINI_MULTIMODAL_MODEL if has_media else settings.GEMINI_TEXT_MODEL
        )

        contents: list[object] = [f"{SYSTEM_PROMPT}\n\nInput Content:\n{text_context}"]

        uploaded_file = None
        try:
            if video_path and video_path.exists():
                uploaded_file = await client.aio.files.upload(file=str(video_path))
                contents.append(uploaded_file)

            for img_path in image_paths:
                if img_path.exists():
                    img_bytes = await asyncio.to_thread(img_path.read_bytes)
                    contents.append(
                        types.Part.from_bytes(
                            data=img_bytes,
                            mime_type=_guess_mime(img_path),
                        )
                    )

            candidate_models = [model_name]
            fallback_model = (settings.GEMINI_TEXT_MODEL or "").strip()
            if fallback_model and fallback_model not in candidate_models:
                candidate_models.append(fallback_model)

            gen_config = types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ExtractionPayload,
                temperature=0.1,
            )
            last_exc: Exception | None = None
            for idx, candidate_model in enumerate(candidate_models):
                for attempt in range(3):
                    try:
                        response = await client.aio.models.generate_content(
                            model=candidate_model,
                            contents=contents,
                            config=gen_config,
                        )
                        raw_text = response.text or "{}"
                        return ExtractionPayload.model_validate_json(raw_text)
                    except Exception as exc:
                        last_exc = exc
                        if _is_daily_quota_error(exc):
                            logger.warning(
                                "Gemini model '%s' daily quota exhausted; skipping retries.",
                                candidate_model,
                            )
                            break
                        if not _is_transient_gemini_error(exc):
                            raise
                        if attempt < 2:
                            delay = 1.5 * (2**attempt)
                            logger.warning(
                                "Gemini model '%s' transient error (attempt %d/3): %s — retrying in %.1fs",
                                candidate_model,
                                attempt + 1,
                                exc,
                                delay,
                            )
                            await asyncio.sleep(delay)
                if idx + 1 < len(candidate_models):
                    logger.warning(
                        "Gemini model '%s' stayed unavailable; falling back to '%s'.",
                        candidate_model,
                        candidate_models[idx + 1],
                    )
            assert last_exc is not None
            raise last_exc
        finally:
            if uploaded_file is not None and getattr(uploaded_file, "name", None):
                try:
                    await client.aio.files.delete(name=uploaded_file.name)
                except Exception:
                    pass

    async def _run_openai_compat(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        text_context: str,
        image_paths: list[Path],
        probe_first: bool,
    ) -> ExtractionPayload:
        base = base_url.rstrip("/")
        headers = {"Authorization": f"Bearer {api_key}"}

        async with httpx.AsyncClient(timeout=60.0) as client:
            if probe_first:
                probe_resp = await client.get(f"{base}/models", headers=headers, timeout=2.0)
                probe_resp.raise_for_status()

            user_content: list[dict[str, object]] = [
                {
                    "type": "text",
                    "text": (
                        f"{SYSTEM_PROMPT}\n"
                        'Return JSON: {"creator": str|null, "items": [{"title": str, '
                        '"media_type": "movie|tv|anime|manga|book|game|comic", "year": int|null, '
                        '"author_or_director": str|null, "hook": str, "confidence": float}]}.\n\n'
                        f"Input Content:\n{text_context}"
                    ),
                }
            ]
            for img_path in image_paths[:6]:
                if img_path.exists():
                    raw_bytes = await asyncio.to_thread(img_path.read_bytes)
                    b64 = base64.b64encode(raw_bytes).decode("ascii")
                    mime = _guess_mime(img_path)
                    user_content.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime};base64,{b64}"},
                        }
                    )

            resp = await client.post(
                f"{base}/chat/completions",
                headers=headers,
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": user_content},
                    ],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.1,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            return ExtractionPayload.model_validate_json(content if isinstance(content, str) else json.dumps(content))
