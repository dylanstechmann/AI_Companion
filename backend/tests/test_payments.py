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

    def test_stripe_check_invoice_reconciles_paid_expired_and_open(self):
        tokens = self.register("stripe-rec@example.test", "strong-password", "StripeRec")
        user_id = tokens["user"]["id"]
        headers = self.headers(tokens)
        self.settings.STRIPE_SECRET_KEY = "sk_live_test"

        asyncio.run(database.create_payment(user_id, "cs_rec_paid", 2000, provider="stripe", pack_id="plus"))
        asyncio.run(database.create_payment(user_id, "cs_rec_expired", 500, provider="stripe", pack_id="starter"))
        asyncio.run(database.create_payment(user_id, "cs_rec_open", 500, provider="stripe", pack_id="starter"))

        paid_resp = Mock(
            status_code=200,
            json=Mock(return_value={
                "id": "cs_rec_paid",
                "status": "complete",
                "payment_status": "paid",
                "client_reference_id": str(user_id),
                "metadata": {"pack": "plus"},
                "currency": "usd",
                "amount_total": 2000,
            }),
        )
        expired_resp = Mock(
            status_code=200,
            json=Mock(return_value={
                "id": "cs_rec_expired",
                "status": "expired",
                "payment_status": "unpaid",
                "client_reference_id": str(user_id),
                "metadata": {"pack": "starter"},
                "currency": "usd",
                "amount_total": 500,
            }),
        )
        open_resp = Mock(
            status_code=200,
            json=Mock(return_value={
                "id": "cs_rec_open",
                "status": "open",
                "payment_status": "unpaid",
                "client_reference_id": str(user_id),
                "metadata": {"pack": "starter"},
                "currency": "usd",
                "amount_total": 500,
            }),
        )

        get_mock = AsyncMock(side_effect=[paid_resp, expired_resp, open_resp])
        mock_client = Mock(is_closed=False, get=get_mock, aclose=AsyncMock())
        ps = payments.get_payment_service()
        with patch.object(ps, "_get_client", AsyncMock(return_value=mock_client)):
            r_paid = self.client.get("/api/payments/invoice/cs_rec_paid", headers=headers)
            # Second poll on already-paid invoice must short-circuit with 0 upstream calls.
            r_paid_again = self.client.get("/api/payments/invoice/cs_rec_paid", headers=headers)
            r_exp = self.client.get("/api/payments/invoice/cs_rec_expired", headers=headers)
            r_open = self.client.get("/api/payments/invoice/cs_rec_open", headers=headers)

        self.assertEqual(r_paid.status_code, 200, r_paid.text)
        self.assertEqual(r_paid.json()["status"], "paid")
        self.assertEqual(r_paid_again.json()["status"], "paid")
        self.assertEqual(r_exp.json()["status"], "expired")
        self.assertEqual(r_open.json()["status"], "pending")
        self.assertEqual(get_mock.await_count, 3)
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 2500.0)
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("cs_rec_paid"))["status"], "paid")
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("cs_rec_expired"))["status"], "expired")
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("cs_rec_open"))["status"], "pending")

    def test_stripe_check_invoice_rejects_mismatched_ownership_pack_amount_currency(self):
        tokens = self.register("stripe-bad@example.test", "strong-password", "StripeBad")
        user_id = tokens["user"]["id"]
        headers = self.headers(tokens)
        self.settings.STRIPE_SECRET_KEY = "sk_live_test"

        bad_cases = [
            ("cs_bad_user", {"id": "cs_bad_user", "payment_status": "paid", "client_reference_id": "999999", "metadata": {"pack": "plus"}, "currency": "usd", "amount_total": 2000}),
            ("cs_bad_pack", {"id": "cs_bad_pack", "payment_status": "paid", "client_reference_id": str(user_id), "metadata": {"pack": "starter"}, "currency": "usd", "amount_total": 2000}),
            ("cs_bad_amt", {"id": "cs_bad_amt", "payment_status": "paid", "client_reference_id": str(user_id), "metadata": {"pack": "plus"}, "currency": "usd", "amount_total": 500}),
            ("cs_bad_bool", {"id": "cs_bad_bool", "payment_status": "paid", "client_reference_id": str(user_id), "metadata": {"pack": "plus"}, "currency": "usd", "amount_total": True}),
            ("cs_bad_cur", {"id": "cs_bad_cur", "payment_status": "paid", "client_reference_id": str(user_id), "metadata": {"pack": "plus"}, "currency": "eur", "amount_total": 2000}),
            ("cs_bad_id", {"id": "cs_other_session", "payment_status": "paid", "client_reference_id": str(user_id), "metadata": {"pack": "plus"}, "currency": "usd", "amount_total": 2000}),
            ("cs_missing_amt", {"id": "cs_missing_amt", "payment_status": "paid", "client_reference_id": str(user_id), "metadata": {"pack": "plus"}, "currency": "usd"}),
        ]

        ps = payments.get_payment_service()
        for inv_id, body in bad_cases:
            with self.subTest(inv_id=inv_id):
                asyncio.run(database.create_payment(user_id, inv_id, 2000, provider="stripe", pack_id="plus"))
                resp = Mock(status_code=200, json=Mock(return_value=body))
                mock_client = Mock(is_closed=False, get=AsyncMock(return_value=resp), aclose=AsyncMock())
                with patch.object(ps, "_get_client", AsyncMock(return_value=mock_client)):
                    res = self.client.get(f"/api/payments/invoice/{inv_id}", headers=headers)
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual(res.json()["status"], "pending")
                self.assertEqual(asyncio.run(database.get_payment_by_invoice(inv_id))["status"], "pending")

        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 0.0)

    def test_btcpay_check_invoice_reconciles_settled_expired_invalid_and_processing(self):
        tokens = self.register("btcpay-rec@example.test", "strong-password", "BTCPayRec")
        user_id = tokens["user"]["id"]
        headers = self.headers(tokens)
        self.settings.BTCPAY_URL = "https://btcpay.example.test"
        self.settings.BTCPAY_API_KEY = "btc-api-key"
        self.settings.BTCPAY_STORE_ID = "store-1"

        for inv_id, cents, pack in (
            ("btc_rec_settled", 2000, "plus"),
            ("btc_rec_legacy_blank_pack", 2000, ""),
            ("btc_rec_proc", 500, "starter"),
            ("btc_rec_exp", 500, "starter"),
            ("btc_rec_inv", 500, "starter"),
        ):
            asyncio.run(database.create_payment(user_id, inv_id, cents, provider="btcpay", pack_id=pack))

        settled_resp = Mock(
            status_code=200,
            json=Mock(return_value={
                "id": "btc_rec_settled",
                "status": "Settled",
                "amount": "20.00",
                "currency": "USD",
                "metadata": {"userId": str(user_id), "pack": "plus"},
            }),
        )
        legacy_blank_pack_resp = Mock(
            status_code=200,
            json=Mock(return_value={
                "id": "btc_rec_legacy_blank_pack",
                "status": "Settled",
                "amount": "20.00",
                "currency": "USD",
                "metadata": {"userId": str(user_id), "pack": "plus"},
            }),
        )
        proc_resp = Mock(
            status_code=200,
            json=Mock(return_value={
                "id": "btc_rec_proc",
                "status": "Processing",
                "amount": "5.00",
                "currency": "USD",
                "metadata": {"userId": str(user_id), "pack": "starter"},
            }),
        )
        exp_resp = Mock(
            status_code=200,
            json=Mock(return_value={
                "id": "btc_rec_exp",
                "status": "Expired",
                "amount": "5.00",
                "currency": "USD",
                "metadata": {"userId": str(user_id), "pack": "starter"},
            }),
        )
        inv_resp = Mock(
            status_code=200,
            json=Mock(return_value={
                "id": "btc_rec_inv",
                "status": "Invalid",
                "amount": "5.00",
                "currency": "USD",
                "metadata": {"userId": str(user_id), "pack": "starter"},
            }),
        )

        get_mock = AsyncMock(side_effect=[settled_resp, legacy_blank_pack_resp, proc_resp, exp_resp, inv_resp])
        mock_client = Mock(is_closed=False, get=get_mock, aclose=AsyncMock())
        ps = payments.get_payment_service()
        with patch.object(ps, "_get_client", AsyncMock(return_value=mock_client)):
            r_settled = self.client.get("/api/payments/invoice/btc_rec_settled", headers=headers)
            r_settled_again = self.client.get("/api/payments/invoice/btc_rec_settled", headers=headers)
            r_legacy_blank = self.client.get("/api/payments/invoice/btc_rec_legacy_blank_pack", headers=headers)
            r_proc = self.client.get("/api/payments/invoice/btc_rec_proc", headers=headers)
            r_exp = self.client.get("/api/payments/invoice/btc_rec_exp", headers=headers)
            r_inv = self.client.get("/api/payments/invoice/btc_rec_inv", headers=headers)

        self.assertEqual(r_settled.json()["status"], "paid")
        self.assertEqual(r_settled_again.json()["status"], "paid")
        self.assertEqual(r_legacy_blank.json()["status"], "paid")
        self.assertEqual(r_proc.json()["status"], "pending")
        self.assertEqual(r_exp.json()["status"], "expired")
        self.assertEqual(r_inv.json()["status"], "failed")
        self.assertEqual(get_mock.await_count, 5)
        # Both 'plus' settlements grant full 2500 bonus credits (even when local pack_id was blank).
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 5000.0)
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("btc_rec_settled"))["status"], "paid")
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("btc_rec_legacy_blank_pack"))["status"], "paid")
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("btc_rec_proc"))["status"], "pending")
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("btc_rec_exp"))["status"], "expired")
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("btc_rec_inv"))["status"], "failed")

    def test_btcpay_check_invoice_rejects_mismatched_metadata_amount_currency(self):
        tokens = self.register("btcpay-bad@example.test", "strong-password", "BTCPayBad")
        user_id = tokens["user"]["id"]
        headers = self.headers(tokens)
        self.settings.BTCPAY_URL = "https://btcpay.example.test"
        self.settings.BTCPAY_API_KEY = "btc-api-key"
        self.settings.BTCPAY_STORE_ID = "store-1"

        bad_cases = [
            ("btc_bad_uid", {"id": "btc_bad_uid", "status": "Settled", "amount": "20.00", "currency": "USD", "metadata": {"userId": "999999", "pack": "plus"}}),
            ("btc_bad_pack", {"id": "btc_bad_pack", "status": "Settled", "amount": "20.00", "currency": "USD", "metadata": {"userId": str(user_id), "pack": "starter"}}),
            ("btc_bad_amt", {"id": "btc_bad_amt", "status": "Settled", "amount": "5.00", "currency": "USD", "metadata": {"userId": str(user_id), "pack": "plus"}}),
            ("btc_bad_nan", {"id": "btc_bad_nan", "status": "Settled", "amount": "NaN", "currency": "USD", "metadata": {"userId": str(user_id), "pack": "plus"}}),
            ("btc_bad_inf", {"id": "btc_bad_inf", "status": "Settled", "amount": "Infinity", "currency": "USD", "metadata": {"userId": str(user_id), "pack": "plus"}}),
            ("btc_bad_bool", {"id": "btc_bad_bool", "status": "Settled", "amount": True, "currency": "USD", "metadata": {"userId": str(user_id), "pack": "plus"}}),
            ("btc_bad_cur", {"id": "btc_bad_cur", "status": "Settled", "amount": "20.00", "currency": "EUR", "metadata": {"userId": str(user_id), "pack": "plus"}}),
            ("btc_bad_id", {"id": "btc_other", "status": "Settled", "amount": "20.00", "currency": "USD", "metadata": {"userId": str(user_id), "pack": "plus"}}),
        ]

        ps = payments.get_payment_service()
        for inv_id, body in bad_cases:
            with self.subTest(inv_id=inv_id):
                asyncio.run(database.create_payment(user_id, inv_id, 2000, provider="btcpay", pack_id="plus"))
                resp = Mock(status_code=200, json=Mock(return_value=body))
                mock_client = Mock(is_closed=False, get=AsyncMock(return_value=resp), aclose=AsyncMock())
                with patch.object(ps, "_get_client", AsyncMock(return_value=mock_client)):
                    res = self.client.get(f"/api/payments/invoice/{inv_id}", headers=headers)
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual(res.json()["status"], "pending")
                self.assertEqual(asyncio.run(database.get_payment_by_invoice(inv_id))["status"], "pending")

        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 0.0)

    def test_reconcile_and_webhook_race_credits_once(self):
        tokens = self.register("race-rec@example.test", "strong-password", "RaceRec")
        user_id = tokens["user"]["id"]

        self.settings.STRIPE_SECRET_KEY = "sk_live_race"
        self.settings.STRIPE_WEBHOOK_SECRET = "whsec_live_race"
        self.settings.BTCPAY_URL = "https://btcpay.example.test"
        self.settings.BTCPAY_API_KEY = "btc-race-key"
        self.settings.BTCPAY_STORE_ID = "store-race"
        self.settings.BTCPAY_WEBHOOK_SECRET = "btcpay_race_secret"

        asyncio.run(database.create_payment(user_id, "cs_race_1", 2000, provider="stripe", pack_id="plus"))
        asyncio.run(database.create_payment(user_id, "btc_race_1", 500, provider="btcpay", pack_id="starter"))
        asyncio.run(database.create_payment(user_id, "cs_race_stale_exp", 500, provider="stripe", pack_id="starter"))

        stripe_paid_body = {
            "id": "cs_race_1",
            "status": "complete",
            "payment_status": "paid",
            "client_reference_id": str(user_id),
            "metadata": {"pack": "plus"},
            "currency": "usd",
            "amount_total": 2000,
        }
        btcpay_settled_body = {
            "id": "btc_race_1",
            "status": "Settled",
            "amount": "5.00",
            "currency": "USD",
            "metadata": {"userId": str(user_id), "pack": "starter"},
        }

        async def _get(url, **_kwargs):
            if "cs_race_1" in url:
                return Mock(status_code=200, json=Mock(return_value=stripe_paid_body))
            if "btc_race_1" in url:
                return Mock(status_code=200, json=Mock(return_value=btcpay_settled_body))
            # Simulate concurrent settlement winning before an expired poll finishes.
            await database.claim_and_credit_payment(
                "cs_race_stale_exp", "stripe", credits=500, expected_user_id=user_id
            )
            return Mock(
                status_code=200,
                json=Mock(return_value={
                    "id": "cs_race_stale_exp",
                    "status": "expired",
                    "payment_status": "unpaid",
                    "client_reference_id": str(user_id),
                }),
            )

        ps = payments.get_payment_service()
        mock_client = Mock(is_closed=False, get=AsyncMock(side_effect=_get), aclose=AsyncMock())

        stripe_payload = json.dumps({
            "type": "checkout.session.completed",
            "data": {"object": {"id": "cs_race_1"}},
        })
        stripe_sig = _stripe_sig(stripe_payload, self.settings.STRIPE_WEBHOOK_SECRET)
        btcpay_payload = json.dumps({
            "type": "InvoiceSettled",
            "invoice": {"id": "btc_race_1", "amount": 0.0},
        })
        btcpay_sig = _btcpay_sig(btcpay_payload, self.settings.BTCPAY_WEBHOOK_SECRET)

        async def _run_races():
            with patch.object(ps, "_get_client", AsyncMock(return_value=mock_client)), patch(
                "app.payments.swap_crypto_to_stablecoin", AsyncMock(return_value={"executed": False})
            ):
                s_check, s_hook = await asyncio.gather(
                    ps.check_invoice("cs_race_1", expected_user_id=user_id),
                    ps.handle_stripe_webhook(stripe_payload, stripe_sig),
                )
                b_check, b_hook = await asyncio.gather(
                    ps.check_invoice("btc_race_1", expected_user_id=user_id),
                    ps.handle_btcpay_webhook(btcpay_payload, btcpay_sig),
                )
                # Stale expired poll cannot downgrade concurrently-paid row and reports refreshed 'paid'.
                stale_exp_check = await ps.check_invoice("cs_race_stale_exp", expected_user_id=user_id)
                return s_check, s_hook, b_check, b_hook, stale_exp_check

        s_check, s_hook, b_check, b_hook, stale_exp_check = asyncio.run(_run_races())
        self.assertEqual(s_check["status"], "paid")
        self.assertTrue(s_hook["processed"])
        self.assertEqual(b_check["status"], "paid")
        self.assertTrue(b_hook["processed"])
        self.assertEqual(stale_exp_check["status"], "paid")
        # 2500 (plus) + 500 (starter) + 500 (stale_exp) = 3500 exact, zero double-credit!
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 3500.0)

        # If claim_and_credit_payment returns None, check_invoice returns the refreshed DB row status (not assumed 'paid').
        asyncio.run(database.create_payment(user_id, "cs_claim_none", 500, provider="stripe", pack_id="starter"))
        claim_none_resp = Mock(
            status_code=200,
            json=Mock(return_value={
                "id": "cs_claim_none",
                "status": "complete",
                "payment_status": "paid",
                "client_reference_id": str(user_id),
                "metadata": {"pack": "starter"},
                "currency": "usd",
                "amount_total": 500,
            }),
        )
        with patch.object(
            ps, "_get_client", AsyncMock(return_value=Mock(is_closed=False, get=AsyncMock(return_value=claim_none_resp), aclose=AsyncMock()))
        ), patch.object(database, "claim_and_credit_payment", AsyncMock(return_value=None)):
            refreshed_res = asyncio.run(ps.check_invoice("cs_claim_none", expected_user_id=user_id))
        self.assertEqual(refreshed_res["status"], "pending")

    def test_check_invoice_reconcile_guardrails(self):
        import httpx

        u1 = self.register("guard1@example.test", "strong-password", "Guard1")
        u2 = self.register("guard2@example.test", "strong-password", "Guard2")
        uid1 = u1["user"]["id"]
        h1, h2 = self.headers(u1), self.headers(u2)

        # 1) Mock IDs make 0 HTTP calls even when live credentials are configured.
        self.settings.STRIPE_SECRET_KEY = "sk_live_guard"
        self.settings.BTCPAY_URL = "https://btcpay.example.test"
        self.settings.BTCPAY_API_KEY = "btc-key"
        self.settings.BTCPAY_STORE_ID = "store-1"
        asyncio.run(database.create_payment(uid1, "stripe-mock-abc123", 500, provider="stripe", pack_id="starter"))
        asyncio.run(database.create_payment(uid1, "btcpay-mock-abc123", 500, provider="btcpay", pack_id="starter"))
        asyncio.run(database.create_payment(uid1, "cs_live_guard", 500, provider="stripe", pack_id="starter"))
        asyncio.run(database.create_payment(uid1, "btc_live_guard", 500, provider="btcpay", pack_id="starter"))

        ps = payments.get_payment_service()
        get_mock = AsyncMock()
        mock_client = Mock(is_closed=False, get=get_mock, aclose=AsyncMock())
        with patch.object(ps, "_get_client", AsyncMock(return_value=mock_client)):
            self.assertEqual(self.client.get("/api/payments/invoice/stripe-mock-abc123", headers=h1).json()["status"], "pending")
            self.assertEqual(self.client.get("/api/payments/invoice/btcpay-mock-abc123", headers=h1).json()["status"], "pending")
            # 2) Foreign user receives 404 BEFORE any upstream call.
            self.assertEqual(self.client.get("/api/payments/invoice/cs_live_guard", headers=h2).status_code, 404)
            self.assertEqual(self.client.get("/api/payments/invoice/btc_live_guard", headers=h2).status_code, 404)
        get_mock.assert_not_awaited()

        # 3) Unconfigured/whitespace credentials make 0 HTTP calls and return pending.
        self.settings.STRIPE_SECRET_KEY = "   "
        self.settings.BTCPAY_API_KEY = "   "
        with patch.object(ps, "_get_client", AsyncMock(return_value=mock_client)):
            self.assertEqual(self.client.get("/api/payments/invoice/cs_live_guard", headers=h1).json()["status"], "pending")
            self.assertEqual(self.client.get("/api/payments/invoice/btc_live_guard", headers=h1).json()["status"], "pending")
        get_mock.assert_not_awaited()

        # 4) Transient 500 / 429 / TimeoutError / ConnectError / non-JSON leave DB pending.
        self.settings.STRIPE_SECRET_KEY = "sk_live_guard"
        self.settings.BTCPAY_API_KEY = "btc-key"
        transient_effects = [
            Mock(status_code=500, json=Mock(return_value={"error": {"code": "internal"}})),
            Mock(status_code=429, json=Mock(return_value={"error": {"code": "rate_limit"}})),
            asyncio.TimeoutError(),
            httpx.ConnectError("network down"),
            Mock(status_code=200, json=Mock(side_effect=ValueError("bad json"))),
        ]
        with patch.object(payments, "_INVOICE_RECONCILE_COOLDOWN_SECONDS", 0.0):
            for idx, effect in enumerate(transient_effects):
                err_client = Mock(is_closed=False, get=AsyncMock(side_effect=[effect]), aclose=AsyncMock())
                with patch.object(ps, "_get_client", AsyncMock(return_value=err_client)):
                    r_s = self.client.get("/api/payments/invoice/cs_live_guard", headers=h1)
                    self.assertEqual(r_s.status_code, 200, f"stripe transient #{idx}: {r_s.text}")
                    self.assertEqual(r_s.json()["status"], "pending")
                err_client_b = Mock(is_closed=False, get=AsyncMock(side_effect=[effect]), aclose=AsyncMock())
                with patch.object(ps, "_get_client", AsyncMock(return_value=err_client_b)):
                    r_b = self.client.get("/api/payments/invoice/btc_live_guard", headers=h1)
                    self.assertEqual(r_b.status_code, 200, f"btcpay transient #{idx}: {r_b.text}")
                    self.assertEqual(r_b.json()["status"], "pending")
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("cs_live_guard"))["status"], "pending")
        self.assertEqual(asyncio.run(database.get_payment_by_invoice("btc_live_guard"))["status"], "pending")

        # 5) Per-invoice cooldown suppresses back-to-back upstream calls and evicts LRU entries at cap.
        ps._reconcile_last_poll.clear()
        with patch.object(payments, "_MAX_RECONCILE_COOLDOWN_KEYS", 2), patch.object(
            payments, "_INVOICE_RECONCILE_COOLDOWN_SECONDS", 60.0
        ):
            ps._mark_reconcile_polled("inv_a")
            ps._mark_reconcile_polled("inv_b")
            # Re-polling inv_a refreshes its LRU position ahead of inv_b.
            ps._mark_reconcile_polled("inv_a")
            ps._mark_reconcile_polled("inv_c")
            self.assertEqual(list(ps._reconcile_last_poll.keys()), ["inv_a", "inv_c"])

        ps._reconcile_last_poll.clear()
        open_stripe = Mock(status_code=200, json=Mock(return_value={"id": "cs_live_guard", "status": "open", "payment_status": "unpaid"}))
        cool_get = AsyncMock(return_value=open_stripe)
        cool_client = Mock(is_closed=False, get=cool_get, aclose=AsyncMock())
        with patch.object(ps, "_get_client", AsyncMock(return_value=cool_client)):
            self.client.get("/api/payments/invoice/cs_live_guard", headers=h1)
            self.client.get("/api/payments/invoice/cs_live_guard", headers=h1)
            self.client.get("/api/payments/invoice/cs_live_guard", headers=h1)
        self.assertEqual(cool_get.await_count, 1)

        # 6) Per-user route rate limit returns 429 with Retry-After after 30 requests in window.
        payments.reset_payment_rate_limits()
        with patch.object(ps, "_get_client", AsyncMock(return_value=cool_client)):
            for _ in range(30):
                ok = self.client.get("/api/payments/invoice/stripe-mock-abc123", headers=h1)
                self.assertEqual(ok.status_code, 200)
            throttled = self.client.get("/api/payments/invoice/stripe-mock-abc123", headers=h1)
        self.assertEqual(throttled.status_code, 429)
        self.assertIn("Retry-After", throttled.headers)

    def test_crypto_swap_rejects_invalid_symbol_without_http_request(self):
        with patch("app.crypto_swap.httpx.AsyncClient") as client_cls:
            rate, is_live = asyncio.run(crypto_swap._fetch_live_rate("../admin"))
        self.assertEqual((rate, is_live), (1.0, False))
        client_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main()
