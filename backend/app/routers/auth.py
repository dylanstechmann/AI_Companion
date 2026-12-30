"""Authentication endpoints."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app import config
from app.auth import auth_service, extract_client_ip, require_auth
from app.schemas import (
    AuthOptionsResponse,
    LoginRequest,
    MeResponse,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Auth"])


@router.get("/api/auth/options", response_model=AuthOptionsResponse)
async def auth_options() -> AuthOptionsResponse:
    """Expose only the login choices enabled by the operator."""
    settings = config.get_settings()
    return AuthOptionsResponse(
        registration_enabled=settings.ALLOW_REGISTRATION,
        demo_enabled=settings.ALLOW_DEMO_LOGIN,
    )


@router.post("/api/auth/register", response_model=TokenResponse)
async def register(request: Request, body: RegisterRequest) -> dict:
    """Register a new user account."""
    auth_service.rate_limiter.check_register(extract_client_ip(request))
    return await auth_service.register(body.email, body.password, body.display_name)


@router.post("/api/auth/login", response_model=TokenResponse)
async def login(request: Request, body: LoginRequest) -> dict:
    """Login and return JWT tokens with rate limiting."""
    client_ip = extract_client_ip(request)
    auth_service.rate_limiter.check_login(client_ip, body.email)
    return await auth_service.login(body.email, body.password, client_ip=client_ip)


@router.post("/api/auth/refresh", response_model=TokenResponse)
async def refresh(request: Request, body: RefreshRequest) -> dict:
    """Refresh an expired access token with rate limiting.

    Preserves HTTPException (e.g., 401 on invalid/expired token) while
    returning HTTP 500 on unexpected backend/database errors so clients can
    retain their session across transient outages.
    """
    client_ip = extract_client_ip(request)
    auth_service.rate_limiter.check_refresh(client_ip)
    try:
        return await auth_service.refresh_token(body.refresh_token, client_ip=client_ip)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Unexpected error during token refresh.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Authentication service temporarily unavailable.",
        ) from exc


@router.get("/api/auth/me", response_model=MeResponse)
async def get_me(user: dict = Depends(require_auth)) -> dict:
    """Get the current user's info."""
    return {"user": user}


@router.post("/api/auth/demo", response_model=TokenResponse)
async def create_demo(request: Request) -> dict:
    """Create or get a demo user (for development without auth)."""
    auth_service.rate_limiter.check_demo(extract_client_ip(request))
    user = await auth_service.create_or_get_demo_user()
    return {
        "access_token": auth_service.create_access_token(user["id"]),
        "refresh_token": auth_service.create_refresh_token(user["id"]),
        "token_type": "bearer",
        "user": user,
    }
