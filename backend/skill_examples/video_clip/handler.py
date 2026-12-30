"""
Example skill: short video clips from a text-to-video model on fal.ai.

Copy this folder into the skills folder, set ``FAL_KEY`` and ``MEDIA_VIDEO_MODEL``, and
recreate/restart the backend. A clip takes minutes, so one function starts it and another looks it up.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Callable, Iterator, TypeVar

import httpx

from app import config
from app.http_utils import sanitize_log_value

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

QUEUE_URL = "https://queue.fal.run"
STATE_FILE = Path(__file__).with_name("state.json")
CLIPS_KEPT = 3
MAX_PROMPT_CHARS = 1500

_MODEL_RE = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9][A-Za-z0-9._-]*){1,5}")
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9-]{8,64}")
_VIDEO_URL_RE = re.compile(r"https://[^\s<>()\[\]\"']+")

_state_thread_lock = threading.Lock()
_T = TypeVar("_T")


class ClipError(Exception):
    """A problem to explain to the user. ``refused`` means that nothing was charged."""

    def __init__(self, message: str, *, refused: bool = False) -> None:
        super().__init__(message)
        self.refused = refused


async def start_video_clip(prompt: str) -> dict[str, Any]:
    """Queue one clip and return right away."""
    try:
        return await _start(prompt)
    except ClipError as exc:
        return {"error": str(exc)}


async def check_video_clips() -> dict[str, Any]:
    """Return the status of the most recent clips, newest first."""
    try:
        key, _ = _credentials()
        clips = (await _run_state_op(_read_state))["clips"]
    except ClipError as exc:
        return {"error": str(exc)}
    if not clips:
        return {"clips": [], "note": "No clip has been started yet."}
    async with httpx.AsyncClient(
        timeout=20.0, follow_redirects=False, trust_env=False
    ) as client:
        return {
            "clips": await asyncio.gather(
                *(_look_up(clip, key, client=client) for clip in clips)
            )
        }


async def _start(prompt: Any) -> dict[str, Any]:
    key, model = _credentials()
    if not isinstance(prompt, str) or not prompt.strip():
        raise ClipError("Describe what the clip should show.")
    clean_prompt = prompt.strip()[:MAX_PROMPT_CHARS]

    limit = int(config.get_settings().MEDIA_DAILY_LIMIT)

    def _reserve_slot() -> tuple[str, int]:
        state = _read_state()
        if state["started"] >= limit:
            raise ClipError(
                f"Today's limit of {limit} clips is used up. It resets at midnight UTC."
            )
        # Counted first: when the answer gets lost, the clip may still be made and charged.
        state["started"] += 1
        _write_state(state)
        return state["day"], state["started"]

    reserved_day, started_count = await _run_state_op(_reserve_slot)

    try:
        answer = await _request("POST", f"{QUEUE_URL}/{model}", key, {"prompt": clean_prompt})
    except ClipError as exc:
        if exc.refused:
            def _refund_slot() -> None:
                state = _read_state()
                if state["day"] == reserved_day and state["started"] > 0:
                    state["started"] -= 1
                    _write_state(state)

            with suppress(ClipError):
                await _run_state_op(_refund_slot)
        else:
            logger.warning(
                "video_clip submission outcome uncertain; daily slot kept | model=%s started=%d limit=%d",
                model,
                started_count,
                limit,
            )
        raise

    request_id = str(answer.get("request_id", ""))
    if not _REQUEST_ID_RE.fullmatch(request_id):
        logger.warning(
            "video_clip received invalid request_id from fal.ai | model=%s started=%d limit=%d",
            model,
            started_count,
            limit,
        )
        raise ClipError("The video service gave an answer that this skill does not understand.")

    clip = {"id": request_id, "model": model, "prompt": clean_prompt[:120]}

    def _record_clip() -> int:
        state = _read_state()
        state["clips"] = [clip, *state["clips"]][:CLIPS_KEPT]
        _write_state(state)
        return state["started"]

    latest_started = await _run_state_op(_record_clip)
    logger.info(
        "video_clip queued | model=%s request_id=%s started=%d limit=%d",
        model,
        request_id,
        latest_started,
        limit,
    )
    return {"status": "started", "clips_left_today": max(0, limit - latest_started)}


async def _look_up(
    clip: dict[str, str],
    key: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, str]:
    """Return one clip's prompt and status, plus its link once it is finished."""
    # Requests live under the first two parts of the model name, whatever follows them.
    app_name = "/".join(clip["model"].split("/")[:2])
    url = f"{QUEUE_URL}/{app_name}/requests/{clip['id']}"
    result = {"prompt": clip["prompt"]}
    try:
        progress = await _request("GET", f"{url}/status", key, client=client)
        remote_status = progress.get("status")
        if remote_status in ("IN_QUEUE", "IN_PROGRESS"):
            return {**result, "status": "still being made"}
        if remote_status != "COMPLETED" or progress.get("error"):
            logger.warning(
                "video_clip render failed | request_id=%s remote_status=%s has_error=%s",
                clip["id"],
                sanitize_log_value(remote_status, 32),
                bool(progress.get("error")),
            )
            return {**result, "status": "failed"}
        video = (await _request("GET", url, key, client=client)).get("video")
    except ClipError as exc:
        return {**result, "status": "unknown", "error": str(exc)}
    link = str(video.get("url", "")) if isinstance(video, dict) else ""
    if not _VIDEO_URL_RE.fullmatch(link):
        logger.warning(
            "video_clip returned invalid video URL | request_id=%s",
            clip["id"],
        )
        return {**result, "status": "failed"}
    return {**result, "status": "finished", "url": link}


def _credentials() -> tuple[str, str]:
    """Return the key and model name, or explain what is missing."""
    settings = config.get_settings()
    key, model = settings.FAL_KEY.strip(), settings.MEDIA_VIDEO_MODEL.strip()
    if not key or not model:
        raise ClipError("Video clips are not set up: FAL_KEY and MEDIA_VIDEO_MODEL are needed.")
    if not _MODEL_RE.fullmatch(model):
        raise ClipError("MEDIA_VIDEO_MODEL has to look like owner/model/text-to-video.")
    return key, model


async def _request(
    method: str,
    url: str,
    key: str,
    body: dict[str, str] | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Call the video service without following redirects, which could leak the key."""
    target_path = url.removeprefix(QUEUE_URL)
    try:
        if client is not None:
            response = await client.request(
                method, url, json=body, headers={"Authorization": f"Key {key}"}
            )
        else:
            async with httpx.AsyncClient(
                timeout=20.0, follow_redirects=False, trust_env=False
            ) as owned_client:
                response = await owned_client.request(
                    method, url, json=body, headers={"Authorization": f"Key {key}"}
                )
    except httpx.HTTPError as exc:
        logger.warning(
            "video_clip HTTP request failed | method=%s path=%s error_type=%s refused=False",
            method,
            target_path,
            type(exc).__name__,
        )
        raise ClipError("The video service could not be reached.") from exc

    status = response.status_code
    if status in (401, 403):
        logger.warning(
            "video_clip auth/credit failure | method=%s path=%s status=%d refused=True",
            method,
            target_path,
            status,
        )
        raise ClipError(
            "The video service rejected FAL_KEY, or the account has no credit.",
            refused=True,
        )
    if status == 404:
        logger.warning(
            "video_clip not found | method=%s path=%s status=%d refused=True",
            method,
            target_path,
            status,
        )
        raise ClipError("The video service does not know this model or clip.", refused=True)
    if status in (400, 422):
        logger.warning(
            "video_clip prompt rejected | method=%s path=%s status=%d refused=True",
            method,
            target_path,
            status,
        )
        raise ClipError("The video service did not accept this prompt.", refused=True)
    if status == 429:
        logger.warning(
            "video_clip rate-limited | method=%s path=%s status=%d refused=True",
            method,
            target_path,
            status,
        )
        raise ClipError("The video service is busy. Try again in a few minutes.", refused=True)
    try:
        answer = response.json() if response.is_success else None
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        logger.warning(
            "video_clip unexpected response | method=%s path=%s status=%d refused=False",
            method,
            target_path,
            status,
        )
        raise ClipError(f"The video service had a problem (status {status}).")
    return answer


@contextmanager
def _locked_state() -> Iterator[None]:
    """Serialize state.json reads/writes across both threads and worker processes."""
    lock_path = STATE_FILE.with_name(f".{STATE_FILE.name}.lock")
    with _state_thread_lock:
        lock_file = None
        if fcntl is not None:
            try:
                lock_file = lock_path.open("a+", encoding="utf-8")
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            except OSError as exc:
                if lock_file is not None:
                    with suppress(OSError):
                        lock_file.close()
                logger.error(
                    "video_clip could not lock state file | error_type=%s",
                    type(exc).__name__,
                )
                raise ClipError(
                    "The skill folder is not writable, so the daily limit cannot be kept."
                ) from exc
        try:
            yield
        finally:
            if lock_file is not None:
                with suppress(OSError):
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                with suppress(OSError):
                    lock_file.close()


async def _run_state_op(fn: Callable[[], _T]) -> _T:
    def _locked() -> _T:
        with _locked_state():
            return fn()

    return await asyncio.to_thread(_locked)


def _read_state() -> dict[str, Any]:
    """Return today's count and the recent clips."""
    today = datetime.now(timezone.utc).date().isoformat()
    if not STATE_FILE.exists():
        return {"day": today, "started": 0, "clips": []}
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("state is not an object")
        started = int(state["started"]) if state["day"] == today else 0
        if started < 0:
            raise ValueError("count is negative")
        clips = state["clips"]
        if not isinstance(clips, list) or not all(_is_saved_clip(clip) for clip in clips):
            raise ValueError("clips are not the shape this skill writes")
        return {"day": today, "started": started, "clips": clips[:CLIPS_KEPT]}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.error(
            "video_clip state.json read failed | error_type=%s",
            type(exc).__name__,
        )
        raise ClipError(
            f"{STATE_FILE.name} in the skill folder is damaged. Delete it to start over."
        ) from exc


def _is_saved_clip(clip: Any) -> bool:
    """Whether a stored clip entry looks like one this skill wrote."""
    return (
        isinstance(clip, dict)
        and isinstance(clip.get("model"), str)
        and isinstance(clip.get("id"), str)
        and isinstance(clip.get("prompt"), str)
        and _MODEL_RE.fullmatch(clip["model"]) is not None
        and _REQUEST_ID_RE.fullmatch(clip["id"]) is not None
    )


def _write_state(state: dict[str, Any]) -> None:
    """Atomically save state via temp file + fsync + os.replace."""
    payload = json.dumps(state)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=STATE_FILE.parent,
            prefix=f".{STATE_FILE.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, STATE_FILE)
        tmp_path = None
    except OSError as exc:
        logger.error(
            "video_clip state.json write failed | error_type=%s",
            type(exc).__name__,
        )
        raise ClipError(
            "The skill folder is not writable, so the daily limit cannot be kept."
        ) from exc
    finally:
        if tmp_path is not None:
            with suppress(OSError):
                os.unlink(tmp_path)
