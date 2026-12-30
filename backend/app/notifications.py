"""
AI Companion — Web Push Notification Service
============================================
Handles registration and delivery of web push notifications to PWA clients
using the standard VAPID authentication protocol.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

from app import config, database, ssrf
from app.http_utils import sanitize_log_value
from app.rate_limit import SlidingWindowRateLimiter

logger = logging.getLogger(__name__)

_MAX_SUBSCRIPTIONS_PER_USER = 20
_notification_rate_limiter = SlidingWindowRateLimiter()

try:
    from pywebpush import webpush, WebPushException  # type: ignore
    _PYWEBPUSH_AVAILABLE = True
except Exception:  # pragma: no cover - import guard
    webpush = None  # type: ignore
    WebPushException = Exception  # type: ignore
    _PYWEBPUSH_AVAILABLE = False


_MAX_PUSH_RESPONSE_BYTES = 65_536
_PUSH_TOTAL_DEADLINE_SECONDS = 10.0


def _sanitize_log(val: Any) -> str:
    return sanitize_log_value(val, 240)


def _normalize_idna_host(host: str) -> str:
    return host.rstrip(".").encode("idna").decode("ascii").lower().rstrip(".")


def _make_no_redirect_session(
    *,
    pinned_ip: Optional[str] = None,
    expected_host: Optional[str] = None,
) -> Any:
    """Create a requests.Session that forbids redirects, disables env proxies, and fails closed on IP pinning."""
    try:
        import requests  # noqa: PLC0415
    except ImportError:
        return None

    normalized_expected: Optional[str] = (
        _normalize_idna_host(expected_host) if expected_host else None
    )

    class _NoRedirectSession(requests.Session):
        def send(self, request, **kwargs):  # type: ignore[override]
            kwargs["allow_redirects"] = False
            if pinned_ip and normalized_expected:
                if not request.url:
                    raise ValueError("Missing URL for pinned push delivery.")
                parsed = urlsplit(request.url)
                if parsed.scheme.lower() != "https":
                    raise ValueError(f"Disallowed push scheme: {parsed.scheme!r}")
                raw_req_host = parsed.hostname or ""
                try:
                    req_host = _normalize_idna_host(raw_req_host)
                except UnicodeError as exc:
                    raise ValueError("Invalid push request hostname.") from exc
                if req_host != normalized_expected:
                    raise ValueError(
                        f"Push request host mismatch: expected {normalized_expected!r}, got {req_host!r}"
                    )
                ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
                netloc = f"{ip_host}:{parsed.port}" if parsed.port is not None else ip_host
                request.url = urlunsplit(
                    (parsed.scheme, netloc, parsed.path, parsed.query, "")
                )
                host_hdr = (
                    f"[{normalized_expected}]"
                    if ":" in normalized_expected
                    else normalized_expected
                )
                request.headers["Host"] = (
                    f"{host_hdr}:{parsed.port}" if parsed.port is not None else host_hdr
                )
            request.headers["Accept-Encoding"] = "identity"
            kwargs["stream"] = True
            raw_timeout = kwargs.get("timeout", _PUSH_TOTAL_DEADLINE_SECONDS)
            if isinstance(raw_timeout, (tuple, list)) and raw_timeout:
                total_budget = float(sum(float(t) for t in raw_timeout if t is not None) or _PUSH_TOTAL_DEADLINE_SECONDS)
            else:
                try:
                    total_budget = float(raw_timeout) if raw_timeout is not None else _PUSH_TOTAL_DEADLINE_SECONDS
                except (TypeError, ValueError):
                    total_budget = _PUSH_TOTAL_DEADLINE_SECONDS
            deadline = time.monotonic() + max(0.5, min(total_budget, _PUSH_TOTAL_DEADLINE_SECONDS))
            resp = super().send(request, **kwargs)
            if getattr(resp, "_content", None) is False and (
                callable(getattr(getattr(resp, "raw", None), "read1", None))
                or callable(getattr(resp, "iter_content", None))
            ):
                buf = bytearray()
                raw_obj = getattr(resp, "raw", None)
                read1_fn = getattr(raw_obj, "read1", None)
                sock = None
                try:
                    sock = getattr(getattr(getattr(raw_obj, "_fp", None), "fp", None), "raw", None)
                    sock = getattr(sock, "_sock", None)
                except Exception:
                    sock = None
                try:
                    if callable(read1_fn):
                        while True:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError("Web Push response exceeded total wall-clock deadline.")
                            if sock is not None and callable(getattr(sock, "settimeout", None)):
                                sock.settimeout(max(0.1, remaining))
                            chunk = read1_fn(8192)
                            if not chunk:
                                break
                            if len(buf) + len(chunk) > _MAX_PUSH_RESPONSE_BYTES:
                                raise ValueError(
                                    f"Web Push response exceeded {_MAX_PUSH_RESPONSE_BYTES} bytes."
                                )
                            buf.extend(chunk)
                    else:
                        for chunk in resp.iter_content(chunk_size=8192):
                            if time.monotonic() > deadline:
                                raise TimeoutError("Web Push response exceeded total wall-clock deadline.")
                            if not chunk:
                                continue
                            if len(buf) + len(chunk) > _MAX_PUSH_RESPONSE_BYTES:
                                raise ValueError(
                                    f"Web Push response exceeded {_MAX_PUSH_RESPONSE_BYTES} bytes."
                                )
                            buf.extend(chunk)
                    resp._content = bytes(buf)
                    resp._content_consumed = True
                except Exception:
                    close_fn = getattr(resp, "close", None)
                    if callable(close_fn):
                        close_fn()
                    raise
                else:
                    close_fn = getattr(resp, "close", None)
                    if callable(close_fn):
                        close_fn()
            return resp

        def resolve_redirects(self, resp, req, **kwargs):  # type: ignore[override]
            raise requests.TooManyRedirects("Redirects are disabled for Web Push delivery.")

    session = _NoRedirectSession()
    session.trust_env = False
    if pinned_ip and normalized_expected:
        adapter_cls = getattr(getattr(requests, "adapters", None), "HTTPAdapter", None)
        if adapter_cls is not None:
            class _PinnedTLSAdapter(adapter_cls):  # type: ignore[misc, valid-type]
                def init_poolmanager(self, *args, **kwargs):  # type: ignore[override]
                    kwargs["assert_hostname"] = normalized_expected
                    kwargs["server_hostname"] = normalized_expected
                    return super().init_poolmanager(*args, **kwargs)

            session.mount("https://", _PinnedTLSAdapter())
    return session


class NotificationService:
    """Service to send web push notifications to PWA clients."""

    @property
    def public_key(self) -> str:
        """The VAPID public key the frontend uses to subscribe (may be empty)."""
        return getattr(config.get_settings(), "VAPID_PUBLIC_KEY", "").strip()

    @property
    def _private_key(self) -> str:
        return getattr(config.get_settings(), "VAPID_PRIVATE_KEY", "").strip()

    @property
    def _subject(self) -> str:
        return getattr(config.get_settings(), "VAPID_SUBJECT", "") or "mailto:admin@example.com"

    @property
    def is_configured(self) -> bool:
        """True when real delivery is possible."""
        return bool(_PYWEBPUSH_AVAILABLE and self.public_key and self._private_key)

    async def close(self) -> None:
        return None

    async def subscribe(
        self,
        user_id: int,
        endpoint: str,
        p256dh: str,
        auth_key: str,
        *,
        max_subscriptions: int = _MAX_SUBSCRIPTIONS_PER_USER,
    ) -> str:
        """Validate push endpoint (SSRF) and atomically persist with per-user cap."""
        safe_endpoint = await ssrf.validate_public_url(endpoint, require_https=True)
        await database.add_push_subscription_with_limit(
            user_id,
            safe_endpoint,
            p256dh,
            auth_key,
            max_subscriptions=max_subscriptions,
        )
        return safe_endpoint

    def _send_one(
        self,
        sub: dict[str, Any],
        payload: str,
        private_key: str,
        subject: str,
        *,
        pinned_ip: Optional[str] = None,
        expected_host: Optional[str] = None,
    ) -> None:
        """Blocking single send (runs in a worker thread) with timeout, IP pinning, and no redirects."""
        subscription_info = {
            "endpoint": sub["endpoint"],
            "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
        }
        kwargs: dict[str, Any] = {
            "subscription_info": subscription_info,
            "data": payload,
            "vapid_private_key": private_key,
            "vapid_claims": {"sub": subject},
            "timeout": 10,
        }
        session = _make_no_redirect_session(
            pinned_ip=pinned_ip,
            expected_host=expected_host,
        )
        if session is not None:
            kwargs["requests_session"] = session
        try:
            webpush(**kwargs)  # type: ignore[misc]
        finally:
            if session is not None:
                session.close()

    async def send_notification(
        self,
        user_id: int,
        title: str,
        body: str,
        icon: str = "/icons/icon-192x192.png",
    ) -> int:
        """Send a push notification to all of a user's subscriptions safely."""
        if not self.is_configured:
            reason = (
                "pywebpush not installed"
                if not _PYWEBPUSH_AVAILABLE
                else "VAPID keys not configured (set VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY)"
            )
            logger.warning(
                "Web push not delivered for user %s — %s. No message was sent.",
                user_id,
                reason,
            )
            return 0

        subscriptions = await database.get_push_subscriptions(user_id)
        if not subscriptions:
            logger.info("No push subscriptions found for user %s", user_id)
            return 0

        payload = json.dumps(
            {
                "notification": {
                    "title": title,
                    "body": body,
                    "icon": icon,
                    "vibrate": [100, 50, 100],
                    "data": {"primaryKey": user_id},
                }
            }
        )

        private_key = self._private_key
        subject = self._subject
        sem = asyncio.Semaphore(5)

        async def _deliver(sub: dict[str, Any]) -> bool:
            async with sem:
                # Resolve & pin endpoint IP at send time to defeat DNS-rebinding SSRF.
                try:
                    _cleaned, host, _port, pinned_ips = await ssrf.resolve_public_url(
                        sub["endpoint"], require_https=True
                    )
                except ValueError as exc:
                    logger.warning(
                        "Blocked unsafe push endpoint at delivery time (user_id=%s, reason=%s).",
                        user_id,
                        _sanitize_log(exc),
                    )
                    return False

                try:
                    await asyncio.to_thread(
                        self._send_one,
                        sub,
                        payload,
                        private_key,
                        subject,
                        pinned_ip=pinned_ips[0] if pinned_ips else None,
                        expected_host=host,
                    )
                    return True
                except WebPushException as exc:  # type: ignore[misc]
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    if status in (404, 410):
                        removed = await database.delete_push_subscription(sub["endpoint"])
                        logger.info(
                            "Removed expired push subscription (user_id=%s, status=%s, removed=%s).",
                            user_id,
                            status,
                            removed,
                        )
                    else:
                        logger.warning(
                            "Web push delivery failed (user_id=%s, status=%s, error=%s).",
                            user_id,
                            status,
                            _sanitize_log(exc),
                        )
                    return False
                except Exception:
                    logger.exception("Unexpected error delivering push notification (user_id=%s).", user_id)
                    return False

        results = await asyncio.gather(*(_deliver(sub) for sub in subscriptions))
        success_count = sum(1 for ok in results if ok)
        logger.info(
            "Delivered %d/%d push notifications for user %s.",
            success_count,
            len(subscriptions),
            user_id,
        )
        return success_count


_notification_service: Optional[NotificationService] = None


def get_notification_service() -> NotificationService:
    global _notification_service
    if _notification_service is None:
        _notification_service = NotificationService()
    return _notification_service


def get_notification_rate_limiter() -> SlidingWindowRateLimiter:
    """Return the notification-scoped sliding-window rate limiter."""
    return _notification_rate_limiter


async def close_notification_service() -> None:
    """Close and reset the singleton NotificationService if instantiated."""
    global _notification_service
    if _notification_service is not None:
        await _notification_service.close()
    reset_notification_service()


def reset_notification_service() -> None:
    """Reset the singleton NotificationService and rate limiter (primarily for tests)."""
    global _notification_service
    _notification_service = None
    _notification_rate_limiter.reset()
