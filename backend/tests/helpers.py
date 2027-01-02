from __future__ import annotations

import asyncio
import importlib
import logging
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app import auth, config, database, notifications, payments  # noqa: E402


def _clear_app_modules() -> None:
    for name in list(sys.modules):
        if name == "app.main" or name == "app.routers" or name.startswith("app.routers."):
            sys.modules.pop(name, None)


class AppRouteTestCase(unittest.TestCase):
    """Base test case patching config.get_settings BEFORE importing app.main.

    Ensures import-time middleware (CORS, logging) and all routers bind to the
    isolated per-test settings and temporary SQLite database.
    """

    TEST_SECRET = "shared-route-test-secret-" * 2

    def make_settings(self, temp_dir: Path) -> config.Settings:
        return config.Settings(
            _env_file=None,
            APP_ENV="development",
            APP_BASE_URL="https://app.example.test",
            JWT_SECRET=self.TEST_SECRET,
            ALLOW_REGISTRATION=False,
            ALLOW_DEMO_LOGIN=False,
            ALLOW_MOCK_PAYMENTS=False,
            DATABASE_PATH=str(temp_dir / "test.sqlite3"),
            DATA_DIR=str(temp_dir / "data"),
            CORS_ORIGINS="http://localhost:3000",
        )

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.temp_dir = Path(self.directory.name)
        self.data_dir = self.temp_dir / "data"
        self.settings = self.make_settings(self.temp_dir)

        self._settings_patcher = patch.object(config, "get_settings", return_value=self.settings)
        self._settings_patcher.start()
        self.addCleanup(self._settings_patcher.stop)

        _clear_app_modules()
        self.addCleanup(_clear_app_modules)

        previous_cwd = Path.cwd()
        try:
            os.chdir(self.directory.name)
            self.main = importlib.import_module("app.main")
        finally:
            os.chdir(previous_cwd)

        logging.getLogger("httpx").setLevel(logging.WARNING)
        payments.reset_payment_service()
        self.addCleanup(payments.reset_payment_service)
        notifications.reset_notification_service()
        self.addCleanup(notifications.reset_notification_service)
        auth.auth_service.rate_limiter.reset()
        self.addCleanup(auth.auth_service.rate_limiter.reset)

        asyncio.run(database.init_db())
        self.client = TestClient(self.main.app)
        self.addCleanup(self.client.close)

    def register(
        self,
        email: str = "owner@example.test",
        password: str = "correct-password",
        display_name: str = "Owner",
    ) -> dict:
        self.settings.ALLOW_REGISTRATION = True
        response = self.client.post(
            "/api/auth/register",
            json={"email": email, "password": password, "display_name": display_name},
        )
        self.settings.ALLOW_REGISTRATION = False
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def register_and_fund(
        self,
        email: str = "user@example.test",
        credits: float = 100.0,
        password: str = "strong-password",
    ) -> dict:
        data = self.register(email=email, password=password, display_name="Tester")
        if credits > 0:
            asyncio.run(database.add_user_credits(data["user"]["id"], credits))
        return data

    @staticmethod
    def headers(tokens: dict) -> dict[str, str]:
        return {"Authorization": f"Bearer {tokens['access_token']}"}
