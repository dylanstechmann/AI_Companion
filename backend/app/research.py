"""
AI Companion – Deep Research Agent
====================================
Orchestrates a multi-step research pipeline: query expansion, search,
SSRF-safe deep read, synthesis, PDF generation, and optional email delivery.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import inspect
import json
import logging
import os
import re
import shutil
import tempfile
import time
from typing import Any, Callable, Optional
import uuid

import anyio

from app import config, database
from app.http_utils import sanitize_log_value
from app.tools import generate_pdf, read_webpage, send_email, web_search

logger = logging.getLogger(__name__)

_SHUTDOWN_ERROR = "Research was interrupted by a server shutdown."
_NO_SOURCES_ERROR = "No web sources could be found or read, so no report was written."


class NoSourcesError(RuntimeError):
    """Every search and page read came back empty, so there is nothing to report on."""


class ResearchAgent:
    """Run a full deep-research pipeline asynchronously."""

    def __init__(self) -> None:
        import openai  # noqa: PLC0415

        settings = config.get_settings()
        self._client = openai.AsyncOpenAI(
            api_key=settings.OPENROUTER_API_KEY,
            base_url="https://openrouter.ai/api/v1",
            timeout=60.0,
        )
        self._model = settings.LLM_MODEL

    async def close(self) -> None:
        """Close the OpenAI client cleanly."""
        close_fn = getattr(self._client, "close", None)
        if callable(close_fn):
            await close_fn()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _generate_queries(
        self, research_request: str, *, job_id: Optional[str] = None
    ) -> list[str]:
        """Ask the LLM to decompose the research request into search queries."""
        resp = await self._client.chat.completions.create(
            model=self._model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are a research assistant. Given a research request, "
                        "generate 3–5 specific web-search queries that would help "
                        "gather comprehensive information. Return ONLY a JSON array "
                        "of query strings, nothing else."
                    ),
                },
                {"role": "user", "content": research_request},
            ],
            temperature=0.4,
            max_tokens=512,
        )

        raw = (resp.choices[0].message.content or "[]") if getattr(resp, "choices", None) else "[]"
        raw = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()

        try:
            queries = json.loads(raw)
            if isinstance(queries, list):
                cleaned = [
                    q.strip() for q in queries if isinstance(q, str) and q.strip()
                ][:5]
                if cleaned:
                    return cleaned
        except json.JSONDecodeError:
            logger.warning(
                "LLM returned non-JSON search queries | job_id=%s",
                job_id or "-",
            )

        return [research_request]

    async def _synthesise(
        self,
        research_request: str,
        gathered: list[dict],
    ) -> str:
        """Synthesise all gathered material into a long-form report."""
        context_block = "\n\n---\n\n".join(
            f"**Source:** {g.get('url', 'N/A')}\n{g.get('content', '')}"
            for g in gathered
        )[:60_000]

        resp = await self._client.chat.completions.create(
            model=self._model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are an expert research analyst. Using the provided "
                        "source material, write a comprehensive, well-structured "
                        "report that answers the user's research question. Include "
                        "key findings, supporting evidence, and cite sources by URL. "
                        "Use clear section headings and bullet points where helpful."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"## Research Question\n{research_request}\n\n"
                        f"## Source Material\n{context_block}"
                    ),
                },
            ],
            temperature=0.5,
            max_tokens=4096,
        )
        content = resp.choices[0].message.content if getattr(resp, "choices", None) else None
        if not content or not content.strip():
            raise RuntimeError("Research model returned an empty report.")
        # Some models wrap the whole report in a Markdown code fence.
        return re.sub(r"\A```(?:markdown|md)?[ \t]*\n(.+)\n```\Z", r"\1", content.strip(), flags=re.DOTALL)

    # ------------------------------------------------------------------
    # Public entry-point
    # ------------------------------------------------------------------

    async def run(
        self,
        query: str,
        email_to: Optional[str] = None,
        *,
        job_id: Optional[str] = None,
    ) -> dict:
        """Execute the full research pipeline and clean up temporary files."""
        job_tag = job_id or "-"
        if job_id is None:
            logger.info("Research agent started | job_id=%s query_len=%d", job_tag, len(query))

        search_queries = await self._generate_queries(query, job_id=job_tag)
        logger.info("Generated %d search queries | job_id=%s", len(search_queries), job_tag)

        fetch_sem = asyncio.Semaphore(5)

        async def _search_one(sq: str) -> list[dict]:
            async with fetch_sem:
                try:
                    return await web_search(sq)
                except Exception:
                    logger.warning(
                        "Web search failed for a generated query | job_id=%s",
                        job_tag,
                        exc_info=True,
                    )
                    return []

        search_batches = await asyncio.gather(
            *(_search_one(sq) for sq in search_queries),
            return_exceptions=True,
        )
        all_results: list[dict] = []
        for batch in search_batches:
            if isinstance(batch, list):
                all_results.extend(batch)

        seen_urls: set[str] = set()
        unique_results = []
        for r in all_results:
            url = r.get("url", "")
            if url and url not in seen_urls:
                seen_urls.add(url)
                unique_results.append(r)

        async def _read_one(url: str) -> Optional[dict]:
            async with fetch_sem:
                try:
                    content = await read_webpage(url)
                    if not content or content.startswith("[Error"):
                        logger.warning(
                            "Skipping unread source | job_id=%s detail=%s",
                            job_tag,
                            sanitize_log_value(content or "empty", 80),
                        )
                        return None
                    return {"url": url, "content": content}
                except Exception:
                    logger.warning("Failed to read source URL | job_id=%s", job_tag, exc_info=True)
                    return None

        read_targets = [r["url"] for r in unique_results[:10] if r.get("url")]
        read_results = await asyncio.gather(
            *(_read_one(u) for u in read_targets),
            return_exceptions=True,
        )
        gathered: list[dict] = [
            entry for entry in read_results if isinstance(entry, dict)
        ]

        for r in unique_results:
            if r.get("snippet"):
                gathered.append(
                    {"url": r.get("url", ""), "content": r["snippet"]}
                )

        logger.info("Gathered content from %d source entries | job_id=%s", len(gathered), job_tag)
        if not gathered:
            # Without sources the model writes from memory and makes up the links it cites.
            raise NoSourcesError(_NO_SOURCES_ERROR)

        report = await self._synthesise(query, gathered)

        email_sent: Optional[bool] = None
        if email_to:
            pdf_dir = tempfile.mkdtemp(prefix="research_")
            pdf_path = os.path.join(pdf_dir, "research_report.pdf")
            try:
                await generate_pdf(report, output_path=pdf_path)

                email_res = await send_email(
                    to=email_to,
                    subject=f"Research Report: {query[:80]}",
                    body="Please find your research report attached.",
                    attachments=[pdf_path],
                )
                email_sent = bool(email_res.get("success"))
                if email_sent:
                    logger.info("Research report emailed successfully | job_id=%s", job_tag)
                else:
                    logger.warning(
                        "Failed to email research report | job_id=%s reason=%s",
                        job_tag,
                        sanitize_log_value(email_res.get("error", "unknown"), 80),
                    )
            except Exception as exc:
                # Never dump ReportLab/SMTP tracebacks that can contain report prose or recipient PII.
                logger.warning(
                    "Could not prepare the research report email | job_id=%s error_type=%s",
                    job_tag,
                    type(exc).__name__,
                )
                email_sent = False
            finally:
                shutil.rmtree(pdf_dir, ignore_errors=True)

        if job_id is None:
            logger.info("Research agent finished | job_id=%s report_len=%d", job_tag, len(report))
        return {"report": report, "email_sent": email_sent}


class ResearchJobRunner:
    """Bounded, detached async task runner for background deep-research jobs."""

    def __init__(
        self,
        *,
        max_concurrent: int = 4,
        max_pending: int = 12,
        job_timeout: float = 180.0,
    ) -> None:
        self._max_concurrent = max_concurrent
        self._max_pending = max_pending
        self._job_timeout = job_timeout
        self._pending: int = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        self._task_jobs: dict[asyncio.Task[Any], tuple[str, Any]] = {}
        self._sem: Optional[asyncio.Semaphore] = None
        self._sem_loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def pending_count(self) -> int:
        return self._pending

    @property
    def max_pending(self) -> int:
        return self._max_pending

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._sem is None or self._sem_loop is not loop:
            self._sem = asyncio.Semaphore(self._max_concurrent)
            self._sem_loop = loop
        return self._sem

    def try_reserve_slot(self) -> bool:
        """Synchronously reserve a pending queue slot before billing or launching."""
        if self._pending >= self._max_pending:
            return False
        self._pending += 1
        return True

    def release_slot(self) -> None:
        """Release a previously reserved queue slot if submission aborts early."""
        self._pending = max(0, self._pending - 1)

    @staticmethod
    async def recover_interrupted_jobs(
        error: str = "Research was interrupted by a server restart.",
    ) -> int:
        """Settle any unfinished jobs left behind by a previous process crash/restart."""
        interrupted = await database.fail_research_jobs(error)
        if interrupted:
            logger.warning("Refunded %d research job(s) interrupted by a restart.", interrupted)
        return interrupted

    async def submit(
        self,
        *,
        user_id: int,
        query: str,
        email: Optional[str],
        reservation: Any,
        agent_factory: Callable[[], ResearchAgent] = ResearchAgent,
    ) -> str:
        """Record a job and launch a detached task atomically with respect to cancellation."""
        job_id = uuid.uuid4().hex[:12]
        queued_at = time.monotonic()
        sem = self._get_semaphore()

        async def _run() -> None:
            started: Optional[float] = None
            agent: Optional[ResearchAgent] = None
            try:
                async with sem:
                    started = time.monotonic()
                    queue_wait = started - queued_at
                    await database.start_research_job(job_id)
                    agent = agent_factory()
                    logger.info(
                        "Research job started | job_id=%s user_id=%s query_len=%d queue_wait=%.2fs",
                        job_id,
                        user_id,
                        len(query),
                        queue_wait,
                    )
                    async with asyncio.timeout(self._job_timeout):
                        run_kwargs: dict[str, Any] = {"query": query, "email_to": email}
                        run_params = inspect.signature(agent.run).parameters
                        if "job_id" in run_params or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD
                            for p in run_params.values()
                        ):
                            run_kwargs["job_id"] = job_id
                        result = await agent.run(**run_kwargs)
                    # Save the report before keeping the credits, so nobody pays for a lost one.
                    await database.complete_research_job(
                        job_id, result["report"], result.get("email_sent")
                    )
                    elapsed = time.monotonic() - started
                    logger.info(
                        "Research job completed | job_id=%s user_id=%s report_len=%d elapsed=%.2fs queue_wait=%.2fs",
                        job_id,
                        user_id,
                        len(result["report"]),
                        elapsed,
                        queue_wait,
                    )
                    await reservation.commit()
            except asyncio.CancelledError:
                now = time.monotonic()
                if started is None:
                    logger.warning(
                        "Research job cancelled | job_id=%s user_id=%s stage=queued elapsed=0.00s queue_wait=%.2fs",
                        job_id,
                        user_id,
                        now - queued_at,
                    )
                else:
                    logger.warning(
                        "Research job cancelled | job_id=%s user_id=%s stage=running elapsed=%.2fs queue_wait=%.2fs",
                        job_id,
                        user_id,
                        now - started,
                        started - queued_at,
                    )
                await self._fail(job_id, reservation, _SHUTDOWN_ERROR)
                raise
            except (asyncio.TimeoutError, TimeoutError):
                now = time.monotonic()
                elapsed = (now - started) if started is not None else 0.0
                queue_wait = (started - queued_at) if started is not None else (now - queued_at)
                logger.warning(
                    "Research job failed | job_id=%s user_id=%s reason=timeout elapsed=%.2fs queue_wait=%.2fs",
                    job_id,
                    user_id,
                    elapsed,
                    queue_wait,
                )
                await self._fail(job_id, reservation, "Research failed before a report was saved.")
            except NoSourcesError:
                now = time.monotonic()
                elapsed = (now - started) if started is not None else 0.0
                queue_wait = (started - queued_at) if started is not None else (now - queued_at)
                logger.warning(
                    "Research job failed | job_id=%s user_id=%s reason=no_sources elapsed=%.2fs queue_wait=%.2fs",
                    job_id,
                    user_id,
                    elapsed,
                    queue_wait,
                )
                await self._fail(job_id, reservation, _NO_SOURCES_ERROR)
            except Exception:
                now = time.monotonic()
                elapsed = (now - started) if started is not None else 0.0
                queue_wait = (started - queued_at) if started is not None else (now - queued_at)
                logger.exception(
                    "Research job failed | job_id=%s user_id=%s reason=error elapsed=%.2fs queue_wait=%.2fs",
                    job_id,
                    user_id,
                    elapsed,
                    queue_wait,
                )
                await self._fail(job_id, reservation, "Research failed before a report was saved.")
            finally:
                if agent is not None:
                    close_fn = getattr(agent, "close", None)
                    if callable(close_fn):
                        with anyio.move_on_after(5.0, shield=True):
                            with suppress(Exception):
                                await close_fn()
                self._pending = max(0, self._pending - 1)

        # Shield DB insert + task registration together so request cancellation cannot
        # leave a committed 'queued' row unowned while the caller also refunds credits.
        row_created = False
        with anyio.CancelScope(shield=True):
            try:
                await database.create_research_job(job_id, user_id, query, reservation.cost)
                row_created = True
                task = asyncio.create_task(_run())
                self._tasks.add(task)
                self._task_jobs[task] = (job_id, reservation)

                def _cleanup_task(done_task: asyncio.Task[Any]) -> None:
                    self._tasks.discard(done_task)
                    if reservation.settled:
                        self._task_jobs.pop(done_task, None)

                task.add_done_callback(_cleanup_task)
            except BaseException:
                if row_created:
                    await self._fail(job_id, reservation, "Research failed to start.")
                raise

        logger.info(
            "Research job queued | job_id=%s user_id=%s pending_count=%d",
            job_id,
            user_id,
            self._pending,
        )
        return job_id

    @staticmethod
    async def _fail(job_id: str, reservation: Any, error: str) -> None:
        """Fail a job and return its credits together.

        The job row owns the refund from here on. If this write is lost, the row
        stays unfinished and the next startup settles it instead.
        """
        hand_off = getattr(reservation, "hand_off", None)
        if callable(hand_off):
            hand_off()
        else:
            reservation.settled = True
        with anyio.move_on_after(5.0, shield=True) as scope:
            try:
                await database.fail_research_jobs(error, job_id)
            except Exception:
                logger.exception("Research job left for the next startup to settle | job_id=%s", job_id)
        if scope.cancelled_caught:
            logger.error("Research job left for the next startup to settle | job_id=%s", job_id)

    async def drain(self) -> None:
        """Wait for all currently running/queued research tasks on the active loop."""
        loop = asyncio.get_running_loop()
        active = [t for t in list(self._tasks) if not t.done() and t.get_loop() is loop]
        if active:
            await asyncio.gather(*active, return_exceptions=True)

    async def close(self) -> None:
        """Cancel all active/queued research tasks cleanly on shutdown (with shielded refunds)."""
        loop = asyncio.get_running_loop()
        pending = [t for t in list(self._tasks) if not t.done()]
        same_loop: list[asyncio.Task[Any]] = []
        for task in pending:
            if task.get_loop() is loop:
                task.cancel()
                same_loop.append(task)
        if same_loop:
            with anyio.move_on_after(5.0, shield=True):
                await asyncio.gather(*same_loop, return_exceptions=True)
        # Settle jobs whose task was cancelled before entering _run()'s try block
        for job_id, reservation in list(self._task_jobs.values()):
            if not reservation.settled:
                logger.warning(
                    "Settling pre-entry cancelled research job during shutdown | job_id=%s",
                    job_id,
                )
                await self._fail(job_id, reservation, _SHUTDOWN_ERROR)
        self._task_jobs.clear()
        self._tasks.clear()
        self._pending = 0
        self._sem = None
        self._sem_loop = None
