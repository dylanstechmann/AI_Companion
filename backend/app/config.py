"""
AI Companion – Application Configuration
=========================================
Loads all configuration from environment variables (or a ``.env`` file in the
project root).  Uses *pydantic-settings* ``BaseSettings`` so values are
validated at startup.  Access the singleton via ``get_settings()``.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application-wide settings, populated from environment / ``.env``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Startup errors reach logs; never echo configured secrets back in them.
        hide_input_in_errors=True,
    )

    # ---- OpenRouter / LLM ---------------------------------------------------
    OPENROUTER_API_KEY: str = ""
    LLM_MODEL: str = "openai/gpt-4o"

    # ---- Speech-to-Text -----------------------------------------------------
    STT_MODE: Literal["local", "cloud"] = "local"
    WHISPER_MODEL: str = "large-v3"
    WHISPER_DEVICE: str = "cuda"  # "cuda" | "cpu"
    STT_API_KEY: str = ""
    STT_BASE_URL: str = "https://api.openai.com/v1"

    # ---- Image Generation ---------------------------------------------------
    IMAGE_API_KEY: str = ""
    IMAGE_BASE_URL: str = "https://api.openai.com/v1"

    # ---- Video Clips --------------------------------------------------------
    # Read only by the optional skill in backend/skill_examples/video_clip.
    FAL_KEY: str = ""
    MEDIA_VIDEO_MODEL: str = ""
    MEDIA_DAILY_LIMIT: int = 5

    # ---- Storage / Paths ----------------------------------------------------
    DATA_DIR: str = "data"
    SANDBOX_DIR: str = ""
    SKILLS_DIR: str = ""
    MAX_UPLOAD_BYTES: int = 10 * 1024 * 1024

    # ---- Database ------------------------------------------------------------
    DATABASE_PATH: str = "data/companion.db"

    # ---- ChromaDB / Embeddings -----------------------------------------------
    CHROMA_PERSIST_DIR: str = "data/chroma"
    EMBEDDING_MODEL: str = "openai/text-embedding-3-small"

    # ---- Code Sandbox --------------------------------------------------------
    SANDBOX_TIMEOUT_SECONDS: int = 30
    SANDBOX_MAX_OUTPUT_BYTES: int = 1_048_576
    SANDBOX_MAX_CONCURRENCY: int = 4
    SANDBOX_MAX_MEMORY_BYTES: int = Field(2 * 1024 * 1024 * 1024, ge=256 * 1024 * 1024)
    SANDBOX_MAX_JAVASCRIPT_MEMORY_BYTES: int = Field(8 * 1024 * 1024 * 1024, ge=1024 * 1024 * 1024)
    SANDBOX_MAX_OPEN_FILES: int = Field(64, ge=16)
    SANDBOX_ALLOW_LLM_TOOL: bool = False
    SANDBOX_ALLOW_LLM_EMAIL_TOOL: bool = False

    # ---- Research / Web ------------------------------------------------------
    TAVILY_API_KEY: str = ""
    PROXY_URL: str = ""
    CRAWL_DELAY_SECONDS: float = 2.0

    # ---- Text-to-Speech ------------------------------------------------------
    # Dedicated API key for TTS (OpenAI-compatible). Never falls back to
    # OPENROUTER_API_KEY because OpenRouter does not proxy audio endpoints.
    TTS_API_KEY: str = ""
    TTS_BASE_URL: str = "https://api.openai.com/v1"
    TTS_MODEL: str = "tts-1"  # "tts-1" or "tts-1-hd"
    TTS_VOICE: str = "alloy"

    # ---- Web / CORS / Logging ------------------------------------------------
    APP_ENV: Literal["development", "production"] = "development"
    APP_BASE_URL: str = "http://localhost:3000"
    CORS_ORIGINS: str = "http://localhost:3000,http://127.0.0.1:3000"
    TRUSTED_PROXIES: str = "127.0.0.1,::1"
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    @field_validator("LOG_LEVEL", mode="before")
    @classmethod
    def normalize_log_level(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    # ---- Auth / JWT ----------------------------------------------------------
    ALLOW_REGISTRATION: bool = False
    ALLOW_DEMO_LOGIN: bool = False
    JWT_SECRET: str = ""
    JWT_ALGORITHM: Literal["HS256"] = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    AUTH_RATE_LIMIT_LOGIN_MAX_ATTEMPTS: int = 5
    AUTH_RATE_LIMIT_LOGIN_WINDOW_SECONDS: int = 60
    AUTH_RATE_LIMIT_REFRESH_MAX_ATTEMPTS: int = 20
    AUTH_RATE_LIMIT_REFRESH_WINDOW_SECONDS: int = 60
    AUTH_RATE_LIMIT_REGISTER_MAX_ATTEMPTS: int = 5
    AUTH_RATE_LIMIT_REGISTER_WINDOW_SECONDS: int = 60
    AUTH_RATE_LIMIT_DEMO_MAX_ATTEMPTS: int = 10
    AUTH_RATE_LIMIT_DEMO_WINDOW_SECONDS: int = 60

    # ---- Email (SMTP) --------------------------------------------------------
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    EMAIL_FROM: str = ""

    # ---- Payments / Billing --------------------------------------------------
    ALLOW_MOCK_PAYMENTS: bool = False

    # ---- Bitcoin / Lightning (BTCPay Server) ---------------------------------
    BTCPAY_URL: str = ""
    BTCPAY_API_KEY: str = ""
    BTCPAY_STORE_ID: str = ""
    BTCPAY_WEBHOOK_SECRET: str = ""

    # ---- Stripe Config ------------------------------------------------------
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""

    # ---- PayPal Config ------------------------------------------------------
    PAYPAL_CLIENT_ID: str = ""
    PAYPAL_SECRET: str = ""
    PAYPAL_MODE: str = "sandbox"

    # ---- Exchange Config ----------------------------------------------------
    EXCHANGE_API_KEY: str = ""
    EXCHANGE_API_SECRET: str = ""
    EXCHANGE_NAME: str = ""

    # ---- Ready Player Me (3D Avatars) ---------------------------------------
    RPM_API_KEY: str = ""
    RPM_API_BASE_URL: str = "https://api.readyplayer.me/v1"
    RPM_SUBDOMAIN: str = ""  # e.g. "myapp" -> https://myapp.readyplayer.me

    # ---- Web Push (VAPID) ---------------------------------------------------
    # Generate keys outside the repository (to avoid committing *.pem files):
    #   `vapid --gen --applicationServerKey`
    # (or `python3 -m py_vapid.main --gen --applicationServerKey`)
    # Use the URL-safe base64 Application Server Key for VAPID_PUBLIC_KEY and
    # the matching private key / PEM path for VAPID_PRIVATE_KEY.
    # When both keys are present, the backend delivers REAL web push messages via
    # pywebpush. When unset, notification delivery is skipped (and logged) rather
    # than silently faked.
    VAPID_PUBLIC_KEY: str = ""
    VAPID_PRIVATE_KEY: str = ""
    VAPID_SUBJECT: str = "mailto:admin@example.com"

    def cors_origins_list(self) -> list[str]:
        """Return parsed, non-empty CORS origin strings."""
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    def trusted_proxies_list(self) -> list[str]:
        """Return parsed, non-empty trusted proxy IP/CIDR entries."""
        return [p.strip() for p in self.TRUSTED_PROXIES.split(",") if p.strip()]

    def resolved_sandbox_dir(self) -> Path:
        """Return a writable sandbox directory path."""
        if self.SANDBOX_DIR.strip():
            return Path(self.SANDBOX_DIR.strip()).resolve()
        docker_dir = Path("/app/sandbox")
        if docker_dir.exists() and os.access(docker_dir, os.W_OK):
            return docker_dir
        if Path("/app").exists() and os.access(Path("/app"), os.W_OK):
            return docker_dir
        return Path("sandbox").resolve()

    def resolved_skills_dir(self) -> Path:
        """Return a writable skills directory path."""
        if self.SKILLS_DIR.strip():
            return Path(self.SKILLS_DIR.strip()).resolve()
        custom_data_dir = self.DATA_DIR.strip()
        if custom_data_dir and custom_data_dir != "data":
            return (Path(custom_data_dir) / "skills").resolve()
        docker_dir = Path("/app/data/skills")
        if docker_dir.exists() and os.access(docker_dir, os.W_OK):
            return docker_dir
        if Path("/app/data").exists() and os.access(Path("/app/data"), os.W_OK):
            return docker_dir
        return (Path(self.DATA_DIR) / "skills").resolve()

    @model_validator(mode="after")
    def validate_auth_configuration(self) -> "Settings":
        if self.JWT_SECRET and (
            len(self.JWT_SECRET.strip()) < 32
            or self.JWT_SECRET.strip().lower().startswith("change-me")
        ):
            raise ValueError("JWT_SECRET must be a generated secret of at least 32 characters.")
        if self.APP_ENV == "production":
            if not self.JWT_SECRET:
                raise ValueError("JWT_SECRET is required in production.")
            if self.ALLOW_DEMO_LOGIN or self.ALLOW_REGISTRATION:
                raise ValueError("Demo access and registration must be disabled in production.")
            if self.ALLOW_MOCK_PAYMENTS:
                raise ValueError("ALLOW_MOCK_PAYMENTS must be False in production.")
            if not self.OPENROUTER_API_KEY.strip():
                raise ValueError("OPENROUTER_API_KEY is required in production.")
            origins = self.cors_origins_list()
            if not origins or "*" in origins:
                raise ValueError("CORS_ORIGINS must specify explicit origins (not empty or '*') in production.")
            base_url = self.APP_BASE_URL.strip()
            if not base_url.startswith("https://") or any(
                host in base_url.lower() for host in ("://localhost", "://127.0.0.1", "://[::1]")
            ):
                raise ValueError(
                    "APP_BASE_URL must be a non-localhost https:// URL in production."
                )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached singleton ``Settings`` instance."""
    return Settings()  # type: ignore[call-arg]
