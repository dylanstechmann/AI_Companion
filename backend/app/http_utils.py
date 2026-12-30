"""
AI Companion – Shared HTTP Request & Static Image Helpers
=========================================================
Centralizes bounded upload/body streaming readers, log sanitization, and
safe image FileResponse serving used across multiple routers.
"""

from __future__ import annotations

from contextlib import suppress
import ipaddress
import logging
from pathlib import Path
import re
from typing import Any, Callable, Optional

import anyio
from fastapi import HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from app import config

logger = logging.getLogger(__name__)

IMAGE_EXT_TO_MIME: dict[str, str] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}
UPLOAD_URL_PREFIX = "/api/uploads/"
SAFE_UPLOAD_FILENAME_RE = re.compile(r"^[a-f0-9]{32}\.(png|jpg|jpeg|webp|gif)$")


def require_openrouter_key(feature: str) -> None:
    """Reject OpenRouter-backed requests that cannot run with the current configuration."""
    if not config.get_settings().OPENROUTER_API_KEY.strip():
        logger.warning("Rejected %s request: OPENROUTER_API_KEY is unset.", feature)
        raise HTTPException(
            503,
            f"{feature} requires OPENROUTER_API_KEY. Configure it and recreate/restart the backend.",
        )


def sanitize_log_value(value: object, max_len: int = 128) -> str:
    """Strip control characters and bound length before emitting to logs."""
    return "".join(
        ch if ch.isprintable() and ch not in "\r\n\t" else "_"
        for ch in str(value)
    )[:max_len]


def is_trusted_proxy(host: str, trusted_entries: list[str]) -> bool:
    """Return True if *host* matches one of the configured trusted proxies."""
    if not host or not trusted_entries:
        return False
    if host in trusted_entries:
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False

    for entry in trusted_entries:
        try:
            if addr in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def extract_client_ip(request: Request) -> str:
    """Extract client IP safely, honoring proxy headers only from trusted proxies."""
    direct_host = request.client.host if request.client and request.client.host else "127.0.0.1"
    settings = config.get_settings()
    trusted = settings.trusted_proxies_list()

    if not is_trusted_proxy(direct_host, trusted):
        return sanitize_log_value(direct_host)

    getlist = getattr(request.headers, "getlist", None)
    if callable(getlist):
        xff = ",".join(getlist("x-forwarded-for"))
    else:
        xff = request.headers.get("x-forwarded-for", "")
    if xff:
        candidates = [part.strip() for part in xff.split(",") if part.strip()]
        for candidate in reversed(candidates):
            try:
                ipaddress.ip_address(candidate)
            except ValueError:
                continue
            if not is_trusted_proxy(candidate, trusted):
                return candidate
        for candidate in candidates:
            try:
                ipaddress.ip_address(candidate)
                return candidate
            except ValueError:
                continue

    x_real_ip = request.headers.get("x-real-ip", "").strip()
    if x_real_ip:
        try:
            ipaddress.ip_address(x_real_ip)
            return x_real_ip
        except ValueError:
            pass

    return sanitize_log_value(direct_host)


async def read_upload_with_limit(file: UploadFile, max_bytes: int) -> bytes:
    """Read an UploadFile incrementally and reject payloads exceeding *max_bytes*."""
    chunks: list[bytes] = []
    total = 0
    chunk_size = 65_536
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Upload exceeds maximum allowed size of {max_bytes} bytes.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def read_bounded_body(
    request: Request,
    max_bytes: int,
    *,
    too_large_detail: str = "Request payload too large.",
) -> bytes:
    """Stream-read a request body up to *max_bytes*, returning HTTP 413 if exceeded."""
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(413, too_large_detail)
        except ValueError:
            pass

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(413, too_large_detail)
        chunks.append(chunk)
    return b"".join(chunks)


def serve_safe_image(
    base_dir: Path,
    filename: str,
    pattern: re.Pattern[str],
    *,
    not_found_detail: str = "File not found.",
) -> FileResponse:
    """Serve an image strictly confined within *base_dir* matching *pattern*."""
    if not pattern.match(filename):
        raise HTTPException(status_code=404, detail=not_found_detail)

    resolved_base = base_dir.resolve()
    target = (resolved_base / filename).resolve()
    if target.parent != resolved_base or not target.is_file():
        raise HTTPException(status_code=404, detail=not_found_detail)

    ext = target.suffix.lstrip(".").lower()
    media_type = IMAGE_EXT_TO_MIME.get(ext, "application/octet-stream")
    return FileResponse(target, media_type=media_type)


class ClosingStreamingResponse(StreamingResponse):
    """StreamingResponse that deterministically closes its async iterator on disconnect.

    Starlette's stock ``StreamingResponse`` does not call ``body_iterator.aclose()``
    when a client disconnects while ``await send(...)`` is in flight. Closing the
    iterator first inside a shielded cancel scope ensures generator ``finally:``
    blocks (stream/subprocess teardown, credit settlement, orphan file cleanup)
    run promptly before any fallback refund fires for pre-iteration disconnects.
    """

    def __init__(
        self,
        content: Any,
        *,
        reservation: Any = None,
        on_unsettled_cleanup: Optional[Callable[[], None]] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(content, **kwargs)
        self._reservation = reservation
        self._on_unsettled_cleanup = on_unsettled_cleanup

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if callable(aclose):
                with anyio.move_on_after(10.0, shield=True) as close_scope:
                    try:
                        await aclose()
                    except Exception:
                        logger.warning(
                            "Streaming response iterator aclose() raised an exception.",
                            exc_info=True,
                        )
                if close_scope.cancelled_caught:
                    logger.warning("Streaming response iterator aclose() timed out after 10s.")
            if self._reservation is not None and not self._reservation.settled:
                if callable(self._on_unsettled_cleanup):
                    try:
                        self._on_unsettled_cleanup()
                    except Exception:
                        logger.warning(
                            "Streaming response unsettled cleanup raised an exception.",
                            exc_info=True,
                        )
                with anyio.move_on_after(5.0, shield=True) as refund_scope:
                    await self._reservation.refund()
                if refund_scope.cancelled_caught:
                    logger.critical(
                        "CRITICAL: Streaming response fallback refund timed out after 5s."
                    )
