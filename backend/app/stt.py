"""
AI Companion – Speech-to-Text Service
=======================================
Supports two modes controlled by ``STT_MODE``:

* **local** – runs *faster-whisper* offloaded via ``asyncio.to_thread()``.
* **cloud** – forwards audio to an explicit ``STT_BASE_URL`` authenticated by
  ``STT_API_KEY`` (never falls back to ``OPENROUTER_API_KEY``).
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import io
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Optional

from app import config

logger = logging.getLogger(__name__)

_ALLOWED_AUDIO_EXTS = frozenset({".wav", ".webm", ".mp3", ".m4a", ".ogg", ".flac", ".mp4"})
_LOCAL_QUEUE_TIMEOUT_SECONDS = 15.0


class STTService:
    """Unified speech-to-text service with local / cloud backends."""

    def __init__(self) -> None:
        self._model: Any = None
        self._model_locks: dict[int, asyncio.Lock] = {}
        self._cloud_locks: dict[int, asyncio.Lock] = {}
        self._infer_sems: dict[int, asyncio.Semaphore] = {}
        self._local_executor: Optional[ThreadPoolExecutor] = None
        self._local_busy_lock = threading.Lock()
        self._local_busy: bool = False
        self._cloud_client: Any = None
        self._cloud_client_cfg: Optional[tuple[str, str]] = None

    def _get_local_executor(self) -> ThreadPoolExecutor:
        if self._local_executor is None:
            self._local_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="stt-whisper"
            )
        return self._local_executor

    def _get_cloud_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        lock = self._cloud_locks.get(loop_id)
        if lock is None:
            lock = asyncio.Lock()
            self._cloud_locks[loop_id] = lock
            if len(self._cloud_locks) > 32:
                oldest = next(iter(self._cloud_locks))
                if oldest != loop_id:
                    self._cloud_locks.pop(oldest, None)
        return lock

    def _get_infer_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        sem = self._infer_sems.get(loop_id)
        if sem is None:
            sem = asyncio.Semaphore(1)
            self._infer_sems[loop_id] = sem
            if len(self._infer_sems) > 32:
                oldest = next(iter(self._infer_sems))
                if oldest != loop_id:
                    self._infer_sems.pop(oldest, None)
        return sem

    async def close(self) -> None:
        """Close cached cloud STT client and local Whisper executor cleanly."""
        if self._cloud_client is not None:
            close_fn = getattr(self._cloud_client, "close", None)
            if callable(close_fn):
                with suppress(Exception):
                    await close_fn()
            self._cloud_client = None
            self._cloud_client_cfg = None
        if self._local_executor is not None:
            self._local_executor.shutdown(wait=False, cancel_futures=True)
            self._local_executor = None
        self._clear_local_busy()

    def _clear_local_busy(self, _fut: Any = None) -> None:
        with self._local_busy_lock:
            self._local_busy = False

    def _get_model_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        lock = self._model_locks.get(loop_id)
        if lock is None:
            lock = asyncio.Lock()
            self._model_locks[loop_id] = lock
            if len(self._model_locks) > 32:
                oldest = next(iter(self._model_locks))
                if oldest != loop_id:
                    self._model_locks.pop(oldest, None)
        return lock

    # ------------------------------------------------------------------
    # Local (faster-whisper)
    # ------------------------------------------------------------------

    def _load_model_sync(self, settings: Any) -> Any:
        """Lazy-load the faster-whisper ``WhisperModel`` synchronously."""
        if self._model is None:
            try:
                from faster_whisper import WhisperModel  # noqa: PLC0415

                device = settings.WHISPER_DEVICE
                compute_type = "float16" if device == "cuda" else "int8"
                logger.info(
                    "Loading Whisper model '%s' on %s (%s)…",
                    settings.WHISPER_MODEL,
                    device,
                    compute_type,
                )
                self._model = WhisperModel(
                    settings.WHISPER_MODEL,
                    device=device,
                    compute_type=compute_type,
                )
                logger.info("Whisper model loaded successfully.")
            except Exception:
                logger.exception("Failed to load local Whisper model.")
                raise
        return self._model

    async def _get_model(self, settings: Any) -> Any:
        if self._model is not None:
            return self._model
        async with self._get_model_lock():
            if self._model is None:
                await asyncio.to_thread(self._load_model_sync, settings)
        return self._model

    @staticmethod
    def _transcribe_local_sync(
        model: Any, audio_bytes: bytes, suffix: str
    ) -> tuple[str, float, str]:
        tmp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                tmp.write(audio_bytes)
                tmp_path = tmp.name

            segments, info = model.transcribe(
                tmp_path,
                beam_size=5,
                language=None,
                vad_filter=True,
            )
            text = " ".join(seg.text.strip() for seg in segments)
            return text, float(getattr(info, "duration", 0.0) or 0.0), str(getattr(info, "language", ""))
        finally:
            if tmp_path and os.path.exists(tmp_path):
                with suppress(OSError):
                    os.unlink(tmp_path)

    async def transcribe_local(
        self,
        audio_bytes: bytes,
        filename: str = "audio.wav",
    ) -> dict:
        """Transcribe *audio_bytes* using the local faster-whisper model off-loop."""
        settings = config.get_settings()
        suffix = Path(filename or "audio.wav").suffix.lower()
        if suffix not in _ALLOWED_AUDIO_EXTS:
            suffix = ".wav"

        sem = self._get_infer_semaphore()
        try:
            await asyncio.wait_for(sem.acquire(), timeout=_LOCAL_QUEUE_TIMEOUT_SECONDS)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise RuntimeError(
                "Local STT engine is busy; retry shortly."
            ) from exc

        try:
            with self._local_busy_lock:
                if self._local_busy:
                    raise RuntimeError(
                        "Local STT engine is busy draining a previous request; retry shortly."
                    )

            t0 = time.perf_counter()
            model = await self._get_model(settings)

            loop = asyncio.get_running_loop()
            executor = self._get_local_executor()
            with self._local_busy_lock:
                if self._local_busy:
                    raise RuntimeError(
                        "Local STT engine is busy draining a previous request; retry shortly."
                    )
                self._local_busy = True

            try:
                cfut = executor.submit(
                    self._transcribe_local_sync,
                    model,
                    audio_bytes,
                    suffix,
                )
            except BaseException:
                self._clear_local_busy()
                raise

            cfut.add_done_callback(self._clear_local_busy)
            text, audio_dur, detected_lang = await asyncio.wait_for(
                asyncio.wrap_future(cfut, loop=loop),
                timeout=120.0,
            )
            elapsed = time.perf_counter() - t0

            logger.info(
                "Local STT: %.1fs audio → %.1fs processing, detected=%s",
                audio_dur,
                elapsed,
                detected_lang,
            )
            return {"text": text, "duration_seconds": round(elapsed, 3)}
        finally:
            sem.release()

    # ------------------------------------------------------------------
    # Cloud (OpenAI-compatible STT endpoint)
    # ------------------------------------------------------------------

    async def transcribe_cloud(
        self,
        audio_bytes: bytes,
        filename: str = "audio.webm",
        content_type: str = "audio/webm",
    ) -> dict:
        """Transcribe using an explicit ``STT_BASE_URL`` + ``STT_API_KEY``."""
        settings = config.get_settings()
        api_key = getattr(settings, "STT_API_KEY", "").strip()
        base_url = getattr(settings, "STT_BASE_URL", "").strip()
        if not api_key:
            raise RuntimeError("STT_API_KEY is required for cloud speech-to-text.")
        if not base_url:
            raise RuntimeError("STT_BASE_URL is required for cloud speech-to-text.")

        import openai  # noqa: PLC0415

        safe_content_type = (content_type or "audio/webm").split(";")[0].strip().lower() or "audio/webm"
        mime_to_ext = {
            "audio/mp4": ".mp4",
            "audio/m4a": ".m4a",
            "audio/x-m4a": ".m4a",
            "audio/ogg": ".ogg",
            "audio/mpeg": ".mp3",
            "audio/wav": ".wav",
            "audio/webm": ".webm",
            "audio/flac": ".flac",
        }
        raw_name = Path(filename or "audio.webm").name or "audio.webm"
        expected_ext = mime_to_ext.get(safe_content_type)
        if expected_ext and Path(raw_name).suffix.lower() != expected_ext:
            safe_filename = f"{Path(raw_name).stem}{expected_ext}"
        else:
            safe_filename = raw_name

        cfg_key = (api_key, base_url)
        async with self._get_cloud_lock():
            if self._cloud_client is None or self._cloud_client_cfg != cfg_key:
                old_client = self._cloud_client
                self._cloud_client = openai.AsyncOpenAI(
                    api_key=api_key,
                    base_url=base_url,
                    timeout=60.0,
                )
                self._cloud_client_cfg = cfg_key
                if old_client is not None:
                    close_fn = getattr(old_client, "close", None)
                    if callable(close_fn):
                        with suppress(Exception):
                            await close_fn()
            client = self._cloud_client

        t0 = time.perf_counter()
        audio_file = io.BytesIO(audio_bytes)
        audio_file.name = safe_filename

        transcript = await client.audio.transcriptions.create(
            model="whisper-1",
            file=(safe_filename, audio_file, safe_content_type),
        )
        elapsed = time.perf_counter() - t0
        text = transcript.text if hasattr(transcript, "text") else str(transcript)
        logger.info("Cloud STT: %.1fs processing.", elapsed)
        return {"text": text, "duration_seconds": round(elapsed, 3)}

    # ------------------------------------------------------------------
    # Public unified entry-point
    # ------------------------------------------------------------------

    async def transcribe(
        self,
        audio_bytes: bytes,
        filename: str = "audio.webm",
        content_type: str = "audio/webm",
        *,
        mode_override: Optional[str] = None,
    ) -> dict:
        """Route to the configured STT backend."""
        mode = mode_override or config.get_settings().STT_MODE
        if mode == "cloud":
            return await self.transcribe_cloud(
                audio_bytes, filename=filename, content_type=content_type
            )
        return await self.transcribe_local(audio_bytes, filename=filename)
