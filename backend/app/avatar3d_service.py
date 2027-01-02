"""
AI Companion — 3D Avatar Generation Service
============================================
Generates Ready Player Me (RPM) 3D avatar GLB URLs from text descriptions.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Optional

import httpx

from app import config
from app.http_utils import sanitize_log_value

logger = logging.getLogger(__name__)

DEFAULT_MALE_AVATAR_URL: str = (
    "https://models.readyplayer.me/64bfa15f0e72c63d7c3934a6.glb"
)
DEFAULT_FEMALE_AVATAR_URL: str = (
    "https://models.readyplayer.me/64bfa15f0e72c63d7c3934a5.glb"
)

DEFAULT_MALE_AVATAR_ID: str = "64bfa15f0e72c63d7c3934a6"
DEFAULT_FEMALE_AVATAR_ID: str = "64bfa15f0e72c63d7c3934a5"

_HAIR_COLOR_MAP: dict[str, str] = {
    "black": "Black",
    "dark": "Black",
    "brown": "Brown",
    "brunette": "Brown",
    "blonde": "Blonde",
    "blond": "Blonde",
    "red": "Red",
    "ginger": "Red",
    "auburn": "Red",
    "gray": "Gray",
    "grey": "Gray",
    "white": "Gray",
    "platinum": "Platinum",
}

_EYE_COLOR_MAP: dict[str, str] = {
    "blue": "Blue",
    "brown": "Brown",
    "green": "Green",
    "hazel": "Hazel",
    "gray": "Gray",
    "grey": "Gray",
    "amber": "Amber",
}

_SKIN_TONE_MAP: dict[str, str] = {
    "fair": "Light",
    "light": "Light",
    "pale": "Light",
    "medium": "Medium",
    "tan": "Medium",
    "olive": "Medium",
    "dark": "Dark",
    "brown": "Dark",
    "black": "Dark",
}


def _find_keyword(text: str, mapping: dict[str, str]) -> Optional[str]:
    lowered = text.lower()
    for key, value in mapping.items():
        if re.search(rf"\b{re.escape(key)}\b", lowered):
            return value
    return None


def _detect_gender(text: str) -> str:
    lowered = text.lower()
    female_markers = ("woman", "female", "girl", "she ", "her ", "lady")
    male_markers = ("man", "male", "boy", "he ", "his ", "guy")
    if any(m in lowered for m in female_markers):
        return "female"
    if any(m in lowered for m in male_markers):
        return "male"
    return "male"


class Avatar3DService:
    """Generate Ready Player Me 3D avatar GLB URLs from text / photo input."""

    def __init__(
        self,
        client: Optional[httpx.AsyncClient] = None,
        rpm_api_base_url: Optional[str] = None,
    ) -> None:
        self._injected_client: Optional[httpx.AsyncClient] = client
        self._client: Optional[httpx.AsyncClient] = client
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None
        self._rpm_api_base_url_override: Optional[str] = rpm_api_base_url

    async def _get_client(self) -> httpx.AsyncClient:
        if self._injected_client is not None:
            return self._injected_client
        loop = asyncio.get_running_loop()
        if (
            self._client is None
            or self._client.is_closed
            or self._client_loop is not loop
        ):
            self._client = httpx.AsyncClient(timeout=60.0)
            self._client_loop = loop
        return self._client

    async def close(self) -> None:
        if self._injected_client is not None:
            return
        if self._client is not None and not self._client.is_closed:
            try:
                loop = asyncio.get_running_loop()
                if self._client_loop is loop:
                    await self._client.aclose()
            except Exception:
                logger.debug("Ignoring error closing Avatar3DService client.", exc_info=True)
        self._client = None
        self._client_loop = None

    def _parse_description(self, description: str) -> dict[str, Any]:
        gender = _detect_gender(description)
        return {
            "gender": gender,
            "hair_color": _find_keyword(description, _HAIR_COLOR_MAP),
            "eye_color": _find_keyword(description, _EYE_COLOR_MAP),
            "skin_tone": _find_keyword(description, _SKIN_TONE_MAP),
        }

    def _build_avatar_payload(
        self,
        features: dict[str, Any],
        gender: str,
        rpm_subdomain: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "data": {
                "gender": gender,
                "assets": {},
            }
        }
        if rpm_subdomain:
            payload["data"]["partner"] = rpm_subdomain

        assets: dict[str, Any] = payload["data"]["assets"]
        if features.get("hair_color"):
            assets["hairColor"] = features["hair_color"]
        if features.get("eye_color"):
            assets["eyeColor"] = features["eye_color"]
        if features.get("skin_tone"):
            assets["skinColor"] = features["skin_tone"]
        return payload

    async def generate_avatar_from_description(
        self,
        description: str,
        gender: Optional[str] = None,
    ) -> dict[str, str]:
        """Generate a 3D avatar GLB URL from a text description.

        When *gender* is omitted (``None``), ``_detect_gender(description)``
        determines ``"male"`` or ``"female"``. If ``RPM_API_KEY`` is configured
        and the RPM API call fails, raises ``RuntimeError`` rather than silently
        returning a fallback and billing the user.

        When ``RPM_API_KEY`` is not configured, a pre-made stock avatar is
        returned. That fallback is free (no provider cost) and callers must not
        bill or reserve credits for it.
        """
        effective_gender = (
            gender if gender in ("male", "female") else _detect_gender(description)
        )
        features = self._parse_description(description)
        features["gender"] = effective_gender

        settings = config.get_settings()
        rpm_api_key = getattr(settings, "RPM_API_KEY", "").strip()
        rpm_base_url = (
            self._rpm_api_base_url_override
            or getattr(settings, "RPM_API_BASE_URL", "https://api.readyplayer.me/v1")
        )
        rpm_subdomain = getattr(settings, "RPM_SUBDOMAIN", "").strip()

        if rpm_api_key:
            avatar_url, avatar_id = await self._create_rpm_avatar(
                features,
                effective_gender,
                rpm_api_key=rpm_api_key,
                rpm_base_url=rpm_base_url,
                rpm_subdomain=rpm_subdomain,
            )
        else:
            logger.warning(
                "RPM_API_KEY not configured — using pre-made %s 3D avatar.",
                effective_gender,
            )
            if effective_gender == "female":
                avatar_url = DEFAULT_FEMALE_AVATAR_URL
                avatar_id = DEFAULT_FEMALE_AVATAR_ID
            else:
                avatar_url = DEFAULT_MALE_AVATAR_URL
                avatar_id = DEFAULT_MALE_AVATAR_ID

        thumbnail_url = self._thumbnail_url(avatar_id, avatar_url)
        return {
            "avatar_url": avatar_url,
            "thumbnail_url": thumbnail_url,
            "avatar_id": avatar_id,
        }

    async def _create_rpm_avatar(
        self,
        features: dict[str, Any],
        gender: str,
        *,
        rpm_api_key: str,
        rpm_base_url: str,
        rpm_subdomain: str = "",
    ) -> tuple[str, str]:
        client = await self._get_client()
        payload = self._build_avatar_payload(features, gender, rpm_subdomain=rpm_subdomain)
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {rpm_api_key}",
        }

        url = f"{rpm_base_url.rstrip('/')}/avatars"
        response = await client.post(url, headers=headers, json=payload)
        if response.status_code >= 400:
            logger.error(
                "RPM API returned HTTP %d: %s",
                response.status_code,
                sanitize_log_value(response.text, 200),
            )
            raise RuntimeError(f"RPM API error (HTTP {response.status_code})")

        data = response.json()
        avatar_id = str(data.get("id") or data.get("data", {}).get("id") or "")
        if not avatar_id:
            raise RuntimeError("RPM API response missing avatar id")

        glb_url = (
            data.get("modelUrl")
            or data.get("model_url")
            or f"https://models.readyplayer.me/{avatar_id}.glb"
        )
        return glb_url, avatar_id

    @staticmethod
    def _thumbnail_url(avatar_id: str, glb_url: str) -> str:
        if avatar_id:
            return f"https://models.readyplayer.me/{avatar_id}.png"
        return glb_url.rsplit(".glb", 1)[0] + ".png"

    async def generate_avatar_from_photo(
        self,
        photo_bytes: bytes,
        description: str = "",
    ) -> dict[str, str]:
        if not description:
            logger.info(
                "Photo-to-3D not implemented and no description supplied — "
                "returning default male avatar."
            )
            return {
                "avatar_url": DEFAULT_MALE_AVATAR_URL,
                "thumbnail_url": f"https://models.readyplayer.me/{DEFAULT_MALE_AVATAR_ID}.png",
                "avatar_id": DEFAULT_MALE_AVATAR_ID,
            }
        return await self.generate_avatar_from_description(description)

    async def get_default_male_avatar(self) -> str:
        return DEFAULT_MALE_AVATAR_URL

    async def get_default_female_avatar(self) -> str:
        return DEFAULT_FEMALE_AVATAR_URL


_service: Optional[Avatar3DService] = None


def get_avatar3d_service() -> Avatar3DService:
    global _service
    if _service is None:
        _service = Avatar3DService()
    return _service


async def close_avatar3d_service() -> None:
    """Close and reset the singleton Avatar3DService if instantiated."""
    global _service
    if _service is not None:
        await _service.close()
        _service = None


def reset_avatar3d_service() -> None:
    """Reset the singleton Avatar3DService (primarily for tests)."""
    global _service
    _service = None
