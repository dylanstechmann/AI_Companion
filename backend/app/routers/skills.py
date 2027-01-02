"""Skill / plugin management endpoints."""

from __future__ import annotations

import asyncio
import inspect
import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from app import state
from app.auth import require_auth
from app.http_utils import sanitize_log_value
from app.schemas import (
    DetailResponse,
    SkillCreateRequest,
    SkillCreateResponse,
    SkillExecuteRequest,
    SkillExecuteResponse,
    SkillListResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Skills"])

SKILL_EXECUTION_TIMEOUT_SECONDS = 60.0
SKILL_DELETE_LOCK_TIMEOUT_SECONDS = 5.0


@router.get("/api/skills", response_model=SkillListResponse)
async def list_skills(request: Request) -> SkillListResponse:
    """List all installed skills."""
    sm = state.get_skill_manager(request.app)
    if sm is None:
        return SkillListResponse(skills=[])
    discovered = await asyncio.to_thread(sm.discover)
    return SkillListResponse(skills=discovered)


@router.post("/api/skills", response_model=SkillCreateResponse)
async def create_skill(
    body: SkillCreateRequest,
    request: Request,
    user: dict = Depends(require_auth),
) -> SkillCreateResponse:
    """Create a new skill from code."""
    sm = state.get_skill_manager(request.app)
    if sm is None:
        raise HTTPException(503, "Skill manager not initialised.")

    functions_payload = [fn.model_dump() for fn in body.functions]
    try:
        created = await sm.create_skill(body.name, body.description, body.code, functions_payload)
        logger.info("Skill created | user_id=%s skill=%s", user.get("id"), body.name)
        return SkillCreateResponse(**created)
    except ValueError as exc:
        logger.warning(
            "Skill creation rejected | user_id=%s skill=%s reason=%s",
            user.get("id"),
            sanitize_log_value(body.name, 64),
            sanitize_log_value(exc, 160),
        )
        raise HTTPException(400, "Invalid skill definition or handler failed to load.") from exc
    except Exception as exc:
        logger.exception("Failed to create skill | user_id=%s skill=%s", user.get("id"), body.name)
        raise HTTPException(400, "Failed to create skill.") from exc


@router.delete("/api/skills/{skill_name}", response_model=DetailResponse)
async def delete_skill(
    skill_name: str,
    request: Request,
    user: dict = Depends(require_auth),
) -> DetailResponse:
    """Delete a skill."""
    sm = state.get_skill_manager(request.app)
    if sm is None:
        raise HTTPException(503, "Skill manager not initialised.")
    delete_params = inspect.signature(sm.delete_skill).parameters
    accepts_lock_timeout = "lock_timeout" in delete_params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in delete_params.values()
    )
    try:
        if accepts_lock_timeout:
            success = await asyncio.wait_for(
                asyncio.to_thread(
                    sm.delete_skill,
                    skill_name,
                    lock_timeout=SKILL_DELETE_LOCK_TIMEOUT_SECONDS,
                ),
                timeout=SKILL_DELETE_LOCK_TIMEOUT_SECONDS + 1.0,
            )
        else:
            success = await asyncio.wait_for(
                asyncio.to_thread(sm.delete_skill, skill_name),
                timeout=SKILL_DELETE_LOCK_TIMEOUT_SECONDS,
            )
    except (asyncio.TimeoutError, TimeoutError) as exc:
        logger.warning(
            "Skill deletion timed out waiting on lock | user_id=%s skill=%r",
            user.get("id"),
            sanitize_log_value(skill_name, 64),
        )
        raise HTTPException(
            503, "Skill is currently busy; please try again shortly."
        ) from exc
    except ValueError as exc:
        logger.warning("Skill deletion rejected: invalid name | user_id=%s", user.get("id"))
        raise HTTPException(400, "Invalid skill name.") from exc
    if not success:
        raise HTTPException(404, "Skill not found.")
    logger.info("Skill deleted | user_id=%s skill=%r", user.get("id"), sanitize_log_value(skill_name, 64))
    return DetailResponse(detail="Skill deleted.")


@router.post("/api/skills/{skill_name}/execute", response_model=SkillExecuteResponse)
async def execute_skill(
    skill_name: str,
    body: SkillExecuteRequest,
    request: Request,
    user: dict = Depends(require_auth),
) -> SkillExecuteResponse:
    """Execute a skill function."""
    sm = state.get_skill_manager(request.app)
    if sm is None:
        raise HTTPException(503, "Skill manager not initialised.")

    safe_skill = sanitize_log_value(skill_name, 64)
    safe_fn = sanitize_log_value(body.function, 64)
    logger.info(
        "Skill execution requested | user_id=%s skill=%r function=%r",
        user.get("id"),
        safe_skill,
        safe_fn,
    )
    try:
        result = await asyncio.wait_for(
            sm.execute(skill_name, body.function, body.args),
            timeout=SKILL_EXECUTION_TIMEOUT_SECONDS,
        )
        return SkillExecuteResponse(result=result)
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning(
            "Skill execution timed out | user_id=%s skill=%r function=%r timeout=%.1fs",
            user.get("id"),
            safe_skill,
            safe_fn,
            SKILL_EXECUTION_TIMEOUT_SECONDS,
        )
        raise HTTPException(504, "Skill execution timed out.")
    except KeyError as exc:
        raise HTTPException(404, "Skill or function not found.") from exc
    except ValueError as exc:
        raise HTTPException(400, "Invalid skill execution request.") from exc
    except Exception as exc:
        logger.exception(
            "Skill execution failed | user_id=%s skill=%r function=%r",
            user.get("id"),
            safe_skill,
            safe_fn,
        )
        raise HTTPException(400, "Skill execution failed.") from exc
