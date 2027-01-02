from __future__ import annotations

import asyncio
import re
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi.routing import APIRoute
from jose import jwt
from pydantic import ValidationError
from starlette.datastructures import Headers

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import auth, config, database
from tests.helpers import AppRouteTestCase

TEST_SECRET = "test-only-secret-" * 4

EXPECTED_PUBLIC_ENDPOINTS = frozenset({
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


def _iter_api_routes(routes):
    """Yield APIRoute instances including those nested under FastAPI _IncludedRouter."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "effective_route_contexts"):
            for ctx in route.effective_route_contexts():
                orig = getattr(ctx, "original_route", None)
                if isinstance(orig, APIRoute):
                    yield orig
        elif hasattr(route, "original_router"):
            yield from _iter_api_routes(route.original_router.routes)


class AuthConfigurationTests(unittest.TestCase):
    def settings(self, **values):
        defaults = dict(
            APP_ENV="development",
            JWT_SECRET="",
            ALLOW_REGISTRATION=False,
            ALLOW_DEMO_LOGIN=False,
            OPENROUTER_API_KEY="test-provider-key",
        )
        defaults.update(values)
        return config.Settings(_env_file=None, **defaults)

    def test_registration_and_demo_default_to_disabled(self):
        settings = self.settings()
        self.assertFalse(settings.ALLOW_REGISTRATION)
        self.assertFalse(settings.ALLOW_DEMO_LOGIN)
        self.assertFalse(settings.ALLOW_MOCK_PAYMENTS)

    def test_development_tokens_share_one_process_key(self):
        with patch.object(config, "get_settings", return_value=self.settings()):
            first = auth.auth_service.create_access_token(7)
            second = auth.auth_service.create_refresh_token(7)
            self.assertEqual(auth.AuthService()._decode(first, "access")["sub"], "7")
            self.assertEqual(auth.auth_service._decode(second, "refresh")["sub"], "7")

    def test_development_rejects_weak_non_empty_jwt_secrets(self):
        for secret in ("short", "   ", "change-me-to-a-random-secret", "CHANGE-ME" + "x" * 40):
            with self.subTest(secret=secret), self.assertRaises(ValidationError):
                self.settings(APP_ENV="development", JWT_SECRET=secret)

    def test_production_rejects_missing_weak_bootstrap_cors_and_bad_base_url(self):
        for secret in ("", "short", "change-me-to-a-random-secret", "change-me" + "x" * 40):
            with self.subTest(secret=secret), self.assertRaises(ValidationError):
                self.settings(
                    APP_ENV="production",
                    JWT_SECRET=secret,
                    APP_BASE_URL="https://app.example.com",
                    CORS_ORIGINS="https://app.example.com",
                )
        for option in ("ALLOW_REGISTRATION", "ALLOW_DEMO_LOGIN", "ALLOW_MOCK_PAYMENTS"):
            with self.subTest(option=option), self.assertRaises(ValidationError):
                self.settings(
                    APP_ENV="production",
                    JWT_SECRET=TEST_SECRET,
                    APP_BASE_URL="https://app.example.com",
                    CORS_ORIGINS="https://app.example.com",
                    **{option: True},
                )
        for bad_cors in ("", "*", "https://app.example.com,*"):
            with self.subTest(bad_cors=bad_cors), self.assertRaises(ValidationError):
                self.settings(
                    APP_ENV="production",
                    JWT_SECRET=TEST_SECRET,
                    APP_BASE_URL="https://app.example.com",
                    CORS_ORIGINS=bad_cors,
                )
        for bad_base_url in ("", "http://localhost:3000", "http://app.example.com", "https://localhost", "https://127.0.0.1"):
            with self.subTest(bad_base_url=bad_base_url), self.assertRaises(ValidationError):
                self.settings(
                    APP_ENV="production",
                    JWT_SECRET=TEST_SECRET,
                    APP_BASE_URL=bad_base_url,
                    CORS_ORIGINS="https://app.example.com",
                )
        prod = self.settings(
            APP_ENV="production",
            JWT_SECRET=TEST_SECRET,
            APP_BASE_URL="https://app.example.com",
            CORS_ORIGINS="https://app.example.com",
        )
        self.assertEqual(prod.JWT_SECRET, TEST_SECRET)
        self.assertEqual(prod.cors_origins_list(), ["https://app.example.com"])

    def test_production_requires_a_non_blank_openrouter_key(self):
        production = dict(
            APP_ENV="production",
            JWT_SECRET=TEST_SECRET,
            APP_BASE_URL="https://app.example.com",
            CORS_ORIGINS="https://app.example.com",
        )
        for key in ("", "   "):
            with self.subTest(key=key), self.assertRaisesRegex(ValidationError, "OPENROUTER_API_KEY"):
                self.settings(**production, OPENROUTER_API_KEY=key)
        self.assertEqual(self.settings(**production).APP_ENV, "production")

    def test_startup_validation_errors_do_not_echo_configured_values(self):
        provider_key = "sk-or-only-key"
        with self.assertRaises(ValidationError) as caught:
            self.settings(
                APP_ENV="production",
                JWT_SECRET=TEST_SECRET,
                APP_BASE_URL="https://app.example.com",
                CORS_ORIGINS="*",
                OPENROUTER_API_KEY=provider_key,
            )
        message = str(caught.exception)
        self.assertIn("CORS_ORIGINS", message)
        for leaked in ("input_value", TEST_SECRET[-12:], provider_key[:6]):
            self.assertNotIn(leaked, message)

    def test_extract_client_ip_respects_trusted_proxies_cidrs_and_multi_xff(self):
        settings = self.settings(TRUSTED_PROXIES="127.0.0.1,172.30.0.0/24")

        def _req(direct: str, raw_headers: list[tuple[bytes, bytes]]):
            return types.SimpleNamespace(
                client=types.SimpleNamespace(host=direct),
                headers=Headers(raw=raw_headers),
            )

        with patch.object(config, "get_settings", return_value=settings):
            # Untrusted direct peer cannot spoof XFF
            r_untrusted = _req("198.51.100.5", [(b"x-forwarded-for", b"203.0.113.9")])
            self.assertEqual(auth.extract_client_ip(r_untrusted), "198.51.100.5")

            # Trusted single IP honors XFF
            r_single = _req("127.0.0.1", [(b"x-forwarded-for", b"203.0.113.10")])
            self.assertEqual(auth.extract_client_ip(r_single), "203.0.113.10")

            # Trusted CIDR picks rightmost non-trusted client in multi-hop chain
            r_cidr = _req("172.30.0.5", [(b"x-forwarded-for", b"198.51.100.1, 203.0.113.20, 172.30.0.2")])
            self.assertEqual(auth.extract_client_ip(r_cidr), "203.0.113.20")

            # Multiple X-Forwarded-For headers are joined in order (rightmost trusted-hop wins)
            r_multi_hdr = _req(
                "172.30.0.5",
                [
                    (b"x-forwarded-for", b"198.51.100.77"),
                    (b"x-forwarded-for", b"203.0.113.88"),
                ],
            )
            self.assertEqual(auth.extract_client_ip(r_multi_hdr), "203.0.113.88")

            # X-Real-IP fallback when XFF absent
            r_real = _req("172.30.0.5", [(b"x-real-ip", b"203.0.113.42")])
            self.assertEqual(auth.extract_client_ip(r_real), "203.0.113.42")


class AuthRouteTests(AppRouteTestCase):
    TEST_SECRET = TEST_SECRET

    def test_public_endpoints_allowlist_is_exact(self):
        self.assertEqual(auth.PUBLIC_ENDPOINTS, EXPECTED_PUBLIC_ENDPOINTS)

    def test_generated_avatars_route_is_public_and_blocks_traversal(self):
        avatars_dir = self.data_dir / "avatars"
        avatars_dir.mkdir(parents=True, exist_ok=True)
        (avatars_dir / "greg_1234abcd.png").write_bytes(b"\x89PNG\r\n\x1a\nOK")

        ok = self.client.get("/api/avatars/greg_1234abcd.png")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.content, b"\x89PNG\r\n\x1a\nOK")

        self.assertEqual(self.client.get("/api/avatars/%2e%2e%2ftest.sqlite3").status_code, 404)
        self.assertEqual(self.client.get("/api/avatars/evil.svg").status_code, 404)

    def test_registration_login_refresh_and_me_use_one_contract(self):
        tokens = self.register()
        self.assertNotIn("password_hash", tokens["user"])
        me = self.client.get("/api/auth/me", headers=self.headers(tokens))
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["user"]["id"], tokens["user"]["id"])
        login = self.client.post(
            "/api/auth/login",
            json={
                "email": "OWNER@example.test",
                "password": "correct-password",
            },
        )
        self.assertEqual(login.status_code, 200)
        refreshed = self.client.post(
            "/api/auth/refresh",
            json={"refresh_token": tokens["refresh_token"]},
        )
        self.assertEqual(refreshed.status_code, 200)
        for result in (tokens, login.json(), refreshed.json()):
            self.assertEqual(set(result), {"access_token", "refresh_token", "token_type", "user"})
            self.assertEqual(result["token_type"], "bearer")
            self.assertEqual(self.client.get("/api/auth/me", headers=self.headers(result)).status_code, 200)
        wrong = self.client.post(
            "/api/auth/login",
            json={"email": "owner@example.test", "password": "wrong"},
        )
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(wrong.headers.get("www-authenticate"), "Bearer")

    def test_bootstrap_is_disabled_before_database_mutation(self):
        with patch.object(database, "create_user", new_callable=AsyncMock) as create:
            self.assertEqual(
                self.client.post(
                    "/api/auth/register",
                    json={"email": "new@example.test", "password": "password"},
                ).status_code,
                403,
            )
            self.assertEqual(self.client.post("/api/auth/demo").status_code, 403)
            me_res = self.client.get("/api/auth/me")
            self.assertEqual(me_res.status_code, 401)
            self.assertEqual(me_res.headers.get("www-authenticate"), "Bearer")
            create.assert_not_awaited()
        self.assertEqual(
            self.client.get("/api/auth/options").json(),
            {"registration_enabled": False, "demo_enabled": False},
        )

    def test_all_operational_routes_reject_unauthenticated_requests(self):
        expired = jwt.encode(
            {
                "sub": "1",
                "type": "access",
                "exp": datetime.now(timezone.utc) - timedelta(minutes=1),
            },
            TEST_SECRET,
            algorithm="HS256",
        )
        credentials = [
            None,
            "Basic invalid",
            "Bearer invalid",
            "Bearer " + expired,
            "Bearer " + auth.auth_service.create_refresh_token(1),
        ]
        checked = 0
        for route in _iter_api_routes(self.main.app.routes):
            for method in route.methods:
                if (method, route.path) in EXPECTED_PUBLIC_ENDPOINTS:
                    continue
                if (method, route.path) == ("GET", "/api/avatars/{filename}"):
                    continue
                path = re.sub(r"\{[^}]+\}", "1", route.path)
                for credential in credentials:
                    with self.subTest(path=path, method=method, credential=credential):
                        headers = {"Authorization": credential} if credential else {}
                        response = self.client.request(method, path, headers=headers, json={})
                        self.assertEqual(response.status_code, 401, response.text)
                        self.assertEqual(response.headers.get("www-authenticate"), "Bearer")
                checked += 1
        self.assertGreater(checked, 30)

    def test_unauthorized_skills_browser_and_code_never_reach_services(self):
        skills = Mock(create_skill=AsyncMock(), execute=AsyncMock())
        sandbox = Mock(execute=AsyncMock())
        with patch.object(self.main, "skill_manager", skills), \
             patch.object(self.main, "code_sandbox", sandbox), \
             patch.dict(sys.modules, {"app.browser": None}):
            for path, body in (
                ("/api/skills", {"name": "test", "code": "raise RuntimeError()"}),
                ("/api/skills/test/execute", {"function": "test"}),
                ("/api/code/execute", {"language": "python", "code": "print(1)"}),
                ("/api/browser/navigate", {"url": "https://example.test"}),
            ):
                self.assertEqual(self.client.post(path, json=body).status_code, 401)
        skills.create_skill.assert_not_awaited()
        skills.execute.assert_not_awaited()
        sandbox.execute.assert_not_awaited()

    def test_valid_token_reaches_skills_browser_and_streaming_handlers(self):
        tokens = self.register()
        skills = Mock(create_skill=AsyncMock(return_value={"name": "test"}))
        browser = types.ModuleType("app.browser")
        browser_instance = Mock(navigate=AsyncMock(return_value={"title": "test"}))
        browser.BrowserService = Mock(return_value=browser_instance)

        async def events(*args):
            yield {"type": "output", "text": "test"}

        sandbox = Mock(execute_streaming=events)
        with patch.object(self.main, "skill_manager", skills), \
             patch.object(self.main, "code_sandbox", sandbox), \
             patch.dict(sys.modules, {"app.browser": browser}):
            headers = self.headers(tokens)
            result = self.client.post(
                "/api/skills",
                headers=headers,
                json={"name": "test", "code": "# test"},
            )
            self.assertEqual(result.status_code, 200, result.text)
            skills.create_skill.assert_awaited_once()
            result = self.client.post(
                "/api/browser/navigate",
                headers=headers,
                json={"url": "https://example.test"},
            )
            self.assertEqual(result.status_code, 200, result.text)
            browser_instance.navigate.assert_awaited_once_with("https://example.test")
            result = self.client.post(
                "/api/code/execute/stream",
                headers=headers,
                json={"language": "python", "code": "print(1)"},
            )
            self.assertEqual(result.status_code, 200, result.text)
            self.assertIn("text/event-stream", result.headers["content-type"])
            self.assertIn("data: [DONE]", result.text)

    def test_demo_tokens_stop_working_when_demo_is_disabled(self):
        self.settings.ALLOW_DEMO_LOGIN = True
        response = self.client.post("/api/auth/demo")
        self.assertEqual(response.status_code, 200, response.text)
        tokens = response.json()
        self.assertEqual(self.client.get("/api/auth/me", headers=self.headers(tokens)).status_code, 200)
        self.settings.ALLOW_DEMO_LOGIN = False
        me_res = self.client.get("/api/auth/me", headers=self.headers(tokens))
        self.assertEqual(me_res.status_code, 401)
        self.assertEqual(me_res.headers.get("www-authenticate"), "Bearer")
        ref_res = self.client.post("/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
        self.assertEqual(ref_res.status_code, 401)
        self.assertEqual(ref_res.headers.get("www-authenticate"), "Bearer")

    def test_inactive_account_is_rejected_across_login_me_and_refresh(self):
        tokens = self.register()

        async def _deactivate():
            async with database._connect() as conn:
                await conn.execute("UPDATE users SET is_active = 0 WHERE id = ?", (tokens["user"]["id"],))
                await conn.commit()

        asyncio.run(_deactivate())

        login_res = self.client.post(
            "/api/auth/login",
            json={"email": "owner@example.test", "password": "correct-password"},
        )
        self.assertEqual(login_res.status_code, 401)
        self.assertEqual(login_res.headers.get("www-authenticate"), "Bearer")

        me_res = self.client.get("/api/auth/me", headers=self.headers(tokens))
        self.assertEqual(me_res.status_code, 401)
        self.assertEqual(me_res.headers.get("www-authenticate"), "Bearer")

        ref_res = self.client.post("/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
        self.assertEqual(ref_res.status_code, 401)
        self.assertEqual(ref_res.headers.get("www-authenticate"), "Bearer")

    def test_bad_or_missing_jwt_subjects_return_401(self):
        for subject in (None, "", "abc", "-1", "0", "1.5", "9" * 5000):
            payload = {"type": "access", "exp": datetime.now(timezone.utc) + timedelta(minutes=1)}
            if subject is not None:
                payload["sub"] = subject
            token = jwt.encode(payload, TEST_SECRET, algorithm="HS256")
            with self.subTest(subject=str(subject)[:20]):
                res = self.client.get("/api/auth/me", headers={"Authorization": "Bearer " + token})
                self.assertEqual(res.status_code, 401)
                self.assertEqual(res.headers.get("www-authenticate"), "Bearer")

    def test_public_auth_metadata_and_health_remain_accessible(self):
        self.assertEqual(self.client.get("/api/auth/options").status_code, 200)
        self.assertEqual(self.client.get("/api/health").status_code, 200)

    def test_login_rate_limiting_enforces_429_after_threshold(self):
        self.register()
        for _ in range(5):
            res = self.client.post(
                "/api/auth/login",
                json={"email": "owner@example.test", "password": "wrong-password"},
            )
            self.assertEqual(res.status_code, 401)
        throttled = self.client.post(
            "/api/auth/login",
            json={"email": "owner@example.test", "password": "wrong-password"},
        )
        self.assertEqual(throttled.status_code, 429)
        self.assertIn("Retry-After", throttled.headers)
        self.assertIn("Too many login attempts", throttled.json()["detail"])

    def test_login_rate_limiting_blocks_multi_email_spray_from_same_ip(self):
        self.register()
        for idx in range(5):
            res = self.client.post(
                "/api/auth/login",
                json={"email": f"spray{idx}@example.test", "password": "wrong-password"},
            )
            self.assertEqual(res.status_code, 401)
        throttled = self.client.post(
            "/api/auth/login",
            json={"email": "spray5@example.test", "password": "wrong-password"},
        )
        self.assertEqual(throttled.status_code, 429)
        self.assertIn("Retry-After", throttled.headers)

    def test_untrusted_x_forwarded_for_cannot_bypass_rate_limiter(self):
        self.register()
        for idx in range(5):
            res = self.client.post(
                "/api/auth/login",
                headers={"X-Forwarded-For": f"203.0.113.{10 + idx}"},
                json={"email": "owner@example.test", "password": "wrong-password"},
            )
            self.assertEqual(res.status_code, 401)
        throttled = self.client.post(
            "/api/auth/login",
            headers={"X-Forwarded-For": "203.0.113.99"},
            json={"email": "owner@example.test", "password": "wrong-password"},
        )
        self.assertEqual(throttled.status_code, 429)

    def test_token_refresh_rate_limiting_enforces_429(self):
        tokens = self.register()
        for _ in range(20):
            res = self.client.post("/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
            self.assertEqual(res.status_code, 200)
        throttled = self.client.post("/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
        self.assertEqual(throttled.status_code, 429)
        self.assertIn("Retry-After", throttled.headers)
        self.assertIn("Too many token refresh attempts", throttled.json()["detail"])

    def test_refresh_preserves_500_on_unexpected_infrastructure_error(self):
        tokens = self.register()
        with patch.object(database, "get_user_by_id", side_effect=RuntimeError("sqlite locked")):
            res = self.client.post(
                "/api/auth/refresh",
                json={"refresh_token": tokens["refresh_token"]},
            )
        self.assertEqual(res.status_code, 500)
        self.assertEqual(res.json()["detail"], "Authentication service temporarily unavailable.")

    def test_ipv6_64_normalization_and_per_account_login_rate_limit(self):
        limiter = auth.AuthRateLimiter(login_max=3, login_window=60, login_account_max=5, login_account_window=300)
        self.settings.AUTH_RATE_LIMIT_LOGIN_MAX_ATTEMPTS = 3
        # Distinct IPv6 addresses inside the same /64 share one IP bucket
        for host_suffix in ("1", "2", "3"):
            limiter.check_login(f"2001:db8:abcd:1234::{host_suffix}", f"u{host_suffix}@example.test")
        with self.assertRaises(Exception) as ctx:
            limiter.check_login("2001:db8:abcd:1234::ffff", "u4@example.test")
        self.assertEqual(getattr(ctx.exception, "status_code", None), 429)

        # Rotating distinct IPv4 addresses against one email still trips the per-account cap
        limiter.reset()
        self.settings.AUTH_RATE_LIMIT_LOGIN_MAX_ATTEMPTS = 2
        # account_limit = max(5, 2 * 5) = 10
        for idx in range(10):
            limiter.check_login(f"198.51.100.{idx + 1}", "target@example.test")
        with self.assertRaises(Exception) as acct_ctx:
            limiter.check_login("198.51.100.99", "target@example.test")
        self.assertEqual(getattr(acct_ctx.exception, "status_code", None), 429)

    def test_register_duplicate_409_invalid_email_422_and_rate_limit_429(self):
        self.settings.ALLOW_REGISTRATION = True
        first = self.client.post(
            "/api/auth/register",
            json={"email": "dup@example.test", "password": "strong-password-1", "display_name": "One"},
        )
        self.assertEqual(first.status_code, 200)

        dup = self.client.post(
            "/api/auth/register",
            json={"email": "DUP@example.test", "password": "strong-password-2", "display_name": "Two"},
        )
        self.assertEqual(dup.status_code, 409)

        bad_email = self.client.post(
            "/api/auth/register",
            json={"email": "bad\r\nBcc:evil@example.test", "password": "strong-password-3"},
        )
        self.assertEqual(bad_email.status_code, 422)

        # Exhaust remaining registration attempts (5 total per window) -> 429
        for idx in range(3):
            res = self.client.post(
                "/api/auth/register",
                json={"email": f"extra{idx}@example.test", "password": "strong-password-9"},
            )
            self.assertEqual(res.status_code, 200)
        throttled = self.client.post(
            "/api/auth/register",
            json={"email": "extra99@example.test", "password": "strong-password-9"},
        )
        self.assertEqual(throttled.status_code, 429)

    def test_sliding_window_rate_limiter_ipv4_mapped_and_spray_eviction(self):
        from app import rate_limit

        self.assertEqual(rate_limit.normalize_ip_for_rate_limit("::ffff:192.0.2.55"), "192.0.2.55")
        rl = rate_limit.SlidingWindowRateLimiter()
        with patch.object(rate_limit.SlidingWindowRateLimiter, "_MAX_REGISTRY_KEYS", 8):
            # Attacker fills their bucket to 3/3 hits
            for _ in range(3):
                rl.check("login", "hot-attacker", 3, 60, "login")
            # Spray 20 single-hit IPs past _MAX_REGISTRY_KEYS -> hot attacker bucket must NOT be evicted
            for i in range(20):
                rl.check("login", f"spray-{i}", 3, 60, "login")
            self.assertLessEqual(len(rl._buckets["login"]), 8)
            with self.assertRaises(Exception) as ctx:
                rl.check("login", "hot-attacker", 3, 60, "login")
            self.assertEqual(getattr(ctx.exception, "status_code", None), 429)

    def test_sliding_window_rate_limiter_stale_prune_preserves_active_and_cap_one(self):
        from app import rate_limit

        rl = rate_limit.SlidingWindowRateLimiter()
        now = 1000.0
        with patch.object(rate_limit.SlidingWindowRateLimiter, "_MAX_REGISTRY_KEYS", 6), \
             patch("app.rate_limit.time.monotonic", side_effect=lambda: now):
            # Seed 2 stale entries and 4 active entries (= cap 6).
            rl._buckets["login"] = {
                "stale-1": [now - 120.0],
                "stale-2": [now - 90.0],
                "active-1": [now - 10.0],
                "active-2": [now - 8.0],
                "active-3": [now - 5.0],
                "active-4": [now - 2.0],
            }
            # Adding one new key should remove only stale keys and keep ALL 4 active keys.
            rl.check("login", "new-key", 5, 60, "login")
            for active_key in ("active-1", "active-2", "active-3", "active-4", "new-key"):
                self.assertIn(active_key, rl._buckets["login"])
            self.assertNotIn("stale-1", rl._buckets["login"])
            self.assertNotIn("stale-2", rl._buckets["login"])

            # Fill to exact cap (6 active keys); existing key hitting again must NOT evict itself.
            rl.check("login", "active-5", 2, 60, "login")
            self.assertEqual(len(rl._buckets["login"]), 6)
            rl.check("login", "active-5", 2, 60, "login")
            self.assertEqual(len(rl._buckets["login"]), 6)
            with self.assertRaises(Exception) as ctx:
                rl.check("login", "active-5", 2, 60, "login")
            self.assertEqual(getattr(ctx.exception, "status_code", None), 429)

        # _MAX_REGISTRY_KEYS == 1 keeps existing key until 429 and caps new keys at size 1.
        rl_one = rate_limit.SlidingWindowRateLimiter()
        with patch.object(rate_limit.SlidingWindowRateLimiter, "_MAX_REGISTRY_KEYS", 1):
            rl_one.check("login", "solo", 2, 60, "login")
            rl_one.check("login", "solo", 2, 60, "login")
            with self.assertRaises(Exception) as ctx_one:
                rl_one.check("login", "solo", 2, 60, "login")
            self.assertEqual(getattr(ctx_one.exception, "status_code", None), 429)
            rl_one.check("login", "other", 2, 60, "login")
            self.assertLessEqual(len(rl_one._buckets["login"]), 1)
            self.assertIn("other", rl_one._buckets["login"])


if __name__ == "__main__":
    unittest.main()
