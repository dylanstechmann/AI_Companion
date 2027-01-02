"""
AI Companion — Payments, Credits & Billing Service
===================================================
Supports buying USD-denominated credit packs using:
1. Stripe (Credit/Debit Card, Apple Pay, Google Pay)
2. PayPal
3. BTCPay Server (Bitcoin / Lightning) with optional simulated swap logging

Credits are denominated in cents (1 credit = $0.01, with pack bonuses).
Cost-per-operation is calculated at operation cost + 10% margin.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import json
import logging
import re
import time
from typing import Any, Optional
import uuid

import anyio
from fastapi import HTTPException
import httpx

from app import config, database
from app.crypto_swap import swap_crypto_to_stablecoin
from app.http_utils import sanitize_log_value
from app.rate_limit import SlidingWindowRateLimiter

logger = logging.getLogger(__name__)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_STRIPE_TIMESTAMP_TOLERANCE_SECONDS = 300
_MAX_BG_SWAP_TASKS = 16
_INVOICE_RECONCILE_TIMEOUT_SECONDS = 8.0
_INVOICE_RECONCILE_COOLDOWN_SECONDS = 2.0
_MAX_RECONCILE_COOLDOWN_KEYS = 2048
_MOCK_INVOICE_PREFIXES = ("stripe-mock-", "paypal-mock-", "btcpay-mock-")

_payment_rate_limiter = SlidingWindowRateLimiter()


def get_payment_rate_limiter() -> SlidingWindowRateLimiter:
    """Return the shared sliding-window rate limiter for payment routes."""
    return _payment_rate_limiter


def reset_payment_rate_limits() -> None:
    """Clear payment route rate-limit state (primarily for tests)."""
    _payment_rate_limiter.reset()

# ---------------------------------------------------------------------------
# Credit packs definitions (1 credit = $0.01 + pack bonuses)
# ---------------------------------------------------------------------------
CREDIT_PACKS: dict[str, dict[str, Any]] = {
    "starter": {"name": "Starter Pack", "price_usd": 5.00, "credits": 500},
    "plus": {"name": "Plus Pack", "price_usd": 20.00, "credits": 2500},
    "pro": {"name": "Pro Pack", "price_usd": 75.00, "credits": 10000},
    "enterprise": {"name": "Enterprise Pack", "price_usd": 300.00, "credits": 50000},
}
_PACK_CREDITS_MAP: dict[str, float] = {
    pack_id: float(pack["credits"]) for pack_id, pack in CREDIT_PACKS.items()
}

# Operational costs (in credits, cost + 10%)
OPERATION_COSTS: dict[str, float] = {
    "chat_message_flash": 0.05,       # $0.0004 * 1.10 = $0.00044 -> ~0.05 credits
    "chat_message_gpt4": 1.1,         # $0.01 * 1.10 = $0.011 -> 1.1 credits
    "tts_generation": 0.8,            # $0.0075 * 1.10 = $0.00825 -> ~0.8 credits
    "stt_transcription": 0.3,         # $0.003 * 1.10 = $0.0033 -> ~0.3 credits
    "avatar_generation": 4.4,         # $0.04 * 1.10 = $0.044 -> 4.4 credits
    "web_research": 2.2,              # $0.02 * 1.10 = $0.022 -> 2.2 credits
    "agent_orchestration": 2.2,       # Multi-agent orchestration baseline cost
}


def _validate_id(value: Any, label: str = "ID") -> str:
    if not isinstance(value, str) or not _SAFE_ID_RE.match(value):
        raise ValueError(f"Invalid {label} format.")
    return value


def _pack_credits(pack_id: str, fallback_amount: int | float = 0) -> int:
    pack = CREDIT_PACKS.get(pack_id)
    if pack is not None:
        return int(pack["credits"])
    return int(fallback_amount)


def _resolve_expected_pack(payment: dict[str, Any], remote_pack: Any) -> Optional[str]:
    """Resolve and cross-check local and provider pack IDs against CREDIT_PACKS."""
    local_pack = str(payment.get("pack_id") or "").strip()
    if remote_pack is not None and not isinstance(remote_pack, str):
        return None
    provider_pack = remote_pack.strip() if isinstance(remote_pack, str) else ""
    if local_pack and provider_pack and local_pack != provider_pack:
        return None
    pack_id = local_pack or provider_pack
    return pack_id if pack_id in CREDIT_PACKS else None


def _expected_pack_cents(payment: dict[str, Any], pack_id: str) -> Optional[int]:
    """Return the expected USD cents for *pack_id* if consistent with *payment*."""
    pack_cents = int(round(CREDIT_PACKS[pack_id]["price_usd"] * 100))
    local_amount = payment.get("amount_sats")
    if (
        isinstance(local_amount, int)
        and not isinstance(local_amount, bool)
        and local_amount > 0
        and local_amount != pack_cents
    ):
        return None
    return pack_cents


def _stripe_amount_matches(
    session_data: dict[str, Any],
    expected_cents: int,
    *,
    require_fields: bool = True,
) -> bool:
    """Verify Stripe Checkout Session currency and integer amount_total in USD cents."""
    has_currency = "currency" in session_data and session_data.get("currency") is not None
    has_amount = "amount_total" in session_data and session_data.get("amount_total") is not None
    if require_fields and (not has_currency or not has_amount):
        return False
    if has_currency:
        currency = session_data.get("currency")
        if not isinstance(currency, str) or currency.strip().lower() != "usd":
            return False
    if has_amount:
        amount_total = session_data.get("amount_total")
        if (
            not isinstance(amount_total, int)
            or isinstance(amount_total, bool)
            or amount_total != expected_cents
        ):
            return False
    return True


def _btcpay_amount_matches(inv_data: dict[str, Any], expected_cents: int) -> bool:
    """Verify BTCPay Greenfield invoice USD currency and exact decimal amount."""
    currency = inv_data.get("currency")
    if not isinstance(currency, str) or currency.strip().upper() != "USD":
        return False
    raw_amount = inv_data.get("amount")
    if (
        raw_amount is None
        or isinstance(raw_amount, bool)
        or not isinstance(raw_amount, (int, float, str))
    ):
        return False
    try:
        dec_amount = Decimal(str(raw_amount).strip())
    except (InvalidOperation, ValueError):
        return False
    if not dec_amount.is_finite():
        return False
    return (dec_amount * Decimal("100")) == Decimal(expected_cents)


# Words that mark a low-cost OpenRouter model, including sizes up to 49B parameters.
# Whole words only, so "gemini" does not count as "mini".
_LOW_COST_MODEL_RE = re.compile(
    r"(?:^|[-_./:])(?:flash|lite|mini|nano|small|[1-4]?\db)(?=$|[-_./:])"
)
# Surcharged suffixes, reasoning families, and built-in search/deep-research slugs
# always bill at the standard tier.
_STANDARD_SURCHARGE_RE = re.compile(
    r":(?:online|thinking|extended)(?=$|:)"
    r"|(?:^|[-_./])(?:o1|o3|o4|r1|search|deep-research)(?=$|[-_./:])"
)
_FLAGSHIP_DEFAULT_RE = re.compile(
    r"(?:gpt-4|gpt-5|claude|grok|opus|sonnet|(?:^|[-_./])pro(?=$|[-_./:]))"
)


def classify_chat_action(model_name: str, *, is_override: bool = False) -> str:
    """Return the billing tier for a chat model.

    Models carrying OpenRouter web-search/reasoning surcharges (``:online``,
    ``:thinking``, ``:extended``) or reasoning families (``o1``, ``o3``, ``o4``, ``r1``)
    always bill at the standard rate (``1.1`` credits). Otherwise, models explicitly
    marked small (``flash``, ``mini``, ``nano``, ``lite``, ``small``, ``:free``, or up
    to 49B parameters — including ``gpt-4o-mini`` and ``gpt-4.1-mini``/``nano``) bill
    at the low-cost rate (``0.05`` credits). Character overrides default to standard
    when unmarked; the server's default ``LLM_MODEL`` bills known flagship families at
    standard and other non-flagship models at low-cost.
    """
    lowered = (model_name or "").strip().lower()
    if _STANDARD_SURCHARGE_RE.search(lowered):
        return "chat_message_gpt4"

    model_with_suffix = lowered.split("/", 1)[-1]
    model_part, _, suffix = model_with_suffix.partition(":")
    is_low_cost = suffix == "free" or bool(_LOW_COST_MODEL_RE.search(model_part))
    if is_low_cost:
        return "chat_message_flash"
    if is_override or _FLAGSHIP_DEFAULT_RE.search(model_part):
        return "chat_message_gpt4"
    return "chat_message_flash"


def _extract_provider_error_summary(resp: httpx.Response) -> str:
    """Extract a sanitized, non-sensitive error code / debug_id summary from provider JSON."""
    try:
        body = resp.json()
    except Exception:
        return ""
    if not isinstance(body, dict):
        return ""
    parts: list[str] = []
    if isinstance(body.get("error"), dict):
        err = body["error"]
        for k in ("type", "code", "param"):
            if err.get(k):
                parts.append(f"{k}={sanitize_log_value(err[k], 64)}")
    elif body.get("name"):
        parts.append(f"name={sanitize_log_value(body['name'], 64)}")
    if body.get("debug_id"):
        parts.append(f"debug_id={sanitize_log_value(body['debug_id'], 64)}")
    if body.get("code") and not parts:
        parts.append(f"code={sanitize_log_value(body['code'], 64)}")
    return " ".join(parts)


class UsageReservation:
    """Async context manager ensuring upfront credit reservations always settle or refund.

    Refunds automatically on any uncommitted exit — including ``Exception``,
    ``asyncio.CancelledError``, and ``GeneratorExit`` — inside a shielded AnyIO
    cancel scope so client disconnects or graceful shutdowns never lose credits.
    """

    def __init__(
        self,
        payment_service: "PaymentService",
        user_id: int,
        action: str,
        multiplier: float = 1.0,
    ) -> None:
        self._ps = payment_service
        self.user_id = user_id
        self.action = action
        self.multiplier = multiplier
        self.cost: float = 0.0
        self.settled: bool = False

    async def acquire(self) -> "UsageReservation":
        """Reserve credits immediately (for streaming/background flows entering manually)."""
        self.cost = await self._ps.reserve_usage(
            self.user_id, self.action, multiplier=self.multiplier
        )
        return self

    async def __aenter__(self) -> "UsageReservation":
        return await self.acquire()

    async def commit(self) -> None:
        if self.settled:
            return
        self.settled = True
        with anyio.move_on_after(5.0, shield=True) as scope:
            try:
                await self._ps.commit_usage(self.user_id, self.action, self.cost)
            except Exception:
                logger.exception(
                    "Failed to record usage log for committed reservation | user_id=%s action=%s cost=%.2f",
                    self.user_id,
                    self.action,
                    self.cost,
                )
        if scope.cancelled_caught:
            logger.error(
                "Timed out recording usage log for committed reservation | user_id=%s action=%s cost=%.2f",
                self.user_id,
                self.action,
                self.cost,
            )

    async def refund(self) -> None:
        if self.settled:
            return
        self.settled = True
        with anyio.move_on_after(5.0, shield=True) as scope:
            try:
                await self._ps.refund_usage(self.user_id, self.action, self.cost)
            except Exception:
                logger.critical(
                    "CRITICAL: Failed to refund reserved credits | user_id=%s action=%s cost=%.2f",
                    self.user_id,
                    self.action,
                    self.cost,
                    exc_info=True,
                )
        if scope.cancelled_caught:
            logger.critical(
                "CRITICAL: Timed out refunding reserved credits | user_id=%s action=%s cost=%.2f",
                self.user_id,
                self.action,
                self.cost,
            )

    def hand_off(self) -> None:
        """Transfer refund ownership to a persisted job row so __aexit__/refund will not double-refund."""
        self.settled = True

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if not self.settled:
            await self.refund()


class PaymentService:
    """Billing facade supporting Stripe, PayPal, and BTCPay Server."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None
        self._paypal_token: Optional[str] = None
        self._paypal_token_expires_at: float = 0.0
        self._paypal_token_key: tuple[str, str, str] = ("", "", "")
        self._paypal_token_lock: Optional[asyncio.Lock] = None
        self._paypal_token_lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._swap_tasks: set[asyncio.Task[Any]] = set()
        self._reconcile_last_poll: dict[str, float] = {}

    @staticmethod
    def _settings():
        return config.get_settings()

    @staticmethod
    def _is_mock_allowed(settings: Any) -> bool:
        return (
            getattr(settings, "APP_ENV", "production") == "development"
            and bool(getattr(settings, "ALLOW_MOCK_PAYMENTS", False))
        )

    def _get_paypal_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._paypal_token_lock is None or self._paypal_token_lock_loop is not loop:
            self._paypal_token_lock = asyncio.Lock()
            self._paypal_token_lock_loop = loop
        return self._paypal_token_lock

    async def _get_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if (
            self._client is None
            or self._client.is_closed
            or self._client_loop is not loop
        ):
            if self._client is not None and not self._client.is_closed:
                if self._client_loop is loop:
                    await self._client.aclose()
            self._client = httpx.AsyncClient(timeout=30.0)
            self._client_loop = loop
        return self._client

    async def close(self) -> None:
        for task in list(self._swap_tasks):
            if not task.done():
                task.cancel()
        if self._swap_tasks:
            with suppress(Exception):
                await asyncio.gather(*self._swap_tasks, return_exceptions=True)
            self._swap_tasks.clear()

        if self._client is not None and not self._client.is_closed:
            try:
                loop = asyncio.get_running_loop()
                if self._client_loop is loop:
                    await self._client.aclose()
            except Exception:
                logger.debug("Ignoring error closing PaymentService HTTP client.", exc_info=True)
        self._client = None
        self._client_loop = None
        self._paypal_token = None
        self._paypal_token_expires_at = 0.0
        self._reconcile_last_poll.clear()

    # ---- Credit balance & Usage -------------------------------------------

    async def get_user_balance(self, user_id: int) -> float:
        """Return user's credit balance (1 credit = $0.01)."""
        return await database.get_user_credits(user_id)

    async def reserve_usage(self, user_id: int, action: str, multiplier: float = 1.0) -> float:
        """Atomically reserve (deduct) credits upfront to prevent concurrent TOCTOU bypass."""
        cost = OPERATION_COSTS.get(action, 0.0) * multiplier
        if cost <= 0.0:
            return 0.0

        ok = await database.deduct_user_credits(user_id, cost)
        if not ok:
            logger.info("Insufficient balance for user %s (%s, cost=%.2f)", user_id, action, cost)
            raise HTTPException(status_code=402, detail="Insufficient credits.")
        return cost

    async def commit_usage(self, user_id: int, action: str, reserved_cost: float) -> None:
        """Record usage log for an already-reserved credit deduction."""
        if reserved_cost > 0.0:
            await database.add_usage_log(user_id, action, reserved_cost)

    async def refund_usage(self, user_id: int, action: str, reserved_cost: float) -> None:
        """Refund previously reserved credits when an upstream call fails before completing."""
        if reserved_cost > 0.0:
            await database.add_user_credits(user_id, reserved_cost)
            logger.info("Refunded %.2f reserved credits to user %s (%s)", reserved_cost, user_id, action)

    def usage_reservation(
        self, user_id: int, action: str, multiplier: float = 1.0
    ) -> UsageReservation:
        """Return an async context manager guaranteeing shielded commit/refund settlement."""
        return UsageReservation(self, user_id, action, multiplier=multiplier)

    # ---- Stripe Integration -----------------------------------------------

    async def create_stripe_checkout(
        self,
        user_id: int,
        pack_id: str,
    ) -> dict[str, Any]:
        """Create a Stripe checkout session for a credit pack."""
        if pack_id not in CREDIT_PACKS:
            raise ValueError(f"Unknown credit pack: {pack_id}")

        settings = self._settings()
        pack = CREDIT_PACKS[pack_id]
        price_cents = int(round(pack["price_usd"] * 100))
        base_url = getattr(settings, "APP_BASE_URL", "http://localhost:3000").rstrip("/")

        stripe_secret_key = (getattr(settings, "STRIPE_SECRET_KEY", "") or "").strip()
        stripe_webhook_secret = (getattr(settings, "STRIPE_WEBHOOK_SECRET", "") or "").strip()
        if not stripe_secret_key or not stripe_webhook_secret:
            if not self._is_mock_allowed(settings):
                raise HTTPException(503, "Payment provider is not configured.")
            mock_session_id = f"stripe-mock-{uuid.uuid4().hex[:12]}"
            await database.create_payment(
                user_id, mock_session_id, price_cents, provider="stripe", pack_id=pack_id
            )
            logger.info(
                "Payment checkout created | provider=stripe mode=mock user_id=%s invoice_id=%s pack_id=%s",
                user_id,
                mock_session_id,
                pack_id,
            )
            return {
                "session_id": mock_session_id,
                "checkout_url": f"{base_url}/?session_id={mock_session_id}&mock_status=success",
                "mode": "mock",
            }

        client = await self._get_client()
        stripe_url = "https://api.stripe.com/v1/checkout/sessions"
        headers = {"Authorization": f"Bearer {stripe_secret_key}"}
        payload = {
            "success_url": f"{base_url}/?session_id={{CHECKOUT_SESSION_ID}}",
            "cancel_url": f"{base_url}/",
            "mode": "payment",
            "client_reference_id": str(user_id),
            "metadata[pack]": pack_id,
            "line_items[0][price_data][currency]": "usd",
            "line_items[0][price_data][product_data][name]": f"{pack['name']} ({pack['credits']} Credits)",
            "line_items[0][price_data][unit_amount]": str(price_cents),
            "line_items[0][quantity]": "1",
        }

        response = await client.post(stripe_url, headers=headers, data=payload)
        if response.status_code != 200:
            err_summary = _extract_provider_error_summary(response)
            logger.error(
                "Stripe Checkout creation failed (HTTP %s) | user_id=%s pack_id=%s %s",
                response.status_code,
                user_id,
                pack_id,
                err_summary,
            )
            raise RuntimeError("Failed to create Stripe Checkout session")

        data = response.json()
        session_id = _validate_id(data.get("id"), "Stripe session_id")
        await database.create_payment(
            user_id, session_id, price_cents, provider="stripe", pack_id=pack_id
        )
        logger.info(
            "Payment checkout created | provider=stripe mode=live user_id=%s invoice_id=%s pack_id=%s",
            user_id,
            session_id,
            pack_id,
        )
        return {
            "session_id": session_id,
            "checkout_url": data["url"],
            "mode": "live",
        }

    @staticmethod
    def _verify_stripe_signature(payload_str: str, signature_header: str, secret: str) -> None:
        if not signature_header:
            logger.warning("Stripe webhook rejected: missing Stripe-Signature header.")
            raise HTTPException(401, "Missing Stripe-Signature header.")

        timestamp_str: Optional[str] = None
        v1_signatures: list[str] = []
        for part in signature_header.split(","):
            key, sep, val = part.strip().partition("=")
            if not sep:
                continue
            if key == "t":
                timestamp_str = val
            elif key == "v1":
                v1_signatures.append(val)

        if not timestamp_str or not v1_signatures:
            logger.warning("Stripe webhook rejected: malformed Stripe-Signature header.")
            raise HTTPException(400, "Malformed Stripe-Signature header.")

        try:
            timestamp = int(timestamp_str)
        except ValueError as exc:
            logger.warning("Stripe webhook rejected: invalid timestamp in signature.")
            raise HTTPException(400, "Invalid Stripe-Signature timestamp.") from exc

        if abs(time.time() - timestamp) > _STRIPE_TIMESTAMP_TOLERANCE_SECONDS:
            logger.warning("Stripe webhook rejected: expired signature timestamp.")
            raise HTTPException(400, "Expired Stripe-Signature timestamp.")

        signed_payload = f"{timestamp}.{payload_str}".encode("utf-8")
        expected = hmac.new(
            secret.encode("utf-8"),
            signed_payload,
            hashlib.sha256,
        ).hexdigest()

        if not any(hmac.compare_digest(expected, sig) for sig in v1_signatures):
            logger.warning("Stripe webhook rejected: signature mismatch.")
            raise HTTPException(401, "Invalid Stripe webhook signature.")

    async def handle_stripe_webhook(self, payload_str: str, signature: str) -> dict[str, Any]:
        """Verify and process Stripe webhook events (fail-closed)."""
        settings = self._settings()
        stripe_secret_key = (getattr(settings, "STRIPE_SECRET_KEY", "") or "").strip()
        stripe_webhook_secret = (getattr(settings, "STRIPE_WEBHOOK_SECRET", "") or "").strip()
        if not stripe_secret_key or not stripe_webhook_secret:
            logger.warning("Stripe webhook rejected: webhook verification not configured.")
            raise HTTPException(401, "Stripe webhook verification is not configured.")

        self._verify_stripe_signature(payload_str, signature, stripe_webhook_secret)

        try:
            event = json.loads(payload_str)
        except json.JSONDecodeError as exc:
            logger.warning("Stripe webhook rejected: invalid JSON payload.")
            raise HTTPException(400, "Invalid JSON payload.") from exc

        if not isinstance(event, dict):
            logger.warning("Stripe webhook rejected: event payload is not a JSON object.")
            raise HTTPException(400, "Invalid Stripe event payload.")

        raw_event_type = event.get("type")
        event_type = raw_event_type if isinstance(raw_event_type, str) else ""
        if event_type in {"checkout.session.async_payment_failed", "checkout.session.expired"}:
            event_data = event.get("data")
            failed_session = event_data.get("object", {}) if isinstance(event_data, dict) else {}
            raw_failed_session_id = failed_session.get("id") if isinstance(failed_session, dict) else None
            try:
                failed_session_id = _validate_id(raw_failed_session_id, "session_id")
            except ValueError as exc:
                logger.warning("Stripe failure webhook rejected: invalid session_id format.")
                raise HTTPException(400, str(exc)) from exc
            failure_status = "expired" if event_type == "checkout.session.expired" else "failed"
            marked_failed = await database.fail_payment(
                failed_session_id, "stripe", status=failure_status
            )
            local_payment = await database.get_payment_by_invoice(failed_session_id)
            log_failure = logger.info if event_type == "checkout.session.expired" else logger.warning
            log_failure(
                "Stripe session failure event | event_type=%s event_id=%s session_id=%s livemode=%s record_found=%s user_id=%s pack_id=%s marked=%s local_status=%s",
                sanitize_log_value(event_type, 64),
                sanitize_log_value(event.get("id"), 128),
                sanitize_log_value(failed_session_id, 128),
                sanitize_log_value(event.get("livemode"), 8),
                local_payment is not None,
                local_payment.get("user_id") if local_payment else None,
                local_payment.get("pack_id") if local_payment else None,
                marked_failed,
                local_payment.get("status") if local_payment else "not_found",
            )
            return {
                "processed": True,
                "message": (
                    "Session expiration recorded"
                    if event_type == "checkout.session.expired"
                    else "Async payment failure recorded"
                ),
            }
        if event_type not in {"checkout.session.completed", "checkout.session.async_payment_succeeded"}:
            logger.info(
                "Stripe webhook ignored event type | event_type=%s event_id=%s livemode=%s",
                sanitize_log_value(event_type, 64),
                sanitize_log_value(event.get("id"), 128),
                sanitize_log_value(event.get("livemode"), 8),
            )
            return {"processed": True, "message": "Ignored event type"}

        event_data = event.get("data")
        session_obj = event_data.get("object", {}) if isinstance(event_data, dict) else {}
        raw_session_id = session_obj.get("id") if isinstance(session_obj, dict) else None
        try:
            session_id = _validate_id(raw_session_id, "session_id")
        except ValueError as exc:
            logger.warning("Stripe webhook rejected: invalid session_id format.")
            raise HTTPException(400, str(exc)) from exc

        client = await self._get_client()
        stripe_url = f"https://api.stripe.com/v1/checkout/sessions/{session_id}"
        headers = {"Authorization": f"Bearer {stripe_secret_key}"}
        resp = await client.get(stripe_url, headers=headers)
        if resp.status_code != 200:
            logger.warning(
                "Stripe webhook verification API failed | invoice_id=%s status=%s",
                session_id,
                resp.status_code,
            )
            raise HTTPException(502, "Failed to verify session with Stripe.")

        verified_session = resp.json()
        if verified_session.get("payment_status") != "paid":
            logger.info(
                "Stripe webhook ignored unpaid session | invoice_id=%s payment_status=%s",
                session_id,
                verified_session.get("payment_status"),
            )
            return {"processed": False, "message": "Session payment is not paid."}

        payment = await database.get_payment_by_invoice(session_id)
        if payment is None or payment.get("provider") not in ("stripe", "unknown"):
            logger.warning(
                "Stripe webhook rejected: payment record missing or wrong provider | invoice_id=%s",
                session_id,
            )
            raise HTTPException(404, "Payment record not found.")

        client_ref = str(verified_session.get("client_reference_id") or "")
        if client_ref != str(payment["user_id"]):
            logger.warning(
                "Stripe webhook rejected: client_reference_id mismatch | invoice_id=%s expected_user_id=%s",
                session_id,
                payment["user_id"],
            )
            raise HTTPException(400, "Stripe client_reference_id mismatch.")

        metadata = verified_session.get("metadata")
        remote_pack = metadata.get("pack") if isinstance(metadata, dict) else None
        pack_id = _resolve_expected_pack(payment, remote_pack)
        if pack_id is None:
            logger.warning(
                "Stripe webhook rejected: unknown or mismatched credit pack | invoice_id=%s",
                session_id,
            )
            raise HTTPException(400, "Unknown credit pack.")

        expected_cents = _expected_pack_cents(payment, pack_id)
        if expected_cents is None or not _stripe_amount_matches(
            verified_session, expected_cents, require_fields=False
        ):
            logger.warning(
                "Stripe webhook rejected: currency or amount_total mismatch | invoice_id=%s pack_id=%s",
                session_id,
                pack_id,
            )
            raise HTTPException(400, "Stripe amount or currency mismatch.")

        credits_to_grant = _pack_credits(pack_id, payment["amount_sats"])
        settlement = await database.claim_and_credit_payment(
            session_id,
            "stripe",
            credits=credits_to_grant,
            expected_user_id=payment["user_id"],
        )
        if settlement is None:
            return {"processed": True, "already_processed": True}

        claimed, credited = settlement
        credits_int = int(credited)
        logger.info(
            "Payment credited | provider=stripe mode=live user_id=%s invoice_id=%s pack_id=%s credits=%d",
            claimed["user_id"],
            session_id,
            pack_id,
            credits_int,
        )
        return {"processed": True, "user_id": claimed["user_id"], "credits": credits_int}

    # ---- PayPal Integration -----------------------------------------------

    @staticmethod
    def _paypal_base_url(settings: Any) -> str:
        mode = getattr(settings, "PAYPAL_MODE", "sandbox").lower()
        return "https://api-m.paypal.com" if mode == "live" else "https://api-m.sandbox.paypal.com"

    async def _get_paypal_token(self, settings: Any) -> str:
        base_url = self._paypal_base_url(settings)
        client_id = (getattr(settings, "PAYPAL_CLIENT_ID", "") or "").strip()
        secret = (getattr(settings, "PAYPAL_SECRET", "") or "").strip()
        cache_key = (base_url, client_id, secret)
        now = time.monotonic()
        if (
            self._paypal_token
            and self._paypal_token_key == cache_key
            and now < self._paypal_token_expires_at
        ):
            return self._paypal_token

        async with self._get_paypal_lock():
            now = time.monotonic()
            if (
                self._paypal_token
                and self._paypal_token_key == cache_key
                and now < self._paypal_token_expires_at
            ):
                return self._paypal_token

            client = await self._get_client()
            token_url = f"{base_url}/v1/oauth2/token"
            headers = {"Accept": "application/json", "Accept-Language": "en_US"}
            auth = (client_id, secret)
            data = {"grant_type": "client_credentials"}

            resp = await client.post(token_url, headers=headers, auth=auth, data=data)
            if resp.status_code != 200:
                logger.warning("PayPal OAuth token request failed (HTTP %s).", resp.status_code)
                raise RuntimeError("Failed to obtain PayPal access token.")
            body = resp.json()
            token = body["access_token"]
            try:
                expires_in = int(body.get("expires_in", 300))
            except (TypeError, ValueError):
                expires_in = 300
            self._paypal_token = token
            self._paypal_token_key = cache_key
            self._paypal_token_expires_at = time.monotonic() + max(0, expires_in - 60)
            return token

    async def _invalidate_paypal_token(self, failed_token: Optional[str] = None) -> None:
        async with self._get_paypal_lock():
            if failed_token is None or self._paypal_token == failed_token:
                self._paypal_token = None
                self._paypal_token_expires_at = 0.0

    async def _paypal_request(
        self,
        method: str,
        path: str,
        settings: Any,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send an authenticated PayPal API request, refreshing token once on HTTP 401."""
        client = await self._get_client()
        base_url = self._paypal_base_url(settings)
        url = f"{base_url}{path}"
        extra_headers = dict(kwargs.pop("headers", {}) or {})

        for attempt in range(2):
            token = await self._get_paypal_token(settings)
            headers = {**extra_headers, "Authorization": f"Bearer {token}"}
            req_fn = getattr(client, method.lower())
            resp = await req_fn(url, headers=headers, **kwargs)
            if resp.status_code == 401 and attempt == 0:
                logger.warning(
                    "PayPal API returned HTTP 401 (%s %s); refreshing cached OAuth token.",
                    method.upper(),
                    path,
                )
                await self._invalidate_paypal_token(token)
                continue
            return resp
        return resp  # pragma: no cover - defensive

    async def create_paypal_order(self, user_id: int, pack_id: str) -> dict[str, Any]:
        """Create a PayPal order for a credit pack."""
        if pack_id not in CREDIT_PACKS:
            raise ValueError(f"Unknown credit pack: {pack_id}")

        settings = self._settings()
        pack = CREDIT_PACKS[pack_id]
        price_usd = pack["price_usd"]
        price_cents = int(round(price_usd * 100))
        base_app_url = getattr(settings, "APP_BASE_URL", "http://localhost:3000").rstrip("/")
        paypal_mode = getattr(settings, "PAYPAL_MODE", "sandbox").lower()

        paypal_client_id = (getattr(settings, "PAYPAL_CLIENT_ID", "") or "").strip()
        paypal_secret = (getattr(settings, "PAYPAL_SECRET", "") or "").strip()
        if not paypal_client_id or not paypal_secret:
            if not self._is_mock_allowed(settings):
                raise HTTPException(503, "Payment provider is not configured.")
            mock_order_id = f"paypal-mock-{uuid.uuid4().hex[:12]}"
            await database.create_payment(
                user_id, mock_order_id, price_cents, provider="paypal", pack_id=pack_id
            )
            logger.info(
                "Payment checkout created | provider=paypal mode=mock user_id=%s invoice_id=%s pack_id=%s",
                user_id,
                mock_order_id,
                pack_id,
            )
            return {
                "order_id": mock_order_id,
                "checkout_url": f"{base_app_url}/?order_id={mock_order_id}&mock_status=success",
                "mode": "mock",
            }

        payload = {
            "intent": "CAPTURE",
            "purchase_units": [
                {
                    "amount": {
                        "currency_code": "USD",
                        "value": f"{price_usd:.2f}",
                    },
                    "description": f"{pack['name']} ({pack['credits']} Credits)",
                }
            ],
            "application_context": {
                "return_url": f"{base_app_url}/?payment=success",
                "cancel_url": f"{base_app_url}/?payment=cancel",
            },
        }

        resp = await self._paypal_request(
            "post",
            "/v2/checkout/orders",
            settings,
            headers={"Content-Type": "application/json"},
            json=payload,
        )
        if resp.status_code != 201:
            err_summary = _extract_provider_error_summary(resp)
            logger.error(
                "PayPal order creation failed (HTTP %s) | user_id=%s pack_id=%s paypal_mode=%s %s",
                resp.status_code,
                user_id,
                pack_id,
                paypal_mode,
                err_summary,
            )
            raise RuntimeError("Failed to create PayPal order.")

        data = resp.json()
        order_id = _validate_id(data.get("id"), "PayPal order_id")
        approve_link = next(link["href"] for link in data["links"] if link["rel"] == "approve")

        await database.create_payment(
            user_id, order_id, price_cents, provider="paypal", pack_id=pack_id
        )
        logger.info(
            "Payment checkout created | provider=paypal mode=live paypal_mode=%s user_id=%s invoice_id=%s pack_id=%s",
            paypal_mode,
            user_id,
            order_id,
            pack_id,
        )
        return {
            "order_id": order_id,
            "checkout_url": approve_link,
            "mode": "live",
        }

    async def capture_paypal_order(self, user_id: int, order_id: str) -> dict[str, Any]:
        """Capture an approved PayPal order and credit the owning user."""
        order_id = _validate_id(order_id, "order_id")
        payment = await database.get_payment_by_invoice(order_id)
        if payment is None:
            logger.warning("PayPal capture rejected: order not found | user_id=%s invoice_id=%s", user_id, order_id)
            raise HTTPException(404, "Order not found.")
        if payment["user_id"] != user_id:
            logger.warning(
                "PayPal capture rejected: ownership mismatch | user_id=%s owner_id=%s invoice_id=%s",
                user_id,
                payment["user_id"],
                order_id,
            )
            raise PermissionError("Order does not belong to current user.")
        if payment.get("provider") not in ("paypal", "unknown"):
            logger.warning(
                "PayPal capture rejected: wrong provider=%s | user_id=%s invoice_id=%s",
                payment.get("provider"),
                user_id,
                order_id,
            )
            raise ValueError("Invalid payment provider for order.")
        if payment["status"] != "pending":
            return {"status": "already_processed", "credits": 0}

        settings = self._settings()
        paypal_client_id = (getattr(settings, "PAYPAL_CLIENT_ID", "") or "").strip()
        paypal_secret = (getattr(settings, "PAYPAL_SECRET", "") or "").strip()

        if not paypal_client_id or not paypal_secret:
            if not self._is_mock_allowed(settings) or not order_id.startswith("paypal-mock-"):
                raise HTTPException(503, "Payment provider is not configured.")
            settlement = await database.claim_and_credit_payment(
                order_id,
                "paypal",
                pack_credits=_PACK_CREDITS_MAP,
                expected_user_id=user_id,
            )
            if settlement is None:
                return {"status": "already_processed", "credits": 0}
            claimed, credited = settlement
            credits_int = int(credited)
            logger.info(
                "Payment credited | provider=paypal mode=mock user_id=%s invoice_id=%s pack_id=%s credits=%d",
                user_id,
                order_id,
                claimed.get("pack_id", ""),
                credits_int,
            )
            return {"status": "success", "credits": credits_int, "mode": "mock"}

        paypal_mode = getattr(settings, "PAYPAL_MODE", "sandbox").lower()
        resp = await self._paypal_request(
            "post",
            f"/v2/checkout/orders/{order_id}/capture",
            settings,
            headers={"Content-Type": "application/json"},
            json={},
        )
        if resp.status_code not in (200, 201):
            err_summary = _extract_provider_error_summary(resp)
            logger.error(
                "PayPal capture failed (HTTP %s) | user_id=%s invoice_id=%s paypal_mode=%s %s",
                resp.status_code,
                user_id,
                order_id,
                paypal_mode,
                err_summary,
            )
            raise RuntimeError("Failed to capture PayPal order.")

        data = resp.json()
        if data.get("status") == "COMPLETED":
            settlement = await database.claim_and_credit_payment(
                order_id,
                "paypal",
                pack_credits=_PACK_CREDITS_MAP,
                expected_user_id=user_id,
            )
            if settlement is None:
                return {"status": "already_processed", "credits": 0}
            claimed, credited = settlement
            credits_int = int(credited)
            logger.info(
                "Payment credited | provider=paypal mode=live user_id=%s invoice_id=%s pack_id=%s credits=%d",
                user_id,
                order_id,
                claimed.get("pack_id", ""),
                credits_int,
            )
            return {"status": "success", "credits": credits_int, "mode": "live"}

        logger.warning(
            "PayPal capture returned non-completed status=%s | user_id=%s invoice_id=%s",
            data.get("status"),
            user_id,
            order_id,
        )
        return {"status": "failed", "detail": data.get("status")}

    # ---- BTCPay Server Integration (Crypto) --------------------------------

    async def create_btcpay_invoice(
        self,
        user_id: int,
        pack_id: str,
    ) -> dict[str, Any]:
        """Create a BTCPay invoice for a credit pack."""
        if pack_id not in CREDIT_PACKS:
            raise ValueError(f"Unknown credit pack: {pack_id}")

        settings = self._settings()
        pack = CREDIT_PACKS[pack_id]
        price_usd = pack["price_usd"]
        price_cents = int(round(price_usd * 100))
        base_app_url = getattr(settings, "APP_BASE_URL", "http://localhost:3000").rstrip("/")

        btcpay_url = (getattr(settings, "BTCPAY_URL", "") or "").strip().rstrip("/")
        btcpay_api_key = (getattr(settings, "BTCPAY_API_KEY", "") or "").strip()
        btcpay_store_id = (getattr(settings, "BTCPAY_STORE_ID", "") or "").strip()
        btcpay_webhook_secret = (getattr(settings, "BTCPAY_WEBHOOK_SECRET", "") or "").strip()
        if (
            not btcpay_url
            or not btcpay_api_key
            or not btcpay_store_id
            or not btcpay_webhook_secret
        ):
            if not self._is_mock_allowed(settings):
                raise HTTPException(503, "Payment provider is not configured.")
            mock_invoice_id = f"btcpay-mock-{uuid.uuid4().hex[:12]}"
            await database.create_payment(
                user_id, mock_invoice_id, price_cents, provider="btcpay", pack_id=pack_id
            )
            logger.info(
                "Payment invoice created | provider=btcpay mode=mock user_id=%s invoice_id=%s pack_id=%s",
                user_id,
                mock_invoice_id,
                pack_id,
            )
            return {
                "invoice_id": mock_invoice_id,
                "payment_url": f"{base_app_url}/?invoice_id={mock_invoice_id}&mock_status=success",
                "mode": "mock",
            }

        client = await self._get_client()
        btcpay_invoice_url = f"{btcpay_url}/api/v1/stores/{btcpay_store_id}/invoices"
        headers = {
            "Authorization": f"token {btcpay_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "amount": price_usd,
            "currency": "USD",
            "metadata": {
                "userId": str(user_id),
                "pack": pack_id,
            },
            "checkout": {
                "redirectURL": f"{base_app_url}/?payment=success",
            },
        }

        resp = await client.post(btcpay_invoice_url, headers=headers, json=payload)
        if resp.status_code != 200:
            err_summary = _extract_provider_error_summary(resp)
            logger.error(
                "BTCPay Invoice creation failed (HTTP %s) | user_id=%s pack_id=%s %s",
                resp.status_code,
                user_id,
                pack_id,
                err_summary,
            )
            raise RuntimeError("Failed to create BTCPay invoice.")

        data = resp.json()
        invoice_id = _validate_id(data.get("id"), "BTCPay invoice_id")
        payment_url = data["checkoutLink"]

        await database.create_payment(
            user_id, invoice_id, price_cents, provider="btcpay", pack_id=pack_id
        )
        logger.info(
            "Payment invoice created | provider=btcpay mode=live user_id=%s invoice_id=%s pack_id=%s",
            user_id,
            invoice_id,
            pack_id,
        )
        return {
            "invoice_id": invoice_id,
            "payment_url": payment_url,
            "mode": "live",
        }

    def _schedule_simulated_swap_log(self, btc_amount: float) -> None:
        """Schedule optional simulated swap rate lookup off the webhook response path."""
        if btc_amount <= 0 or len(self._swap_tasks) >= _MAX_BG_SWAP_TASKS:
            return

        async def _run() -> None:
            try:
                await swap_crypto_to_stablecoin(btc_amount, "BTC", "USDC")
            except Exception:
                logger.debug("Optional simulated crypto swap logging skipped.", exc_info=True)

        task = asyncio.create_task(_run())
        self._swap_tasks.add(task)
        task.add_done_callback(self._swap_tasks.discard)

    async def handle_btcpay_webhook(self, payload_str: str, signature: str) -> dict[str, Any]:
        """Verify BTCPay webhook signature (fail-closed) and atomically credit user."""
        settings = self._settings()
        secret = (getattr(settings, "BTCPAY_WEBHOOK_SECRET", "") or "").strip()
        if not secret:
            logger.warning("BTCPay webhook rejected: webhook verification not configured.")
            raise HTTPException(401, "BTCPay webhook verification is not configured.")

        if not signature or not signature.lower().startswith("sha256="):
            logger.warning("BTCPay webhook rejected: missing or malformed BTCPay-Sig header.")
            raise HTTPException(401, "Missing or malformed BTCPay-Sig header.")

        sig_hex = signature.split("=", 1)[1].strip().lower()
        expected = hmac.new(
            secret.encode("utf-8"),
            payload_str.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not sig_hex or not hmac.compare_digest(expected, sig_hex):
            logger.warning("BTCPay webhook rejected: signature mismatch.")
            raise HTTPException(401, "Invalid BTCPay webhook signature.")

        try:
            payload = json.loads(payload_str)
        except json.JSONDecodeError as exc:
            logger.warning("BTCPay webhook rejected: invalid JSON payload.")
            raise HTTPException(400, "Invalid JSON payload.") from exc

        if not isinstance(payload, dict):
            logger.warning("BTCPay webhook rejected: payload is not a JSON object.")
            raise HTTPException(400, "Invalid BTCPay webhook payload.")

        raw_event_type = payload.get("type", "")
        event_type = raw_event_type if isinstance(raw_event_type, str) else ""
        invoice_data = payload.get("invoice") if isinstance(payload.get("invoice"), dict) else {}
        raw_invoice_id = invoice_data.get("id") or payload.get("invoiceId")
        if event_type in {"InvoiceExpired", "InvoiceInvalid", "InvoicePaymentFailed"}:
            try:
                invoice_id = _validate_id(raw_invoice_id, "invoice_id")
            except ValueError as exc:
                logger.warning("BTCPay failure webhook rejected: invalid invoice_id format.")
                raise HTTPException(400, str(exc)) from exc
            failure_status = "expired" if event_type == "InvoiceExpired" else "failed"
            marked_failed = await database.fail_payment(
                invoice_id, "btcpay", status=failure_status
            )
            local_payment = await database.get_payment_by_invoice(invoice_id)
            log_failure = logger.info if event_type == "InvoiceExpired" else logger.warning
            log_failure(
                "BTCPay invoice failure event | event_type=%s invoice_id=%s delivery_id=%s record_found=%s user_id=%s pack_id=%s marked=%s local_status=%s",
                sanitize_log_value(event_type, 64),
                sanitize_log_value(invoice_id, 128),
                sanitize_log_value(payload.get("deliveryId") or payload.get("id"), 128),
                local_payment is not None,
                local_payment.get("user_id") if local_payment else None,
                local_payment.get("pack_id") if local_payment else None,
                marked_failed,
                local_payment.get("status") if local_payment else "not_found",
            )
            return {"processed": True, "message": "Invoice failure recorded"}
        if event_type not in {"InvoiceSettled", "InvoiceCompleted"}:
            logger.info(
                "BTCPay webhook ignored event type | event_type=%s delivery_id=%s",
                sanitize_log_value(event_type, 64),
                sanitize_log_value(payload.get("deliveryId") or payload.get("id"), 128),
            )
            return {"processed": True, "message": "Ignored or already processed"}

        try:
            invoice_id = _validate_id(raw_invoice_id, "invoice_id")
        except ValueError as exc:
            logger.warning("BTCPay webhook rejected: invalid invoice_id format.")
            raise HTTPException(400, str(exc)) from exc

        # Atomically claim and credit in a single SQLite transaction before any external call.
        settlement = await database.claim_and_credit_payment(
            invoice_id,
            "btcpay",
            pack_credits=_PACK_CREDITS_MAP,
        )
        if settlement is None:
            existing = await database.get_payment_by_invoice(invoice_id)
            if existing is None:
                logger.warning(
                    "BTCPay webhook ignored: payment record not found | invoice_id=%s",
                    invoice_id,
                )
            elif existing.get("provider") not in ("btcpay", "unknown"):
                logger.warning(
                    "BTCPay webhook ignored: provider mismatch (provider=%s) | invoice_id=%s",
                    existing.get("provider"),
                    invoice_id,
                )
            else:
                logger.info(
                    "BTCPay webhook duplicate/already settled (status=%s) | invoice_id=%s",
                    existing.get("status"),
                    invoice_id,
                )
            return {"processed": True, "message": "Ignored or already processed"}

        claimed, credited = settlement
        credits_int = int(credited)
        logger.info(
            "Payment credited | provider=btcpay mode=live user_id=%s invoice_id=%s pack_id=%s credits=%d",
            claimed["user_id"],
            invoice_id,
            claimed.get("pack_id", ""),
            credits_int,
        )

        try:
            btc_amount = float(invoice_data.get("amount", 0.0) or 0.0)
        except (TypeError, ValueError):
            btc_amount = 0.0
        self._schedule_simulated_swap_log(btc_amount)

        return {"processed": True, "user_id": claimed["user_id"], "credits": credits_int}

    # ---- Development mock settlement --------------------------------------

    async def settle_mock_invoice(self, user_id: int, invoice_id: str) -> dict[str, Any]:
        """Atomically settle an owned development mock invoice when enabled."""
        settings = self._settings()
        if not self._is_mock_allowed(settings):
            logger.warning("Mock payment settle rejected: mock payments disabled | user_id=%s", user_id)
            raise HTTPException(403, "Mock payments are disabled.")

        invoice_id = _validate_id(invoice_id, "invoice_id")
        if not invoice_id.startswith(("stripe-mock-", "paypal-mock-", "btcpay-mock-")):
            logger.warning(
                "Mock payment settle rejected: non-mock invoice | user_id=%s invoice_id=%s",
                user_id,
                invoice_id,
            )
            raise HTTPException(400, "Invoice is not a mock invoice.")

        payment = await database.get_payment_by_invoice(invoice_id)
        if payment is None or payment["user_id"] != user_id:
            logger.warning(
                "Mock payment settle rejected: not found or ownership mismatch | user_id=%s invoice_id=%s",
                user_id,
                invoice_id,
            )
            raise HTTPException(404, "Invoice not found.")

        provider = payment.get("provider")
        if not provider or provider == "unknown":
            provider = invoice_id.split("-", 1)[0]

        settlement = await database.claim_and_credit_payment(
            invoice_id,
            provider,
            pack_credits=_PACK_CREDITS_MAP,
            expected_user_id=user_id,
        )
        if settlement is None:
            raise HTTPException(409, "Invoice has already been settled.")

        claimed, credited = settlement
        credits_int = int(credited)
        logger.info(
            "Payment credited | provider=%s mode=mock user_id=%s invoice_id=%s pack_id=%s credits=%d",
            provider,
            user_id,
            invoice_id,
            claimed.get("pack_id", ""),
            credits_int,
        )
        return {"status": "paid", "credits": credits_int, "mode": "mock"}

    # ---- Invoice inspection & live reconciliation (read-only for mocks) ---

    def _should_skip_reconcile(self, invoice_id: str) -> bool:
        cooldown = _INVOICE_RECONCILE_COOLDOWN_SECONDS
        if cooldown <= 0:
            return False
        last = self._reconcile_last_poll.get(invoice_id)
        return last is not None and (time.monotonic() - last) < cooldown

    def _mark_reconcile_polled(self, invoice_id: str) -> None:
        now = time.monotonic()
        if invoice_id in self._reconcile_last_poll:
            self._reconcile_last_poll.pop(invoice_id, None)
        elif len(self._reconcile_last_poll) >= _MAX_RECONCILE_COOLDOWN_KEYS:
            cutoff = now - max(0.0, _INVOICE_RECONCILE_COOLDOWN_SECONDS)
            stale = [k for k, ts in self._reconcile_last_poll.items() if ts <= cutoff]
            for k in stale:
                self._reconcile_last_poll.pop(k, None)
            while len(self._reconcile_last_poll) >= _MAX_RECONCILE_COOLDOWN_KEYS:
                self._reconcile_last_poll.pop(next(iter(self._reconcile_last_poll)), None)
        self._reconcile_last_poll[invoice_id] = now

    @staticmethod
    async def _refreshed_invoice_status(
        invoice_id: str, fallback_payment: dict[str, Any]
    ) -> dict[str, Any]:
        refreshed = await database.get_payment_by_invoice(invoice_id)
        row = refreshed if refreshed is not None else fallback_payment
        return {"status": row["status"], "amount_sats": row["amount_sats"]}

    async def _reconcile_stripe_invoice(
        self,
        invoice_id: str,
        payment: dict[str, Any],
        settings: Any,
    ) -> dict[str, Any]:
        stripe_secret_key = (getattr(settings, "STRIPE_SECRET_KEY", "") or "").strip()
        if not stripe_secret_key or self._should_skip_reconcile(invoice_id):
            return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

        self._mark_reconcile_polled(invoice_id)
        try:
            client = await self._get_client()
            stripe_url = f"https://api.stripe.com/v1/checkout/sessions/{invoice_id}"
            headers = {"Authorization": f"Bearer {stripe_secret_key}"}
            resp = await asyncio.wait_for(
                client.get(stripe_url, headers=headers),
                timeout=_INVOICE_RECONCILE_TIMEOUT_SECONDS,
            )
            if resp.status_code != 200:
                logger.warning(
                    "Stripe session status poll returned HTTP %s | invoice_id=%s %s",
                    resp.status_code,
                    invoice_id,
                    _extract_provider_error_summary(resp),
                )
                return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

            session_data = resp.json()
            if not isinstance(session_data, dict):
                logger.warning("Stripe session poll returned non-object payload | invoice_id=%s", invoice_id)
                return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

            remote_id = session_data.get("id")
            if remote_id is not None and str(remote_id) != invoice_id:
                logger.warning("Stripe session poll rejected: session id mismatch | invoice_id=%s", invoice_id)
                return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

            payment_status = str(session_data.get("payment_status") or "").strip().lower()
            session_status = str(session_data.get("status") or "").strip().lower()

            if payment_status == "paid":
                client_ref = str(session_data.get("client_reference_id") or "")
                if client_ref != str(payment["user_id"]):
                    logger.warning(
                        "Stripe reconcile rejected: client_reference_id mismatch | invoice_id=%s expected_user_id=%s",
                        invoice_id,
                        payment["user_id"],
                    )
                    return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

                metadata = session_data.get("metadata")
                if metadata is not None and not isinstance(metadata, dict):
                    logger.warning(
                        "Stripe reconcile rejected: malformed metadata | invoice_id=%s",
                        invoice_id,
                    )
                    return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

                remote_pack = metadata.get("pack") if isinstance(metadata, dict) else None
                pack_id = _resolve_expected_pack(payment, remote_pack)
                if pack_id is None:
                    logger.warning(
                        "Stripe reconcile rejected: unknown or mismatched credit pack | invoice_id=%s",
                        invoice_id,
                    )
                    return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

                expected_cents = _expected_pack_cents(payment, pack_id)
                if expected_cents is None or not _stripe_amount_matches(
                    session_data, expected_cents, require_fields=True
                ):
                    logger.warning(
                        "Stripe reconcile rejected: currency or amount_total mismatch | invoice_id=%s pack_id=%s",
                        invoice_id,
                        pack_id,
                    )
                    return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

                credits_to_grant = _pack_credits(pack_id, payment["amount_sats"])
                settlement = await database.claim_and_credit_payment(
                    invoice_id,
                    "stripe",
                    credits=credits_to_grant,
                    expected_user_id=payment["user_id"],
                )
                if settlement is not None:
                    claimed, credited = settlement
                    logger.info(
                        "Payment credited | provider=stripe mode=live source=reconcile user_id=%s invoice_id=%s pack_id=%s credits=%d",
                        claimed["user_id"],
                        invoice_id,
                        pack_id,
                        int(credited),
                    )
                    return {"status": claimed["status"], "amount_sats": claimed["amount_sats"]}
                return await self._refreshed_invoice_status(invoice_id, payment)

            if session_status == "expired":
                raw_client_ref = session_data.get("client_reference_id")
                if (
                    raw_client_ref is not None
                    and str(raw_client_ref) != ""
                    and str(raw_client_ref) != str(payment["user_id"])
                ):
                    logger.warning(
                        "Stripe expire reconcile rejected: client_reference_id mismatch | invoice_id=%s expected_user_id=%s",
                        invoice_id,
                        payment["user_id"],
                    )
                    return {"status": payment["status"], "amount_sats": payment["amount_sats"]}
                await database.fail_payment(invoice_id, "stripe", status="expired")
                return await self._refreshed_invoice_status(invoice_id, payment)
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                "Stripe session status poll timed out | invoice_id=%s timeout=%.1fs",
                invoice_id,
                _INVOICE_RECONCILE_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.exception("Failed to poll Stripe session status | invoice_id=%s", invoice_id)

        return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

    async def _reconcile_btcpay_invoice(
        self,
        invoice_id: str,
        payment: dict[str, Any],
        settings: Any,
    ) -> dict[str, Any]:
        btcpay_url = (getattr(settings, "BTCPAY_URL", "") or "").strip().rstrip("/")
        btcpay_api_key = (getattr(settings, "BTCPAY_API_KEY", "") or "").strip()
        btcpay_store_id = (getattr(settings, "BTCPAY_STORE_ID", "") or "").strip()
        if (
            not btcpay_url
            or not btcpay_api_key
            or not btcpay_store_id
            or self._should_skip_reconcile(invoice_id)
        ):
            return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

        self._mark_reconcile_polled(invoice_id)
        try:
            client = await self._get_client()
            inv_url = f"{btcpay_url}/api/v1/stores/{btcpay_store_id}/invoices/{invoice_id}"
            headers = {"Authorization": f"token {btcpay_api_key}"}
            resp = await asyncio.wait_for(
                client.get(inv_url, headers=headers),
                timeout=_INVOICE_RECONCILE_TIMEOUT_SECONDS,
            )
            if resp.status_code != 200:
                logger.warning(
                    "BTCPay invoice status poll returned HTTP %s | invoice_id=%s %s",
                    resp.status_code,
                    invoice_id,
                    _extract_provider_error_summary(resp),
                )
                return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

            inv_data = resp.json()
            if not isinstance(inv_data, dict):
                logger.warning("BTCPay invoice poll returned non-object payload | invoice_id=%s", invoice_id)
                return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

            remote_id = inv_data.get("id")
            if remote_id is not None and str(remote_id) != invoice_id:
                logger.warning("BTCPay invoice poll rejected: invoice id mismatch | invoice_id=%s", invoice_id)
                return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

            btcpay_status = str(inv_data.get("status") or "").strip().lower()
            metadata = inv_data.get("metadata")

            if btcpay_status in {"settled", "complete", "completed"}:
                if not isinstance(metadata, dict) or str(metadata.get("userId") or "") != str(payment["user_id"]):
                    logger.warning(
                        "BTCPay reconcile rejected: metadata.userId mismatch | invoice_id=%s expected_user_id=%s",
                        invoice_id,
                        payment["user_id"],
                    )
                    return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

                pack_id = _resolve_expected_pack(payment, metadata.get("pack"))
                if pack_id is None:
                    logger.warning(
                        "BTCPay reconcile rejected: unknown or mismatched credit pack | invoice_id=%s",
                        invoice_id,
                    )
                    return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

                expected_cents = _expected_pack_cents(payment, pack_id)
                if expected_cents is None or not _btcpay_amount_matches(inv_data, expected_cents):
                    logger.warning(
                        "BTCPay reconcile rejected: currency or amount mismatch | invoice_id=%s pack_id=%s",
                        invoice_id,
                        pack_id,
                    )
                    return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

                credits_to_grant = _pack_credits(pack_id, payment["amount_sats"])
                settlement = await database.claim_and_credit_payment(
                    invoice_id,
                    "btcpay",
                    credits=credits_to_grant,
                    expected_user_id=payment["user_id"],
                )
                if settlement is not None:
                    claimed, credited = settlement
                    logger.info(
                        "Payment credited | provider=btcpay mode=live source=reconcile user_id=%s invoice_id=%s pack_id=%s credits=%d",
                        claimed["user_id"],
                        invoice_id,
                        pack_id,
                        int(credited),
                    )
                    return {"status": claimed["status"], "amount_sats": claimed["amount_sats"]}
                return await self._refreshed_invoice_status(invoice_id, payment)

            if btcpay_status in {"expired", "invalid"}:
                if isinstance(metadata, dict):
                    raw_uid = metadata.get("userId")
                    if (
                        raw_uid is not None
                        and str(raw_uid) != ""
                        and str(raw_uid) != str(payment["user_id"])
                    ):
                        logger.warning(
                            "BTCPay failure reconcile rejected: metadata.userId mismatch | invoice_id=%s expected_user_id=%s",
                            invoice_id,
                            payment["user_id"],
                        )
                        return {"status": payment["status"], "amount_sats": payment["amount_sats"]}
                failure_status = "expired" if btcpay_status == "expired" else "failed"
                await database.fail_payment(invoice_id, "btcpay", status=failure_status)
                return await self._refreshed_invoice_status(invoice_id, payment)
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                "BTCPay invoice status poll timed out | invoice_id=%s timeout=%.1fs",
                invoice_id,
                _INVOICE_RECONCILE_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.exception("Failed to poll BTCPay invoice status | invoice_id=%s", invoice_id)

        return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

    async def check_invoice(
        self,
        invoice_id: str,
        *,
        expected_user_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Check status of an invoice with live provider read-through (read-only for mocks)."""
        invoice_id = _validate_id(invoice_id, "invoice_id")
        payment = await database.get_payment_by_invoice(invoice_id)
        if not payment or (
            expected_user_id is not None and payment["user_id"] != expected_user_id
        ):
            if expected_user_id is not None:
                logger.warning(
                    "Invoice status rejected: not found or ownership mismatch | user_id=%s invoice_id=%s",
                    expected_user_id,
                    invoice_id,
                )
                raise HTTPException(404, "Invoice not found.")
            return {"status": "not_found"}

        if payment["status"] != "pending" or invoice_id.startswith(_MOCK_INVOICE_PREFIXES):
            return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

        settings = self._settings()
        provider = payment.get("provider") or "unknown"

        if provider == "stripe" or (provider == "unknown" and invoice_id.startswith("cs_")):
            return await self._reconcile_stripe_invoice(invoice_id, payment, settings)

        if provider == "btcpay":
            return await self._reconcile_btcpay_invoice(invoice_id, payment, settings)

        paypal_client_id = (getattr(settings, "PAYPAL_CLIENT_ID", "") or "").strip()
        paypal_secret = (getattr(settings, "PAYPAL_SECRET", "") or "").strip()

        if (
            provider in ("paypal", "unknown")
            and paypal_client_id
            and paypal_secret
            and not self._should_skip_reconcile(invoice_id)
        ):
            self._mark_reconcile_polled(invoice_id)
            try:
                resp = await asyncio.wait_for(
                    self._paypal_request(
                        "get",
                        f"/v2/checkout/orders/{invoice_id}",
                        settings,
                    ),
                    timeout=_INVOICE_RECONCILE_TIMEOUT_SECONDS,
                )
                if resp.status_code == 200:
                    order_data = resp.json()
                    paypal_status = order_data.get("status") if isinstance(order_data, dict) else None
                    if paypal_status == "APPROVED":
                        capture_result = await asyncio.wait_for(
                            self.capture_paypal_order(payment["user_id"], invoice_id),
                            timeout=_INVOICE_RECONCILE_TIMEOUT_SECONDS,
                        )
                        if capture_result.get("status") == "success":
                            return {"status": "paid", "amount_sats": payment["amount_sats"]}
                        if capture_result.get("status") == "already_processed":
                            return await self._refreshed_invoice_status(invoice_id, payment)
                    elif paypal_status == "COMPLETED":
                        settlement = await database.claim_and_credit_payment(
                            invoice_id,
                            "paypal",
                            pack_credits=_PACK_CREDITS_MAP,
                            expected_user_id=payment["user_id"],
                        )
                        if settlement is not None:
                            claimed, credited = settlement
                            logger.info(
                                "Payment credited | provider=paypal mode=live source=reconcile user_id=%s invoice_id=%s pack_id=%s credits=%d",
                                claimed["user_id"],
                                invoice_id,
                                claimed.get("pack_id", ""),
                                int(credited),
                            )
                            return {"status": claimed["status"], "amount_sats": claimed["amount_sats"]}
                        return await self._refreshed_invoice_status(invoice_id, payment)
                else:
                    logger.warning(
                        "PayPal order status poll returned HTTP %s | invoice_id=%s paypal_mode=%s %s",
                        resp.status_code,
                        invoice_id,
                        getattr(settings, "PAYPAL_MODE", "sandbox").lower(),
                        _extract_provider_error_summary(resp),
                    )
            except (asyncio.TimeoutError, TimeoutError):
                logger.warning(
                    "PayPal order status poll timed out | invoice_id=%s timeout=%.1fs",
                    invoice_id,
                    _INVOICE_RECONCILE_TIMEOUT_SECONDS,
                )
            except Exception:
                logger.exception("Failed to poll PayPal order status | invoice_id=%s", invoice_id)

        return {"status": payment["status"], "amount_sats": payment["amount_sats"]}

    async def get_usage_history(self, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
        return await database.get_usage_history(user_id, limit)

    async def get_payment_history(self, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
        return await database.get_payment_history(user_id, limit)


_payment_service: Optional[PaymentService] = None


def get_payment_service() -> PaymentService:
    global _payment_service
    if _payment_service is None:
        _payment_service = PaymentService()
    return _payment_service


async def close_payment_service() -> None:
    """Close and reset the singleton PaymentService if instantiated."""
    global _payment_service
    if _payment_service is not None:
        await _payment_service.close()
        _payment_service = None


def reset_payment_service() -> None:
    """Clear the module-level PaymentService singleton and rate limits (primarily for tests)."""
    global _payment_service
    _payment_service = None
    _payment_rate_limiter.reset()
