"""Speech-to-text and text-to-speech endpoints."""

from __future__ import annotations

import inspect
import logging

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import Response

from app import config, state
from app.auth import require_auth
from app.http_utils import read_upload_with_limit
from app.payments import get_payment_service
from app.schemas import STTResponse, TTSRequest

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Media"])


@router.post("/api/stt", response_model=STTResponse, tags=["STT"])
async def speech_to_text(
    request: Request,
    file: UploadFile = File(...),
    user: dict = Depends(require_auth),
) -> STTResponse:
    """Accept an audio file upload and return the transcript."""
    stt_service = state.get_stt_service(request.app)
    if stt_service is None:
        raise HTTPException(503, "STT service not initialised.")

    settings = config.get_settings()
    stt_mode = state.get_stt_mode(request.app)
    if stt_mode == "cloud" and (not settings.STT_API_KEY or not settings.STT_BASE_URL):
        raise HTTPException(
            501,
            "Cloud STT is not configured. Set STT_API_KEY and STT_BASE_URL in .env "
            "or switch to local STT mode.",
        )

    audio_bytes = await read_upload_with_limit(file, settings.MAX_UPLOAD_BYTES)
    if not audio_bytes:
        raise HTTPException(400, "Empty audio file.")

    ps = get_payment_service()
    transcribe_params = inspect.signature(stt_service.transcribe).parameters

    async with ps.usage_reservation(user["id"], "stt_transcription") as reservation:
        try:
            call_kwargs: dict = {}
            if "filename" in transcribe_params and "content_type" in transcribe_params:
                call_kwargs["filename"] = file.filename or "audio.webm"
                call_kwargs["content_type"] = file.content_type or "audio/webm"
            if "mode_override" in transcribe_params:
                call_kwargs["mode_override"] = stt_mode
            result = await stt_service.transcribe(audio_bytes, **call_kwargs)
        except HTTPException:
            raise
        except ValueError as exc:
            logger.warning("STT configuration or input error | user_id=%s", user.get("id"))
            raise HTTPException(501, str(exc)) from exc
        except RuntimeError as exc:
            if "busy" in str(exc).lower():
                logger.warning("Local STT busy | user_id=%s", user.get("id"))
                raise HTTPException(503, str(exc)) from exc
            logger.exception("STT transcription failed | user_id=%s", user.get("id"))
            raise HTTPException(502, "Speech transcription failed.") from exc
        except Exception as exc:
            logger.exception("STT transcription failed | user_id=%s", user.get("id"))
            raise HTTPException(502, "Speech transcription failed.") from exc

        await reservation.commit()
        return STTResponse(**result)


@router.post("/api/tts", tags=["TTS"])
async def text_to_speech(
    request: Request,
    body: TTSRequest,
    user: dict = Depends(require_auth),
) -> Response:
    """Convert text to speech audio via an OpenAI-compatible TTS API."""
    settings = config.get_settings()
    api_key = settings.TTS_API_KEY
    if not api_key:
        raise HTTPException(
            501,
            "TTS API key not configured. Set TTS_API_KEY in .env "
            "or use browser TTS mode.",
        )

    ps = get_payment_service()

    async with ps.usage_reservation(user["id"], "tts_generation") as reservation:
        client = await state.get_tts_client(request.app)
        try:
            response = await client.audio.speech.create(
                model=settings.TTS_MODEL,
                voice=body.voice or settings.TTS_VOICE,
                input=body.text,
                speed=body.speed,
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("TTS generation failed | user_id=%s", user.get("id"))
            raise HTTPException(502, "TTS generation failed.") from exc

        await reservation.commit()
        return Response(content=response.content, media_type="audio/mpeg")
