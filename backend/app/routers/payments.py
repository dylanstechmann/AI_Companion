"""Payments, credit packs, and billing endpoints."""

from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Depends, HTTPException, Request

from app import config
from app.auth import require_auth
from app.http_utils import read_bounded_body
from app.payments import CREDIT_PACKS, get_payment_rate_limiter, get_payment_service
from app.schemas import (
    BTCPayInvoiceResponse,
    BalanceResponse,
    CheckoutRequest,
    CreditPacksResponse,
    InvoiceStatusResponse,
    MockSettleRequest,
    MockSettleResponse,
    PayPalCaptureRequest,
    PayPalCaptureResponse,
    PayPalOrderResponse,
    PaymentHistoryResponse,
    StripeCheckoutResponse,
    UsageHistoryResponse,
    WebhookResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Payments"])

_SAFE_INVOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MAX_WEBHOOK_BODY_BYTES = 262_144  # 256 KiB
_INVOICE_STATUS_BUCKET = "payments_invoice_status"
_INVOICE_STATUS_MAX_ATTEMPTS = 30
_INVOICE_STATUS_WINDOW_SECONDS = 60


def reset_payment_rate_limits() -> None:
    """Clear per-user payment invoice status rate limit state (primarily for tests)."""
    get_payment_rate_limiter().reset_bucket(_INVOICE_STATUS_BUCKET)


def _reject_unsupported_redirect_url(body: CheckoutRequest) -> None:
    if "redirect_url" not in body.model_fields_set:
        return
    # Read from __dict__ so inspecting the deprecated field does not emit a
    # Pydantic DeprecationWarning on every checkout request.
    raw_redirect = body.__dict__.get("redirect_url")
    if raw_redirect is not None and raw_redirect != "":
        raise HTTPException(
            400,
            "redirect_url is not supported. Checkout returns to APP_BASE_URL; configure that value instead.",
        )


@router.get("/api/payments/credit-packs", response_model=CreditPacksResponse)
async def get_credit_packs() -> CreditPacksResponse:
    """List available credit packs."""
    return CreditPacksResponse(packs=CREDIT_PACKS)


@router.get("/api/payments/balance", response_model=BalanceResponse)
async def get_balance(user: dict = Depends(require_auth)) -> BalanceResponse:
    """Get user's credit balance."""
    ps = get_payment_service()
    balance = float(await ps.get_user_balance(user["id"]))
    rounded_bal = int(round(balance))
    return BalanceResponse(
        balance_sats=rounded_bal,
        credits=rounded_bal,
        credits_exact=round(balance, 2),
    )


@router.post("/api/payments/stripe/checkout", response_model=StripeCheckoutResponse)
async def create_stripe_checkout(
    body: CheckoutRequest,
    user: dict = Depends(require_auth),
) -> StripeCheckoutResponse:
    """Create a Stripe Checkout session for a credit pack."""
    _reject_unsupported_redirect_url(body)
    ps = get_payment_service()
    try:
        res = await ps.create_stripe_checkout(user["id"], body.pack_id)
        return StripeCheckoutResponse(**res)
    except HTTPException:
        raise
    except ValueError as val_err:
        raise HTTPException(400, str(val_err)) from val_err
    except RuntimeError as rt_err:
        raise HTTPException(503, str(rt_err)) from rt_err
    except Exception as exc:
        logger.exception("Stripe checkout creation failed | user_id=%s", user.get("id"))
        raise HTTPException(500, "Failed to create checkout session.") from exc


@router.post("/api/payments/stripe/webhook", response_model=WebhookResponse)
async def stripe_webhook(request: Request) -> WebhookResponse:
    """Stripe webhook handler."""
    settings = config.get_settings()
    if not settings.STRIPE_SECRET_KEY.strip() or not settings.STRIPE_WEBHOOK_SECRET.strip():
        logger.warning("Stripe webhook rejected at route: verification secrets not configured.")
        raise HTTPException(401, "Stripe webhook verification is not configured.")

    signature = request.headers.get("Stripe-Signature", "")
    if not signature:
        logger.warning("Stripe webhook rejected at route: missing Stripe-Signature header.")
        raise HTTPException(401, "Missing Stripe-Signature header.")

    raw_body = await read_bounded_body(
        request, _MAX_WEBHOOK_BODY_BYTES, too_large_detail="Webhook payload too large."
    )
    ps = get_payment_service()
    res = await ps.handle_stripe_webhook(raw_body.decode("utf-8", errors="replace"), signature)
    return WebhookResponse(**res)


@router.post("/api/payments/paypal/create-order", response_model=PayPalOrderResponse)
async def create_paypal_order(
    body: CheckoutRequest,
    user: dict = Depends(require_auth),
) -> PayPalOrderResponse:
    """Create a PayPal order for a credit pack."""
    _reject_unsupported_redirect_url(body)
    ps = get_payment_service()
    try:
        res = await ps.create_paypal_order(user["id"], body.pack_id)
        return PayPalOrderResponse(**res)
    except HTTPException:
        raise
    except ValueError as val_err:
        raise HTTPException(400, str(val_err)) from val_err
    except RuntimeError as rt_err:
        raise HTTPException(503, str(rt_err)) from rt_err
    except Exception as exc:
        logger.exception("PayPal order creation failed | user_id=%s", user.get("id"))
        raise HTTPException(500, "Failed to create PayPal order.") from exc


@router.post("/api/payments/paypal/capture-order", response_model=PayPalCaptureResponse)
async def capture_paypal_order(
    body: PayPalCaptureRequest,
    user: dict = Depends(require_auth),
) -> PayPalCaptureResponse:
    """Capture a PayPal order after user approval."""
    ps = get_payment_service()
    try:
        res = await ps.capture_paypal_order(user["id"], body.order_id)
        return PayPalCaptureResponse(**res)
    except HTTPException:
        raise
    except ValueError as val_err:
        raise HTTPException(400, str(val_err)) from val_err
    except PermissionError as perm_err:
        raise HTTPException(403, str(perm_err)) from perm_err
    except RuntimeError as rt_err:
        raise HTTPException(503, str(rt_err)) from rt_err
    except Exception as exc:
        logger.exception("PayPal capture failed | user_id=%s", user.get("id"))
        raise HTTPException(500, "Failed to capture PayPal order.") from exc


@router.post("/api/payments/btcpay/invoice", response_model=BTCPayInvoiceResponse)
async def create_btcpay_invoice(
    body: CheckoutRequest,
    user: dict = Depends(require_auth),
) -> BTCPayInvoiceResponse:
    """Create a BTCPay Server invoice for a credit pack."""
    _reject_unsupported_redirect_url(body)
    ps = get_payment_service()
    try:
        res = await ps.create_btcpay_invoice(user["id"], body.pack_id)
        return BTCPayInvoiceResponse(**res)
    except HTTPException:
        raise
    except ValueError as val_err:
        raise HTTPException(400, str(val_err)) from val_err
    except RuntimeError as rt_err:
        raise HTTPException(503, str(rt_err)) from rt_err
    except Exception as exc:
        logger.exception("BTCPay invoice creation failed | user_id=%s", user.get("id"))
        raise HTTPException(500, "Failed to create BTCPay invoice.") from exc


@router.post("/api/payments/btcpay/webhook", response_model=WebhookResponse)
async def btcpay_webhook(request: Request) -> WebhookResponse:
    """BTCPay Server webhook handler."""
    settings = config.get_settings()
    if not settings.BTCPAY_WEBHOOK_SECRET.strip():
        logger.warning("BTCPay webhook rejected at route: webhook secret not configured.")
        raise HTTPException(401, "BTCPay webhook verification is not configured.")

    signature = request.headers.get("BTCPay-Sig", "")
    if not signature or not signature.lower().startswith("sha256="):
        logger.warning("BTCPay webhook rejected at route: missing or malformed BTCPay-Sig header.")
        raise HTTPException(401, "Missing or malformed BTCPay-Sig header.")

    raw_body = await read_bounded_body(
        request, _MAX_WEBHOOK_BODY_BYTES, too_large_detail="Webhook payload too large."
    )
    ps = get_payment_service()
    res = await ps.handle_btcpay_webhook(raw_body.decode("utf-8", errors="replace"), signature)
    return WebhookResponse(**res)


@router.post("/api/payments/webhook", response_model=WebhookResponse)
async def btcpay_webhook_compat(request: Request) -> WebhookResponse:
    """BTCPay Server webhook compatibility wrapper."""
    return await btcpay_webhook(request)


@router.post("/api/payments/mock/settle", response_model=MockSettleResponse)
async def settle_mock_payment(
    body: MockSettleRequest,
    user: dict = Depends(require_auth),
) -> MockSettleResponse:
    """Explicitly settle a development mock invoice when ALLOW_MOCK_PAYMENTS is enabled."""
    ps = get_payment_service()
    res = await ps.settle_mock_invoice(user["id"], body.invoice_id)
    return MockSettleResponse(**res)


@router.get("/api/payments/invoice/{invoice_id}", response_model=InvoiceStatusResponse)
async def check_invoice_status(
    invoice_id: str,
    user: dict = Depends(require_auth),
) -> InvoiceStatusResponse:
    """Check status of an invoice owned by the current user."""
    if not _SAFE_INVOICE_ID_RE.match(invoice_id):
        raise HTTPException(400, "Invalid invoice ID format.")

    get_payment_rate_limiter().check(
        _INVOICE_STATUS_BUCKET,
        f"user:{user['id']}",
        _INVOICE_STATUS_MAX_ATTEMPTS,
        _INVOICE_STATUS_WINDOW_SECONDS,
        "invoice status check",
    )

    ps = get_payment_service()
    result = await ps.check_invoice(invoice_id, expected_user_id=user["id"])
    return InvoiceStatusResponse(**result)


@router.get("/api/payments/history", response_model=PaymentHistoryResponse)
async def payment_history(user: dict = Depends(require_auth)) -> PaymentHistoryResponse:
    """Get payment history for the current user."""
    ps = get_payment_service()
    return PaymentHistoryResponse(history=await ps.get_payment_history(user["id"]))


@router.get("/api/payments/usage", response_model=UsageHistoryResponse)
async def usage_history(user: dict = Depends(require_auth)) -> UsageHistoryResponse:
    """Get usage history for the current user."""
    ps = get_payment_service()
    return UsageHistoryResponse(usage=await ps.get_usage_history(user["id"]))
