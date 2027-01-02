"""
AI Companion – Authentication Service
======================================
JWT-based user authentication built on top of the async SQLite database layer.

Features
--------
* Password hashing via ``bcrypt``.
* Access & refresh JWT tokens via ``python-jose``.
* ``AuthService`` covering register / login / refresh / current-user flows.
* FastAPI dependencies (``require_auth``, ``require_api_user``,
  ``get_optional_user``) for routes with OpenAPI ``HTTPBearer`` security.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import logging
import secrets
from typing import Any, Optional

import bcrypt as _bcrypt
from fastapi import HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt

from app import config, database as db
from app.http_utils import extract_client_ip, is_trusted_proxy as _is_trusted_proxy, sanitize_log_value
from app.rate_limit import (
    SlidingWindowRateLimiter,
    normalize_ip_for_rate_limit,
)

logger = logging.getLogger(__name__)

# Precomputed bcrypt hash used when login is attempted for an unknown email
# to equalize response timing against known-email checks.
_DUMMY_PASSWORD_HASH: str = _bcrypt.hashpw(
    b"timing-equalization-dummy-secret", _bcrypt.gensalt()
).decode("utf-8")

bearer_scheme = HTTPBearer(auto_error=False)


# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------

class PasswordHasher:
    """Bcrypt password hashing wrapper."""

    def hash_password(self, plain: str) -> str:
        """Return a bcrypt hash for the given plaintext password."""
        pwd_bytes = plain.encode("utf-8")[:72]
        return _bcrypt.hashpw(pwd_bytes, _bcrypt.gensalt()).decode("utf-8")

    def verify_password(self, plain: str, hashed: str) -> bool:
        """Return ``True`` if *plain* matches *hashed*."""
        try:
            pwd_bytes = plain.encode("utf-8")[:72]
            hash_bytes = hashed.encode("utf-8") if isinstance(hashed, str) else hashed
            return _bcrypt.checkpw(pwd_bytes, hash_bytes)
        except Exception:  # noqa: BLE001 – invalid hash format, etc.
            return False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _public_user(user: dict[str, Any]) -> dict[str, Any]:
    """Strip sensitive fields and coerce legacy NULL display_name before returning."""
    public = {k: v for k, v in user.items() if k != "password_hash"}
    if public.get("display_name") is None:
        public["display_name"] = ""
    return public


def _sanitize_log_value(value: str) -> str:
    """Strip control characters from values before logging."""
    return sanitize_log_value(value)


@lru_cache(maxsize=1)
def _development_secret() -> str:
    """Use one ephemeral key per process, without writing it to disk."""
    logger.warning("JWT_SECRET is unset; development tokens expire on process restart.")
    return secrets.token_urlsafe(32)


def _default_secret() -> str:
    settings = config.get_settings()
    return settings.JWT_SECRET or _development_secret()


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

class AuthRateLimiter(SlidingWindowRateLimiter):
    """Sliding-window rate limiter for sensitive authentication endpoints."""

    def __init__(
        self,
        login_max: int = 5,
        login_window: int = 60,
        refresh_max: int = 20,
        refresh_window: int = 60,
        register_max: int = 5,
        register_window: int = 60,
        demo_max: int = 10,
        demo_window: int = 60,
        login_account_max: int = 25,
        login_account_window: int = 300,
    ) -> None:
        super().__init__()
        self.login_max = login_max
        self.login_window = login_window
        self.refresh_max = refresh_max
        self.refresh_window = refresh_window
        self.register_max = register_max
        self.register_window = register_window
        self.demo_max = demo_max
        self.demo_window = demo_window
        self.login_account_max = login_account_max
        self.login_account_window = login_account_window
        self._login_attempts: dict[str, list[float]] = {}
        self._account_login_attempts: dict[str, list[float]] = {}
        self._refresh_attempts: dict[str, list[float]] = {}
        self._register_attempts: dict[str, list[float]] = {}
        self._demo_attempts: dict[str, list[float]] = {}

    def _check(
        self,
        registry: dict[str, list[float]],
        key: str,
        limit: int,
        window: int,
        action: str,
    ) -> None:
        self.check_registry(registry, key, limit, window, action, scope_label=action)

    def check_login(self, client_ip: str, email: str = "") -> None:
        """Rate limit login requests by IP (/64 for IPv6) and per-account bucket."""
        settings = config.get_settings()
        limit = getattr(settings, "AUTH_RATE_LIMIT_LOGIN_MAX_ATTEMPTS", self.login_max)
        window = getattr(settings, "AUTH_RATE_LIMIT_LOGIN_WINDOW_SECONDS", self.login_window)

        normalized_ip = normalize_ip_for_rate_limit(client_ip)
        self._check(self._login_attempts, f"ip:{normalized_ip}", limit, window, "login")

        if email:
            account_limit = max(self.login_account_max, limit * 5)
            account_window = max(self.login_account_window, window * 5)
            normalized_email = email.strip().lower()
            # Hash normalized email so raw PII never appears in rate-limit warning logs.
            email_hash = hashlib.sha256(normalized_email.encode("utf-8")).hexdigest()[:16]
            self._check(
                self._account_login_attempts,
                f"email_hash:{email_hash}",
                account_limit,
                account_window,
                "login",
            )

    def check_refresh(self, client_ip: str) -> None:
        """Rate limit token refresh requests by IP (/64 for IPv6)."""
        settings = config.get_settings()
        limit = getattr(settings, "AUTH_RATE_LIMIT_REFRESH_MAX_ATTEMPTS", self.refresh_max)
        window = getattr(settings, "AUTH_RATE_LIMIT_REFRESH_WINDOW_SECONDS", self.refresh_window)
        normalized_ip = normalize_ip_for_rate_limit(client_ip)
        self._check(self._refresh_attempts, f"ip:{normalized_ip}", limit, window, "token refresh")

    def check_register(self, client_ip: str) -> None:
        """Rate limit registration requests by IP (/64 for IPv6)."""
        settings = config.get_settings()
        limit = getattr(settings, "AUTH_RATE_LIMIT_REGISTER_MAX_ATTEMPTS", self.register_max)
        window = getattr(settings, "AUTH_RATE_LIMIT_REGISTER_WINDOW_SECONDS", self.register_window)
        normalized_ip = normalize_ip_for_rate_limit(client_ip)
        self._check(self._register_attempts, f"ip:{normalized_ip}", limit, window, "registration")

    def check_demo(self, client_ip: str) -> None:
        """Rate limit demo login requests by IP (/64 for IPv6)."""
        settings = config.get_settings()
        limit = getattr(settings, "AUTH_RATE_LIMIT_DEMO_MAX_ATTEMPTS", self.demo_max)
        window = getattr(settings, "AUTH_RATE_LIMIT_DEMO_WINDOW_SECONDS", self.demo_window)
        normalized_ip = normalize_ip_for_rate_limit(client_ip)
        self._check(self._demo_attempts, f"ip:{normalized_ip}", limit, window, "demo login")

    def check_custom(
        self,
        bucket: str,
        key: str,
        limit: int,
        window: int,
        action: str,
    ) -> None:
        """Rate limit a custom named bucket with bounded key eviction."""
        self.check(bucket, key, limit, window, action)

    def reset(self) -> None:
        """Clear all recorded rate limit attempts."""
        self._login_attempts.clear()
        self._account_login_attempts.clear()
        self._refresh_attempts.clear()
        self._register_attempts.clear()
        self._demo_attempts.clear()
        super().reset()


# ---------------------------------------------------------------------------
# Authentication service
# ---------------------------------------------------------------------------

class AuthService:
    """High-level authentication API used by FastAPI routes."""

    def __init__(self) -> None:
        self.hasher = PasswordHasher()
        self.rate_limiter = AuthRateLimiter()

    # -- token creation ------------------------------------------------------

    def create_access_token(self, user_id: int) -> str:
        """Create a short-lived access JWT for *user_id*."""
        settings = config.get_settings()
        now = datetime.now(timezone.utc)
        payload = {
            "sub": str(user_id),
            "type": "access",
            "iat": now,
            "exp": now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
        }
        return jwt.encode(payload, _default_secret(), algorithm=settings.JWT_ALGORITHM)

    def create_refresh_token(self, user_id: int) -> str:
        """Create a longer-lived refresh JWT for *user_id*."""
        settings = config.get_settings()
        now = datetime.now(timezone.utc)
        payload = {
            "sub": str(user_id),
            "type": "refresh",
            "iat": now,
            "exp": now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        }
        return jwt.encode(payload, _default_secret(), algorithm=settings.JWT_ALGORITHM)

    # -- token validation ----------------------------------------------------

    def _decode(self, token: str, expected_type: str) -> dict[str, Any]:
        """Decode and validate a JWT, enforcing its *type* claim."""
        settings = config.get_settings()
        try:
            payload: dict[str, Any] = jwt.decode(
                token,
                _default_secret(),
                algorithms=[settings.JWT_ALGORITHM],
                options={"require_exp": True, "require_sub": True},
            )
        except JWTError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Could not validate credentials",
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc

        if payload.get("type") != expected_type:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token type",
                headers={"WWW-Authenticate": "Bearer"},
            )
        subject = payload.get("sub")
        if (
            not isinstance(subject, str)
            or len(subject) > 19
            or not subject.isascii()
            or not subject.isdecimal()
            or not 1 <= int(subject) <= 9223372036854775807
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token subject",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return payload

    # -- user flows ----------------------------------------------------------

    async def register(
        self,
        email: str,
        password: str,
        display_name: Optional[str] = None,
    ) -> dict[str, Any]:
        """Create a trusted account only during explicitly enabled setup."""
        if not config.get_settings().ALLOW_REGISTRATION:
            raise HTTPException(status_code=403, detail="Registration is disabled on this instance.")
        existing = await db.get_user_by_email(email)
        if existing is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A user with that email already exists.",
            )

        password_hash = await asyncio.to_thread(self.hasher.hash_password, password)
        user = await db.create_user(
            email=email,
            password_hash=password_hash,
            display_name=display_name or "",
        )
        logger.info("Registered new user: id=%s", user.get("id"))
        return self._token_response(user)

    async def login(self, email: str, password: str, client_ip: str = "") -> dict[str, Any]:
        """Verify credentials and return a token pair plus public user."""
        safe_ip = _sanitize_log_value(client_ip or "unknown")
        user = await db.get_user_by_email(email)
        if user is None or "password_hash" not in user:
            await asyncio.to_thread(self.hasher.verify_password, password, _DUMMY_PASSWORD_HASH)
            logger.warning("Login failed: unknown account (ip=%s)", safe_ip)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect email or password",
                headers={"WWW-Authenticate": "Bearer"},
            )

        verified = await asyncio.to_thread(
            self.hasher.verify_password, password, user["password_hash"]
        )
        if not verified:
            logger.warning(
                "Login failed: invalid credentials (user_id=%s, ip=%s)",
                user.get("id"),
                safe_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect email or password",
                headers={"WWW-Authenticate": "Bearer"},
            )

        result = self._token_response(user)
        logger.info("Login succeeded (user_id=%s, ip=%s)", user.get("id"), safe_ip)
        return result

    @staticmethod
    def _check_enabled(user: dict[str, Any]) -> None:
        if not user.get("is_active", True):
            logger.warning("Auth rejected: disabled account (user_id=%s)", user.get("id"))
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Account is disabled.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if user.get("email") == "demo@companion.local" and not config.get_settings().ALLOW_DEMO_LOGIN:
            logger.warning("Auth rejected: demo access disabled (user_id=%s)", user.get("id"))
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Demo access is disabled.",
                headers={"WWW-Authenticate": "Bearer"},
            )

    def _token_response(self, user: dict[str, Any]) -> dict[str, Any]:
        self._check_enabled(user)
        user_id = int(user["id"])
        return {
            "access_token": self.create_access_token(user_id),
            "refresh_token": self.create_refresh_token(user_id),
            "token_type": "bearer",
            "user": _public_user(user),
        }

    async def refresh_token(self, refresh_token_str: str, client_ip: str = "") -> dict[str, Any]:
        """Validate a refresh token and return a fresh token pair."""
        safe_ip = _sanitize_log_value(client_ip or "unknown")
        try:
            payload = self._decode(refresh_token_str, expected_type="refresh")
        except HTTPException as exc:
            logger.warning("Token refresh rejected: %s (ip=%s)", exc.detail, safe_ip)
            raise
        user_id = int(payload["sub"])
        user = await db.get_user_by_id(user_id)
        if user is None:
            logger.warning("Token refresh rejected: user missing (user_id=%s, ip=%s)", user_id, safe_ip)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="User no longer exists",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return self._token_response(user)

    async def get_current_user(self, token: str) -> dict[str, Any]:
        """Decode an access token and return the matching public user dict."""
        payload = self._decode(token, expected_type="access")
        user_id = int(payload["sub"])
        user = await db.get_user_by_id(user_id)
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="User no longer exists",
                headers={"WWW-Authenticate": "Bearer"},
            )
        self._check_enabled(user)
        return _public_user(user)

    async def create_or_get_demo_user(self) -> dict[str, Any]:
        """Ensure a default demo user exists and return it."""
        if not config.get_settings().ALLOW_DEMO_LOGIN:
            raise HTTPException(status_code=403, detail="Demo access is disabled on this instance.")
        demo_email = "demo@companion.local"
        existing = await db.get_user_by_email(demo_email)
        if existing is not None:
            self._check_enabled(existing)
            current_balance = await db.get_user_credits(existing["id"])
            if current_balance < 100:
                await db.add_user_credits(existing["id"], 5000)
                logger.info("Topped up demo user credits.")
            return _public_user(existing)

        password = secrets.token_urlsafe(32)
        password_hash = await asyncio.to_thread(self.hasher.hash_password, password)
        user = await db.create_user(
            email=demo_email,
            password_hash=password_hash,
            display_name="Demo User",
        )
        await db.add_user_credits(user["id"], 5000)
        logger.info("Created demo user (id=%s) and seeded credits.", user.get("id"))
        return _public_user(user)


# Shared singleton ----------------------------------------------------------
auth_service = AuthService()


# ---------------------------------------------------------------------------
# FastAPI dependencies
# ---------------------------------------------------------------------------

def _extract_bearer(request: Request) -> Optional[str]:
    """Return the Bearer token from the Authorization header, if present."""
    header = request.headers.get("Authorization")
    if not header:
        return None
    parts = header.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1]


async def require_auth(request: Request) -> dict[str, Any]:
    """FastAPI dependency: require a valid Bearer access token."""
    cached_user = getattr(request.state, "authenticated_user", None)
    if cached_user is not None:
        return cached_user
    token = _extract_bearer(request)
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = await auth_service.get_current_user(token)
    request.state.authenticated_user = user
    return user


# Every operational route is authenticated by default. Webhook endpoints
# perform their provider-specific signature verification in their handlers.
PUBLIC_ENDPOINTS = frozenset({
    ("GET", "/api/health"),
    ("GET", "/api/auth/options"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/register"),
    ("POST", "/api/auth/refresh"),
    ("POST", "/api/auth/demo"),
    ("GET", "/api/payments/credit-packs"),
    ("GET", "/api/notifications/vapid-public-key"),
    ("POST", "/api/payments/stripe/webhook"),
    ("POST", "/api/payments/btcpay/webhook"),
    ("POST", "/api/payments/webhook"),
})


async def require_api_user(
    request: Request,
    _credentials: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
) -> dict[str, Any] | None:
    if (request.method, request.url.path) in PUBLIC_ENDPOINTS:
        return None
    if request.method == "GET" and request.url.path.startswith("/api/avatars/"):
        return None
    return await require_auth(request)


async def get_optional_user(request: Request) -> Optional[dict[str, Any]]:
    """FastAPI dependency: return the user if a valid token is supplied."""
    token = _extract_bearer(request)
    if token is None:
        return None
    try:
        return await auth_service.get_current_user(token)
    except HTTPException:
        return None
