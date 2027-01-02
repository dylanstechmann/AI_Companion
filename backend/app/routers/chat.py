"""Chat, message history, and authenticated upload endpoints."""

from __future__ import annotations

import asyncio
import base64
from contextlib import aclosing, suppress
import inspect
import json
import logging
from pathlib import Path
import re
from typing import Literal
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse

from app import config, state
from app.auth import require_auth
from app.database import get_character, get_chat_pdf, get_messages
from app.http_utils import (
    ClosingStreamingResponse,
    IMAGE_EXT_TO_MIME,
    SAFE_UPLOAD_FILENAME_RE,
    UPLOAD_URL_PREFIX,
    read_upload_with_limit,
    require_openrouter_key,
    serve_safe_image,
)
from app.llm import ChatModelError
from app.payments import UsageReservation, classify_chat_action, get_payment_service
from app.schemas import (
    CHAT_PDF_ID_PATTERN,
    ChatRequest,
    ChatStreamEvent,
    MessageResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Chat"])

_ALLOWED_IMAGE_MIME_TO_EXT: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
_MODEL_ERROR_TEXT: dict[str, str] = {
    "image": "This character's model can't read images. In Settings, choose one that can or clear its Model Override.",
    "model": "This character's model isn't available on OpenRouter. Check its Model Override in Settings.",
}


def _require_chat_service(request: Request):
    llm_service = state.get_llm_service(request.app)
    if llm_service is None:
        require_openrouter_key("Chat")
        raise HTTPException(503, "LLM service not initialised.")
    return llm_service


def _accepts_kwarg(params: dict[str, inspect.Parameter], name: str) -> bool:
    """Return True if *params* explicitly declares *name* or accepts ``**kwargs``."""
    return name in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


_LEGACY_RESERVED_EVENT_TYPES = frozenset({"chat_pdfs", "chat_affection", "chat_emotion"})


def _legacy_line_needs_json_envelope(line: str) -> bool:
    """Return True if a raw SSE line could be misparsed as a control/error frame."""
    stripped = line.strip()
    if stripped == "[DONE]":
        return True
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return False
        if isinstance(parsed, dict) and (
            "error" in parsed
            or "text" in parsed
            or "content" in parsed
            or "delta" in parsed
            or parsed.get("type") in _LEGACY_RESERVED_EVENT_TYPES
        ):
            return True
    return False


def _format_legacy_sse_chunk(chunk: str) -> str:
    """Format a text chunk for legacy SSE without allowing terminator/error spoofing."""
    normalized_chunk = chunk.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized_chunk.split("\n")
    if _legacy_line_needs_json_envelope(normalized_chunk) or any(
        _legacy_line_needs_json_envelope(line) for line in lines
    ):
        return f"data: {json.dumps({'text': normalized_chunk})}\n\n"
    # Keep one SSE event with a data line per source line so multiline text
    # cannot escape into control frames.
    return "".join(f"data: {line}\n" for line in lines) + "\n"


def _stream_chat_response(
    *,
    llm_service,
    character_id: int,
    message: str,
    image_url: str | None,
    character: dict,
    user_id: int,
    reservation: UsageReservation,
    model: str,
    stream_format: str = "json",
    persist_image_url: str | None = None,
    orphan_file: Path | None = None,
) -> StreamingResponse:
    turn_saved = False
    billable_work_ran = False

    def mark_turn_saved() -> None:
        nonlocal turn_saved
        turn_saved = True

    def mark_billable_work() -> None:
        nonlocal billable_work_ran
        billable_work_ran = True

    stream_kwargs: dict = {
        "character_id": character_id,
        "message": message,
        "image_url": image_url,
    }
    stream_params = inspect.signature(llm_service.stream_chat).parameters
    if persist_image_url is not None and _accepts_kwarg(stream_params, "persist_image_url"):
        stream_kwargs["persist_image_url"] = persist_image_url
    if _accepts_kwarg(stream_params, "character"):
        stream_kwargs["character"] = character
    if _accepts_kwarg(stream_params, "user_id"):
        stream_kwargs["user_id"] = user_id
    # An interrupted reply still saves the user's message and upload.
    if _accepts_kwarg(stream_params, "on_saved"):
        stream_kwargs["on_saved"] = mark_turn_saved
    if _accepts_kwarg(stream_params, "on_billable_work"):
        stream_kwargs["on_billable_work"] = mark_billable_work

    def _cleanup_orphan() -> None:
        if orphan_file is not None and not turn_saved:
            with suppress(OSError):
                orphan_file.unlink(missing_ok=True)

    async def event_generator():
        yielded_chunks = 0
        try:
            async with aclosing(llm_service.stream_chat(**stream_kwargs)) as stream_gen:
                async for chunk in stream_gen:
                    if isinstance(chunk, ChatStreamEvent):
                        if stream_format == "json":
                            yield f"data: {chunk.model_dump_json()}\n\n"
                        continue
                    if chunk.strip():
                        yielded_chunks += 1
                    if stream_format == "json":
                        yield f"data: {json.dumps({'text': chunk})}\n\n"
                    else:
                        yield _format_legacy_sse_chunk(chunk)
            if yielded_chunks > 0:
                mark_turn_saved()
                await reservation.commit()
            elif billable_work_ran:
                logger.warning(
                    "Chat stream produced 0 text chunks after billable tool work; committing credits | user_id=%s character_id=%s model=%s",
                    user_id,
                    character_id,
                    model,
                )
                await reservation.commit()
                yield f"data: {json.dumps({'error': 'A tool action ran, but the model returned no text reply.'})}\n\n"
            else:
                logger.warning(
                    "Chat stream produced 0 chunks; refunding reserved credits | user_id=%s character_id=%s model=%s",
                    user_id,
                    character_id,
                    model,
                )
                await reservation.refund()
                yield f"data: {json.dumps({'error': 'The reply came back empty, so it was not charged. Please try again.'})}\n\n"
            if stream_format == "json":
                yield "data: [DONE]\n\n"
        except Exception as exc:
            await reservation.refund()
            logger.exception(
                "Chat streaming failed | user_id=%s character_id=%s model=%s yielded_chunks=%d",
                user_id,
                character_id,
                model,
                yielded_chunks,
            )
            error = (
                _MODEL_ERROR_TEXT[exc.kind]
                if isinstance(exc, ChatModelError)
                else "Chat generation failed. Please try again."
            )
            yield f"data: {json.dumps({'error': error})}\n\n"
            if stream_format == "json":
                yield "data: [DONE]\n\n"
        finally:
            _cleanup_orphan()
            if not reservation.settled:
                if yielded_chunks > 0 or billable_work_ran:
                    await reservation.commit()
                else:
                    await reservation.refund()

    return ClosingStreamingResponse(
        event_generator(),
        reservation=reservation,
        on_unsettled_cleanup=_cleanup_orphan if orphan_file is not None else None,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get(
    "/api/characters/{character_id}/messages",
    response_model=list[MessageResponse],
)
async def list_messages(
    character_id: int,
    limit: int = Query(
        100,
        ge=1,
        le=200,
        description="Maximum number of messages to return (1–200) within the selected ordering.",
    ),
    offset: int = Query(
        0,
        ge=0,
        description="Messages to skip within the selected ordering.",
    ),
    order: Literal["legacy", "newest"] = Query(
        "newest",
        description="'newest' is the default newest-window pagination; 'legacy' opts into oldest-first limit/offset pagination.",
    ),
    user: dict = Depends(require_auth),
) -> list[dict]:
    """Return bounded conversation history with explicit legacy or newest-first pagination."""
    char = await get_character(character_id)
    if char is None:
        raise HTTPException(404, "Character not found.")
    return await get_messages(
        character_id,
        limit=limit,
        offset=offset,
        pdf_owner_id=user["id"],
        newest_first=order == "newest",
    )


@router.post("/api/chat")
async def chat(
    body: ChatRequest,
    request: Request,
    user: dict = Depends(require_auth),
) -> StreamingResponse:
    """Stream JSON SSE (default) or newline-safe raw text via stream_format='legacy'."""
    llm_service = _require_chat_service(request)

    char = await get_character(body.character_id)
    if char is None:
        raise HTTPException(404, "Character not found.")

    settings = config.get_settings()
    resolved_image_url = body.image
    persist_image_url: str | None = None
    if body.image and body.image.startswith(UPLOAD_URL_PREFIX):
        filename = body.image[len(UPLOAD_URL_PREFIX) :]
        if not SAFE_UPLOAD_FILENAME_RE.match(filename):
            raise HTTPException(400, "Invalid uploaded image reference.")
        uploads_dir = (Path(settings.DATA_DIR) / "uploads").resolve()
        target = (uploads_dir / filename).resolve()
        if target.parent != uploads_dir or not target.is_file():
            raise HTTPException(404, "Uploaded image not found.")
        if target.stat().st_size > settings.MAX_UPLOAD_BYTES:
            raise HTTPException(413, "Uploaded image exceeds maximum size.")
        raw_bytes = await asyncio.to_thread(target.read_bytes)
        ext = target.suffix.lstrip(".").lower()
        mime = IMAGE_EXT_TO_MIME.get(ext, "image/png")
        resolved_image_url = f"data:{mime};base64,{base64.b64encode(raw_bytes).decode()}"
        persist_image_url = body.image

    model_override = (char.get("model_override") or "").strip()
    model = model_override or settings.LLM_MODEL
    action = (
        "chat_message_gpt4"
        if resolved_image_url
        else classify_chat_action(model, is_override=bool(model_override))
    )
    ps = get_payment_service()
    reservation = await ps.usage_reservation(user["id"], action).acquire()

    return _stream_chat_response(
        llm_service=llm_service,
        character_id=body.character_id,
        message=body.message,
        image_url=resolved_image_url,
        persist_image_url=persist_image_url,
        character=char,
        user_id=user["id"],
        reservation=reservation,
        model=model,
        stream_format=body.stream_format,
    )


@router.post("/api/chat/image")
async def chat_with_image(
    request: Request,
    file: UploadFile = File(...),
    character_id: int = Form(1),
    message: str = Form("What's in this image?", max_length=32_000),
    stream_format: Literal["legacy", "json"] = Form("json"),
    user: dict = Depends(require_auth),
) -> StreamingResponse:
    """Accept an image upload + text prompt and stream the vision-model response."""
    llm_service = _require_chat_service(request)

    char = await get_character(character_id)
    if char is None:
        raise HTTPException(404, "Character not found.")

    raw_mime = (file.content_type or "").split(";")[0].strip().lower()
    ext = _ALLOWED_IMAGE_MIME_TO_EXT.get(raw_mime)
    if ext is None:
        raise HTTPException(
            status_code=400,
            detail="Unsupported image type. Allowed: PNG, JPEG, WEBP, GIF.",
        )

    settings = config.get_settings()
    image_bytes = await read_upload_with_limit(file, settings.MAX_UPLOAD_BYTES)
    if not image_bytes:
        raise HTTPException(400, "Empty image file.")

    ps = get_payment_service()
    action = "chat_message_gpt4"
    reservation = await ps.usage_reservation(user["id"], action).acquire()

    uploads_dir = (Path(settings.DATA_DIR) / "uploads").resolve()
    filename = f"{uuid.uuid4().hex}.{ext}"
    target_path = uploads_dir / filename

    def _write_upload() -> None:
        uploads_dir.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(image_bytes)

    try:
        await asyncio.to_thread(_write_upload)
    except BaseException:
        await reservation.refund()
        raise

    canonical_mime = "image/jpeg" if raw_mime == "image/jpg" else raw_mime
    transient_data_uri = f"data:{canonical_mime};base64,{base64.b64encode(image_bytes).decode()}"
    persist_url = f"{UPLOAD_URL_PREFIX}{filename}"
    effective_message = (message or "").strip() or "What's in this image?"

    return _stream_chat_response(
        llm_service=llm_service,
        character_id=character_id,
        message=effective_message,
        image_url=transient_data_uri,
        persist_image_url=persist_url,
        character=char,
        user_id=user["id"],
        reservation=reservation,
        model=(char.get("model_override") or "").strip() or settings.LLM_MODEL,
        stream_format=stream_format,
        orphan_file=target_path,
    )


@router.get(
    "/api/chat/pdfs/{pdf_id}",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}},
)
async def download_chat_pdf(pdf_id: str, user: dict = Depends(require_auth)) -> Response:
    """Download a generated PDF using its opaque ID, never a filesystem path."""
    pdf = await get_chat_pdf(pdf_id, user["id"]) if re.fullmatch(CHAT_PDF_ID_PATTERN, pdf_id) else None
    if pdf is None:
        raise HTTPException(404, "Chat PDF not found.")
    return Response(
        pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="companion-{pdf_id[:8]}.pdf"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/api/uploads/{filename}")
async def get_uploaded_image(filename: str) -> FileResponse:
    """Serve an authenticated chat image upload stored on disk."""
    settings = config.get_settings()
    return serve_safe_image(
        Path(settings.DATA_DIR) / "uploads",
        filename,
        SAFE_UPLOAD_FILENAME_RE,
        not_found_detail="Upload not found.",
    )
