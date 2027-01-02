from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import crypto_swap, database, payments
from tests.helpers import AppRouteTestCase

TEST_SECRET = "payments-test-secret-" * 3


def _stripe_sig(payload_str: str, secret: str, ts: int | None = None) -> str:
    timestamp = ts if ts is not None else int(time.time())
    signed = f"{timestamp}.{payload_str}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def _btcpay_sig(payload_str: str, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), payload_str.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class PaymentsHardeningTests(AppRouteTestCase):
    TEST_SECRET = TEST_SECRET

    def test_unconfigured_providers_fail_closed_with_503_unless_dev_mocks_enabled(self):
        tokens = self.register("buyer@example.test", "strong-password", "Buyer")
        headers = self.headers(tokens)

        for path in (
            "/api/payments/stripe/checkout",
            "/api/payments/paypal/create-order",
            "/api/payments/btcpay/invoice",
        ):
            res = self.client.post(
                path,
                headers=headers,
                json={"pack_id": "plus"},
            )
            self.assertEqual(res.status_code, 503, f"{path}: {res.text}")

        # Enable dev mock payments -> returns mock checkout using APP_BASE_URL without DeprecationWarning.
        import warnings

        self.settings.ALLOW_MOCK_PAYMENTS = True
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always", DeprecationWarning)
            stripe_res = self.client.post(
                "/api/payments/stripe/checkout",
                headers=headers,
                json={"pack_id": "plus"},
            )
            blank_redirect = self.client.post(
                "/api/payments/stripe/checkout",
                headers=headers,
                json={"pack_id": "plus", "redirect_url": ""},
            )
        payment_deprecations = [
            w for w in caught_warnings if "payments.py" in str(w.filename)
        ]
        self.assertEqual(payment_deprecations, [])
        self.assertEqual(stripe_res.status_code, 200, stripe_res.text)
        stripe_data = stripe_res.json()
        self.assertEqual(stripe_data["mode"], "mock")
        self.assertTrue(stripe_data["checkout_url"].startswith("https://app.example.test/?session_id="))
        self.assertNotIn("evil.example", stripe_data["checkout_url"])
        self.assertEqual(blank_redirect.status_code, 200, blank_redirect.text)

        # GET /api/payments/invoice/{id} is strictly read-only for mock invoices
        inv_id = stripe_data["session_id"]
        for _ in range(3):
            status_res = self.client.get(f"/api/payments/invoice/{inv_id}", headers=headers)
            self.assertEqual(status_res.status_code, 200)
            self.assertEqual(status_res.json()["status"], "pending")
        self.assertEqual(asyncio.run(database.get_user_credits(tokens["user"]["id"])), 0.0)

        # Explicit mock settle credits the pack bonus amount (2500 for "plus", not 2000 cents)
        settle_res = self.client.post(
            "/api/payments/mock/settle",
            headers=headers,
            json={"invoice_id": inv_id},
        )
        self.assertEqual(settle_res.status_code, 200, settle_res.text)
        self.assertEqual(settle_res.json()["credits"], 2500)
        self.assertEqual(asyncio.run(database.get_user_credits(tokens["user"]["id"])), 2500.0)

        # Second settle attempt returns 409 (no double credit)
        dup_res = self.client.post(
            "/api/payments/mock/settle",
            headers=headers,
            json={"invoice_id": inv_id},
        )
        self.assertEqual(dup_res.status_code, 409)
        self.assertEqual(asyncio.run(database.get_user_credits(tokens["user"]["id"])), 2500.0)

        # Disable mocks -> /mock/settle returns 403
        self.settings.ALLOW_MOCK_PAYMENTS = False
        disabled_res = self.client.post(
            "/api/payments/mock/settle",
            headers=headers,
            json={"invoice_id": inv_id},
        )
        self.assertEqual(disabled_res.status_code, 403)

    def test_checkout_redirect_url_is_rejected_instead_of_silently_ignored(self):
        tokens = self.register("redirect@example.test", "strong-password", "Redirect")
        headers = self.headers(tokens)
        for path in (
            "/api/payments/stripe/checkout",
            "/api/payments/paypal/create-order",
            "/api/payments/btcpay/invoice",
        ):
            for bad_redirect in ("https://evil.example/steal", "   "):
                with self.subTest(path=path, redirect_url=bad_redirect):
                    res = self.client.post(
                        path,
                        headers=headers,
                        json={"pack_id": "plus", "redirect_url": bad_redirect},
                    )
                    self.assertEqual(res.status_code, 400, f"{path}: {res.text}")
                    self.assertIn("APP_BASE_URL", res.json()["detail"])

    def test_invoice_and_paypal_idor_and_id_validation(self):
        u1 = self.register("owner1@example.test", "strong-password", "Owner1")
        u2 = self.register("other2@example.test", "strong-password", "Other2")
        self.settings.ALLOW_MOCK_PAYMENTS = True

        inv_res = self.client.post(
            "/api/payments/paypal/create-order",
            headers=self.headers(u1),
            json={"pack_id": "enterprise"},
        )
        self.assertEqual(inv_res.status_code, 200, inv_res.text)
        order_id = inv_res.json()["order_id"]

        # Another user cannot inspect or settle or capture u1's order
        self.assertEqual(
            self.client.get(f"/api/payments/invoice/{order_id}", headers=self.headers(u2)).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/payments/mock/settle",
                headers=self.headers(u2),
                json={"invoice_id": order_id},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/payments/paypal/capture-order",
                headers=self.headers(u2),
                json={"order_id": order_id},
            ).status_code,
            403,
        )

        # Invalid IDs rejected
        self.assertEqual(
            self.client.get("/api/payments/invoice/bad$id!", headers=self.headers(u1)).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/payments/paypal/capture-order",
                headers=self.headers(u1),
                json={"order_id": "../escape"},
            ).status_code,
            422,
        )

        # Owner captures mock order -> credits full enterprise pack (50000)
        cap_res = self.client.post(
            "/api/payments/paypal/capture-order",
            headers=self.headers(u1),
            json={"order_id": order_id},
        )
        self.assertEqual(cap_res.status_code, 200, cap_res.text)
        self.assertEqual(cap_res.json()["credits"], 50000)
        self.assertEqual(asyncio.run(database.get_user_credits(u1["user"]["id"])), 50000.0)

    def test_stripe_webhook_verifies_signature_edge_cases_body_cap_and_replay(self):
        tokens = self.register("stripe@example.test", "strong-password", "Stripe")
        user_id = tokens["user"]["id"]
        asyncio.run(
            database.create_payment(user_id, "cs_test_123", 2000, provider="stripe", pack_id="plus")
        )

        payload_obj = {
            "type": "checkout.session.completed",
            "data": {"object": {"id": "cs_test_123"}},
        }
        payload_str = json.dumps(payload_obj)

        # Fail closed when Stripe secrets are unset
        res_unconfigured = self.client.post("/api/payments/stripe/webhook", content=payload_str)
        self.assertEqual(res_unconfigured.status_code, 401)

        # Configure Stripe secrets
        self.settings.STRIPE_SECRET_KEY = "sk_test_dummy"
        self.settings.STRIPE_WEBHOOK_SECRET = "whsec_dummy_secret"

        # Oversized webhook payload rejected with 413
        oversized = "x" * (300 * 1024)
        self.assertEqual(
            self.client.post(
                "/api/payments/stripe/webhook",
                content=oversized,
                headers={"Stripe-Signature": "t=1,v1=abc"},
            ).status_code,
            413,
        )

        # Missing / invalid / expired signatures rejected
        self.assertEqual(
            self.client.post("/api/payments/stripe/webhook", content=payload_str).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/api/payments/stripe/webhook",
                content=payload_str,
                headers={"Stripe-Signature": "t=123,v1=deadbeef"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/payments/stripe/webhook",
                content=payload_str,
                headers={"Stripe-Signature": _stripe_sig(payload_str, "wrong_secret")},
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/api/payments/stripe/webhook",
                content=payload_str,
                headers={
                    "Stripe-Signature": _stripe_sig(
                        payload_str, self.settings.STRIPE_WEBHOOK_SECRET, ts=int(time.time()) - 1000
                    )
                },
            ).status_code,
            400,
        )

        ps = payments.get_payment_service()
        sig = _stripe_sig(payload_str, self.settings.STRIPE_WEBHOOK_SECRET)

        # Stripe verification API 502
        bad_api_client = Mock(is_closed=False, get=AsyncMock(return_value=Mock(status_code=500)), aclose=AsyncMock())
        with patch.object(ps, "_get_client", AsyncMock(return_value=bad_api_client)):
            self.assertEqual(
                self.client.post("/api/payments/stripe/webhook", content=payload_str, headers={"Stripe-Signature": sig}).status_code,
                502,
            )

        # Unpaid session does not credit
        unpaid_resp = Mock(status_code=200, json=Mock(return_value={"id": "cs_test_123", "payment_status": "unpaid"}))
        with patch.object(ps, "_get_client", AsyncMock(return_value=Mock(is_closed=False, get=AsyncMock(return_value=unpaid_resp), aclose=AsyncMock()))):
            unpaid = self.client.post("/api/payments/stripe/webhook", content=payload_str, headers={"Stripe-Signature": sig})
            self.assertEqual(unpaid.status_code, 200)
            self.assertFalse(unpaid.json()["processed"])

        # client_reference_id mismatch -> 400
        mismatch_resp = Mock(
            status_code=200,
            json=Mock(return_value={"id": "cs_test_123", "payment_status": "paid", "client_reference_id": "999999", "metadata": {"pack": "plus"}}),
        )
        with patch.object(ps, "_get_client", AsyncMock(return_value=Mock(is_closed=False, get=AsyncMock(return_value=mismatch_resp), aclose=AsyncMock()))):
            self.assertEqual(
                self.client.post("/api/payments/stripe/webhook", content=payload_str, headers={"Stripe-Signature": sig}).status_code,
                400,
            )

        # Valid signature + mocked Stripe session verification -> credits once even on replay
        mock_resp = Mock(
            status_code=200,
            json=Mock(
                return_value={
                    "id": "cs_test_123",
                    "payment_status": "paid",
                    "client_reference_id": str(user_id),
                    "metadata": {"pack": "plus"},
                }
            ),
        )
        mock_client = Mock(is_closed=False, get=AsyncMock(return_value=mock_resp), aclose=AsyncMock())
        with patch.object(ps, "_get_client", AsyncMock(return_value=mock_client)):
            first = self.client.post(
                "/api/payments/stripe/webhook",
                content=payload_str,
                headers={"Stripe-Signature": sig},
            )
            replay = self.client.post(
                "/api/payments/stripe/webhook",
                content=payload_str,
                headers={"Stripe-Signature": sig},
            )

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["credits"], 2500)
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json().get("already_processed"))
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 2500.0)

    def test_stripe_async_payment_succeeded_is_credited(self):
        tokens = self.register("stripe-delayed@example.test", "strong-password", "Stripe Delayed")
        user_id = tokens["user"]["id"]
        asyncio.run(
            database.create_payment(user_id, "cs_test_delayed", 2000, provider="stripe", pack_id="plus")
        )
        self.settings.STRIPE_SECRET_KEY = "sk_test_dummy"
        self.settings.STRIPE_WEBHOOK_SECRET = "whsec_dummy_secret"

        payload_str = json.dumps({
            "type": "checkout.session.async_payment_succeeded",
            "data": {"object": {"id": "cs_test_delayed"}},
        })
        paid_resp = Mock(
            status_code=200,
            json=Mock(return_value={
                "id": "cs_test_delayed",
                "payment_status": "paid",
                "client_reference_id": str(user_id),
                "metadata": {"pack": "plus"},
            }),
        )
        ps = payments.get_payment_service()
        with patch.object(
            ps,
            "_get_client",
            AsyncMock(return_value=Mock(is_closed=False, get=AsyncMock(return_value=paid_resp), aclose=AsyncMock())),
        ):
            res = self.client.post(
                "/api/payments/stripe/webhook",
                content=payload_str,
                headers={"Stripe-Signature": _stripe_sig(payload_str, self.settings.STRIPE_WEBHOOK_SECRET)},
            )

        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["credits"], 2500)
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 2500.0)

    def test_failure_then_verified_settlement_credits_once_without_downgrading_paid(self):
        tokens = self.register("failure@example.test", "strong-password", "Failure")
        user_id = tokens["user"]["id"]
        asyncio.run(database.create_payment(user_id, "cs_test_failed", 2000, provider="stripe", pack_id="plus"))
        asyncio.run(database.create_payment(user_id, "cs_test_expired", 500, provider="stripe", pack_id="starter"))
        asyncio.run(database.create_payment(user_id, "inv_expired", 2000, provider="btcpay", pack_id="plus"))
        self.settings.STRIPE_SECRET_KEY = "sk_test_dummy"
        self.settings.STRIPE_WEBHOOK_SECRET = "whsec_dummy_secret"
        self.settings.BTCPAY_WEBHOOK_SECRET = "btcpay_dummy_secret"

        stripe_payload = json.dumps({
            "id": "evt_failed",
            "type": "checkout.session.async_payment_failed",
            "data": {"object": {"id": "cs_test_failed"}},
        })
        stripe_res = self.client.post(
            "/api/payments/stripe/webhook",
            content=stripe_payload,
            headers={"Stripe-Signature": _stripe_sig(stripe_payload, self.settings.STRIPE_WEBHOOK_SECRET)},
        )
        self.assertEqual(stripe_res.status_code, 200, stripe_res.text)
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("cs_test_failed"))["status"], "failed")

        stripe_expired_payload = json.dumps({
            "id": "evt_expired",
            "type": "checkout.session.expired",
            "data": {"object": {"id": "cs_test_expired"}},
        })
        stripe_exp_res = self.client.post(
            "/api/payments/stripe/webhook",
            content=stripe_expired_payload,
            headers={"Stripe-Signature": _stripe_sig(stripe_expired_payload, self.settings.STRIPE_WEBHOOK_SECRET)},
        )
        self.assertEqual(stripe_exp_res.status_code, 200, stripe_exp_res.text)
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("cs_test_expired"))["status"], "expired")

        btcpay_payload = json.dumps({"type": "InvoiceExpired", "invoiceId": "inv_expired", "deliveryId": "delivery_expired"})
        btcpay_res = self.client.post(
            "/api/payments/btcpay/webhook",
            content=btcpay_payload,
            headers={"BTCPay-Sig": _btcpay_sig(btcpay_payload, self.settings.BTCPAY_WEBHOOK_SECRET)},
        )
        self.assertEqual(btcpay_res.status_code, 200, btcpay_res.text)
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("inv_expired"))["status"], "expired")
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 0.0)

        # A later provider-verified settlement wins over the local failure state.
        stripe_success = json.dumps({
            "type": "checkout.session.async_payment_succeeded",
            "data": {"object": {"id": "cs_test_failed"}},
        })
        paid_resp = Mock(
            status_code=200,
            json=Mock(return_value={
                "id": "cs_test_failed",
                "payment_status": "paid",
                "client_reference_id": str(user_id),
                "metadata": {"pack": "plus"},
            }),
        )
        ps = payments.get_payment_service()
        with patch.object(
            ps,
            "_get_client",
            AsyncMock(return_value=Mock(is_closed=False, get=AsyncMock(return_value=paid_resp), aclose=AsyncMock())),
        ):
            stripe_success_res = self.client.post(
                "/api/payments/stripe/webhook",
                content=stripe_success,
                headers={"Stripe-Signature": _stripe_sig(stripe_success, self.settings.STRIPE_WEBHOOK_SECRET)},
            )
        self.assertEqual(stripe_success_res.status_code, 200, stripe_success_res.text)
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("cs_test_failed"))["status"], "paid")

        btcpay_success = json.dumps({"type": "InvoiceSettled", "invoice": {"id": "inv_expired", "amount": 2000}})
        with patch("app.payments.swap_crypto_to_stablecoin", AsyncMock(return_value={"executed": False})):
            btcpay_success_res = self.client.post(
                "/api/payments/btcpay/webhook",
                content=btcpay_success,
                headers={"BTCPay-Sig": _btcpay_sig(btcpay_success, self.settings.BTCPAY_WEBHOOK_SECRET)},
            )
        self.assertEqual(btcpay_success_res.status_code, 200, btcpay_success_res.text)
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("inv_expired"))["status"], "paid")
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 5000.0)

        # Late failure/expiration replays cannot downgrade an already-paid row or double-credit.
        stripe_paid_expire = json.dumps({
            "id": "evt_late_expire",
            "type": "checkout.session.expired",
            "data": {"object": {"id": "cs_test_failed"}},
        })
        for path, payload, header in (
            ("/api/payments/stripe/webhook", stripe_payload, {"Stripe-Signature": _stripe_sig(stripe_payload, self.settings.STRIPE_WEBHOOK_SECRET)}),
            ("/api/payments/stripe/webhook", stripe_paid_expire, {"Stripe-Signature": _stripe_sig(stripe_paid_expire, self.settings.STRIPE_WEBHOOK_SECRET)}),
            ("/api/payments/btcpay/webhook", btcpay_payload, {"BTCPay-Sig": _btcpay_sig(btcpay_payload, self.settings.BTCPAY_WEBHOOK_SECRET)}),
        ):
            replay = self.client.post(path, content=payload, headers=header)
            self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("cs_test_failed"))["status"], "paid")
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("inv_expired"))["status"], "paid")
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 5000.0)

    def test_non_string_webhook_event_types_are_ignored_without_500(self):
        self.settings.STRIPE_SECRET_KEY = "sk_test_dummy"
        self.settings.STRIPE_WEBHOOK_SECRET = "whsec_dummy_secret"
        self.settings.BTCPAY_WEBHOOK_SECRET = "btcpay_dummy_secret"
        payload_str = json.dumps({"type": ["unexpected"]})

        stripe_res = self.client.post(
            "/api/payments/stripe/webhook",
            content=payload_str,
            headers={"Stripe-Signature": _stripe_sig(payload_str, self.settings.STRIPE_WEBHOOK_SECRET)},
        )
        self.assertEqual(stripe_res.status_code, 200, stripe_res.text)

        btcpay_res = self.client.post(
            "/api/payments/btcpay/webhook",
            content=payload_str,
            headers={"BTCPay-Sig": _btcpay_sig(payload_str, self.settings.BTCPAY_WEBHOOK_SECRET)},
        )
        self.assertEqual(btcpay_res.status_code, 200, btcpay_res.text)

        for payload in (
            {"type": "checkout.session.completed", "data": None},
            {"type": "checkout.session.async_payment_failed", "data": ["unexpected"]},
            {"type": "checkout.session.async_payment_failed", "data": {"object": {"id": "../bad"}}},
            {"type": "checkout.session.expired", "data": {"object": {"id": ""}}},
        ):
            malformed = json.dumps(payload)
            response = self.client.post(
                "/api/payments/stripe/webhook",
                content=malformed,
                headers={"Stripe-Signature": _stripe_sig(malformed, self.settings.STRIPE_WEBHOOK_SECRET)},
            )
            self.assertEqual(response.status_code, 400, f"{payload}: {response.text}")

        for btcpay_bad in (
            {"type": "InvoiceSettled", "invoice": "unexpected"},
            {"type": "InvoiceExpired", "invoice": {"id": "../bad"}},
            {"type": "InvoiceInvalid", "invoice": {}},
        ):
            malformed_btcpay = json.dumps(btcpay_bad)
            malformed_btcpay_res = self.client.post(
                "/api/payments/btcpay/webhook",
                content=malformed_btcpay,
                headers={"BTCPay-Sig": _btcpay_sig(malformed_btcpay, self.settings.BTCPAY_WEBHOOK_SECRET)},
            )
            self.assertEqual(malformed_btcpay_res.status_code, 400, f"{btcpay_bad}: {malformed_btcpay_res.text}")

    def test_live_paypal_token_caching_and_check_invoice_capture(self):
        tokens = self.register("pp@example.test", "strong-password", "PayPal")
        user_id = tokens["user"]["id"]
        headers = self.headers(tokens)

        self.settings.PAYPAL_CLIENT_ID = "pp-id"
        self.settings.PAYPAL_SECRET = "pp-secret"
        asyncio.run(
            database.create_payment(user_id, "PP_ORDER_123", 500, provider="paypal", pack_id="starter")
        )

        token_resp = Mock(status_code=200, json=Mock(return_value={"access_token": "tok-1", "expires_in": 3600}))
        order_get_resp = Mock(status_code=200, json=Mock(return_value={"status": "APPROVED"}))
        capture_resp = Mock(status_code=201, json=Mock(return_value={"status": "COMPLETED"}))

        post_mock = AsyncMock(side_effect=[token_resp, capture_resp])
        get_mock = AsyncMock(return_value=order_get_resp)
        mock_client = Mock(is_closed=False, post=post_mock, get=get_mock, aclose=AsyncMock())

        ps = payments.get_payment_service()
        with patch.object(ps, "_get_client", AsyncMock(return_value=mock_client)):
            res = self.client.get("/api/payments/invoice/PP_ORDER_123", headers=headers)

        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["status"], "paid")
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 500.0)
        # Token was fetched ONCE and reused across check_invoice + capture_paypal_order!
        self.assertEqual(post_mock.await_count, 2)

    def test_btcpay_http_webhook_expired_ignored_and_concurrent_replay_atomic(self):
        tokens = self.register("btc@example.test", "strong-password", "BTC")
        user_id = tokens["user"]["id"]
        asyncio.run(
            database.create_payment(user_id, "btc_inv_http", 500, provider="btcpay", pack_id="starter")
        )
        asyncio.run(
            database.create_payment(user_id, "btc_inv_777", 7500, provider="btcpay", pack_id="pro")
        )

        expired_str = json.dumps({"type": "InvoiceExpired", "invoice": {"id": "btc_inv_http"}})
        payload_http = json.dumps({"type": "InvoiceSettled", "invoice": {"id": "btc_inv_http", "amount": 0.0001}})
        payload_race = json.dumps({"type": "InvoiceSettled", "invoice": {"id": "btc_inv_777", "amount": 0.0012}})

        # Unconfigured secret -> 401 on both routes
        for route in ("/api/payments/btcpay/webhook", "/api/payments/webhook"):
            self.assertEqual(self.client.post(route, content=payload_http).status_code, 401)

        self.settings.BTCPAY_WEBHOOK_SECRET = "btcpay_secret_key"
        raw_hmac = hmac.new(
            self.settings.BTCPAY_WEBHOOK_SECRET.encode(),
            payload_http.encode(),
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(
            self.client.post(
                "/api/payments/btcpay/webhook",
                content=payload_http,
                headers={"BTCPay-Sig": raw_hmac},  # missing sha256=
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/api/payments/webhook",
                content=payload_http,
                headers={"BTCPay-Sig": "sha256=0000"},
            ).status_code,
            401,
        )

        # Expired event is ignored and does not credit
        exp_res = self.client.post(
            "/api/payments/btcpay/webhook",
            content=expired_str,
            headers={"BTCPay-Sig": _btcpay_sig(expired_str, self.settings.BTCPAY_WEBHOOK_SECRET)},
        )
        self.assertEqual(exp_res.status_code, 200)
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 0.0)

        # Valid HTTP webhook delivery on /api/payments/webhook credits starter pack (500)
        ps = payments.get_payment_service()
        with patch("app.payments.swap_crypto_to_stablecoin", AsyncMock(return_value={"executed": False})):
            http_res = self.client.post(
                "/api/payments/webhook",
                content=payload_http,
                headers={"BTCPay-Sig": _btcpay_sig(payload_http, self.settings.BTCPAY_WEBHOOK_SECRET)},
            )
            asyncio.run(ps.close())
        self.assertEqual(http_res.status_code, 200, http_res.text)
        self.assertEqual(http_res.json()["credits"], 500)

        # Concurrent delivery must only credit pro pack (10000) once!
        sig = _btcpay_sig(payload_race, self.settings.BTCPAY_WEBHOOK_SECRET)

        async def _concurrent():
            with patch("app.payments.swap_crypto_to_stablecoin", AsyncMock(return_value={"executed": False})):
                res = await asyncio.gather(
                    *(ps.handle_btcpay_webhook(payload_race, sig) for _ in range(6))
                )
                if ps._swap_tasks:
                    await asyncio.gather(*list(ps._swap_tasks), return_exceptions=True)
                return res

        outcomes = asyncio.run(_concurrent())
        credited = [o for o in outcomes if o.get("credits")]
        self.assertEqual(len(credited), 1)
        self.assertEqual(credited[0]["credits"], 10000)
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 10500.0)

    def test_cross_provider_capture_non_mock_settle_live_checkout_and_paypal_401_retry(self):
        tokens = self.register("livepay@example.test", "strong-password", "LivePay")
        user_id = tokens["user"]["id"]
        headers = self.headers(tokens)

        # Non-mock invoice rejected by /api/payments/mock/settle -> 400
        self.settings.ALLOW_MOCK_PAYMENTS = True
        asyncio.run(
            database.create_payment(user_id, "cs_live_12345", 500, provider="stripe", pack_id="starter")
        )
        non_mock_res = self.client.post(
            "/api/payments/mock/settle",
            headers=headers,
            json={"invoice_id": "cs_live_12345"},
        )
        self.assertEqual(non_mock_res.status_code, 400)

        # Cross-provider capture (Stripe invoice submitted to PayPal capture) -> 400
        cross_res = self.client.post(
            "/api/payments/paypal/capture-order",
            headers=headers,
            json={"order_id": "cs_live_12345"},
        )
        self.assertEqual(cross_res.status_code, 400)

        # Live checkout creation (Stripe, PayPal with 401 token refresh retry, BTCPay)
        self.settings.ALLOW_MOCK_PAYMENTS = False
        self.settings.STRIPE_SECRET_KEY = "sk_live_test"
        self.settings.STRIPE_WEBHOOK_SECRET = "whsec_stripe_live_test"
        self.settings.PAYPAL_CLIENT_ID = "pp-cid"
        self.settings.PAYPAL_SECRET = "pp-sec"
        self.settings.BTCPAY_URL = "https://btcpay.example.test"
        self.settings.BTCPAY_API_KEY = "btc-key"
        self.settings.BTCPAY_STORE_ID = "store-1"
        self.settings.BTCPAY_WEBHOOK_SECRET = "whsec_btcpay_live_test"

        ps = payments.get_payment_service()
        post_mock = AsyncMock(
            side_effect=[
                # Stripe checkout
                Mock(status_code=200, json=Mock(return_value={"id": "cs_live_new", "url": "https://checkout.stripe.com/c/pay/cs_live_new"})),
                # PayPal OAuth #1 -> order returns 401 -> OAuth #2 -> order succeeds 201
                Mock(status_code=200, json=Mock(return_value={"access_token": "tok-stale", "expires_in": 3600})),
                Mock(status_code=401, json=Mock(return_value={"name": "INVALID_TOKEN"})),
                Mock(status_code=200, json=Mock(return_value={"access_token": "tok-fresh", "expires_in": 3600})),
                Mock(status_code=201, json=Mock(return_value={"id": "PP_LIVE_1", "links": [{"rel": "approve", "href": "https://www.sandbox.paypal.com/checkoutnow?token=PP_LIVE_1"}]})),
                # BTCPay invoice
                Mock(status_code=200, json=Mock(return_value={"id": "btc_live_1", "checkoutLink": "https://btcpay.example.test/i/btc_live_1"})),
            ]
        )
        mock_client = Mock(is_closed=False, post=post_mock, aclose=AsyncMock())
        with patch.object(ps, "_get_client", AsyncMock(return_value=mock_client)):
            s_res = self.client.post("/api/payments/stripe/checkout", headers=headers, json={"pack_id": "starter"})
            p_res = self.client.post("/api/payments/paypal/create-order", headers=headers, json={"pack_id": "plus"})
            b_res = self.client.post("/api/payments/btcpay/invoice", headers=headers, json={"pack_id": "pro"})

        self.assertEqual(s_res.status_code, 200, s_res.text)
        self.assertEqual(s_res.json()["mode"], "live")
        self.assertEqual(p_res.status_code, 200, p_res.text)
        self.assertEqual(p_res.json()["order_id"], "PP_LIVE_1")
        self.assertEqual(b_res.status_code, 200, b_res.text)
        self.assertEqual(b_res.json()["invoice_id"], "btc_live_1")

    def test_live_credentials_without_webhook_secrets_fail_closed_without_http_or_payment_row(self):
        tokens = self.register("nohook@example.test", "strong-password", "NoHook")
        user_id = tokens["user"]["id"]
        headers = self.headers(tokens)

        self.settings.ALLOW_MOCK_PAYMENTS = False
        self.settings.STRIPE_SECRET_KEY = "sk_live_test"
        self.settings.STRIPE_WEBHOOK_SECRET = "   "
        self.settings.PAYPAL_CLIENT_ID = "   "
        self.settings.PAYPAL_SECRET = "   "
        self.settings.BTCPAY_URL = "https://btcpay.example.test"
        self.settings.BTCPAY_API_KEY = "btc-key"
        self.settings.BTCPAY_STORE_ID = "store-1"
        self.settings.BTCPAY_WEBHOOK_SECRET = "   "

        ps = payments.get_payment_service()
        with patch.object(ps, "_get_client", AsyncMock(return_value=Mock(is_closed=False, post=AsyncMock()))) as get_client:
            for path in (
                "/api/payments/stripe/checkout",
                "/api/payments/paypal/create-order",
                "/api/payments/btcpay/invoice",
            ):
                res = self.client.post(path, headers=headers, json={"pack_id": "starter"})
                self.assertEqual(res.status_code, 503, f"{path}: {res.text}")
                self.assertEqual(res.json()["detail"], "Payment provider is not configured.")
            get_client.assert_not_called()

        self.assertEqual(
            self.client.post("/api/payments/stripe/webhook", content="{}").status_code,
            401,
        )
        self.assertEqual(
            self.client.post("/api/payments/btcpay/webhook", content="{}").status_code,
            401,
        )
        self.assertEqual(asyncio.run(database.get_payment_history(user_id)), [])

    def test_crypto_swap_rejects_invalid_symbol_without_http_request(self):
        with patch("app.crypto_swap.httpx.AsyncClient") as client_cls:
            rate, is_live = asyncio.run(crypto_swap._fetch_live_rate("../admin"))
        self.assertEqual((rate, is_live), (1.0, False))
        client_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main()
