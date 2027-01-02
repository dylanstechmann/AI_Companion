"""
AI Companion — Avatar Generator Service
========================================
Generates realistic character portrait images from text descriptions
using an explicit ``IMAGE_BASE_URL`` authenticated by ``IMAGE_API_KEY``
(never falls back to ``OPENROUTER_API_KEY``).
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Optional
import uuid

import httpx

from app import config, ssrf
from app.http_utils import sanitize_log_value

logger = logging.getLogger(__name__)


class AvatarGenerator:
    """Generate realistic character portraits from text descriptions."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None

    async def _get_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if (
            self._client is None
            or self._client.is_closed
            or self._client_loop is not loop
        ):
            self._client = httpx.AsyncClient(timeout=60.0)
            self._client_loop = loop
        return self._client

    async def generate(
        self,
        description: str,
        character_name: str = "character",
    ) -> str:
        """Generate a portrait image and return the relative URL path."""
        settings = config.get_settings()
        api_key = getattr(settings, "IMAGE_API_KEY", "").strip()
        if not api_key:
            raise ValueError("IMAGE_API_KEY is required for avatar generation.")
        base_url = getattr(settings, "IMAGE_BASE_URL", "https://api.openai.com/v1").rstrip("/")

        prompt = (
            f"Professional portrait photograph, headshot style. "
            f"{description} "
            f"Dark moody background with subtle blue-purple gradient. "
            f"Photorealistic, high quality, studio lighting. "
            f"Looking directly at camera."
        )

        client = await self._get_client()
        response = await client.post(
            f"{base_url}/images/generations",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": "dall-e-3",
                "prompt": prompt,
                "n": 1,
                "size": "1024x1024",
                "quality": "standard",
                "response_format": "url",
            },
        )

        if response.status_code != 200:
            logger.error(
                "Image generation failed: %d %s",
                response.status_code,
                sanitize_log_value(response.text, 200),
            )
            raise RuntimeError(
                f"Avatar generation failed (HTTP {response.status_code})"
            )

        data = response.json()
        image_url = data["data"][0]["url"]
        try:
            _final_url, image_bytes = await ssrf.safe_fetch_bytes(
                image_url,
                max_bytes=15_000_000,
                max_redirects=5,
                timeout=30.0,
            )
        except ValueError as exc:
            logger.warning(
                "Blocked or oversized avatar image URL (%s)",
                sanitize_log_value(exc, 200),
            )
            raise

        avatar_dir = (Path(settings.DATA_DIR) / "avatars").resolve()
        safe_name = "".join(
            c if (c.isascii() and c.isalnum()) or c in "_-" else "_"
            for c in character_name.lower()
        ).strip("_")[:64] or "avatar"
        filename = f"{safe_name}_{uuid.uuid4().hex[:8]}.png"
        filepath = avatar_dir / filename

        def _write_avatar() -> None:
            avatar_dir.mkdir(parents=True, exist_ok=True)
            filepath.write_bytes(image_bytes)

        await asyncio.to_thread(_write_avatar)

        logger.info("Generated avatar saved: %s", filename)
        return f"/api/avatars/{filename}"

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._client is not None and not self._client.is_closed:
            try:
                loop = asyncio.get_running_loop()
                if self._client_loop is loop:
                    await self._client.aclose()
            except Exception:
                logger.debug("Ignoring error closing AvatarGenerator client.", exc_info=True)
        self._client = None
        self._client_loop = None


_generator: Optional[AvatarGenerator] = None


def get_avatar_generator() -> AvatarGenerator:
    """Return the lazily-instantiated singleton ``AvatarGenerator``."""
    global _generator
    if _generator is None:
        _generator = AvatarGenerator()
    return _generator


async def close_avatar_generator() -> None:
    """Close and reset the singleton AvatarGenerator if instantiated."""
    global _generator
    if _generator is not None:
        await _generator.close()
        _generator = None


def reset_avatar_generator() -> None:
    """Reset the singleton AvatarGenerator (primarily for tests)."""
    global _generator
    _generator = None
