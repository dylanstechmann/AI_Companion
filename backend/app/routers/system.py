"""System health and runtime configuration endpoints."""

from __future__ import annotations

import asyncio
from functools import lru_cache
import inspect
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app import config, database, state
from app.http_utils import sanitize_log_value
from app.schemas import ConfigResponse, ConfigUpdate, HealthResponse

logger = logging.getLogger(__name__)

router = APIRouter(tags=["System"])

_HEALTH_PROBE_TIMEOUT_SECONDS = 3.0
_VALID_CHROMA_STATUSES = frozenset({"ok", "degraded", "busy", "error", "uninitialised"})


@lru_cache(maxsize=1)
def _detect_gpu_available() -> bool:
    """Detect CUDA availability once per process without re-importing torch."""
    try:
        import torch  # noqa: PLC0415

        return bool(torch.cuda.is_available())
    except ImportError:
        try:
            import ctranslate2  # noqa: PLC0415

            return ctranslate2.get_cuda_device_count() > 0
        except ImportError:
            return False


async def _probe_chroma(memory_manager: object) -> str:
    if memory_manager is None:
        return "uninitialised"
    try:
        astatus = getattr(memory_manager, "astatus", None)
        if callable(astatus):
            res = astatus()
            if inspect.isawaitable(res):
                raw_status = str(await asyncio.wait_for(res, timeout=_HEALTH_PROBE_TIMEOUT_SECONDS))
            else:
                raw_status = str(res)
        else:
            status_fn = getattr(memory_manager, "status", None)
            if callable(status_fn):
                raw_status = str(
                    await asyncio.wait_for(
                        asyncio.to_thread(status_fn),
                        timeout=_HEALTH_PROBE_TIMEOUT_SECONDS,
                    )
                )
            else:
                return "uninitialised"
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning("ChromaDB health probe timed out.")
        return "error"
    except Exception:
        logger.warning("ChromaDB health probe failed.", exc_info=True)
        return "error"
    if raw_status not in _VALID_CHROMA_STATUSES:
        logger.warning(
            "ChromaDB health probe returned unexpected status=%r; treating as error.",
            sanitize_log_value(raw_status, 64),
        )
        return "error"
    return raw_status


@router.get("/api/health", response_model=HealthResponse)
async def health_check(request: Request) -> HealthResponse | JSONResponse:
    """Probe SQLite and ChromaDB health and report runtime mode."""
    settings = config.get_settings()
    gpu_available = _detect_gpu_available()
    try:
        db_ok = await asyncio.wait_for(
            database.check_db_health(),
            timeout=_HEALTH_PROBE_TIMEOUT_SECONDS,
        )
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning("SQLite health probe timed out.")
        db_ok = False
    except Exception:
        logger.warning("SQLite health probe failed.", exc_info=True)
        db_ok = False

    mm = state.get_memory_manager(request.app)
    chroma_status = await _probe_chroma(mm)
    database_status = "ok" if db_ok else "error"
    # Lock contention and a false heartbeat degrade recall, but do not make the
    # whole API unready. Only a real Chroma probe error fails health.
    chroma_unhealthy = mm is not None and chroma_status == "error"
    stt_mode = state.get_stt_mode(request.app)

    if not db_ok or chroma_unhealthy:
        logger.warning(
            "Health check returning 503 | database_status=%s chromadb_status=%s stt_mode=%s",
            database_status,
            chroma_status,
            stt_mode,
        )
        payload = HealthResponse(
            status="error",
            database_status=database_status,
            gpu_available=gpu_available,
            stt_mode=stt_mode,
            chromadb_status=chroma_status,
        )
        return JSONResponse(status_code=503, content=payload.model_dump())

    return HealthResponse(
        status="ok",
        database_status=database_status,
        gpu_available=gpu_available,
        stt_mode=stt_mode,
        chromadb_status=chroma_status,
    )


@router.get("/api/config", response_model=ConfigResponse)
async def get_config(request: Request) -> ConfigResponse:
    """Return the current (safe) runtime configuration."""
    settings = config.get_settings()
    return ConfigResponse(
        stt_mode=state.get_stt_mode(request.app),
        whisper_model=settings.WHISPER_MODEL,
        whisper_device=settings.WHISPER_DEVICE,
        llm_model=settings.LLM_MODEL,
        embedding_model=settings.EMBEDDING_MODEL,
        sandbox_timeout_seconds=settings.SANDBOX_TIMEOUT_SECONDS,
    )


@router.put("/api/config", response_model=ConfigResponse)
async def update_config(request: Request, body: ConfigUpdate) -> ConfigResponse:
    """Update mutable runtime settings (stored on app.state without mutating Settings)."""
    settings = config.get_settings()
    if body.stt_mode is not None:
        state.set_stt_mode(request.app, body.stt_mode)
        auth_user = getattr(request.state, "authenticated_user", None)
        user_id = auth_user.get("id") if isinstance(auth_user, dict) else None
        logger.info(
            "Runtime config updated | user_id=%s stt_mode=%s",
            user_id,
            body.stt_mode,
        )

    return ConfigResponse(
        stt_mode=state.get_stt_mode(request.app),
        whisper_model=settings.WHISPER_MODEL,
        whisper_device=settings.WHISPER_DEVICE,
        llm_model=settings.LLM_MODEL,
        embedding_model=settings.EMBEDDING_MODEL,
        sandbox_timeout_seconds=settings.SANDBOX_TIMEOUT_SECONDS,
    )
