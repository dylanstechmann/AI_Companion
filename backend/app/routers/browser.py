"""Browser automation endpoints."""

from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any, Awaitable, TypeVar

from fastapi import APIRouter, HTTPException, Request

from app import state
from app.http_utils import sanitize_log_value
from app.schemas import (
    BrowserActionResponse,
    BrowserClickRequest,
    BrowserExtractRequest,
    BrowserFillFormRequest,
    BrowserFillFormResponse,
    BrowserNavigateRequest,
    BrowserNavigateResponse,
    BrowserScreenshotRequest,
    BrowserScreenshotResponse,
    BrowserTypeRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Browser"])

_T = TypeVar("_T")


async def _run_browser_call(
    coro: Awaitable[_T], *, reject_value_error: bool = False
) -> _T:
    try:
        return await coro
    except ValueError as exc:
        if reject_value_error:
            logger.warning("Browser operation rejected unsafe or invalid URL.")
            raise HTTPException(400, "Invalid or disallowed target URL.") from exc
        raise
    except (asyncio.TimeoutError, TimeoutError) as exc:
        logger.warning("Browser operation timed out.")
        raise HTTPException(504, "Browser operation timed out.") from exc
    except RuntimeError as exc:
        msg = str(exc)
        if "busy" in msg.lower():
            logger.warning("Browser service busy.")
            raise HTTPException(503, msg) from exc
        logger.warning("Browser operation failed: %s", sanitize_log_value(msg, 200))
        raise HTTPException(502, "Browser operation failed.") from exc


@router.post("/api/browser/navigate", response_model=BrowserNavigateResponse)
async def browser_navigate(
    body: BrowserNavigateRequest,
    request: Request,
) -> BrowserNavigateResponse:
    """Navigate to a URL and return page content."""
    bs = state.get_browser_service(request.app)
    res = await _run_browser_call(bs.navigate(body.url))
    return BrowserNavigateResponse(**res)


@router.post("/api/browser/screenshot", response_model=BrowserScreenshotResponse)
async def browser_screenshot(
    body: BrowserScreenshotRequest,
    request: Request,
) -> BrowserScreenshotResponse:
    """Take a screenshot. Returns base64 PNG."""
    bs = state.get_browser_service(request.app)
    png = await _run_browser_call(bs.screenshot(body.url), reject_value_error=True)
    return BrowserScreenshotResponse(
        screenshot=base64.b64encode(png).decode(),
        mime_type="image/png",
    )


@router.post("/api/browser/click", response_model=BrowserActionResponse)
async def browser_click(
    body: BrowserClickRequest,
    request: Request,
) -> BrowserActionResponse:
    """Click an element by CSS selector."""
    bs = state.get_browser_service(request.app)
    res = await _run_browser_call(bs.click(body.selector))
    return BrowserActionResponse(**res)


@router.post("/api/browser/type", response_model=BrowserActionResponse)
async def browser_type(
    body: BrowserTypeRequest,
    request: Request,
) -> BrowserActionResponse:
    """Type text into a field."""
    bs = state.get_browser_service(request.app)
    res = await _run_browser_call(bs.type_text(body.selector, body.text))
    return BrowserActionResponse(**res)


@router.post("/api/browser/extract", response_model=dict[str, str])
async def browser_extract(
    body: BrowserExtractRequest,
    request: Request,
) -> dict[str, str]:
    """Extract text from CSS selectors."""
    bs = state.get_browser_service(request.app)
    return await _run_browser_call(bs.extract(body.selectors))


@router.post("/api/browser/fill-form", response_model=BrowserFillFormResponse)
async def browser_fill_form(
    body: BrowserFillFormRequest,
    request: Request,
) -> BrowserFillFormResponse:
    """Navigate to URL and fill form fields."""
    bs = state.get_browser_service(request.app)
    res = await _run_browser_call(bs.fill_form(body.url, body.form_data))
    return BrowserFillFormResponse(**res)
