"""
AI Companion – Multi-Agent Orchestrator
========================================
Plans complex user requests into sub-tasks, dispatches them concurrently to
specialised agents, streams progress events, and synthesises results.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import aclosing, suppress
import inspect
import json
import logging
import re
import time
from typing import AsyncGenerator, Optional, TypedDict

import anyio

from app import config
from app.agents import AGENT_REGISTRY, BaseAgent, get_agent
from app.http_utils import sanitize_log_value

logger = logging.getLogger(__name__)

_MAX_PLANNED_TASKS = 8
_MAX_CONCURRENT_AGENTS = 4
_TASK_TIMEOUT_SECONDS = 120.0
_ORCHESTRATION_TIMEOUT_SECONDS = 300.0
_BATCH_DONE = object()


class AgentTask(TypedDict):
    id: int
    agent: str
    description: str
    dependencies: list[int]
    input: str


_FALLBACK_SINGLE_TASK: AgentTask = {
    "id": 0,
    "agent": "research",
    "description": "Answer the user's request directly.",
    "dependencies": [],
    "input": "",
}


def _make_fallback_task(user_request: str) -> dict:
    task = dict(_FALLBACK_SINGLE_TASK)
    task["dependencies"] = []
    task["input"] = user_request
    return task


class AgentOrchestrator:
    """Plan, execute, and merge multi-agent workflows."""

    _PLANNER_SYSTEM_PROMPT = (
        "You are the Planner for a multi-agent AI Companion system.\n"
        "Your job is to decompose a complex user request into a set of "
        "sub-tasks, each assigned to one of the following specialised "
        "agents:\n\n"
        "- research: Finds accurate, up-to-date information on the web and "
        "synthesises it into a cited summary.\n"
        "- writer: Drafts and formats written documents, rendering output "
        "as a PDF when requested.\n"
        "- code: Writes, executes, and iterates on code (Python/JavaScript) "
        "in a sandbox.\n"
        "- analysis: Performs data analysis using sandboxed code execution "
        "and web lookups.\n\n"
        "Decomposition rules:\n"
        "1. Only create sub-tasks that are genuinely needed; a single task "
        "is fine for simple requests.\n"
        "2. Assign each task to the single most appropriate agent.\n"
        "3. Express ordering with dependencies (list of task ids that must "
        "complete first). Tasks with no dependencies run concurrently.\n"
        "4. The `input` field should contain any context the agent needs "
        "(it may reference prior tasks by id, but the orchestrator will "
        "automatically feed dependency results to the agent).\n\n"
        "Respond with STRICT JSON only – no markdown, no prose. The schema "
        "is:\n"
        '{"tasks": [{"id": 0, "agent": "research|writer|code|analysis", '
        '"description": "what to do", "dependencies": [list of task ids], '
        '"input": "context for the agent"}]}'
    )

    _MERGER_SYSTEM_PROMPT = (
        "You are the Merger for a multi-agent AI Companion system.\n"
        "Several specialised agents have each completed a sub-task. You are "
        "given their individual results. Synthesise them into a single, "
        "coherent, well-structured final response for the user.\n\n"
        "Rules:\n"
        "- Integrate information rather than listing agent outputs verbatim.\n"
        "- Resolve contradictions by preferring research/analysis findings.\n"
        "- Preserve any file paths or citations produced by the agents.\n"
        "- PDFs are attached separately with a download button; mention them, "
        "but do not make up a path or link.\n"
        "- If only one agent ran, you may lightly polish its output.\n"
        "- Do not invent information that is not present in the results."
    )

    def __init__(self) -> None:
        import openai  # noqa: PLC0415

        settings = config.get_settings()
        self._client = openai.AsyncOpenAI(
            api_key=settings.OPENROUTER_API_KEY,
            base_url="https://openrouter.ai/api/v1",
            timeout=60.0,
        )
        self._model = settings.LLM_MODEL
        logger.info(
            "AgentOrchestrator initialised – model=%s, agents=%s",
            self._model,
            list(AGENT_REGISTRY),
        )

    async def close(self) -> None:
        """Close the OpenRouter async client cleanly."""
        close_fn = getattr(self._client, "close", None)
        if callable(close_fn):
            await close_fn()

    # ------------------------------------------------------------------
    # Planning
    # ------------------------------------------------------------------

    async def plan(self, user_request: str) -> list[dict]:
        """Decompose *user_request* into a list of sub-task dicts."""
        logger.info("Planning sub-tasks for request (%d chars).", len(user_request))
        try:
            response = await self._client.chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": self._PLANNER_SYSTEM_PROMPT},
                    {"role": "user", "content": user_request},
                ],
                max_tokens=2048,
                temperature=0.3,
            )
            if not getattr(response, "choices", None):
                logger.warning("Planner LLM returned empty choices; using fallback single task.")
                return [_make_fallback_task(user_request)]
            raw = response.choices[0].message.content or ""
        except Exception:
            logger.exception("Planner LLM call failed; using fallback single task.")
            return [_make_fallback_task(user_request)]

        tasks = self._parse_plan_json(raw)

        if not tasks:
            logger.warning("Planner produced no usable tasks; using fallback.")
            return [_make_fallback_task(user_request)]

        logger.info("Planner produced %d task(s).", len(tasks))
        return tasks

    @staticmethod
    def _parse_plan_json(raw: str) -> list[dict]:
        """Extract and validate the task list from a raw LLM response."""
        fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", raw, re.DOTALL)
        candidate = fence_match.group(1) if fence_match else raw

        if not candidate.strip().startswith("{"):
            brace_match = re.search(r"\{.*\}", candidate, re.DOTALL)
            if not brace_match:
                return []
            candidate = brace_match.group(0)

        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            logger.warning("Failed to parse planner JSON output (%d chars).", len(candidate))
            return []

        raw_tasks = data.get("tasks") if isinstance(data, dict) else None
        if not isinstance(raw_tasks, list):
            return []

        tasks: list[dict] = []
        seen_ids: set[int] = set()
        for entry in raw_tasks:
            if not isinstance(entry, dict):
                continue
            agent_name = str(entry.get("agent", "")).strip().lower()
            if agent_name not in AGENT_REGISTRY:
                logger.warning(
                    "Planner returned unknown agent %r; skipping task.",
                    sanitize_log_value(agent_name, 64),
                )
                continue
            deps = entry.get("dependencies", [])
            if not isinstance(deps, list):
                deps = []
            try:
                task_id = int(entry.get("id", len(tasks)))
            except (TypeError, ValueError):
                task_id = len(tasks)
            while task_id in seen_ids:
                task_id += 1
            seen_ids.add(task_id)
            clean_deps: list[int] = []
            for d in deps:
                if str(d).lstrip("-").isdigit():
                    dep_id = int(d)
                    if dep_id != task_id and dep_id not in clean_deps:
                        clean_deps.append(dep_id)
            tasks.append(
                {
                    "id": task_id,
                    "agent": agent_name,
                    "description": str(entry.get("description", "")),
                    "dependencies": clean_deps,
                    "input": str(entry.get("input", "")),
                }
            )
            if len(tasks) >= _MAX_PLANNED_TASKS:
                logger.warning("Planner output exceeded max task cap (%d); truncating.", _MAX_PLANNED_TASKS)
                break
        return tasks

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    async def execute(
        self, tasks: list[dict], *, deadline: Optional[float] = None
    ) -> AsyncGenerator[dict, None]:
        """Execute tasks with live progress events, per-task timeouts, and cancellation cleanup."""
        results: dict[int, str] = {}
        tainted_tasks: set[int] = set()
        pending: list[dict] = list(tasks)

        while pending:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Orchestration exceeded total deadline of {int(_ORCHESTRATION_TIMEOUT_SECONDS)}s."
                )

            ready = [
                t for t in pending
                if all(d in results for d in t.get("dependencies", []))
            ]
            if not ready:
                logger.warning(
                    "Execution deadlock – %d task(s) have unsatisfiable "
                    "dependencies; running them anyway.",
                    len(pending),
                )
                ready = pending

            queue: asyncio.Queue[object] = asyncio.Queue()
            sem = asyncio.Semaphore(_MAX_CONCURRENT_AGENTS)

            async def run_one(task: dict) -> None:
                async with sem:
                    task_id = task["id"]
                    agent_name = task["agent"]
                    await queue.put(
                        {"type": "task_started", "task_id": task_id, "agent": agent_name}
                    )
                    dep_ids = task.get("dependencies", [])
                    dep_tainted = any(d in tainted_tasks for d in dep_ids)
                    dep_context = ""
                    for dep_id in dep_ids:
                        dep_context += (
                            f"\n\n[Result of task {dep_id}]\n"
                            f"{results.get(dep_id, '')}"
                        )
                    message = task.get("description", "")
                    user_input = task.get("input", "")
                    full_context = "\n\n".join(
                        part for part in [user_input, dep_context.strip()] if part
                    )

                    agent: BaseAgent | None = None
                    try:
                        agent = get_agent(agent_name)
                        await queue.put(
                            {
                                "type": "task_output",
                                "task_id": task_id,
                                "text": f"Dispatching to {agent_name} agent.",
                            }
                        )
                        task_timeout = _TASK_TIMEOUT_SECONDS
                        if deadline is not None:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError("Orchestration deadline exceeded.")
                            task_timeout = min(_TASK_TIMEOUT_SECONDS, remaining)
                        run_kwargs: dict[str, object] = {"context": full_context}
                        if dep_tainted:
                            run_params = inspect.signature(agent.run).parameters
                            if "has_untrusted_web" in run_params or any(
                                p.kind == inspect.Parameter.VAR_KEYWORD
                                for p in run_params.values()
                            ):
                                run_kwargs["has_untrusted_web"] = True
                        result_text = await asyncio.wait_for(
                            agent.run(message, **run_kwargs),
                            timeout=task_timeout,
                        )
                    except (asyncio.TimeoutError, TimeoutError):
                        logger.warning(
                            "Task %d (%s) timed out.", task_id, agent_name
                        )
                        err_msg = f"{agent_name} agent timed out"
                        results[task_id] = f"[Error: {err_msg}]"
                        await queue.put(
                            {
                                "type": "task_failed",
                                "task_id": task_id,
                                "agent": agent_name,
                                "error": err_msg,
                            }
                        )
                        return
                    except Exception:
                        # The details stay in the log; this text reaches the browser and the merger.
                        logger.exception("Task %d (%s) failed.", task_id, agent_name)
                        err_msg = f"{agent_name} agent failed"
                        results[task_id] = f"[Error: {err_msg}]"
                        await queue.put(
                            {
                                "type": "task_failed",
                                "task_id": task_id,
                                "agent": agent_name,
                                "error": err_msg,
                            }
                        )
                        return
                    finally:
                        if agent is not None:
                            with anyio.move_on_after(5.0, shield=True):
                                with suppress(Exception):
                                    await agent.close()

                    results[task_id] = result_text
                    if dep_tainted or getattr(agent, "used_external_web", False) is True:
                        tainted_tasks.add(task_id)
                    completed = {
                        "type": "task_completed",
                        "task_id": task_id,
                        "result": result_text,
                    }
                    if agent.pdfs:
                        # Agent runs are not stored, so the event carries the files.
                        completed["pdfs"] = [
                            base64.b64encode(body).decode("ascii") for body in agent.pdfs
                        ]
                    await queue.put(completed)

            async def runner() -> None:
                try:
                    await asyncio.gather(*(run_one(t) for t in ready))
                finally:
                    await queue.put(_BATCH_DONE)

            runner_task = asyncio.create_task(runner())
            try:
                while True:
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError(
                                f"Orchestration exceeded total deadline of {int(_ORCHESTRATION_TIMEOUT_SECONDS)}s."
                            )
                        event = await asyncio.wait_for(queue.get(), timeout=remaining)
                    else:
                        event = await queue.get()
                    if event is _BATCH_DONE:
                        break
                    assert isinstance(event, dict)
                    yield event
                await runner_task
            finally:
                if not runner_task.done():
                    runner_task.cancel()
                    with anyio.move_on_after(5.0, shield=True):
                        await asyncio.gather(runner_task, return_exceptions=True)

            pending = [t for t in pending if t not in ready]

        yield {"type": "all_completed", "results": dict(results)}

    # ------------------------------------------------------------------
    # Merging
    # ------------------------------------------------------------------

    async def merge_results(self, results: dict) -> str:
        """Synthesise all agent results into a single coherent response."""
        logger.info("Merging %d agent result(s).", len(results))
        if not results:
            return ""
        if len(results) == 1:
            return next(iter(results.values()))

        formatted = "\n\n".join(
            f"--- Task {tid} result ---\n{text}" for tid, text in results.items()
        )
        try:
            response = await self._client.chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": self._MERGER_SYSTEM_PROMPT},
                    {"role": "user", "content": formatted},
                ],
                max_tokens=4096,
                temperature=0.5,
            )
            if not getattr(response, "choices", None):
                merged = "\n\n".join(results.values())
            else:
                merged = response.choices[0].message.content or ""
        except Exception:
            logger.exception("Merger LLM call failed; concatenating raw results.")
            merged = "\n\n".join(results.values())
        return merged

    # ------------------------------------------------------------------
    # Convenience: full pipeline
    # ------------------------------------------------------------------

    async def run(self, user_request: str) -> AsyncGenerator[dict, None]:
        """Run the full plan -> execute -> merge pipeline within an overall deadline."""
        deadline = time.monotonic() + _ORCHESTRATION_TIMEOUT_SECONDS
        tasks = await asyncio.wait_for(
            self.plan(user_request),
            timeout=max(1.0, deadline - time.monotonic()),
        )
        yield {"type": "plan", "tasks": tasks}

        results: dict[int, str] = {}
        async with aclosing(self.execute(tasks, deadline=deadline)) as stream:
            async for event in stream:
                if event["type"] == "all_completed":
                    results = event["results"]
                yield event

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Orchestration exceeded total deadline of {int(_ORCHESTRATION_TIMEOUT_SECONDS)}s."
            )
        merged = await asyncio.wait_for(
            self.merge_results(results),
            timeout=remaining,
        )
        yield {"type": "final_result", "text": merged}
