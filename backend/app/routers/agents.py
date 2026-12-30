"""Multi-agent orchestration endpoints."""

from __future__ import annotations

from contextlib import aclosing, suppress
import json
import logging

import anyio
from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse

from app.auth import require_auth
from app.http_utils import ClosingStreamingResponse, require_openrouter_key
from app.payments import get_payment_service
from app.schemas import OrchestrateRequest

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Agents"])


@router.post("/api/agents/orchestrate")
async def orchestrate(
    body: OrchestrateRequest,
    user: dict = Depends(require_auth),
) -> StreamingResponse:
    """Start a multi-agent orchestration task. Streams progress via SSE."""
    require_openrouter_key("Agent orchestration")
    ps = get_payment_service()
    action = "agent_orchestration"
    reservation = await ps.usage_reservation(user["id"], action).acquire()

    async def event_generator():
        orchestrator = None
        yielded_events = 0
        completed_tasks = 0
        try:
            from app.orchestrator import AgentOrchestrator  # noqa: PLC0415

            orchestrator = AgentOrchestrator()
            async with aclosing(orchestrator.run(body.query.strip())) as stream_gen:
                async for event in stream_gen:
                    yielded_events += 1
                    if isinstance(event, dict) and event.get("type") == "task_completed":
                        completed_tasks += 1
                    yield f"data: {json.dumps(event)}\n\n"
            if completed_tasks > 0:
                await reservation.commit()
            else:
                logger.warning(
                    "Orchestration completed with 0 successful tasks; refunding | user_id=%s yielded_events=%d",
                    user.get("id"),
                    yielded_events,
                )
                await reservation.refund()
            yield "data: [DONE]\n\n"
        except Exception:
            await reservation.refund()
            logger.exception(
                "Agent orchestration stream failed | user_id=%s yielded_events=%d completed_tasks=%d",
                user.get("id"),
                yielded_events,
                completed_tasks,
            )
            yield f"data: {json.dumps({'type': 'error', 'error': 'Orchestration failed.'})}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            if not reservation.settled:
                if completed_tasks > 0:
                    await reservation.commit()
                else:
                    await reservation.refund()
            if orchestrator is not None:
                close_fn = getattr(orchestrator, "close", None)
                if callable(close_fn):
                    with anyio.move_on_after(5.0, shield=True):
                        with suppress(Exception):
                            await close_fn()

    return ClosingStreamingResponse(
        event_generator(),
        reservation=reservation,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
