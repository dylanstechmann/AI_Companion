"""
AI Companion – Code Sandbox
============================
Executes user-submitted Python or JavaScript code in a restricted subprocess
with hard time-outs, scrubbed environment, process-group teardown, bounded
output, and working-directory isolation.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import time
from typing import AsyncGenerator, Optional

import anyio

from app import config

logger = logging.getLogger(__name__)


def _resolve_command(language: str) -> list[str]:
    if language == "python":
        py = sys.executable or shutil.which("python3") or shutil.which("python") or "python3"
        return [py]
    node = shutil.which("node") or "node"
    return [node]


def _scrubbed_env(sandbox_dir: Path) -> dict[str, str]:
    """Return a minimal environment with zero server secrets."""
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(sandbox_dir),
        "TMPDIR": str(sandbox_dir),
        "LANG": "C.UTF-8",
        # Bound native thread pools and the Node heap alongside the per-language
        # address-space limits applied in the child preexec hook.
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "NODE_OPTIONS": "--max-old-space-size=128",
    }
    if os.name == "nt":
        for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "OS"):
            if key in os.environ:
                env[key] = os.environ[key]
        env["TEMP"] = str(sandbox_dir)
        env["TMP"] = str(sandbox_dir)
        env["USERPROFILE"] = str(sandbox_dir)
    return env


def _make_preexec_limits(timeout: int, language: str = "python"):
    """Build a POSIX preexec_fn applying process-group isolation and rlimits."""
    if os.name != "posix":
        return None
    try:
        import resource  # noqa: PLC0415
    except ImportError:
        return None

    settings = config.get_settings()
    cpu_limit = max(2, int(timeout) + 2)
    fsize_limit = 10 * 1024 * 1024  # 10 MiB max file write
    memory_limit = settings.SANDBOX_MAX_MEMORY_BYTES
    javascript_memory_limit = settings.SANDBOX_MAX_JAVASCRIPT_MEMORY_BYTES
    open_file_limit = settings.SANDBOX_MAX_OPEN_FILES

    def _set_clamped(kind: int, desired: int) -> None:
        with suppress(ValueError, OSError):
            _soft, hard = resource.getrlimit(kind)
            effective = min(desired, hard) if hard != resource.RLIM_INFINITY else desired
            resource.setrlimit(kind, (effective, effective))

    def _apply() -> None:
        os.setsid()
        _set_clamped(resource.RLIMIT_CPU, cpu_limit)
        _set_clamped(resource.RLIMIT_FSIZE, fsize_limit)
        # V8 reserves large virtual regions for its pointer-compression cage,
        # so JavaScript has a separate, higher but still finite AS budget.
        address_space_limit = javascript_memory_limit if language == "javascript" else memory_limit
        _set_clamped(resource.RLIMIT_AS, address_space_limit)
        _set_clamped(resource.RLIMIT_NOFILE, open_file_limit)

    return _apply


async def _read_stream_bounded(
    stream: Optional[asyncio.StreamReader],
    max_bytes: int,
    chunk_size: int = 8192,
    proc: Optional[asyncio.subprocess.Process] = None,
) -> tuple[bytes, bool]:
    """Read *stream* in fixed chunks, capping retained and drained bytes on flood."""
    if stream is None:
        return b"", False
    retained = bytearray()
    truncated = False
    max_drain = max(4 * max_bytes, 4_194_304)
    drained = 0
    while True:
        read_size = 65_536 if truncated else chunk_size
        chunk = await stream.read(read_size)
        if not chunk:
            break
        drained += len(chunk)
        if len(retained) < max_bytes:
            remaining = max_bytes - len(retained)
            if len(chunk) > remaining:
                retained.extend(chunk[:remaining])
                truncated = True
            else:
                retained.extend(chunk)
        else:
            truncated = True
            if drained >= max_drain:
                if proc is not None:
                    _signal_process_group(proc)
                break
    return bytes(retained), truncated


def _signal_process_group(proc: asyncio.subprocess.Process) -> None:
    """Synchronously SIGKILL the subprocess group without touching StreamReaders."""
    if proc.returncode is None:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        except OSError:
            with suppress(ProcessLookupError):
                proc.kill()


async def _reap_process(proc: asyncio.subprocess.Process) -> None:
    """Wait for a killed process to exit without conflicting with StreamReader tasks."""
    if proc.returncode is not None:
        return
    with suppress(asyncio.TimeoutError, TimeoutError, ProcessLookupError, OSError):
        await asyncio.wait_for(proc.wait(), timeout=5.0)


async def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """Terminate the entire subprocess group and reap it inside a shielded scope."""
    with anyio.move_on_after(5.0, shield=True):
        _signal_process_group(proc)
        await _reap_process(proc)


class CodeSandbox:
    """Execute Python / JavaScript in an isolated subprocess with resource limits."""

    def __init__(self) -> None:
        settings = config.get_settings()
        self._timeout = settings.SANDBOX_TIMEOUT_SECONDS
        self._sandbox_dir = settings.resolved_sandbox_dir()
        self._sandbox_dir.mkdir(parents=True, exist_ok=True)
        self._semaphores: dict[int, asyncio.Semaphore] = {}
        logger.info(
            "CodeSandbox ready – timeout=%ds, dir=%s",
            self._timeout,
            self._sandbox_dir,
        )

    def _get_semaphore(self, max_concurrency: int) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        sem = self._semaphores.get(loop_id)
        if sem is None:
            sem = asyncio.Semaphore(max(1, max_concurrency))
            self._semaphores[loop_id] = sem
            if len(self._semaphores) > 32:
                oldest = next(iter(self._semaphores))
                if oldest != loop_id:
                    self._semaphores.pop(oldest, None)
        return sem

    @staticmethod
    def _decode_capped(raw: bytes, max_bytes: int, truncated: bool = False) -> str:
        if not truncated and len(raw) <= max_bytes:
            return raw.decode(errors="replace")
        body = raw[:max_bytes].decode(errors="replace")
        return f"{body}\n[Output truncated at {max_bytes} bytes]"

    async def execute(self, language: str, code: str) -> dict:
        """Run *code* in *language* with bounded incremental output reading."""
        language = language.lower().strip()
        if language not in ("python", "javascript"):
            return {
                "stdout": "",
                "stderr": f"Unsupported language: {language}",
                "exit_code": 1,
                "execution_time": 0.0,
            }

        settings = config.get_settings()
        timeout = settings.SANDBOX_TIMEOUT_SECONDS
        max_bytes = settings.SANDBOX_MAX_OUTPUT_BYTES
        sandbox_dir = settings.resolved_sandbox_dir()
        sandbox_dir.mkdir(parents=True, exist_ok=True)
        sem = self._get_semaphore(settings.SANDBOX_MAX_CONCURRENCY)

        ext = ".py" if language == "python" else ".js"
        cmd_prefix = _resolve_command(language)

        run_dir: Optional[Path] = None
        proc: Optional[asyncio.subprocess.Process] = None
        try:
            await asyncio.wait_for(sem.acquire(), timeout=15.0)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise RuntimeError("Code sandbox is busy; please retry shortly.") from exc

        try:
            try:
                run_dir = Path(tempfile.mkdtemp(prefix="run_", dir=str(sandbox_dir)))
                script_path = str(run_dir / f"script{ext}")
                Path(script_path).write_text(code, encoding="utf-8")

                t0 = time.perf_counter()
                preexec = _make_preexec_limits(timeout, language)
                spawn_kwargs: dict = dict(
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(run_dir),
                    env=_scrubbed_env(run_dir),
                )
                if preexec is not None:
                    spawn_kwargs["preexec_fn"] = preexec
                elif os.name == "posix":
                    spawn_kwargs["start_new_session"] = True

                proc = await asyncio.create_subprocess_exec(
                    *cmd_prefix,
                    script_path,
                    **spawn_kwargs,
                )

                try:
                    async with asyncio.timeout(timeout):
                        (stdout_bytes, stdout_trunc), (stderr_bytes, stderr_trunc) = (
                            await asyncio.gather(
                                _read_stream_bounded(proc.stdout, max_bytes, proc=proc),
                                _read_stream_bounded(proc.stderr, max_bytes, proc=proc),
                            )
                        )
                        await proc.wait()
                except (asyncio.TimeoutError, TimeoutError):
                    await _kill_process_group(proc)
                    elapsed = time.perf_counter() - t0
                    logger.warning(
                        "Sandbox execution timed out (language=%s, timeout=%ds, code_len=%d).",
                        language,
                        timeout,
                        len(code),
                    )
                    return {
                        "stdout": "",
                        "stderr": f"Execution timed out after {timeout}s.",
                        "exit_code": -1,
                        "execution_time": round(elapsed, 3),
                    }
                except asyncio.CancelledError:
                    await _kill_process_group(proc)
                    raise

                elapsed = time.perf_counter() - t0
                truncated = stdout_trunc or stderr_trunc
                if truncated:
                    logger.warning(
                        "Sandbox output truncated (language=%s, max_bytes=%d).",
                        language,
                        max_bytes,
                    )
                logger.info(
                    "Sandbox execution complete (language=%s, exit_code=%d, elapsed=%.3fs, code_len=%d, truncated=%s).",
                    language,
                    proc.returncode or 0,
                    elapsed,
                    len(code),
                    truncated,
                )
                return {
                    "stdout": self._decode_capped(stdout_bytes, max_bytes, stdout_trunc),
                    "stderr": self._decode_capped(stderr_bytes, max_bytes, stderr_trunc),
                    "exit_code": proc.returncode or 0,
                    "execution_time": round(elapsed, 3),
                }

            except asyncio.CancelledError:
                if proc is not None:
                    await _kill_process_group(proc)
                raise
            except Exception as exc:
                logger.exception("Sandbox execution failed.")
                return {
                    "stdout": "",
                    "stderr": str(exc),
                    "exit_code": 1,
                    "execution_time": 0.0,
                }
            finally:
                with anyio.move_on_after(5.0, shield=True):
                    if proc is not None and proc.returncode is None:
                        await _kill_process_group(proc)
                    if run_dir is not None:
                        await asyncio.to_thread(shutil.rmtree, run_dir, True)
        finally:
            sem.release()

    async def execute_streaming(
        self, language: str, code: str
    ) -> AsyncGenerator[dict, None]:
        """Run *code* and yield bounded output lines concurrently via fixed-size reads."""
        language = language.lower().strip()
        if language not in ("python", "javascript"):
            yield {
                "type": "output",
                "text": f"Unsupported language: {language}",
                "stream": "stderr",
            }
            yield {"type": "status", "exit_code": 1, "execution_time": 0.0}
            return

        settings = config.get_settings()
        timeout = settings.SANDBOX_TIMEOUT_SECONDS
        max_bytes = settings.SANDBOX_MAX_OUTPUT_BYTES
        sandbox_dir = settings.resolved_sandbox_dir()
        sandbox_dir.mkdir(parents=True, exist_ok=True)
        sem = self._get_semaphore(settings.SANDBOX_MAX_CONCURRENCY)

        ext = ".py" if language == "python" else ".js"
        cmd_prefix = _resolve_command(language)

        run_dir: Optional[Path] = None
        proc: Optional[asyncio.subprocess.Process] = None
        reader_tasks: list[asyncio.Task] = []

        try:
            await asyncio.wait_for(sem.acquire(), timeout=15.0)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise RuntimeError("Code sandbox is busy; please retry shortly.") from exc

        try:
            try:
                run_dir = Path(tempfile.mkdtemp(prefix="run_", dir=str(sandbox_dir)))
                script_path = str(run_dir / f"script{ext}")
                Path(script_path).write_text(code, encoding="utf-8")

                t0 = time.perf_counter()
                preexec = _make_preexec_limits(timeout, language)
                spawn_kwargs: dict = dict(
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(run_dir),
                    env=_scrubbed_env(run_dir),
                )
                if preexec is not None:
                    spawn_kwargs["preexec_fn"] = preexec
                elif os.name == "posix":
                    spawn_kwargs["start_new_session"] = True

                proc = await asyncio.create_subprocess_exec(
                    *cmd_prefix,
                    script_path,
                    **spawn_kwargs,
                )

                queue: asyncio.Queue[Optional[tuple[str, str]]] = asyncio.Queue(maxsize=64)
                budget = {"bytes": 0, "capped": False, "drained": 0}
                max_drain = max(4 * max_bytes, 4_194_304)
                line_flush_cap = 16_384

                async def _pump_stream(
                    stream: Optional[asyncio.StreamReader], stream_name: str
                ) -> None:
                    cancelled = False
                    try:
                        if stream is None:
                            return
                        pending = bytearray()
                        while True:
                            chunk = await stream.read(65_536 if budget["capped"] else 8192)
                            if not chunk:
                                break
                            budget["drained"] += len(chunk)
                            if budget["capped"]:
                                # Stop runaway output floods from spinning the event loop until timeout.
                                if budget["drained"] >= max_drain:
                                    if proc is not None:
                                        _signal_process_group(proc)
                                    break
                                continue
                            pending.extend(chunk)
                            while True:
                                nl_idx = pending.find(b"\n")
                                if nl_idx != -1:
                                    raw_line = bytes(pending[:nl_idx]).rstrip(b"\r")
                                    del pending[: nl_idx + 1]
                                elif len(pending) >= line_flush_cap:
                                    raw_line = bytes(pending[:line_flush_cap])
                                    del pending[:line_flush_cap]
                                else:
                                    break
                                line_len = len(raw_line) + 1
                                remaining = max_bytes - budget["bytes"]
                                if remaining <= 0:
                                    budget["capped"] = True
                                    pending.clear()
                                    await queue.put(
                                        ("stderr", f"[Output truncated at {max_bytes} bytes]")
                                    )
                                    break
                                if line_len > remaining:
                                    raw_line = raw_line[:remaining]
                                    budget["bytes"] = max_bytes
                                    budget["capped"] = True
                                    pending.clear()
                                    await queue.put(
                                        (stream_name, raw_line.decode(errors="replace"))
                                    )
                                    await queue.put(
                                        ("stderr", f"[Output truncated at {max_bytes} bytes]")
                                    )
                                    break
                                budget["bytes"] += line_len
                                await queue.put(
                                    (stream_name, raw_line.decode(errors="replace"))
                                )
                        if pending and not budget["capped"]:
                            raw_line = bytes(pending).rstrip(b"\r")
                            remaining = max_bytes - budget["bytes"]
                            if remaining > 0:
                                if len(raw_line) > remaining:
                                    raw_line = raw_line[:remaining]
                                    budget["capped"] = True
                                    await queue.put(
                                        (stream_name, raw_line.decode(errors="replace"))
                                    )
                                    await queue.put(
                                        ("stderr", f"[Output truncated at {max_bytes} bytes]")
                                    )
                                else:
                                    budget["bytes"] += len(raw_line) + 1
                                    await queue.put(
                                        (stream_name, raw_line.decode(errors="replace"))
                                    )
                            else:
                                budget["capped"] = True
                                await queue.put(
                                    ("stderr", f"[Output truncated at {max_bytes} bytes]")
                                )
                    except asyncio.CancelledError:
                        cancelled = True
                        raise
                    finally:
                        if not cancelled:
                            await queue.put(None)

                async def _abort_readers_and_proc() -> None:
                    with anyio.move_on_after(5.0, shield=True):
                        if proc is not None:
                            _signal_process_group(proc)
                        for task in reader_tasks:
                            if not task.done():
                                task.cancel()
                        while not queue.empty():
                            try:
                                queue.get_nowait()
                            except asyncio.QueueEmpty:
                                break
                        if reader_tasks:
                            await asyncio.gather(*reader_tasks, return_exceptions=True)
                        if proc is not None:
                            await _reap_process(proc)

                reader_tasks = [
                    asyncio.create_task(_pump_stream(proc.stdout, "stdout")),
                    asyncio.create_task(_pump_stream(proc.stderr, "stderr")),
                ]

                finished_streams = 0
                deadline = time.monotonic() + timeout
                try:
                    while finished_streams < 2:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise asyncio.TimeoutError()
                        item = await asyncio.wait_for(queue.get(), timeout=remaining)
                        if item is None:
                            finished_streams += 1
                            continue
                        stream_name, text = item
                        yield {
                            "type": "output",
                            "text": text,
                            "stream": stream_name,
                        }
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise asyncio.TimeoutError()
                    await asyncio.wait_for(proc.wait(), timeout=remaining)
                except (asyncio.TimeoutError, TimeoutError):
                    await _abort_readers_and_proc()
                    elapsed = time.perf_counter() - t0
                    logger.warning(
                        "Streaming sandbox timed out (language=%s, timeout=%ds, code_len=%d).",
                        language,
                        timeout,
                        len(code),
                    )
                    yield {
                        "type": "output",
                        "text": f"\n[Execution timed out after {timeout}s]",
                        "stream": "stderr",
                    }
                    yield {
                        "type": "status",
                        "exit_code": -1,
                        "execution_time": round(elapsed, 3),
                    }
                    return
                except asyncio.CancelledError:
                    await _abort_readers_and_proc()
                    raise

                await asyncio.gather(*reader_tasks, return_exceptions=True)
                elapsed = time.perf_counter() - t0
                if budget["capped"]:
                    logger.warning(
                        "Streaming sandbox output truncated (language=%s, max_bytes=%d).",
                        language,
                        max_bytes,
                    )
                logger.info(
                    "Streaming sandbox complete (language=%s, exit_code=%d, elapsed=%.3fs, code_len=%d, truncated=%s).",
                    language,
                    proc.returncode or 0,
                    elapsed,
                    len(code),
                    budget["capped"],
                )
                yield {
                    "type": "status",
                    "exit_code": proc.returncode or 0,
                    "execution_time": round(elapsed, 3),
                }

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Streaming sandbox execution failed.")
                yield {"type": "output", "text": str(exc), "stream": "stderr"}
                yield {"type": "status", "exit_code": 1, "execution_time": 0.0}
            finally:
                with anyio.move_on_after(5.0, shield=True):
                    if proc is not None and proc.returncode is None:
                        _signal_process_group(proc)
                    for task in reader_tasks:
                        if not task.done():
                            task.cancel()
                    if reader_tasks:
                        with suppress(Exception):
                            await asyncio.gather(*reader_tasks, return_exceptions=True)
                    if proc is not None and proc.returncode is None:
                        await _reap_process(proc)
                    if run_dir is not None:
                        await asyncio.to_thread(shutil.rmtree, run_dir, True)
        finally:
            sem.release()
