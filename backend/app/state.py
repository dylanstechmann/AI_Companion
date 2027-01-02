"""
AI Companion – Shared Application State & Service Accessors
===========================================================
Provides centralized accessors backed by ``app.state`` with clean fallbacks to
``app.main`` module attributes so unit tests patching ``app.main.<service>``
without running FastAPI's lifespan continue to work seamlessly.
"""

from __future__ import annotations

import inspect
import logging
import sys
from typing import Any, Optional

from fastapi import FastAPI

from app import config

logger = logging.getLogger(__name__)

_active_app: Optional[FastAPI] = None


def register_app(app: Optional[FastAPI]) -> None:
    """Register the active FastAPI instance so non-request callers resolve app.state first."""
    global _active_app
    _active_app = app


def _main_module() -> Any:
    return sys.modules.get("app.main")


def _state_or_main(app: Optional[FastAPI], attr: str) -> Any:
    target_app = app if app is not None else _active_app
    if target_app is not None:
        val = getattr(target_app.state, attr, None)
        if val is not None:
            return val
        main_mod = getattr(target_app.state, "_main_module", None)
        if main_mod is not None:
            val = getattr(main_mod, attr, None)
            if val is not None:
                return val
    main_mod = _main_module()
    if main_mod is not None:
        return getattr(main_mod, attr, None)
    return None


def get_stt_service(app: Optional[FastAPI] = None) -> Any:
    return _state_or_main(app, "stt_service")


def get_llm_service(app: Optional[FastAPI] = None) -> Any:
    return _state_or_main(app, "llm_service")


def get_memory_manager(app: Optional[FastAPI] = None) -> Any:
    return _state_or_main(app, "memory_manager")


def get_code_sandbox(app: Optional[FastAPI] = None) -> Any:
    return _state_or_main(app, "code_sandbox")


def get_skill_manager(app: Optional[FastAPI] = None) -> Any:
    return _state_or_main(app, "skill_manager")


def get_research_runner(app: Optional[FastAPI] = None) -> Any:
    """Return the shared ResearchJobRunner from app.state, initializing lazily when absent."""
    target_app = app if app is not None else _active_app
    if target_app is not None:
        runner = getattr(target_app.state, "research_runner", None)
        if runner is not None:
            return runner
        from app.research import ResearchJobRunner  # noqa: PLC0415

        runner = ResearchJobRunner()
        target_app.state.research_runner = runner
        return runner
    from app.research import ResearchJobRunner  # noqa: PLC0415

    return ResearchJobRunner()


def get_stt_mode(app: Optional[FastAPI] = None) -> str:
    """Return effective STT mode (app.state runtime override or configured Settings)."""
    target_app = app if app is not None else _active_app
    if target_app is not None:
        override = getattr(target_app.state, "stt_mode_override", None)
        if override in ("local", "cloud"):
            return override
    return config.get_settings().STT_MODE


def set_stt_mode(app: Optional[FastAPI], mode: str) -> str:
    """Store a runtime STT mode override on *app.state* without mutating Settings."""
    if mode not in ("local", "cloud"):
        raise ValueError(f"Unsupported stt_mode: {mode!r}")
    target_app = app if app is not None else _active_app
    if target_app is not None:
        target_app.state.stt_mode_override = mode
    return mode


def get_browser_service(app: Optional[FastAPI] = None) -> Any:
    """Return shared BrowserService from app.state or app.browser module."""
    target_app = app if app is not None else _active_app
    if target_app is not None:
        bs = getattr(target_app.state, "browser_service", None)
        if bs is not None:
            return bs

    browser_mod = sys.modules.get("app.browser")
    if browser_mod is None:
        import app.browser as browser_mod  # noqa: PLC0415

    factory = getattr(browser_mod, "get_browser_service", None)
    if callable(factory):
        bs = factory()
    else:
        bs = browser_mod.BrowserService()

    # Only cache real BrowserService instances on app.state when lifespan is active.
    if target_app is not None and getattr(target_app.state, "lifespan_active", False):
        target_app.state.browser_service = bs
    return bs


async def get_tts_client(app: Optional[FastAPI] = None) -> Any:
    """Return a shared, timed-out AsyncOpenAI client for TTS."""
    import openai  # noqa: PLC0415

    settings = config.get_settings()
    target_key = settings.TTS_API_KEY
    target_url = settings.TTS_BASE_URL
    target_app = app if app is not None else _active_app

    if target_app is not None:
        existing = getattr(target_app.state, "tts_client", None)
        existing_cfg = getattr(target_app.state, "tts_client_cfg", None)
        if existing is not None and existing_cfg == (target_key, target_url):
            return existing
        client = openai.AsyncOpenAI(
            api_key=target_key,
            base_url=target_url,
            timeout=60.0,
        )
        target_app.state.tts_client = client
        target_app.state.tts_client_cfg = (target_key, target_url)
        if existing is not None:
            await _maybe_close(existing, "tts_client")
        return client

    return openai.AsyncOpenAI(
        api_key=target_key,
        base_url=target_url,
        timeout=60.0,
    )


async def _maybe_close(obj: Any, label: str) -> None:
    if obj is None:
        return
    for method_name in ("close", "aclose"):
        closer = getattr(obj, method_name, None)
        if callable(closer):
            try:
                res = closer()
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.warning("Failed to close %s during shutdown.", label, exc_info=True)
            return


async def close_shared_services(app: Optional[FastAPI] = None) -> None:
    """Close shared clients and subprocesses on application shutdown."""
    global _active_app
    closed_ids: set[int] = set()

    async def _close_once(obj: Any, label: str) -> None:
        if obj is None or id(obj) in closed_ids:
            return
        closed_ids.add(id(obj))
        await _maybe_close(obj, label)

    if app is not None:
        research_runner = getattr(app.state, "research_runner", None)
        if research_runner is not None:
            await _close_once(research_runner, "research_runner")
            app.state.research_runner = None

        for attr in (
            "browser_service",
            "tts_client",
            "stt_service",
            "llm_service",
            "memory_manager",
            "code_sandbox",
            "skill_manager",
        ):
            await _close_once(getattr(app.state, attr, None), attr)
            setattr(app.state, attr, None)
        app.state.tts_client_cfg = None
        app.state.stt_mode_override = None
        app.state.lifespan_active = False

    if app is None or app is _active_app:
        _active_app = None

    # Clean up lazily-created module singletons through their public close APIs.
    for mod_name, closer_name, label in (
        ("app.browser", "close_browser_service", "browser_service"),
        ("app.payments", "close_payment_service", "payment_service"),
        ("app.avatar_generator", "close_avatar_generator", "avatar_generator"),
        ("app.avatar3d_service", "close_avatar3d_service", "avatar3d_service"),
        ("app.notifications", "close_notification_service", "notification_service"),
        ("app.tools", "close_fallback_services", "fallback_tool_services"),
    ):
        try:
            mod = sys.modules.get(mod_name)
            if mod is None:
                continue
            close_fn = getattr(mod, closer_name, None)
            if callable(close_fn):
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
        except Exception:
            logger.debug("%s cleanup skipped.", label, exc_info=True)
