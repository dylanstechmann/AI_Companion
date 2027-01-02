"""
AI Companion – FastAPI Application Entry-Point
================================================
Assembles the FastAPI application, lifespan services, middleware, and
domain routers under the ``/api/`` prefix.

Run locally from the repository root::

    uvicorn --app-dir backend app.main:app --host 127.0.0.1 --port 8000 --reload
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
import inspect
import logging
import re
import sys
import uuid

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import config, state
from app.auth import require_api_user
from app.database import init_db, seed_defaults
from app.http_utils import sanitize_log_value
from app.llm import LLMService
from app.memory import MemoryManager
from app.routers import (
    agents,
    auth,
    browser,
    characters,
    chat,
    media,
    notifications,
    payments,
    skills,
    system,
    tools,
)
from app.research import ResearchJobRunner
from app.sandbox import CodeSandbox
from app.stt import STTService

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

_orig_record_factory = logging.getLogRecordFactory()
if not getattr(_orig_record_factory, "_ai_companion_request_id", False):
    def _record_factory(*args, **kwargs):
        record = _orig_record_factory(*args, **kwargs)
        record.request_id = request_id_var.get()
        return record

    _record_factory._ai_companion_request_id = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(_record_factory)

_settings = config.get_settings()
logging.basicConfig(
    level=getattr(logging, _settings.LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)-8s | %(request_id)s | %(name)s | %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

# ---------------------------------------------------------------------------
# Singleton service instances (populated during lifespan; patchable in tests)
# ---------------------------------------------------------------------------
stt_service: STTService | None = None
llm_service: LLMService | None = None
memory_manager: MemoryManager | None = None
code_sandbox: CodeSandbox | None = None
skill_manager = None


class RequestIDMiddleware:
    """Pure ASGI middleware propagating X-Request-ID into logs and all responses (including 500s)."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        incoming_id = ""
        for raw_key, raw_val in scope.get("headers") or ():
            if raw_key.lower() == b"x-request-id":
                incoming_id = raw_val.decode("latin-1").strip()
                break

        request_id = (
            incoming_id if _SAFE_REQUEST_ID_RE.match(incoming_id) else uuid.uuid4().hex
        )
        scope.setdefault("state", {})["request_id"] = request_id
        token = request_id_var.set(request_id)

        async def send_with_request_id(message) -> None:
            if message.get("type") == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != b"x-request-id"
                ]
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            request_id_var.reset(token)


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup / shutdown lifecycle hook."""
    global stt_service, llm_service, memory_manager, code_sandbox, skill_manager

    logger.info("Starting AI Companion backend…")
    settings = config.get_settings()
    logging.getLogger().setLevel(getattr(logging, settings.LOG_LEVEL, logging.INFO))
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    app.state.lifespan_active = True
    app.state.research_runner = ResearchJobRunner()
    state.register_app(app)

    # Database
    await init_db()
    await seed_defaults()
    await ResearchJobRunner.recover_interrupted_jobs()

    # Skill manager
    try:
        from app.skills import SkillManager  # noqa: PLC0415

        skill_manager = SkillManager()
        skill_manager.load_all()
        logger.info("SkillManager loaded %d skills.", len(skill_manager.loaded_skills))
    except Exception:
        skill_manager = None
        logger.warning("SkillManager failed to initialise.", exc_info=True)

    # Core services
    stt_service = STTService()
    memory_manager = MemoryManager()
    if settings.OPENROUTER_API_KEY.strip():
        llm_params = inspect.signature(LLMService.__init__).parameters
        if "skill_manager" in llm_params:
            llm_service = LLMService(memory=memory_manager, skill_manager=skill_manager)
        else:
            llm_service = LLMService(memory=memory_manager)
    else:
        llm_service = None
        logger.warning("OPENROUTER_API_KEY is unset; OpenRouter-backed features are disabled.")
    code_sandbox = CodeSandbox()

    app.state.stt_service = stt_service
    app.state.memory_manager = memory_manager
    app.state.llm_service = llm_service
    app.state.code_sandbox = code_sandbox
    app.state.skill_manager = skill_manager

    logger.info("Backend startup complete.")
    try:
        yield
    finally:
        logger.info("Shutting down AI Companion backend…")
        await state.close_shared_services(app)
        stt_service = None
        llm_service = None
        memory_manager = None
        code_sandbox = None
        skill_manager = None


# ---------------------------------------------------------------------------
# App assembly
# ---------------------------------------------------------------------------

app = FastAPI(
    title="AI Companion API",
    version="0.1.0",
    description="Backend for the AI Companion application.",
    lifespan=lifespan,
    dependencies=[Depends(require_api_user)],
)
app.state._main_module = sys.modules[__name__]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_settings.cors_origins_list(),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
    expose_headers=["X-Request-ID", "Retry-After"],
)
# Registered after CORSMiddleware so RequestIDMiddleware wraps CORS and exception handling.
app.add_middleware(RequestIDMiddleware)

for _router in (
    system.router,
    auth.router,
    characters.router,
    chat.router,
    media.router,
    tools.router,
    agents.router,
    skills.router,
    browser.router,
    payments.router,
    notifications.router,
):
    app.include_router(_router)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Return structured 500 JSON with X-Request-ID preserved on unhandled errors."""
    request_id = getattr(request.state, "request_id", None) or request_id_var.get()
    if not request_id or request_id == "-":
        request_id = uuid.uuid4().hex
    token = request_id_var.set(request_id)
    try:
        logger.exception(
            "Unhandled exception during %s %s",
            sanitize_log_value(request.method, 16),
            sanitize_log_value(request.url.path, 256),
            exc_info=(type(exc), exc, exc.__traceback__),
        )
    finally:
        request_id_var.reset(token)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error."},
        headers={"X-Request-ID": request_id},
    )
