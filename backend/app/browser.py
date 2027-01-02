"""
AI Companion – Browser Automation Service
=========================================
Provides a :class:`BrowserService` that wraps **Playwright** (headless Chromium)
for rate-limited, SSRF-protected web automation.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import html
import inspect
import logging
import time
from typing import Any, AsyncIterator, Optional
from urllib.parse import urljoin, urlsplit

import anyio

from app import config, ssrf
from app.http_utils import sanitize_log_value

logger = logging.getLogger(__name__)

_MIN_NAV_INTERVAL: float = 1.0
_NAV_TIMEOUT_MS: int = 30_000
_OP_TIMEOUT_SECONDS: float = 30.0
_BATCH_OP_TIMEOUT_SECONDS: float = 60.0
_LOCK_ACQUIRE_TIMEOUT_SECONDS: float = 30.0
_MAX_TEXT_CHARS: int = 5_000
_MAX_ROUTE_RESPONSE_BYTES: int = 15_000_000
_MAX_NAVIGATION_BYTES: int = 50_000_000
_MAX_NAVIGATION_REQUESTS: int = 256
_MAX_NAVIGATION_SECONDS: float = 60.0
_MAX_REDIRECT_HOPS: int = 5
_IDLE_CLOSE_SECONDS: float = 600.0
_MAX_NAVIGATIONS_PER_CONTEXT: int = 50


def _redact_proxy_url(proxy_url: str) -> str:
    return ssrf.redact_proxy_url(proxy_url)


def _sanitize_log_field(value: str) -> str:
    return sanitize_log_value(value, 200)


def _url_origin(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").rstrip(".").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port


class BrowserService:
    """Asynchronous Playwright wrapper for headless Chromium automation."""

    def __init__(self) -> None:
        self.playwright: Any = None
        self.browser: Any = None
        self.context: Any = None
        self.page: Any = None

        self._nav_timeout_ms: int = _NAV_TIMEOUT_MS
        self._min_nav_interval: float = _MIN_NAV_INTERVAL
        self._last_nav_time: float = 0.0
        self._last_used_time: float = 0.0
        self._nav_count: int = 0
        self._nav_redirect_hops: int = 0
        self._frame_redirect_hops: dict[int, int] = {}
        self._in_managed_goto: bool = False
        self._pending_nav_redirect: Optional[str] = None
        self._idle_timer: Optional[asyncio.TimerHandle] = None
        self._idle_close_task: Optional[asyncio.Task[Any]] = None
        self._lock: asyncio.Lock = asyncio.Lock()
        self._nav_budget_generation: int = 0
        self._nav_bytes_used: int = 0
        self._nav_requests_used: int = 0
        self._nav_deadline: float = 0.0
        self._ws_deadline_timers: set[asyncio.TimerHandle] = set()
        self._ws_close_tasks: set[asyncio.Task[Any]] = set()
        self._reset_navigation_budget()

    def _cancel_ws_timers(self) -> None:
        for handle in list(self._ws_deadline_timers):
            handle.cancel()
        self._ws_deadline_timers.clear()

    def _reset_navigation_budget(self) -> None:
        self._cancel_ws_timers()
        self._nav_budget_generation += 1
        self._nav_bytes_used = 0
        self._nav_requests_used = 0
        self._nav_deadline = time.monotonic() + _MAX_NAVIGATION_SECONDS

    def _reserve_navigation_request(self, generation: int) -> bool:
        if generation != self._nav_budget_generation:
            return False
        if time.monotonic() >= self._nav_deadline:
            return False
        if self._nav_requests_used >= _MAX_NAVIGATION_REQUESTS:
            return False
        self._nav_requests_used += 1
        return True

    def _reserve_navigation_bytes(self, generation: int, amount: int) -> bool:
        if generation != self._nav_budget_generation:
            return False
        if amount < 0:
            return False
        if self._nav_bytes_used + amount > _MAX_NAVIGATION_BYTES:
            return False
        self._nav_bytes_used += amount
        return True

    def _consume_navigation_bytes_clamped(self, generation: int, amount: int) -> None:
        """Record bytes already downloaded even when they exceed the navigation cap."""
        if generation != self._nav_budget_generation or amount <= 0:
            return
        self._nav_bytes_used = min(_MAX_NAVIGATION_BYTES, self._nav_bytes_used + amount)

    def _release_navigation_bytes(self, generation: int, amount: int) -> None:
        if generation != self._nav_budget_generation:
            return
        if amount <= 0:
            return
        self._nav_bytes_used = max(0, self._nav_bytes_used - amount)

    def _navigation_remaining_seconds(self, generation: int) -> Optional[float]:
        if generation != self._nav_budget_generation:
            return None
        remaining = self._nav_deadline - time.monotonic()
        return remaining if remaining > 0 else None

    def _cancel_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        task = self._idle_close_task
        if task is not None:
            self._idle_close_task = None
            current = None
            with suppress(RuntimeError):
                current = asyncio.current_task()
            if not task.done() and task is not current:
                task.cancel()

    def _schedule_idle_close(self) -> None:
        self._cancel_idle_timer()
        if self.browser is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def _trigger() -> None:
            self._idle_timer = None
            task = asyncio.create_task(self._close_if_idle())
            self._idle_close_task = task

            def _clear(done_task: asyncio.Task[Any]) -> None:
                if self._idle_close_task is done_task:
                    self._idle_close_task = None

            task.add_done_callback(_clear)

        self._idle_timer = loop.call_later(_IDLE_CLOSE_SECONDS, _trigger)

    async def _close_if_idle(self) -> None:
        if self._lock.locked():
            return
        async with self._lock:
            if (
                self.browser is not None
                and self._last_used_time > 0
                and (time.monotonic() - self._last_used_time) >= _IDLE_CLOSE_SECONDS
            ):
                logger.info("Closing idle headless Chromium after %.0fs.", _IDLE_CLOSE_SECONDS)
                await self._close_unlocked()

    @asynccontextmanager
    async def _acquire_lock(self) -> AsyncIterator[None]:
        """Acquire the browser lock with a timeout so stuck ops cannot hang callers forever."""
        try:
            await asyncio.wait_for(
                self._lock.acquire(), timeout=_LOCK_ACQUIRE_TIMEOUT_SECONDS
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise RuntimeError("Browser service is busy; please try again shortly.") from exc
        self._cancel_idle_timer()
        self._reset_navigation_budget()
        try:
            yield
        finally:
            self._last_used_time = time.monotonic()
            self._schedule_idle_close()
            self._lock.release()

    @staticmethod
    async def _dispose_response(response: Any) -> None:
        dispose_fn = getattr(response, "dispose", None)
        if callable(dispose_fn):
            with suppress(Exception):
                res = dispose_fn()
                if inspect.isawaitable(res):
                    await res

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def _safe_abort(self, route: Any) -> None:
        try:
            await route.abort()
        except Exception:
            logger.debug("Ignoring route.abort error on closed target.", exc_info=True)

    async def _route_handler(self, route: Any) -> None:
        """Intercept subresource/navigation requests and 3xx redirects against SSRF."""
        req_url = getattr(route.request, "url", "")
        scheme = urlsplit(req_url).scheme.lower()
        if scheme in ("data", "blob"):
            try:
                await route.continue_()
            except Exception:
                logger.debug("Ignoring route.continue_ error for %s.", scheme, exc_info=True)
            return
        if scheme not in ("http", "https"):
            logger.warning("Browser route blocked non-HTTP(S) scheme: %s", _sanitize_log_field(scheme))
            await self._safe_abort(route)
            return

        budget_generation = self._nav_budget_generation
        if not self._reserve_navigation_request(budget_generation):
            logger.warning("Browser route aborted: navigation request budget exhausted or expired.")
            await self._safe_abort(route)
            return
        nav_reserved_bytes = 0

        try:
            current_url = await ssrf.validate_public_url(req_url)
        except ValueError as exc:
            logger.warning("Browser route blocked unsafe URL (%s)", _sanitize_log_field(str(exc)))
            await self._safe_abort(route)
            return
        if budget_generation != self._nav_budget_generation:
            logger.warning("Browser route aborted: navigation budget was reset.")
            await self._safe_abort(route)
            return

        fetch_fn = getattr(route, "fetch", None)
        fulfill_fn = getattr(route, "fulfill", None)
        if not (inspect.iscoroutinefunction(fetch_fn) and inspect.iscoroutinefunction(fulfill_fn)):
            try:
                await route.continue_()
            except Exception:
                logger.debug("Ignoring route.continue_ error on closed target.", exc_info=True)
            return

        is_nav_fn = getattr(route.request, "is_navigation_request", None)
        is_navigation = bool(is_nav_fn()) if callable(is_nav_fn) else (
            getattr(route.request, "resource_type", None) == "document"
        )
        req_frame = getattr(route.request, "frame", None)
        main_frame = getattr(self.page, "main_frame", None) if self.page is not None else None
        if req_frame is not None and main_frame is not None:
            is_main_frame = req_frame is main_frame
        else:
            is_main_frame = is_navigation
        orig_origin = _url_origin(current_url)

        response = None
        try:
            # Never fulfill raw 3xx redirects directly: Chromium does not re-enter
            # context.route for redirected hops (CRNetworkManager skips redirectedFrom),
            # which would allow 2-hop SSRF bypasses. Instead:
            #  - Managed main-frame goto 3xx -> record _pending_nav_redirect and return
            #    an empty 200 so _goto_with_redirects deterministically follows each
            #    validated hop via page.goto() until the final document settles.
            #  - Unmanaged / iframe navigation 3xx -> bounce through a validated 200
            #    HTML meta-refresh (capped at _MAX_REDIRECT_HOPS).
            #  - Subresource 3xx -> follow ONLY same-origin hops with max_redirects=0;
            #    abort cross-origin subresource redirects to prevent SOP/CORS cookie leaks.
            #  - Non-redirect 3xx (e.g., 304 Not Modified) -> pass through to fulfill.
            fetch_url: Optional[str] = None
            method = getattr(route.request, "method", "GET") or "GET"
            for hop in range(_MAX_REDIRECT_HOPS + 1):
                if hop > 0 and not self._reserve_navigation_request(budget_generation):
                    logger.warning(
                        "Browser route aborted: navigation request budget exhausted on redirect hop."
                    )
                    await self._safe_abort(route)
                    return
                remaining_seconds = self._navigation_remaining_seconds(budget_generation)
                if remaining_seconds is None:
                    logger.warning("Browser route aborted: navigation budget expired or reset.")
                    await self._safe_abort(route)
                    return
                timeout_ms = max(
                    1,
                    min(self._nav_timeout_ms, int(remaining_seconds * 1000)),
                )
                if fetch_url is None:
                    response = await fetch_fn(
                        max_redirects=0,
                        timeout=timeout_ms,
                    )
                else:
                    response = await fetch_fn(
                        url=fetch_url,
                        method=method,
                        max_redirects=0,
                        timeout=timeout_ms,
                    )
                if budget_generation != self._nav_budget_generation:
                    logger.warning("Browser route aborted: navigation budget was reset.")
                    await self._safe_abort(route)
                    return
                status_code = getattr(response, "status", 200)
                resp_headers = getattr(response, "headers", {}) or {}
                location = resp_headers.get("location") or resp_headers.get("Location")
                is_redirect = status_code in (301, 302, 303, 307, 308) or (
                    status_code == 300 and bool(location)
                )
                if is_redirect:
                    await self._dispose_response(response)
                    response = None
                    if not location or "\\" in location.split("?", 1)[0].split("#", 1)[0]:
                        logger.warning("Browser route blocked 3xx with missing or backslash Location.")
                        await self._safe_abort(route)
                        return
                    next_url = urljoin(current_url, location)
                    try:
                        validated_next = await ssrf.validate_public_url(next_url)
                    except ValueError as exc:
                        logger.warning(
                            "Browser route blocked unsafe redirect (%s)",
                            _sanitize_log_field(str(exc)),
                        )
                        await self._safe_abort(route)
                        return
                    if budget_generation != self._nav_budget_generation:
                        logger.warning("Browser route aborted: navigation budget was reset.")
                        await self._safe_abort(route)
                        return

                    if is_navigation:
                        if is_main_frame and self._in_managed_goto:
                            self._pending_nav_redirect = validated_next
                            await fulfill_fn(
                                status=200,
                                content_type="text/html; charset=utf-8",
                                body="",
                            )
                            return

                        if is_main_frame:
                            if self._nav_redirect_hops >= _MAX_REDIRECT_HOPS:
                                logger.warning(
                                    "Browser navigation aborted after exceeding %d redirect hops.",
                                    _MAX_REDIRECT_HOPS,
                                )
                                await self._safe_abort(route)
                                return
                            self._nav_redirect_hops += 1
                        else:
                            frame_key = id(req_frame) if req_frame is not None else 0
                            hops = self._frame_redirect_hops.get(frame_key, 0)
                            if hops >= _MAX_REDIRECT_HOPS:
                                logger.warning(
                                    "Browser iframe navigation aborted after exceeding %d redirect hops.",
                                    _MAX_REDIRECT_HOPS,
                                )
                                await self._safe_abort(route)
                                return
                            if len(self._frame_redirect_hops) >= 32:
                                self._frame_redirect_hops.pop(next(iter(self._frame_redirect_hops)), None)
                            self._frame_redirect_hops[frame_key] = hops + 1

                        escaped = html.escape(validated_next, quote=True)
                        bounce_html = (
                            f'<!doctype html><html><head>'
                            f'<meta http-equiv="refresh" content="0;url={escaped}">'
                            f"</head><body></body></html>"
                        )
                        await fulfill_fn(
                            status=200,
                            content_type="text/html; charset=utf-8",
                            body=bounce_html,
                        )
                        return

                    # Subresource redirect: allow same-origin hops only
                    if _url_origin(validated_next) != orig_origin:
                        logger.warning("Browser route blocked cross-origin subresource redirect.")
                        await self._safe_abort(route)
                        return
                    if hop >= _MAX_REDIRECT_HOPS:
                        logger.warning("Browser subresource exceeded max redirect hops.")
                        await self._safe_abort(route)
                        return
                    current_url = validated_next
                    fetch_url = validated_next
                    if status_code in (301, 302, 303) and method.upper() not in ("GET", "HEAD"):
                        method = "GET"
                    continue

                if is_navigation:
                    if is_main_frame:
                        self._nav_redirect_hops = 0
                    elif req_frame is not None:
                        self._frame_redirect_hops.pop(id(req_frame), None)

                content_length = (
                    resp_headers.get("content-length")
                    or resp_headers.get("Content-Length")
                )
                content_length_value: Optional[int] = None
                if content_length is not None:
                    try:
                        parsed_content_length: Optional[int] = int(content_length)
                    except (TypeError, ValueError):
                        parsed_content_length = None
                    if parsed_content_length is not None and parsed_content_length >= 0:
                        content_length_value = parsed_content_length
                        if parsed_content_length > _MAX_ROUTE_RESPONSE_BYTES:
                            logger.warning(
                                "Browser route aborted oversized response (%s bytes).",
                                _sanitize_log_field(str(content_length)),
                            )
                            await self._safe_abort(route)
                            return

                body_fn = getattr(response, "body", None)
                if inspect.iscoroutinefunction(body_fn):
                    if content_length_value is not None:
                        if not self._reserve_navigation_bytes(budget_generation, content_length_value):
                            logger.warning(
                                "Browser route aborted: navigation byte budget exhausted."
                            )
                            await self._safe_abort(route)
                            return
                        nav_reserved_bytes = content_length_value
                    else:
                        # Unknown-length (e.g. chunked) responses are checked against remaining
                        # budget before reading, without pessimistically locking 15 MB per
                        # concurrent subresource.
                        if (
                            budget_generation != self._nav_budget_generation
                            or self._nav_bytes_used >= _MAX_NAVIGATION_BYTES
                        ):
                            logger.warning(
                                "Browser route aborted: navigation byte budget exhausted."
                            )
                            await self._safe_abort(route)
                            return
                        nav_reserved_bytes = 0

                    remaining_seconds = self._navigation_remaining_seconds(budget_generation)
                    if remaining_seconds is None:
                        logger.warning("Browser route aborted: navigation budget expired before body read.")
                        await self._safe_abort(route)
                        return
                    try:
                        body = await asyncio.wait_for(body_fn(), timeout=remaining_seconds)
                    except (asyncio.TimeoutError, TimeoutError):
                        logger.warning(
                            "Browser route aborted: response body read timed out | remaining=%.1fs",
                            remaining_seconds,
                        )
                        await self._safe_abort(route)
                        return

                    if budget_generation != self._nav_budget_generation:
                        logger.warning("Browser route aborted: navigation budget was reset.")
                        await self._safe_abort(route)
                        return
                    actual_body_bytes = (
                        len(body) if isinstance(body, (bytes, bytearray)) else 0
                    )
                    # Permanently account for all bytes already downloaded into memory
                    # so oversized/over-budget bodies cannot be refunded and retried.
                    delta_bytes = actual_body_bytes - nav_reserved_bytes
                    nav_reserved_bytes = 0
                    if delta_bytes > 0:
                        if not self._reserve_navigation_bytes(budget_generation, delta_bytes):
                            self._consume_navigation_bytes_clamped(budget_generation, delta_bytes)
                            logger.warning(
                                "Browser route aborted: navigation byte budget exceeded by response body."
                            )
                            await self._safe_abort(route)
                            return
                    elif delta_bytes < 0:
                        self._release_navigation_bytes(budget_generation, -delta_bytes)

                    if actual_body_bytes > _MAX_ROUTE_RESPONSE_BYTES:
                        logger.warning(
                            "Browser route aborted oversized response body (%d bytes).",
                            actual_body_bytes,
                        )
                        await self._safe_abort(route)
                        return

                await fulfill_fn(response=response)
                return
        except Exception:
            logger.debug("Browser route fetch/fulfill failed; aborting route.", exc_info=True)
            await self._safe_abort(route)
        finally:
            if nav_reserved_bytes > 0:
                self._release_navigation_bytes(budget_generation, nav_reserved_bytes)
                nav_reserved_bytes = 0
            if response is not None:
                await self._dispose_response(response)

    @staticmethod
    def _ws_message_size(message: Any) -> int:
        if isinstance(message, (bytes, bytearray, memoryview)):
            return len(message)
        if isinstance(message, str):
            return len(message.encode("utf-8", errors="ignore"))
        return 0

    async def _ws_route_handler(self, ws_route: Any) -> None:
        """Validate and budget WebSocket connections opened by the page."""
        server_ws: Any = None
        closed = False
        deadline_handle: Optional[asyncio.TimerHandle] = None

        def _cancel_deadline() -> None:
            nonlocal deadline_handle
            if deadline_handle is not None:
                deadline_handle.cancel()
                self._ws_deadline_timers.discard(deadline_handle)
                deadline_handle = None

        async def _close_endpoint(
            endpoint: Any,
            code: Optional[int] = None,
            reason: Optional[str] = None,
        ) -> None:
            close_fn = getattr(endpoint, "close", None)
            if not callable(close_fn):
                return
            # WebSocket pseudo-codes (1005/1006/1015) can be received in close
            # events but cannot be sent in a close frame.
            sendable_code = (
                code if isinstance(code, int) and code not in (1005, 1006, 1015) else None
            )
            if sendable_code is not None:
                try:
                    res = close_fn(code=sendable_code, reason=reason or "")
                    if inspect.isawaitable(res):
                        await res
                    return
                except Exception:
                    logger.debug(
                        "ws close with code=%s failed; retrying without explicit code.",
                        sendable_code,
                        exc_info=True,
                    )
            try:
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.debug("Ignoring ws close error.", exc_info=True)

        def _track_ws_task(coro: Any) -> None:
            try:
                task = asyncio.create_task(coro)
            except RuntimeError:
                close_coro = getattr(coro, "close", None)
                if callable(close_coro):
                    close_coro()
                return
            self._ws_close_tasks.add(task)
            task.add_done_callback(self._ws_close_tasks.discard)

        async def _close(code: int, reason: str) -> None:
            nonlocal closed
            if closed:
                return
            closed = True
            _cancel_deadline()
            await _close_endpoint(ws_route, code, reason)
            if server_ws is not None and server_ws is not ws_route:
                await _close_endpoint(server_ws, code, reason)

        async def _close_peer(
            peer: Any,
            code: Optional[int] = None,
            reason: Optional[str] = None,
        ) -> None:
            nonlocal closed
            if closed:
                return
            closed = True
            _cancel_deadline()
            if peer is not None:
                await _close_endpoint(peer, code, reason)

        def _schedule_close(code: int, reason: str) -> None:
            if closed:
                return
            _track_ws_task(_close(code, reason))

        def _schedule_peer_close(
            peer: Any,
            code: Optional[int] = None,
            reason: Optional[str] = None,
        ) -> None:
            if closed:
                return
            _track_ws_task(_close_peer(peer, code, reason))

        raw_url = getattr(ws_route, "url", "")
        parsed = urlsplit(raw_url)
        scheme = parsed.scheme.lower()
        host = _sanitize_log_field(parsed.hostname or "")
        if scheme not in ("ws", "wss") or "://" not in raw_url:
            logger.warning("Browser blocked malformed or non-WS WebSocket URL: %s", _sanitize_log_field(scheme))
            await _close(1008, "Disallowed scheme")
            return

        budget_generation = self._nav_budget_generation
        if not self._reserve_navigation_request(budget_generation):
            logger.warning("Browser WebSocket request budget exhausted | host=%s", host)
            await _close(1008, "Navigation request budget exhausted")
            return

        http_equiv = ("https://" if scheme == "wss" else "http://") + raw_url.split("://", 1)[1]
        try:
            await ssrf.validate_public_url(http_equiv)
        except ValueError as exc:
            logger.warning("Browser blocked unsafe WebSocket URL (%s)", _sanitize_log_field(str(exc)))
            await _close(1008, "Blocked internal target")
            return

        remaining = self._navigation_remaining_seconds(budget_generation)
        if remaining is None:
            logger.warning("Browser WebSocket time budget expired | host=%s", host)
            await _close(1008, "Navigation time budget expired")
            return

        connect_fn = getattr(ws_route, "connect_to_server", None)
        if not callable(connect_fn):
            return

        try:
            # In Playwright's Python async_api, WebSocketRoute.connect_to_server()
            # is synchronous and returns a server-side WebSocketRoute handle; we
            # also support awaitable return values defensively.
            connect_result = connect_fn()
            if inspect.isawaitable(connect_result):
                server_ws = await asyncio.wait_for(connect_result, timeout=remaining)
            else:
                server_ws = connect_result
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning("Browser WebSocket connection timed out | host=%s remaining=%.1fs", host, remaining)
            await _close(1008, "WebSocket connection timed out")
            return
        except Exception as exc:
            logger.warning(
                "Browser WebSocket connection failed | host=%s error_type=%s",
                host,
                type(exc).__name__,
                exc_info=True,
            )
            await _close(1008, "WebSocket connection failed")
            return

        # Bound forwarded frame bytes and lifetime to the active navigation budget.
        def _bind_forwarder(source: Any, target: Any, direction: str) -> None:
            on_msg = getattr(source, "on_message", None)
            send_fn = getattr(target, "send", None)
            if not (callable(on_msg) and callable(send_fn)):
                return

            async def _await_send(awaitable: Any) -> None:
                try:
                    await awaitable
                except Exception:
                    logger.debug("Ignoring async ws send error (%s).", direction, exc_info=True)

            def _handle_message(message: Any) -> None:
                if closed:
                    return
                if self._navigation_remaining_seconds(budget_generation) is None:
                    logger.warning(
                        "Browser WebSocket closed: navigation time budget expired | host=%s direction=%s",
                        host,
                        direction,
                    )
                    _schedule_close(1008, "Navigation time budget expired")
                    return
                size = self._ws_message_size(message)
                if size > _MAX_ROUTE_RESPONSE_BYTES or not self._reserve_navigation_bytes(
                    budget_generation, size
                ):
                    self._consume_navigation_bytes_clamped(budget_generation, size)
                    logger.warning(
                        "Browser WebSocket closed: byte budget exceeded | host=%s direction=%s bytes=%d",
                        host,
                        direction,
                        size,
                    )
                    _schedule_close(1008, "Navigation byte budget exhausted")
                    return
                try:
                    send_result = send_fn(message)
                    if inspect.isawaitable(send_result):
                        _track_ws_task(_await_send(send_result))
                except Exception:
                    logger.debug("Ignoring ws send error (%s).", direction, exc_info=True)

            on_msg(_handle_message)

        def _bind_close_forwarder(source: Any, peer: Any) -> None:
            on_close = getattr(source, "on_close", None)
            if not callable(on_close):
                return

            def _handle_close(
                code: Any = None,
                reason: Any = None,
                *_args: Any,
                **_kwargs: Any,
            ) -> None:
                clean_reason = reason if isinstance(reason, str) else None
                _schedule_peer_close(peer, code if isinstance(code, int) else None, clean_reason)

            with suppress(Exception):
                on_close(_handle_close)

        if server_ws is not None and server_ws is not ws_route:
            _bind_forwarder(ws_route, server_ws, "client->server")
            _bind_forwarder(server_ws, ws_route, "server->client")
            _bind_close_forwarder(ws_route, server_ws)
            _bind_close_forwarder(server_ws, ws_route)
        else:
            _bind_close_forwarder(ws_route, None)

        remaining_after = self._navigation_remaining_seconds(budget_generation)
        if remaining_after is None:
            await _close(1008, "Navigation time budget expired")
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        deadline_handle = loop.call_later(
            remaining_after,
            lambda: _schedule_close(1008, "Navigation time budget expired"),
        )
        self._ws_deadline_timers.add(deadline_handle)

    async def _close_unlocked(self) -> None:
        self._cancel_idle_timer()
        self._reset_navigation_budget()
        for task in list(self._ws_close_tasks):
            if not task.done():
                task.cancel()
        self._ws_close_tasks.clear()
        self._frame_redirect_hops.clear()
        self._pending_nav_redirect = None
        self._in_managed_goto = False
        context = self.context
        browser_obj = self.browser
        playwright_obj = self.playwright
        self.context = None
        self.browser = None
        self.playwright = None
        self.page = None
        with anyio.move_on_after(5.0, shield=True):
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    logger.debug("Error closing browser context.", exc_info=True)
            if browser_obj is not None:
                try:
                    await browser_obj.close()
                except Exception:
                    logger.exception("Error closing browser.")
            if playwright_obj is not None:
                try:
                    await playwright_obj.stop()
                except Exception:
                    logger.exception("Error stopping playwright.")

    async def _start_unlocked(self) -> None:
        if self.page is not None:
            return

        settings = config.get_settings()
        try:
            from playwright.async_api import async_playwright  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover - environment-dependent
            raise RuntimeError(
                "Playwright is not installed. Install it with "
                "`pip install playwright` and run `playwright install chromium`."
            ) from exc

        logger.info("Starting headless Chromium browser.")
        try:
            self.playwright = await async_playwright().start()

            launch_args: list[str] = ["--no-sandbox", "--disable-dev-shm-usage"]
            proxy_url = getattr(settings, "PROXY_URL", "")
            if proxy_url:
                logger.info("Browser using proxy: %s", _redact_proxy_url(proxy_url))

            self.browser = await self.playwright.chromium.launch(
                headless=True,
                args=launch_args,
                proxy={"server": proxy_url} if proxy_url else None,
            )

            self.context = await self.browser.new_context(
                viewport={"width": 1280, "height": 720},
                user_agent="AI-Companion/1.0 (browser-automation)",
                service_workers="block",
            )
            self._reset_navigation_budget()
            await self.context.route("**/*", self._route_handler)
            route_ws = getattr(self.context, "route_web_socket", None)
            if callable(route_ws):
                await route_ws("**/*", self._ws_route_handler)
            self.page = await self.context.new_page()
            self.page.set_default_navigation_timeout(self._nav_timeout_ms)
            set_default_timeout = getattr(self.page, "set_default_timeout", None)
            if callable(set_default_timeout):
                set_default_timeout(self._nav_timeout_ms)
            self._nav_count = 0
            self._last_used_time = time.monotonic()
            logger.info("Browser ready (viewport 1280x720).")
        except BaseException:
            await self._close_unlocked()
            raise

    async def start(self) -> None:
        """Launch headless Chromium and create a new page under lock."""
        async with self._lock:
            await self._start_unlocked()

    async def _ensure_started_unlocked(self, *, allow_recycle: bool = False) -> None:
        now = time.monotonic()
        idle_expired = (
            self.browser is not None
            and self._last_used_time > 0
            and (now - self._last_used_time) > _IDLE_CLOSE_SECONDS
        )
        recycle_needed = (
            allow_recycle
            and self.context is not None
            and self._nav_count >= _MAX_NAVIGATIONS_PER_CONTEXT
        )
        page_closed = self.page is None or (
            callable(getattr(self.page, "is_closed", None)) and self.page.is_closed()
        )
        browser_disconnected = (
            self.browser is not None
            and callable(getattr(self.browser, "is_connected", None))
            and not self.browser.is_connected()
        )
        if page_closed or browser_disconnected or idle_expired or recycle_needed:
            if self.context is not None or self.browser is not None or self.playwright is not None:
                logger.info(
                    "Recycling Chromium session (disconnected=%s, idle=%s, navs=%d).",
                    browser_disconnected,
                    idle_expired,
                    self._nav_count,
                )
                await self._close_unlocked()
            await self._start_unlocked()

    async def _ensure_started(self) -> None:
        """Start the browser if it is not already running."""
        async with self._lock:
            await self._ensure_started_unlocked()

    async def close(self) -> None:
        """Close the browser and shut down Playwright."""
        async with self._lock:
            await self._close_unlocked()
        logger.info("Browser closed.")

    # ------------------------------------------------------------------
    # Security helpers
    # ------------------------------------------------------------------

    @staticmethod
    def is_private_url(url: str) -> bool:
        """Fast synchronous lexical and IP-literal check for private/internal hosts."""
        return ssrf.is_private_url_sync(url)

    async def _rate_limit(self) -> None:
        """Sleep if necessary to enforce the minimum navigation interval."""
        now = time.monotonic()
        elapsed = now - self._last_nav_time
        if elapsed < self._min_nav_interval:
            await asyncio.sleep(self._min_nav_interval - elapsed)
        self._last_nav_time = time.monotonic()

    async def _check_url_safe(self, url: str) -> Optional[str]:
        """Validate *url* asynchronously via shared SSRF guard (including DNS)."""
        if not url or not isinstance(url, str):
            logger.warning("Browser SSRF guard blocked empty or non-string URL.")
            return "Invalid URL: empty or non-string."
        try:
            await ssrf.validate_public_url(url)
            return None
        except ValueError as exc:
            logger.warning(
                "Browser SSRF guard blocked URL (%s)",
                _sanitize_log_field(str(exc)),
            )
            return str(exc)

    # ------------------------------------------------------------------
    # Unlocked internal operations (called under self._lock)
    # ------------------------------------------------------------------

    async def _goto_with_redirects(self, url: str) -> None:
        """Navigate *self.page* deterministically through validated main-frame redirects."""
        assert self.page is not None
        current = url
        self._nav_redirect_hops = 0
        self._pending_nav_redirect = None
        self._in_managed_goto = True
        try:
            for hop in range(_MAX_REDIRECT_HOPS + 1):
                self._pending_nav_redirect = None
                await self.page.goto(current, wait_until="domcontentloaded")
                next_url = self._pending_nav_redirect
                if not next_url:
                    return
                if hop >= _MAX_REDIRECT_HOPS:
                    raise RuntimeError(
                        f"Navigation exceeded maximum redirect hops ({_MAX_REDIRECT_HOPS})."
                    )
                current = next_url
        finally:
            self._in_managed_goto = False
            self._pending_nav_redirect = None

    async def _navigate_unlocked(self, url: str) -> dict[str, Any]:
        await self._ensure_started_unlocked(allow_recycle=True)
        assert self.page is not None

        await self._rate_limit()
        try:
            await self._goto_with_redirects(url)
            self._nav_count += 1
        except Exception as exc:
            logger.exception("Navigation failed.")
            return {"error": f"Navigation failed: {exc}"}

        try:
            title: str = await asyncio.wait_for(
                self.page.title(), timeout=_OP_TIMEOUT_SECONDS
            )
        except Exception:
            title = ""
        final_url: str = self.page.url
        try:
            text_content: str = await asyncio.wait_for(
                self.page.evaluate(
                    "() => document.body ? document.body.innerText : ''"
                ),
                timeout=_OP_TIMEOUT_SECONDS,
            )
        except Exception:
            text_content = ""
        return {
            "title": title,
            "url": final_url,
            "text_content": text_content[:_MAX_TEXT_CHARS],
        }

    async def _type_text_unlocked(
        self, selector: str, text: str, *, timeout_ms: Optional[int] = None
    ) -> dict[str, Any]:
        await self._ensure_started_unlocked(allow_recycle=False)
        assert self.page is not None
        try:
            effective_timeout = (
                self._nav_timeout_ms if timeout_ms is None else max(500, int(timeout_ms))
            )
            await self.page.fill(selector, text, timeout=effective_timeout)
            return {"success": True, "error": None}
        except Exception as exc:
            logger.warning(
                "Type into '%s' failed: %s",
                _sanitize_log_field(selector),
                _sanitize_log_field(str(exc)),
            )
            return {"success": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # Public automation API
    # ------------------------------------------------------------------

    async def navigate(self, url: str) -> dict[str, Any]:
        """Navigate to *url* and return page metadata."""
        err = await self._check_url_safe(url)
        if err:
            return {"error": err}

        async with self._acquire_lock():
            return await self._navigate_unlocked(url)

    async def screenshot(self, url: Optional[str] = None) -> bytes:
        """Take a PNG screenshot, optionally navigating to *url* first."""
        target_url = url.strip() if isinstance(url, str) and url.strip() else None
        if target_url is not None:
            err = await self._check_url_safe(target_url)
            if err:
                raise ValueError(err)

        async with self._acquire_lock():
            await self._ensure_started_unlocked(allow_recycle=target_url is not None)
            assert self.page is not None
            if target_url is not None:
                await self._rate_limit()
                try:
                    await self._goto_with_redirects(target_url)
                    self._nav_count += 1
                except Exception as exc:
                    logger.exception("Screenshot navigation failed.")
                    raise RuntimeError(f"Navigation failed: {exc}") from exc
            try:
                return await asyncio.wait_for(
                    self.page.screenshot(type="png", full_page=False),
                    timeout=_OP_TIMEOUT_SECONDS,
                )
            except (asyncio.TimeoutError, TimeoutError):
                logger.warning("Screenshot timed out after %.1fs; recycling browser.", _OP_TIMEOUT_SECONDS)
                await self._close_unlocked()
                raise

    async def click(self, selector: str) -> dict[str, Any]:
        """Click the element matching *selector* (CSS)."""
        async with self._acquire_lock():
            await self._ensure_started_unlocked()
            assert self.page is not None
            try:
                await self.page.click(selector, timeout=self._nav_timeout_ms)
                return {"success": True, "error": None}
            except Exception as exc:
                logger.warning(
                    "Click on '%s' failed: %s",
                    _sanitize_log_field(selector),
                    _sanitize_log_field(str(exc)),
                )
                return {"success": False, "error": str(exc)}

    async def type_text(self, selector: str, text: str) -> dict[str, Any]:
        """Type *text* into the element matching *selector* (CSS)."""
        async with self._acquire_lock():
            return await self._type_text_unlocked(selector, text)

    async def extract(self, selectors: dict[str, str]) -> dict[str, str]:
        """Extract text content from multiple CSS selectors within a bounded deadline."""
        async with self._acquire_lock():
            await self._ensure_started_unlocked()
            assert self.page is not None

            result: dict[str, str] = {}
            deadline = time.monotonic() + _BATCH_OP_TIMEOUT_SECONDS
            for name, css in selectors.items():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning("Browser extract exceeded total deadline (%.1fs).", _BATCH_OP_TIMEOUT_SECONDS)
                    result[name] = ""
                    continue
                step_timeout = min(_OP_TIMEOUT_SECONDS, remaining)
                try:
                    element = await asyncio.wait_for(
                        self.page.query_selector(css),
                        timeout=step_timeout,
                    )
                    if element is None:
                        result[name] = ""
                    else:
                        text = await asyncio.wait_for(
                            element.inner_text(),
                            timeout=max(0.5, min(_OP_TIMEOUT_SECONDS, deadline - time.monotonic())),
                        )
                        result[name] = text or ""
                except Exception as exc:
                    logger.warning(
                        "Extract '%s' (selector '%s') failed: %s",
                        _sanitize_log_field(name),
                        _sanitize_log_field(css),
                        _sanitize_log_field(str(exc)),
                    )
                    result[name] = ""
            return result

    async def execute_js(self, script: str) -> Any:
        """Run *script* (JavaScript) in the page context and return the result."""
        async with self._acquire_lock():
            await self._ensure_started_unlocked()
            assert self.page is not None
            try:
                return await asyncio.wait_for(
                    self.page.evaluate(script),
                    timeout=_OP_TIMEOUT_SECONDS,
                )
            except (asyncio.TimeoutError, TimeoutError):
                logger.warning("JavaScript execution timed out after %.1fs; recycling browser.", _OP_TIMEOUT_SECONDS)
                await self._close_unlocked()
                return {"error": "JavaScript execution timed out."}
            except Exception as exc:
                logger.exception("JavaScript execution failed.")
                return {"error": str(exc)}

    async def fill_form(
        self, url: str, form_data: dict[str, str]
    ) -> dict[str, Any]:
        """Navigate to *url* and fill multiple form fields within a bounded deadline."""
        err = await self._check_url_safe(url)
        if err:
            return {"success": False, "fields_filled": 0, "errors": [err]}

        async with self._acquire_lock():
            deadline = time.monotonic() + _BATCH_OP_TIMEOUT_SECONDS
            nav_result = await self._navigate_unlocked(url)
            if "error" in nav_result:
                return {
                    "success": False,
                    "fields_filled": 0,
                    "errors": [nav_result["error"]],
                }

            fields_filled = 0
            errors: list[str] = []
            for selector, value in form_data.items():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    errors.append(f"{selector}: form fill operation timed out")
                    continue
                res = await self._type_text_unlocked(
                    selector,
                    value,
                    timeout_ms=int(min(_OP_TIMEOUT_SECONDS, remaining) * 1000),
                )
                if res.get("success"):
                    fields_filled += 1
                else:
                    errors.append(f"{selector}: {res.get('error', 'unknown')}")

            return {
                "success": fields_filled == len(form_data),
                "fields_filled": fields_filled,
                "errors": errors,
            }


_browser_service: Optional[BrowserService] = None


def get_browser_service() -> BrowserService:
    """Return the shared singleton ``BrowserService`` instance."""
    global _browser_service
    if _browser_service is None:
        _browser_service = BrowserService()
    return _browser_service


async def close_browser_service() -> None:
    """Close and reset the shared BrowserService singleton if instantiated."""
    global _browser_service
    if _browser_service is not None:
        await _browser_service.close()
        _browser_service = None


def reset_browser_service() -> None:
    """Reset the shared singleton (primarily for tests)."""
    global _browser_service
    _browser_service = None
