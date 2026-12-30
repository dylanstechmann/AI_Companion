"""Code sandbox, research, and memory search endpoints."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse

from app import state
from app.auth import require_auth
from app.database import delete_research_job, get_research_job, list_research_jobs
from app.http_utils import ClosingStreamingResponse, require_openrouter_key
from app.payments import OPERATION_COSTS, get_payment_service
from app.research import ResearchAgent
from app.schemas import (
    CodeExecuteRequest,
    CodeExecuteResponse,
    DetailResponse,
    MemorySearchRequest,
    MemorySearchResponse,
    ResearchJobListResponse,
    ResearchJobResponse,
    ResearchRequest,
    ResearchStartResponse,
)
from app.tools import render_pdf_bytes

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post(
    "/api/code/execute",
    response_model=CodeExecuteResponse,
    tags=["Tools"],
)
async def run_code(
    body: CodeExecuteRequest,
    request: Request,
    user: dict = Depends(require_auth),
) -> CodeExecuteResponse:
    """Execute Python or JavaScript code in the sandbox."""
    code_sandbox = state.get_code_sandbox(request.app)
    if code_sandbox is None:
        raise HTTPException(503, "Sandbox not initialised.")

    logger.info(
        "Sandbox execute requested | user_id=%s language=%s code_bytes=%d",
        user.get("id"),
        body.language,
        len(body.code.encode("utf-8")),
    )
    try:
        result = await code_sandbox.execute(body.language, body.code)
    except RuntimeError as exc:
        if "busy" in str(exc).lower():
            raise HTTPException(503, str(exc)) from exc
        raise
    return CodeExecuteResponse(**result)


@router.post("/api/code/execute/stream", tags=["Tools"])
async def run_code_streaming(
    body: CodeExecuteRequest,
    request: Request,
    user: dict = Depends(require_auth),
) -> StreamingResponse:
    """Stream code execution output in real-time via SSE."""
    code_sandbox = state.get_code_sandbox(request.app)
    if code_sandbox is None:
        raise HTTPException(503, "Sandbox not initialised.")

    logger.info(
        "Sandbox stream requested | user_id=%s language=%s code_bytes=%d",
        user.get("id"),
        body.language,
        len(body.code.encode("utf-8")),
    )

    async def event_generator():
        try:
            async with aclosing(
                code_sandbox.execute_streaming(body.language, body.code)
            ) as stream_gen:
                async for event in stream_gen:
                    yield f"data: {json.dumps(event)}\n\n"
            yield "data: [DONE]\n\n"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if isinstance(exc, RuntimeError) and "busy" in str(exc).lower():
                logger.warning("Sandbox streaming busy | user_id=%s", user.get("id"))
                error_msg = str(exc)
            else:
                logger.exception("Sandbox streaming execution failed | user_id=%s", user.get("id"))
                error_msg = "Sandbox execution failed."
            yield f"data: {json.dumps({'type': 'status', 'exit_code': -1, 'error': error_msg})}\n\n"
            yield "data: [DONE]\n\n"

    return ClosingStreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/api/agent/research",
    response_model=ResearchStartResponse,
    tags=["Tools"],
)
async def start_research(
    body: ResearchRequest,
    request: Request,
    user: dict = Depends(require_auth),
) -> ResearchStartResponse:
    """Kick off a bounded deep-research job on the detached ResearchJobRunner."""
    require_openrouter_key("Research")
    runner = state.get_research_runner(request.app)
    if not runner.try_reserve_slot():
        logger.warning(
            "Research queue saturated (%d/%d) | user_id=%s",
            runner.pending_count,
            runner.max_pending,
            user.get("id"),
        )
        raise HTTPException(
            429,
            "Too many research jobs are currently queued. Please try again shortly.",
        )

    reservation = None
    submitted = False
    try:
        ps = get_payment_service()
        reservation = await ps.usage_reservation(user["id"], "web_research").acquire()
        job_id = await runner.submit(
            user_id=user["id"],
            query=body.query,
            email=body.email,
            reservation=reservation,
            agent_factory=ResearchAgent,
        )
        submitted = True
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to submit research job | user_id=%s", user.get("id"))
        raise HTTPException(500, "Failed to start research job.") from exc
    finally:
        if not submitted:
            runner.release_slot()
            if reservation is not None and not reservation.settled:
                await reservation.refund()

    return ResearchStartResponse(
        detail="Research job started.",
        query=body.query,
        email=body.email,
        job_id=job_id,
    )


@router.get(
    "/api/agent/research",
    response_model=ResearchJobListResponse,
    tags=["Tools"],
)
async def research_history(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: dict = Depends(require_auth),
) -> ResearchJobListResponse:
    """List the research jobs the current user started, newest first."""
    rows = await list_research_jobs(user["id"], limit=limit + 1, offset=offset)
    return ResearchJobListResponse(
        jobs=rows[:limit],
        cost_credits=OPERATION_COSTS["web_research"],
        has_more=len(rows) > limit,
    )


@router.get(
    "/api/agent/research/{job_id}",
    response_model=ResearchJobResponse,
    tags=["Tools"],
)
async def research_job(
    job_id: str,
    user: dict = Depends(require_auth),
) -> ResearchJobResponse:
    """Return the progress or finished report of a research job the current user started."""
    job = await get_research_job(job_id, user["id"])
    if job is None:
        raise HTTPException(404, "Research job not found.")
    return ResearchJobResponse(**job)


@router.get(
    "/api/agent/research/{job_id}/pdf",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}},
    tags=["Tools"],
)
async def research_pdf(
    job_id: str,
    user: dict = Depends(require_auth),
) -> Response:
    """Download a finished report as a PDF."""
    job = await get_research_job(job_id, user["id"])
    if job is None:
        raise HTTPException(404, "Research job not found.")
    if not job["report"]:
        raise HTTPException(409, "This research has no report to download.")
    try:
        pdf = await render_pdf_bytes(job["report"])
    except Exception as exc:
        # ReportLab exceptions can embed report prose; log only metadata.
        logger.error(
            "Research PDF render failed | job_id=%s user_id=%s error_type=%s",
            job["job_id"],
            user.get("id"),
            type(exc).__name__,
        )
        raise HTTPException(500, "Could not create the PDF.") from exc
    return Response(
        pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="research-{job["job_id"]}.pdf"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete(
    "/api/agent/research/{job_id}",
    response_model=DetailResponse,
    tags=["Tools"],
)
async def delete_research(
    job_id: str,
    user: dict = Depends(require_auth),
) -> DetailResponse:
    """Delete a finished research job and its report."""
    if not await delete_research_job(job_id, user["id"]):
        if await get_research_job(job_id, user["id"]) is None:
            raise HTTPException(404, "Research job not found.")
        raise HTTPException(409, "This research is still running. Delete it once it has finished.")
    return DetailResponse(detail="Research deleted.")


@router.post(
    "/api/memory/search",
    response_model=MemorySearchResponse,
    tags=["Memory"],
)
async def search_memory(
    body: MemorySearchRequest,
    request: Request,
) -> MemorySearchResponse:
    """Search a character's long-term memory store."""
    mm = state.get_memory_manager(request.app)
    if mm is None:
        raise HTTPException(503, "Memory manager not initialised.")
    require_openrouter_key("Memory search")

    results = await mm.search(
        character_id=body.character_id,
        query=body.query,
        top_k=body.top_k,
    )
    return MemorySearchResponse(results=results)
