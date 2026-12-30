"""Web Push notification endpoints."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from app.auth import require_auth
from app.http_utils import extract_client_ip, sanitize_log_value
from app.notifications import (
    get_notification_rate_limiter,
    get_notification_service,
)
from app.rate_limit import normalize_ip_for_rate_limit
from app.schemas import (
    DetailResponse,
    PushSubscribeRequest,
    TestNotificationRequest,
    TestNotificationResponse,
    VapidPublicKeyResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Notifications"])

_MAX_SUBSCRIPTIONS_PER_USER = 20
_TEST_NOTIF_BUCKET = "notifications_test"
_TEST_NOTIF_MAX_ATTEMPTS = 5
_TEST_NOTIF_WINDOW_SECONDS = 60


def reset_notification_rate_limits() -> None:
    """Clear per-user test notification rate limit state (primarily for tests)."""
    get_notification_rate_limiter().reset_bucket(_TEST_NOTIF_BUCKET)


@router.get("/api/notifications/vapid-public-key", response_model=VapidPublicKeyResponse)
async def get_vapid_public_key() -> VapidPublicKeyResponse:
    """Return the VAPID public key the PWA needs to create a push subscription."""
    ns = get_notification_service()
    return VapidPublicKeyResponse(public_key=ns.public_key, configured=ns.is_configured)


@router.post("/api/notifications/subscribe", response_model=DetailResponse)
async def subscribe_notifications(
    body: PushSubscribeRequest,
    user: dict = Depends(require_auth),
) -> DetailResponse:
    """Register a browser push subscription for the current user."""
    ns = get_notification_service()
    try:
        await ns.subscribe(
            user["id"],
            body.endpoint,
            body.keys.p256dh,
            body.keys.auth,
            max_subscriptions=_MAX_SUBSCRIPTIONS_PER_USER,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        logger.warning(
            "Rejected push subscription | user_id=%s reason=%s",
            user.get("id"),
            sanitize_log_value(exc, 128),
        )
        detail = (
            str(exc)
            if "Maximum push subscription limit" in str(exc)
            else "Invalid push subscription endpoint. A public HTTPS URL is required."
        )
        raise HTTPException(status_code=400, detail=detail) from exc
    return DetailResponse(detail="Subscribed successfully.")


@router.post("/api/notifications/test", response_model=TestNotificationResponse)
async def send_test_notification(
    request: Request,
    body: TestNotificationRequest,
    user: dict = Depends(require_auth),
) -> TestNotificationResponse:
    """Send a rate-limited test push notification to the current user."""
    client_ip = normalize_ip_for_rate_limit(extract_client_ip(request))
    limiter = get_notification_rate_limiter()
    limiter.check(
        _TEST_NOTIF_BUCKET,
        f"user:{user['id']}",
        _TEST_NOTIF_MAX_ATTEMPTS,
        _TEST_NOTIF_WINDOW_SECONDS,
        "test notification",
    )
    limiter.check(
        _TEST_NOTIF_BUCKET,
        f"ip:{client_ip}",
        _TEST_NOTIF_MAX_ATTEMPTS * 2,
        _TEST_NOTIF_WINDOW_SECONDS,
        "test notification",
    )

    ns = get_notification_service()
    sent = await ns.send_notification(
        user["id"],
        title=body.title,
        body=body.body,
    )
    return TestNotificationResponse(sent_count=sent)
