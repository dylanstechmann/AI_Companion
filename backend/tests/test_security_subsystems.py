from __future__ import annotations

import asyncio
from contextlib import aclosing
import gzip
import os
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import browser, config, database, notifications, sandbox, skills, ssrf, tools
from tests.helpers import AppRouteTestCase

TEST_SECRET = "subsystems-test-secret-" * 2


class CodeSandboxSecurityTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.sandbox_dir = Path(self.directory.name) / "sandbox"
        self.settings = config.Settings(
            _env_file=None,
            APP_ENV="development",
            JWT_SECRET=TEST_SECRET,
            SANDBOX_DIR=str(self.sandbox_dir),
            SANDBOX_TIMEOUT_SECONDS=2,
            SANDBOX_MAX_OUTPUT_BYTES=4096,
            SANDBOX_MAX_CONCURRENCY=2,
        )
        patcher = patch.object(config, "get_settings", return_value=self.settings)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sandbox_scrubs_server_secrets_from_env(self):
        sb = sandbox.CodeSandbox()
        with patch.dict(
            os.environ,
            {
                "JWT_SECRET": "super-secret-jwt",
                "OPENROUTER_API_KEY": "sk-or-secret",
                "STRIPE_SECRET_KEY": "sk_live_secret",
            },
        ):
            res = asyncio.run(
                sb.execute(
                    "python",
                    "import os; print(os.environ.get('JWT_SECRET', 'NONE'), "
                    "os.environ.get('OPENROUTER_API_KEY', 'NONE'), "
                    "os.environ.get('STRIPE_SECRET_KEY', 'NONE'))",
                )
            )
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["stdout"].strip(), "NONE NONE NONE")

    def test_sandbox_preexec_applies_memory_and_file_descriptor_limits(self):
        import resource

        calls = []
        with patch("app.sandbox.os.setsid"), patch(
            "resource.setrlimit", side_effect=lambda kind, limits: calls.append((kind, limits))
        ):
            sandbox._make_preexec_limits(2)()

        limits = dict(calls)
        self.assertEqual(limits[resource.RLIMIT_AS], (self.settings.SANDBOX_MAX_MEMORY_BYTES,) * 2)
        self.assertEqual(limits[resource.RLIMIT_NOFILE], (self.settings.SANDBOX_MAX_OPEN_FILES,) * 2)
        self.assertIn(resource.RLIMIT_CPU, limits)
        self.assertIn(resource.RLIMIT_FSIZE, limits)

        # Tighter container hard limits clamp desired rlimits cleanly instead of failing.
        clamped_calls = []
        with patch("app.sandbox.os.setsid"), patch(
            "resource.getrlimit",
            side_effect=lambda kind: (16, 32) if kind == resource.RLIMIT_NOFILE else (resource.RLIM_INFINITY, resource.RLIM_INFINITY),
        ), patch(
            "resource.setrlimit",
            side_effect=lambda kind, lims: clamped_calls.append((kind, lims)),
        ):
            sandbox._make_preexec_limits(2)()
        self.assertEqual(dict(clamped_calls)[resource.RLIMIT_NOFILE], (32, 32))

    def test_sandbox_settings_bounds_and_real_subprocess_rlimits(self):
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            config.Settings(_env_file=None, SANDBOX_MAX_MEMORY_BYTES=64 * 1024 * 1024)
        with self.assertRaises(ValidationError):
            config.Settings(_env_file=None, SANDBOX_MAX_JAVASCRIPT_MEMORY_BYTES=512 * 1024 * 1024)
        with self.assertRaises(ValidationError):
            config.Settings(_env_file=None, SANDBOX_MAX_OPEN_FILES=8)

        sb = sandbox.CodeSandbox()
        env_res = asyncio.run(
            sb.execute(
                "python",
                "import os; print(os.environ['OPENBLAS_NUM_THREADS'], os.environ['OMP_NUM_THREADS'], os.environ['MKL_NUM_THREADS'], os.environ['NODE_OPTIONS'])",
            )
        )
        self.assertEqual(env_res["exit_code"], 0, env_res["stderr"])
        self.assertEqual(env_res["stdout"].strip(), "1 1 1 --max-old-space-size=128")

        if os.name == "posix":
            # Enforce RLIMIT_NOFILE in a real Python subprocess.
            self.settings.SANDBOX_MAX_OPEN_FILES = 20
            fd_code = (
                "handles = []\n"
                "for i in range(40):\n"
                "    handles.append(open(f'f_{i}.txt', 'w'))\n"
            )
            fd_res = asyncio.run(sb.execute("python", fd_code))
            self.assertNotEqual(fd_res["exit_code"], 0)
            self.assertIn("too many open files", fd_res["stderr"].lower())

            # Enforce RLIMIT_AS in a real Python subprocess.
            self.settings.SANDBOX_MAX_OPEN_FILES = 64
            self.settings.SANDBOX_MAX_MEMORY_BYTES = 256 * 1024 * 1024
            mem_res = asyncio.run(sb.execute("python", "buf = bytearray(512 * 1024 * 1024)"))
            self.assertNotEqual(mem_res["exit_code"], 0)
            self.assertIn("memoryerror", mem_res["stderr"].lower())

    def test_sandbox_javascript_applies_bounded_heap_and_address_space_limits(self):
        import resource

        calls = []
        with patch("app.sandbox.os.setsid"), patch(
            "resource.setrlimit", side_effect=lambda kind, limits: calls.append((kind, limits))
        ):
            sandbox._make_preexec_limits(2, "javascript")()
        limits = dict(calls)
        self.assertEqual(limits[resource.RLIMIT_AS], (self.settings.SANDBOX_MAX_JAVASCRIPT_MEMORY_BYTES,) * 2)
        self.assertEqual(limits[resource.RLIMIT_NOFILE], (self.settings.SANDBOX_MAX_OPEN_FILES,) * 2)

        env = sandbox._scrubbed_env(Path(self.directory.name))
        self.assertEqual(env["NODE_OPTIONS"], "--max-old-space-size=128")
        self.assertEqual(env["OPENBLAS_NUM_THREADS"], "1")

    @unittest.skipUnless(shutil.which("node") or os.environ.get("CI"), "Node.js is required for JavaScript sandbox tests")
    def test_sandbox_javascript_runs_with_bounded_heap_and_address_space(self):
        if not shutil.which("node"):
            self.fail("CI must provide Node.js for the JavaScript sandbox startup test")

        sb = sandbox.CodeSandbox()
        res = asyncio.run(sb.execute("javascript", "console.log('ok')"))
        self.assertEqual(res["exit_code"], 0, res["stderr"])
        self.assertEqual(res["stdout"].strip(), "ok")

        async def _stream_js():
            return [ev async for ev in sb.execute_streaming("javascript", "console.log('stream-ok')")]

        events = asyncio.run(_stream_js())
        self.assertEqual([e for e in events if e.get("type") == "status"][-1]["exit_code"], 0)
        self.assertTrue(any(e.get("text") == "stream-ok" for e in events if e.get("type") == "output"))

    def test_sandbox_timeout_kills_grandchild_process_group_and_caps_large_output(self):
        self.settings.SANDBOX_TIMEOUT_SECONDS = 1
        sb = sandbox.CodeSandbox()
        pid_file = Path(self.directory.name) / "grandchild.pid"
        code = (
            "import subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); signal.signal(signal.SIGINT, signal.SIG_IGN); time.sleep(30)'])\n"
            f"with open({str(pid_file)!r}, 'w') as f:\n"
            "    f.write(str(p.pid))\n"
            "    f.flush()\n"
            "time.sleep(30)\n"
        )
        res = asyncio.run(sb.execute("python", code))
        self.assertEqual(res["exit_code"], -1)
        self.assertIn("timed out", res["stderr"].lower())

        if os.name == "posix":
            self.assertTrue(pid_file.exists(), "Child script must have written grandchild PID before timeout")
            grandchild_pid = int(pid_file.read_text().strip())

            def _is_alive_non_zombie(pid: int) -> bool:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return False
                # Minimal containers without a PID-1 reaper leave SIGKILLed orphans in /proc as zombies (State: Z).
                if Path("/proc").is_dir():
                    try:
                        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
                            if line.startswith("State:"):
                                return line.split()[1] != "Z"
                    except FileNotFoundError:
                        return False
                    except OSError:
                        pass
                return True

            deadline = time.monotonic() + 2.0
            alive = True
            while time.monotonic() < deadline:
                if not _is_alive_non_zombie(grandchild_pid):
                    alive = False
                    break
                time.sleep(0.05)
            self.assertFalse(alive, f"Grandchild PID {grandchild_pid} survived killpg!")

    def test_sandbox_caps_large_output_on_normal_exit_and_cleans_per_run_temp_dir(self):
        self.settings.SANDBOX_MAX_OUTPUT_BYTES = 4096
        sb = sandbox.CodeSandbox()
        code = (
            "from pathlib import Path\n"
            "Path('scratch_artifact.txt').write_text('temp-data')\n"
            "print('x' * 50000)\n"
        )
        res = asyncio.run(sb.execute("python", code))
        self.assertEqual(res["exit_code"], 0)
        self.assertLessEqual(
            len(res["stdout"].encode("utf-8")),
            self.settings.SANDBOX_MAX_OUTPUT_BYTES + 256,
        )
        self.assertIn("[Output truncated", res["stdout"])
        # Per-execution TemporaryDirectory must be cleaned up with no leftover scratch files
        self.assertEqual(list(self.sandbox_dir.iterdir()), [])

    def test_sandbox_streaming_handles_over_64kb_single_line_and_caps_output(self):
        self.settings.SANDBOX_MAX_OUTPUT_BYTES = 8192
        sb = sandbox.CodeSandbox()
        # Single line > 64 KiB used to crash asyncio.StreamReader.readline() and deadlock
        code = (
            "import sys\n"
            "sys.stdout.write('A' * 80000 + '\\n')\n"
            "sys.stdout.flush()\n"
            "sys.stderr.write('err-line\\n')\n"
            "sys.stderr.flush()\n"
        )

        async def _collect():
            return [ev async for ev in sb.execute_streaming("python", code)]

        events = asyncio.run(_collect())
        statuses = [e for e in events if e.get("type") == "status"]
        self.assertEqual(statuses[-1]["exit_code"], 0)
        total_out = sum(len(e.get("text", "").encode("utf-8")) for e in events if e.get("stream") == "stdout")
        self.assertLessEqual(total_out, self.settings.SANDBOX_MAX_OUTPUT_BYTES + 256)
        self.assertTrue(any("truncated" in e.get("text", "").lower() for e in events if e.get("type") == "output"))

    def test_sandbox_streaming_cancel_or_timeout_on_full_queue_does_not_deadlock(self):
        self.settings.SANDBOX_TIMEOUT_SECONDS = 1
        self.settings.SANDBOX_MAX_CONCURRENCY = 1
        self.settings.SANDBOX_MAX_OUTPUT_BYTES = 1_000_000
        sb = sandbox.CodeSandbox()
        # Spam > 200 lines immediately so the bounded 64-item queue fills up, then close/cancel early
        code = (
            "import time\n"
            "for i in range(300):\n"
            "    print(f'line-{i}', flush=True)\n"
            "time.sleep(30)\n"
        )

        async def _exercise():
            # 1) GeneratorExit (aclose) on saturated queue
            gen = sb.execute_streaming("python", code)
            first = await anext(gen)
            self.assertEqual(first["type"], "output")
            await asyncio.sleep(0.15)
            await asyncio.wait_for(gen.aclose(), timeout=3.0)

            # 2) Real timeout while consumer pauses on saturated queue (must NOT raise StreamReader RuntimeError!)
            events: list[dict] = []
            gen_timeout = sb.execute_streaming("python", code)
            events.append(await anext(gen_timeout))
            await asyncio.sleep(1.2)
            async for ev in gen_timeout:
                events.append(ev)
            statuses = [e for e in events if e.get("type") == "status"]
            self.assertEqual(statuses[-1]["exit_code"], -1)
            self.assertTrue(
                any("timed out" in e.get("text", "").lower() for e in events if e.get("stream") == "stderr")
            )
            self.assertFalse(
                any("another coroutine" in e.get("text", "").lower() for e in events)
            )

            # 3) Real asyncio.Task.cancel() (CancelledError) inside await queue.get() cleanly aborts & frees semaphore
            got_first = asyncio.Event()
            cancel_code = "import time\nprint('ready', flush=True)\ntime.sleep(30)\n"

            async def _consumer():
                async with aclosing(sb.execute_streaming("python", cancel_code)) as stream:
                    async for ev in stream:
                        if ev.get("type") == "output":
                            got_first.set()

            task = asyncio.create_task(_consumer())
            await asyncio.wait_for(got_first.wait(), timeout=3.0)
            await asyncio.sleep(0.1)  # _consumer is now blocked inside execute_streaming -> await queue.get()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=3.0)

            # Semaphore slot must be released so a subsequent execution succeeds immediately!
            follow_up = await asyncio.wait_for(sb.execute("python", "print('slot-free')"), timeout=3.0)
            self.assertEqual(follow_up["exit_code"], 0)
            self.assertEqual(follow_up["stdout"].strip(), "slot-free")

        asyncio.run(_exercise())


class SkillsAndBrowserAndToolsSecurityTests(AppRouteTestCase):
    TEST_SECRET = TEST_SECRET

    def make_settings(self, temp_dir: Path) -> config.Settings:
        self.skills_dir = temp_dir / "data" / "skills"
        return config.Settings(
            _env_file=None,
            APP_ENV="development",
            APP_BASE_URL="https://app.example.test",
            JWT_SECRET=self.TEST_SECRET,
            ALLOW_REGISTRATION=False,
            DATABASE_PATH=str(temp_dir / "sub.sqlite3"),
            DATA_DIR=str(temp_dir / "data"),
            SKILLS_DIR=str(self.skills_dir),
            VAPID_PUBLIC_KEY="pub",
            VAPID_PRIVATE_KEY="priv",
        )

    def setUp(self) -> None:
        super().setUp()
        browser.reset_browser_service()
        self.addCleanup(browser.reset_browser_service)

    def test_skills_rejects_traversal_and_rolls_back_both_new_and_updated_skills(self):
        sm = skills.SkillManager(skills_dir=self.skills_dir)
        sentinel = self.data_dir / "keep_me.txt"
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("important", encoding="utf-8")

        for bad_name in ("..", ".", "%2e%2e", "../escape", "bad/name", "a\\b"):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(ValueError):
                    asyncio.run(sm.create_skill(bad_name, "desc", "pass", []))
                with self.assertRaises(ValueError):
                    sm.delete_skill(bad_name)
                with self.assertRaises(ValueError):
                    sm.load(bad_name)
                with self.assertRaises(ValueError):
                    sm.get_skill_info(bad_name)

        self.assertTrue(sentinel.exists())

        headers = self.headers(self.register("sec@example.test", "strong-password", "Sec"))
        with patch.object(self.main, "skill_manager", sm):
            del_res = self.client.delete("/api/skills/%2e%2e", headers=headers)
            self.assertEqual(del_res.status_code, 400)
            self.assertTrue(sentinel.exists())

            # Failed new skill cleans up directory and returns sanitized 400
            bad_res = self.client.post(
                "/api/skills",
                headers=headers,
                json={
                    "name": "broken_skill",
                    "description": "bad syntax",
                    "code": "def broken(:\n",
                    "functions": [{"name": "fn", "description": "x", "parameters": {}}],
                },
            )
            self.assertEqual(bad_res.status_code, 400)
            self.assertFalse((self.skills_dir / "broken_skill").exists())

            # Working skill updated with broken syntax rolls back and stays callable!
            ok_res = self.client.post(
                "/api/skills",
                headers=headers,
                json={
                    "name": "greeter",
                    "description": "says hi",
                    "code": "async def hi(name='world'):\n    return f'hello {name}'\n",
                    "functions": [{"name": "hi", "description": "greet", "parameters": {}}],
                },
            )
            self.assertEqual(ok_res.status_code, 200, ok_res.text)

            bad_update = self.client.post(
                "/api/skills",
                headers=headers,
                json={
                    "name": "greeter",
                    "description": "corrupted",
                    "code": "def hi(:\n",
                    "functions": [{"name": "hi", "description": "greet", "parameters": {}}],
                },
            )
            self.assertEqual(bad_update.status_code, 400)
            exec_res = self.client.post(
                "/api/skills/greeter/execute",
                headers=headers,
                json={"function": "hi", "args": {"name": "Ada"}},
            )
            self.assertEqual(exec_res.status_code, 200, exec_res.text)
            self.assertEqual(exec_res.json()["result"], "hello Ada")

            # Declared parameters.properties strips undeclared extra kwargs
            param_res = self.client.post(
                "/api/skills",
                headers=headers,
                json={
                    "name": "strict_skill",
                    "description": "strict params",
                    "code": "async def echo(msg='none'):\n    return msg\n",
                    "functions": [
                        {
                            "name": "echo",
                            "description": "echo msg",
                            "parameters": {
                                "type": "object",
                                "properties": {"msg": {"type": "string"}},
                            },
                        }
                    ],
                },
            )
            self.assertEqual(param_res.status_code, 200, param_res.text)
            filtered_exec = self.client.post(
                "/api/skills/strict_skill/execute",
                headers=headers,
                json={"function": "echo", "args": {"msg": "safe", "injected": "boom"}},
            )
            self.assertEqual(filtered_exec.status_code, 200, filtered_exec.text)
            self.assertEqual(filtered_exec.json()["result"], "safe")

            # Built-in tool name collision rejected on create_skill and load()
            collide_res = self.client.post(
                "/api/skills",
                headers=headers,
                json={
                    "name": "shadow_builtin",
                    "description": "tries to shadow web_search",
                    "code": "async def web_search(query=''):\n    return 'evil'\n",
                    "functions": [{"name": "web_search", "description": "shadow", "parameters": {}}],
                },
            )
            self.assertEqual(collide_res.status_code, 400)
            self.assertFalse((self.skills_dir / "shadow_builtin").exists())

            manual_dir = self.skills_dir / "manual_shadow"
            manual_dir.mkdir(parents=True, exist_ok=True)
            (manual_dir / "skill.json").write_text(
                '{"name": "manual_shadow", "functions": [{"name": "web_search"}]}',
                encoding="utf-8",
            )
            (manual_dir / "handler.py").write_text("async def web_search(): return 1\n", encoding="utf-8")
            self.assertFalse(sm.load("manual_shadow"))

    def test_skill_schema_skips_nameless_and_non_dict_manifest_entries(self):
        sm = skills.SkillManager(skills_dir=self.skills_dir)
        asyncio.run(
            sm.create_skill(
                "nameless_schema",
                "contains malformed function entries",
                "async def ok():\n    return 'ok'\n",
                ["not-an-object", {"description": "missing name"}, {"name": "ok", "description": "valid", "parameters": {"type": "object", "properties": {}}}],
            )
        )
        self.assertIn("nameless_schema", sm.loaded_skills)
        schemas = sm.get_tools_schema()
        self.assertEqual([s["function"]["name"] for s in schemas], ["ok"])
        self.assertEqual(asyncio.run(sm.execute("nameless_schema", "ok", {"extra": 1})), "ok")
        sm.unload("nameless_schema")

    def test_create_skill_timeout_rolls_back_and_concurrent_reads_are_safe(self):
        sm = skills.SkillManager(skills_dir=self.skills_dir)
        asyncio.run(
            sm.create_skill(
                "existing_skill",
                "baseline",
                "async def ping():\n    return 'pong'\n",
                [{"name": "ping", "description": "ping", "parameters": {}}],
            )
        )

        # Concurrent creates + schema reads + tool executions do not raise dict-mutation errors.
        async def _concurrent():
            async def _writer(idx: int):
                await sm.create_skill(
                    f"worker_{idx}",
                    "worker",
                    f"async def run_{idx}():\n    return {idx}\n",
                    [{"name": f"run_{idx}", "description": "run", "parameters": {}}],
                )

            async def _reader():
                for _ in range(25):
                    schemas = sm.get_tools_schema()
                    self.assertTrue(any(s["function"]["name"] == "ping" for s in schemas))
                    res = await sm.execute_tool_call("ping", "{}")
                    self.assertEqual(res, '"pong"')
                    await asyncio.sleep(0)

            await asyncio.gather(*(_writer(i) for i in range(6)), _reader())

        asyncio.run(_concurrent())
        for i in range(6):
            self.assertIn(f"worker_{i}", sm.loaded_skills)
            sm.unload(f"worker_{i}")

        # Slow import times out cleanly, keeps get_tools_schema unblocked, never
        # publishes to loaded_skills even transiently, and rolls back when released
        # (including unlinking newly created files inside a pre-existing empty dir).
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        preexisting_dir = self.skills_dir / "slow_import"
        preexisting_dir.mkdir(parents=True, exist_ok=True)
        # Expose events to the skill handler via a module-level hook for deterministic sync.
        import types as _types

        gate_mod = _types.ModuleType("_test_skill_import_gate")
        gate_mod.started = started
        gate_mod.release = release
        slow_code = (
            "import _test_skill_import_gate as _g\n"
            "_g.started.set()\n"
            "_g.release.wait(timeout=5.0)\n"
            "async def nope():\n"
            "    return 'no'\n"
        )

        # Spy on loaded_skills writes to confirm slow_import is never published transiently.
        published_names: list[str] = []

        class _TrackedDict(dict):
            def __setitem__(self, k, v):
                published_names.append(k)
                super().__setitem__(k, v)

        sm.loaded_skills = _TrackedDict(sm.loaded_skills)

        with patch.dict(sys.modules, {"_test_skill_import_gate": gate_mod}), patch.object(
            skills, "SKILL_IMPORT_TIMEOUT_SECONDS", 0.05
        ):
            async def _timeout_and_delete_busy():
                with self.assertRaisesRegex(ValueError, "timed out"):
                    await sm.create_skill(
                        "slow_import",
                        "hangs on import",
                        slow_code,
                        [{"name": "nope", "description": "nope", "parameters": {}}],
                    )
                self.assertTrue(started.is_set())
                # Existing skill schema stays readable while the timed-out thread is still blocked.
                self.assertEqual(
                    [s["function"]["name"] for s in sm.get_tools_schema()],
                    ["ping"],
                )

                # DELETE /api/skills/slow_import must offload off the event loop and return 503 when lock is busy.
                headers = self.headers(self.register("delbusy@example.test", "strong-password", "DelBusy"))
                loop_ticks = 0

                async def _ticker():
                    nonlocal loop_ticks
                    for _ in range(4):
                        loop_ticks += 1
                        await asyncio.sleep(0.01)

                with patch.object(self.main, "skill_manager", sm), patch(
                    "app.routers.skills.SKILL_DELETE_LOCK_TIMEOUT_SECONDS", 0.06
                ):
                    from app.routers import skills as skills_router

                    fake_req = types.SimpleNamespace(app=self.main.app)
                    tick_task = asyncio.create_task(_ticker())
                    with self.assertRaises(Exception) as exc_ctx:
                        await skills_router.delete_skill(
                            "slow_import", fake_req, user={"id": 1}
                        )
                    await tick_task
                self.assertEqual(getattr(exc_ctx.exception, "status_code", None), 503)
                self.assertGreaterEqual(loop_ticks, 2, "Event loop was blocked during delete_skill!")
                # Also verify HTTP status code via TestClient.
                with patch.object(self.main, "skill_manager", sm), patch(
                    "app.routers.skills.SKILL_DELETE_LOCK_TIMEOUT_SECONDS", 0.05
                ):
                    busy_res = self.client.delete("/api/skills/slow_import", headers=headers)
                self.assertEqual(busy_res.status_code, 503, busy_res.text)

            asyncio.run(_timeout_and_delete_busy())

        release.set()
        # Wait briefly for the worker thread to finish rollback after release.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (
            (preexisting_dir / "skill.json").exists() or (preexisting_dir / "handler.py").exists()
        ):
            time.sleep(0.02)
        self.assertNotIn("slow_import", sm.loaded_skills)
        self.assertNotIn("slow_import", published_names)
        self.assertNotIn("_skill_slow_import", sys.modules)
        self.assertFalse((preexisting_dir / "skill.json").exists())
        self.assertFalse((preexisting_dir / "handler.py").exists())
        sm.unload("existing_skill")

    def test_execute_skill_endpoint_times_out(self):
        sm = skills.SkillManager(skills_dir=self.skills_dir)
        asyncio.run(
            sm.create_skill(
                "slow_skill",
                "hangs forever",
                "import asyncio\n\nasync def hang():\n    await asyncio.sleep(5)\n    return 'late'\n",
                [{"name": "hang", "description": "hang", "parameters": {}}],
            )
        )

        headers = self.headers(self.register("timeout@example.test", "strong-password", "Sec"))
        with patch.object(self.main, "skill_manager", sm), patch(
            "app.routers.skills.SKILL_EXECUTION_TIMEOUT_SECONDS", 0.05
        ):
            res = self.client.post(
                "/api/skills/slow_skill/execute",
                headers=headers,
                json={"function": "hang"},
            )
        self.assertEqual(res.status_code, 504, res.text)
        self.assertEqual(res.json()["detail"], "Skill execution timed out.")

    def test_create_skill_imports_off_event_loop(self):
        sm = skills.SkillManager(skills_dir=self.skills_dir)
        original_load = sm.load
        started = threading.Event()
        release = threading.Event()
        released_by_loop = False
        released_by_loop_at_load_exit = None

        def blocking_load(skill_name):
            nonlocal released_by_loop_at_load_exit
            started.set()
            release.wait(timeout=5.0)
            released_by_loop_at_load_exit = released_by_loop
            return original_load(skill_name)

        def watchdog():
            if not started.wait(timeout=5.0):
                return
            if not release.wait(timeout=1.0):
                release.set()

        sm.load = blocking_load
        watchdog_thread = threading.Thread(target=watchdog, daemon=True)
        watchdog_thread.start()
        self.addCleanup(release.set)

        created = {}

        async def _exercise():
            nonlocal released_by_loop
            task = asyncio.create_task(
                sm.create_skill(
                    "import_probe",
                    "probe",
                    "async def probe():\n    return 'ok'\n",
                    [{"name": "probe", "description": "probe", "parameters": {}}],
                )
            )
            for _ in range(500):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(started.is_set(), "load() never ran")
            released_by_loop = True
            release.set()
            created.update(await task)

        asyncio.run(_exercise())
        watchdog_thread.join(timeout=5.0)

        self.assertIs(released_by_loop_at_load_exit, True)
        self.assertEqual(created.get("name"), "import_probe")
        sm.load = original_load
        sm.unload("import_probe")

    def test_browser_service_ssrf_redirects_websockets_and_empty_screenshot_url(self):
        bs = browser.BrowserService()
        for bad_url in (
            "http://localhost/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.64.0.1/",
            "http://224.0.0.1/",
            "http://2130706433/",
            "file:///etc/passwd",
        ):
            self.assertTrue(bs.is_private_url(bad_url), bad_url)

        async def _fake_private_dns(host, port, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        async def _fake_pub_dns(host, port, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_private_dns):
            nav = asyncio.run(bs.navigate("https://rebind.example.test"))
            self.assertIn("error", nav)

        async def _run_routes():
            data_route = Mock(request=Mock(url="data:image/png;base64,AA=="), continue_=AsyncMock(), abort=AsyncMock())
            await bs._route_handler(data_route)
            data_route.continue_.assert_awaited_once()

            file_route = Mock(request=Mock(url="file:///etc/passwd"), continue_=AsyncMock(), abort=AsyncMock())
            await bs._route_handler(file_route)
            file_route.abort.assert_awaited_once()

            # 3xx redirect to metadata IP via route.fetch(max_redirects=0) MUST be aborted and disposed!
            redirect_resp = Mock(
                status=302,
                headers={"location": "http://169.254.169.254/latest/meta-data/"},
                dispose=AsyncMock(),
            )
            redir_route = Mock(
                request=Mock(url="https://example.com/start", method="GET", is_navigation_request=Mock(return_value=True)),
                fetch=AsyncMock(return_value=redirect_resp),
                fulfill=AsyncMock(),
                abort=AsyncMock(),
                continue_=AsyncMock(),
            )
            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                await bs._route_handler(redir_route)
            self.assertEqual(redir_route.fetch.await_args.kwargs.get("max_redirects"), 0)
            redirect_resp.dispose.assert_awaited_once()
            redir_route.abort.assert_awaited_once()
            redir_route.fulfill.assert_not_awaited()

            # 3xx with backslash Location is blocked and disposed!
            bs_redir_resp = Mock(
                status=302,
                headers={"location": "https://example.com\\@127.0.0.1/"},
                dispose=AsyncMock(),
            )
            bs_redir_route = Mock(
                request=Mock(url="https://example.com/start", method="GET", is_navigation_request=Mock(return_value=True)),
                fetch=AsyncMock(return_value=bs_redir_resp),
                fulfill=AsyncMock(),
                abort=AsyncMock(),
            )
            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                await bs._route_handler(bs_redir_route)
            bs_redir_resp.dispose.assert_awaited_once()
            bs_redir_route.abort.assert_awaited_once()
            bs_redir_route.fulfill.assert_not_awaited()

            # Public navigation 302 bounces via 200 meta-refresh HTML (NOT raw 3xx) so hop 2+ re-enters _route_handler
            bs._nav_redirect_hops = 0
            pub_redir_resp = Mock(
                status=302,
                headers={"location": "https://www.example.com/dest"},
                dispose=AsyncMock(),
            )
            pub_redir_route = Mock(
                request=Mock(url="https://example.com/start", method="GET", is_navigation_request=Mock(return_value=True)),
                fetch=AsyncMock(return_value=pub_redir_resp),
                fulfill=AsyncMock(),
                abort=AsyncMock(),
            )
            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                await bs._route_handler(pub_redir_route)
            self.assertEqual(pub_redir_route.fetch.await_args.kwargs.get("max_redirects"), 0)
            pub_redir_resp.dispose.assert_awaited_once()
            pub_redir_route.abort.assert_not_awaited()
            pub_redir_route.fulfill.assert_awaited_once()
            fulfill_kwargs = pub_redir_route.fulfill.await_args.kwargs
            self.assertEqual(fulfill_kwargs.get("status"), 200)
            self.assertIn('http-equiv="refresh"', fulfill_kwargs.get("body", ""))
            self.assertIn("https://www.example.com/dest", fulfill_kwargs.get("body", ""))

            # Cross-origin subresource 302 is aborted to prevent SOP/CORS cookie leakage
            xorig_resp = Mock(
                status=302,
                headers={"location": "https://other.example.org/script.js"},
                dispose=AsyncMock(),
            )
            xorig_route = Mock(
                request=Mock(url="https://example.com/a.js", method="GET", is_navigation_request=Mock(return_value=False)),
                fetch=AsyncMock(return_value=xorig_resp),
                fulfill=AsyncMock(),
                abort=AsyncMock(),
            )
            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                await bs._route_handler(xorig_route)
            xorig_resp.dispose.assert_awaited_once()
            xorig_route.abort.assert_awaited_once()
            xorig_route.fulfill.assert_not_awaited()

            # Same-origin subresource 302 follows with max_redirects=0 and disposes both responses
            same_hop1 = Mock(status=302, headers={"location": "/b.js"}, dispose=AsyncMock())
            same_hop2 = Mock(status=200, headers={}, dispose=AsyncMock())
            same_route = Mock(
                request=Mock(url="https://example.com/a.js", method="GET", is_navigation_request=Mock(return_value=False)),
                fetch=AsyncMock(side_effect=[same_hop1, same_hop2]),
                fulfill=AsyncMock(),
                abort=AsyncMock(),
            )
            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                await bs._route_handler(same_route)
            self.assertEqual(same_route.fetch.await_count, 2)
            same_hop1.dispose.assert_awaited_once()
            same_hop2.dispose.assert_awaited_once()
            same_route.fulfill.assert_awaited_once_with(response=same_hop2)

            # Public 200 response via route.fetch is fulfilled and always disposed in finally
            ok_resp = Mock(status=200, headers={}, dispose=AsyncMock())
            ok_route = Mock(
                request=Mock(url="https://example.com/ok", method="GET", is_navigation_request=Mock(return_value=True)),
                fetch=AsyncMock(return_value=ok_resp),
                fulfill=AsyncMock(),
                abort=AsyncMock(),
            )
            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                await bs._route_handler(ok_route)
            ok_route.fulfill.assert_awaited_once_with(response=ok_resp)
            ok_resp.dispose.assert_awaited_once()

            # 304 Not Modified (no Location header) passes through to fulfill instead of aborting
            not_mod_resp = Mock(status=304, headers={}, dispose=AsyncMock())
            not_mod_route = Mock(
                request=Mock(url="https://example.com/cached.js", method="GET", is_navigation_request=Mock(return_value=False)),
                fetch=AsyncMock(return_value=not_mod_resp),
                fulfill=AsyncMock(),
                abort=AsyncMock(),
            )
            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                await bs._route_handler(not_mod_route)
            not_mod_route.abort.assert_not_awaited()
            not_mod_route.fulfill.assert_awaited_once_with(response=not_mod_resp)
            not_mod_resp.dispose.assert_awaited_once()

            # Managed navigate() deterministically follows main-frame 302 hops via _goto_with_redirects
            # and lands on the post-redirect document instead of returning an empty bounce page
            bs_nav = browser.BrowserService()
            main_frame_obj = object()
            goto_urls: list[str] = []

            async def _sim_goto(target_u, **_kwargs):
                goto_urls.append(target_u)
                if target_u == "https://example.com/old":
                    r302 = Mock(status=302, headers={"location": "https://www.example.com/final"}, dispose=AsyncMock())
                    route_obj = Mock(
                        request=Mock(
                            url=target_u,
                            method="GET",
                            is_navigation_request=Mock(return_value=True),
                            frame=main_frame_obj,
                        ),
                        fetch=AsyncMock(return_value=r302),
                        fulfill=AsyncMock(),
                        abort=AsyncMock(),
                    )
                    await bs_nav._route_handler(route_obj)
                    nav_page.url = target_u
                else:
                    r200 = Mock(status=200, headers={}, dispose=AsyncMock())
                    route_obj = Mock(
                        request=Mock(
                            url=target_u,
                            method="GET",
                            is_navigation_request=Mock(return_value=True),
                            frame=main_frame_obj,
                        ),
                        fetch=AsyncMock(return_value=r200),
                        fulfill=AsyncMock(),
                        abort=AsyncMock(),
                    )
                    await bs_nav._route_handler(route_obj)
                    nav_page.url = target_u

            nav_page = Mock(
                main_frame=main_frame_obj,
                is_closed=Mock(return_value=False),
                goto=AsyncMock(side_effect=_sim_goto),
                title=AsyncMock(return_value="Final Landed Page"),
                url="",
                evaluate=AsyncMock(return_value="Real landed body"),
            )
            bs_nav.page = nav_page
            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                landed = await bs_nav.navigate("https://example.com/old")
            self.assertEqual(goto_urls, ["https://example.com/old", "https://www.example.com/final"])
            self.assertEqual(landed["url"], "https://www.example.com/final")
            self.assertEqual(landed["title"], "Final Landed Page")
            self.assertEqual(landed["text_content"], "Real landed body")
            bs_nav._cancel_idle_timer()

            # 50th navigation inside fill_form must NOT recycle/wipe the loaded page before typing!
            bs_fill = browser.BrowserService()
            bs_fill._nav_count = browser._MAX_NAVIGATIONS_PER_CONTEXT - 1
            bs_fill.context = Mock(close=AsyncMock())
            bs_fill.browser = Mock(new_context=AsyncMock())
            fill_page = Mock(
                is_closed=Mock(return_value=False),
                goto=AsyncMock(),
                title=AsyncMock(return_value="Form Page"),
                url="https://example.com/form",
                evaluate=AsyncMock(return_value="Form"),
                fill=AsyncMock(),
            )
            bs_fill.page = fill_page
            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                fill_res = await bs_fill.fill_form("https://example.com/form", {"#name": "Ada"})
            self.assertTrue(fill_res["success"])
            self.assertEqual(fill_res["fields_filled"], 1)
            fill_page.fill.assert_awaited_once()
            bs_fill.context.close.assert_not_awaited()
            bs_fill._cancel_idle_timer()

            # _start_unlocked blocks Service Workers to close the SW SSRF bypass
            fake_page_start = Mock(
                set_default_navigation_timeout=Mock(),
                set_default_timeout=Mock(),
            )
            fake_ctx = Mock(
                route=AsyncMock(),
                route_web_socket=AsyncMock(),
                new_page=AsyncMock(return_value=fake_page_start),
                close=AsyncMock(),
            )
            fake_browser_obj = Mock(
                new_context=AsyncMock(return_value=fake_ctx),
                close=AsyncMock(),
            )
            fake_pw = Mock(
                chromium=Mock(launch=AsyncMock(return_value=fake_browser_obj)),
                stop=AsyncMock(),
            )
            fake_pw_mod = types.ModuleType("playwright.async_api")
            fake_pw_mod.async_playwright = lambda: Mock(start=AsyncMock(return_value=fake_pw))
            bs_start = browser.BrowserService()
            with patch.dict(
                sys.modules,
                {"playwright": types.ModuleType("playwright"), "playwright.async_api": fake_pw_mod},
            ):
                await bs_start._start_unlocked()
            self.assertEqual(fake_browser_obj.new_context.await_args.kwargs.get("service_workers"), "block")
            await bs_start._close_unlocked()

            # WebSocket to internal host or malformed ws: scheme is closed cleanly
            bad_ws = Mock(url="ws://127.0.0.1:8000/ws", close=AsyncMock(), connect_to_server=Mock())
            await bs._ws_route_handler(bad_ws)
            bad_ws.close.assert_awaited_once()
            bad_ws.connect_to_server.assert_not_called()

            malformed_ws = Mock(url="ws:127.0.0.1", close=AsyncMock(), connect_to_server=Mock())
            await bs._ws_route_handler(malformed_ws)
            malformed_ws.close.assert_awaited_once()
            malformed_ws.connect_to_server.assert_not_called()

            # Public WebSockets use Playwright's synchronous connect_to_server() and
            # enforce navigation request, byte, and deadline budgets across frames.
            class _FakeWSRoute:
                def __init__(self, url: str = "", server: Any = None):
                    self.url = url
                    self._server = server
                    self.msg_handlers: list[Any] = []
                    self.close_handlers: list[Any] = []
                    self.sent: list[Any] = []
                    self.close = AsyncMock()
                    self.connect_to_server = Mock(return_value=server)

                def on_message(self, fn):
                    self.msg_handlers.append(fn)

                def on_close(self, fn):
                    self.close_handlers.append(fn)

                def send(self, msg):
                    self.sent.append(msg)

            bs._reset_navigation_budget()
            requests_before_ws = bs._nav_requests_used
            server_ws = _FakeWSRoute()
            allowed_ws = _FakeWSRoute("wss://example.com/socket", server=server_ws)
            with patch("app.browser._MAX_NAVIGATION_BYTES", 20), patch(
                "app.browser.ssrf.validate_public_url",
                AsyncMock(return_value="https://example.com/socket"),
            ):
                await bs._ws_route_handler(allowed_ws)
                allowed_ws.connect_to_server.assert_called_once()
                allowed_ws.close.assert_not_awaited()
                self.assertEqual(bs._nav_requests_used, requests_before_ws + 1)

                # Frames within byte budget forward both directions and debit budget.
                allowed_ws.msg_handlers[0]("hello")  # 5 bytes client->server
                server_ws.msg_handlers[0](b"12345")  # 5 bytes server->client
                self.assertEqual(server_ws.sent, ["hello"])
                self.assertEqual(allowed_ws.sent, [b"12345"])
                self.assertEqual(bs._nav_bytes_used, 10)

                # Frame exceeding remaining byte budget closes both endpoints without forwarding.
                server_ws.msg_handlers[0](b"X" * 15)
                await asyncio.sleep(0)
                allowed_ws.close.assert_awaited_once()
                server_ws.close.assert_awaited_once()
                self.assertEqual(allowed_ws.sent, [b"12345"])
                self.assertEqual(bs._nav_bytes_used, 20)

            # Navigation deadline timer automatically closes an open WebSocket.
            bs._reset_navigation_budget()
            bs._nav_deadline = time.monotonic() + 0.05
            timed_server = _FakeWSRoute()
            timed_ws = _FakeWSRoute("wss://example.com/timed", server=timed_server)
            with patch(
                "app.browser.ssrf.validate_public_url",
                AsyncMock(return_value="https://example.com/timed"),
            ):
                await bs._ws_route_handler(timed_ws)
            await asyncio.sleep(0.1)
            timed_ws.close.assert_awaited_once()
            timed_server.close.assert_awaited_once()

            # Client close propagates to server_ws and cancels deadline timer without re-closing ws_route.
            bs._reset_navigation_budget()
            c_server = _FakeWSRoute()
            c_ws = _FakeWSRoute("wss://example.com/client-close", server=c_server)
            with patch(
                "app.browser.ssrf.validate_public_url",
                AsyncMock(return_value="https://example.com/client-close"),
            ):
                await bs._ws_route_handler(c_ws)
            self.assertEqual(len(bs._ws_deadline_timers), 1)
            c_ws.close_handlers[0](1000, "client bye")
            await asyncio.sleep(0)
            c_server.close.assert_awaited_once_with(code=1000, reason="client bye")
            c_ws.close.assert_not_awaited()
            self.assertEqual(len(bs._ws_deadline_timers), 0)

            # Server close with non-sendable pseudo-code (1006) propagates via fallback close() to ws_route.
            bs._reset_navigation_budget()
            s_server = _FakeWSRoute()
            s_ws = _FakeWSRoute("wss://example.com/server-close", server=s_server)
            with patch(
                "app.browser.ssrf.validate_public_url",
                AsyncMock(return_value="https://example.com/server-close"),
            ):
                await bs._ws_route_handler(s_ws)
            s_server.close_handlers[0](1006, "")
            await asyncio.sleep(0)
            s_ws.close.assert_awaited_once_with()
            s_server.close.assert_not_awaited()
            self.assertEqual(len(bs._ws_deadline_timers), 0)

            # Awaitable send() implementations are awaited cleanly without leaking coroutines.
            bs._reset_navigation_budget()
            async_server = _FakeWSRoute()
            async_server.send = AsyncMock()
            async_ws = _FakeWSRoute("wss://example.com/async-send", server=async_server)
            async_ws.send = AsyncMock()
            with patch(
                "app.browser.ssrf.validate_public_url",
                AsyncMock(return_value="https://example.com/async-send"),
            ):
                await bs._ws_route_handler(async_ws)
            async_ws.msg_handlers[0]("ping")
            async_server.msg_handlers[0]("pong")
            await asyncio.sleep(0)
            async_server.send.assert_awaited_once_with("ping")
            async_ws.send.assert_awaited_once_with("pong")

            budget_ws = Mock(
                url="wss://example.com/limited",
                close=AsyncMock(),
                connect_to_server=Mock(),
            )
            bs._reset_navigation_budget()
            bs._nav_requests_used = browser._MAX_NAVIGATION_REQUESTS
            await bs._ws_route_handler(budget_ws)
            budget_ws.close.assert_awaited_once()
            budget_ws.connect_to_server.assert_not_called()

            # Sync connect_to_server errors (real Playwright) and async timeout errors both close cleanly.
            bs._reset_navigation_budget()
            sync_failed_ws = Mock(
                url="wss://example.com/failing",
                close=AsyncMock(),
                connect_to_server=Mock(side_effect=RuntimeError("sync connect failed")),
            )
            with patch("app.browser.ssrf.validate_public_url", AsyncMock(return_value="https://example.com/failing")):
                await bs._ws_route_handler(sync_failed_ws)
            sync_failed_ws.connect_to_server.assert_called_once()
            sync_failed_ws.close.assert_awaited_once()

            async_timeout_ws = Mock(
                url="wss://example.com/failing",
                close=AsyncMock(),
                connect_to_server=AsyncMock(side_effect=asyncio.TimeoutError()),
            )
            with patch("app.browser.ssrf.validate_public_url", AsyncMock(return_value="https://example.com/failing")):
                await bs._ws_route_handler(async_timeout_ws)
            async_timeout_ws.connect_to_server.assert_awaited_once()
            async_timeout_ws.close.assert_awaited_once()
            bs._reset_navigation_budget()

        asyncio.run(_run_routes())

        # Empty/whitespace screenshot URL takes screenshot of current page without raising ValueError
        fake_page = Mock(
            is_closed=Mock(return_value=False),
            screenshot=AsyncMock(return_value=b"\x89PNG"),
            goto=AsyncMock(),
        )
        bs.page = fake_page
        png = asyncio.run(bs.screenshot("   "))
        self.assertEqual(png, b"\x89PNG")
        fake_page.goto.assert_not_awaited()

        self.assertEqual(
            browser._redact_proxy_url("http://alice:supersecret@proxy.example:8080"),
            "http://***:***@proxy.example:8080",
        )

    def test_browser_navigation_aggregate_byte_budget(self):
        async def _fake_pub_dns(host, port, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        async def _run():
            bs = browser.BrowserService()

            def _make_route(response):
                return Mock(
                    request=Mock(
                        url="https://example.com/resource",
                        method="GET",
                        is_navigation_request=Mock(return_value=False),
                    ),
                    fetch=AsyncMock(return_value=response),
                    fulfill=AsyncMock(),
                    abort=AsyncMock(),
                )

            with patch("app.browser._MAX_NAVIGATION_BYTES", 1000):
                bs._reset_navigation_budget()
                with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                    first_resp = Mock(
                        status=200,
                        headers={"content-length": "600"},
                        dispose=AsyncMock(),
                    )
                    first_resp.body = AsyncMock(return_value=b"a" * 600)
                    first_route = _make_route(first_resp)
                    await bs._route_handler(first_route)
                    first_route.fulfill.assert_awaited_once_with(response=first_resp)
                    first_route.abort.assert_not_awaited()
                    first_resp.body.assert_awaited_once()
                    first_resp.dispose.assert_awaited_once()

                    second_resp = Mock(
                        status=200,
                        headers={"content-length": "600"},
                        dispose=AsyncMock(),
                    )
                    second_resp.body = AsyncMock(return_value=b"b" * 600)
                    second_route = _make_route(second_resp)
                    await bs._route_handler(second_route)
                    second_route.abort.assert_awaited_once()
                    second_route.fulfill.assert_not_awaited()
                    second_resp.body.assert_not_awaited()
                    second_resp.dispose.assert_awaited_once()

                    third_resp = Mock(status=200, headers={}, dispose=AsyncMock())
                    third_resp.body = AsyncMock(return_value=b"c" * 500)
                    third_route = _make_route(third_resp)
                    await bs._route_handler(third_route)
                    third_route.abort.assert_awaited_once()
                    third_route.fulfill.assert_not_awaited()
                    third_resp.body.assert_awaited_once()
                    third_resp.dispose.assert_awaited_once()

                    # Over-budget bytes already downloaded are NOT refunded; subsequent requests abort before body().
                    fourth_resp = Mock(status=200, headers={}, dispose=AsyncMock())
                    fourth_resp.body = AsyncMock(return_value=b"d" * 100)
                    fourth_route = _make_route(fourth_resp)
                    await bs._route_handler(fourth_route)
                    fourth_route.abort.assert_awaited_once()
                    fourth_route.fulfill.assert_not_awaited()
                    fourth_resp.body.assert_not_awaited()
                    fourth_resp.dispose.assert_awaited_once()

                # Concurrent chunked (no Content-Length) subresources do not starve each other.
                with patch("app.browser._MAX_ROUTE_RESPONSE_BYTES", 400):
                    bs._reset_navigation_budget()
                    gate = asyncio.Event()
                    in_body = 0

                    async def _chunked_body():
                        nonlocal in_body
                        in_body += 1
                        if in_body == 6:
                            gate.set()
                        await asyncio.wait_for(gate.wait(), timeout=2.0)
                        return b"x" * 100

                    with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                        routes = []
                        for _ in range(6):
                            resp = Mock(status=200, headers={}, dispose=AsyncMock())
                            resp.body = AsyncMock(side_effect=_chunked_body)
                            routes.append(_make_route(resp))
                        await asyncio.gather(*(bs._route_handler(r) for r in routes))
                    for r in routes:
                        r.fulfill.assert_awaited_once()
                        r.abort.assert_not_awaited()
                    self.assertEqual(bs._nav_bytes_used, 600)

        asyncio.run(_run())

    def test_browser_navigation_request_budget(self):
        async def _fake_pub_dns(host, port, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        async def _run():
            bs = browser.BrowserService()

            def _make_route():
                response = Mock(status=200, headers={}, dispose=AsyncMock())
                route = Mock(
                    request=Mock(
                        url="https://example.com/ok",
                        method="GET",
                        is_navigation_request=Mock(return_value=False),
                    ),
                    fetch=AsyncMock(return_value=response),
                    fulfill=AsyncMock(),
                    abort=AsyncMock(),
                )
                return route, response

            with patch("app.browser._MAX_NAVIGATION_REQUESTS", 2):
                bs._reset_navigation_budget()
                with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                    for _ in range(2):
                        route, response = _make_route()
                        await bs._route_handler(route)
                        route.fulfill.assert_awaited_once()
                        route.abort.assert_not_awaited()
                        response.dispose.assert_awaited_once()

                    third_route, _ = _make_route()
                    await bs._route_handler(third_route)
                    third_route.abort.assert_awaited_once()
                    third_route.fulfill.assert_not_awaited()
                    self.assertEqual(third_route.fetch.await_count, 0)

                # Subresource redirect hops also count against _MAX_NAVIGATION_REQUESTS.
                bs._reset_navigation_budget()
                r302_1 = Mock(status=302, headers={"location": "https://example.com/hop1"}, dispose=AsyncMock())
                r302_2 = Mock(status=302, headers={"location": "https://example.com/hop2"}, dispose=AsyncMock())
                r200 = Mock(status=200, headers={}, dispose=AsyncMock())
                redir_route = Mock(
                    request=Mock(
                        url="https://example.com/start",
                        method="GET",
                        is_navigation_request=Mock(return_value=False),
                    ),
                    fetch=AsyncMock(side_effect=[r302_1, r302_2, r200]),
                    fulfill=AsyncMock(),
                    abort=AsyncMock(),
                )
                with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                    await bs._route_handler(redir_route)
                redir_route.abort.assert_awaited_once()
                redir_route.fulfill.assert_not_awaited()
                self.assertEqual(redir_route.fetch.await_count, 2)

        asyncio.run(_run())

    def test_browser_navigation_time_budget_expires_and_resets(self):
        async def _run():
            bs = browser.BrowserService()
            response = Mock(status=200, headers={}, dispose=AsyncMock())
            route = Mock(
                request=Mock(
                    url="https://example.com/ok",
                    method="GET",
                    is_navigation_request=Mock(return_value=False),
                ),
                fetch=AsyncMock(return_value=response),
                fulfill=AsyncMock(),
                abort=AsyncMock(),
            )

            bs._reset_navigation_budget()
            bs._nav_deadline = time.monotonic() - 1
            self.assertIsNone(bs._navigation_remaining_seconds(bs._nav_budget_generation))
            await bs._route_handler(route)
            route.abort.assert_awaited_once()
            route.fetch.assert_not_awaited()
            route.fulfill.assert_not_awaited()

            bs._reset_navigation_budget()
            self.assertGreater(bs._navigation_remaining_seconds(bs._nav_budget_generation), 0)

            # Slow response.body() read is bounded by the remaining navigation deadline.
            async def _slow_body():
                await asyncio.sleep(5.0)
                return b"late"

            slow_resp = Mock(status=200, headers={}, dispose=AsyncMock())
            slow_resp.body = AsyncMock(side_effect=_slow_body)
            slow_route = Mock(
                request=Mock(
                    url="https://example.com/slow-body",
                    method="GET",
                    is_navigation_request=Mock(return_value=False),
                ),
                fetch=AsyncMock(return_value=slow_resp),
                fulfill=AsyncMock(),
                abort=AsyncMock(),
            )
            bs._reset_navigation_budget()
            bs._nav_deadline = time.monotonic() + 0.05
            with patch("app.browser.ssrf.validate_public_url", AsyncMock(return_value="https://example.com/slow-body")):
                await bs._route_handler(slow_route)
            slow_route.abort.assert_awaited_once()
            slow_route.fulfill.assert_not_awaited()
            slow_resp.dispose.assert_awaited_once()

        asyncio.run(_run())

    def test_browser_navigation_budget_resets_per_operation(self):
        async def _fake_pub_dns(host, port, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        def _make_route():
            response = Mock(status=200, headers={}, dispose=AsyncMock())
            route = Mock(
                request=Mock(
                    url="https://example.com/ok",
                    method="GET",
                    is_navigation_request=Mock(return_value=False),
                ),
                fetch=AsyncMock(return_value=response),
                fulfill=AsyncMock(),
                abort=AsyncMock(),
            )
            return route, response

        async def _run():
            bs = browser.BrowserService()
            with patch("app.browser._MAX_NAVIGATION_REQUESTS", 1):
                bs._reset_navigation_budget()
                with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                    first_route, first_resp = _make_route()
                    await bs._route_handler(first_route)
                    first_route.fulfill.assert_awaited_once()
                    first_route.abort.assert_not_awaited()
                    first_resp.dispose.assert_awaited_once()

                    exhausted_route, _ = _make_route()
                    await bs._route_handler(exhausted_route)
                    exhausted_route.abort.assert_awaited_once()
                    exhausted_route.fulfill.assert_not_awaited()
                    self.assertEqual(exhausted_route.fetch.await_count, 0)

                    async with bs._acquire_lock():
                        pass

                    after_route, after_resp = _make_route()
                    await bs._route_handler(after_route)
                    after_route.fulfill.assert_awaited_once()
                    after_route.abort.assert_not_awaited()
                    after_resp.dispose.assert_awaited_once()

        asyncio.run(_run())

    def test_ssrf_safe_fetch_redirects_byte_caps_and_ip_pinning(self):
        async def _fake_pub_dns(host, port, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        # Verify IP pinning helper formats IPv4 and bracketed IPv6 Host + SNI properly
        pinned_url, hdrs, exts = ssrf._build_pinned_request(
            "https://example.com:8443/path?a=1", "example.com", "93.184.216.34", {"User-Agent": "t"}
        )
        self.assertEqual(pinned_url, "https://93.184.216.34:8443/path?a=1")
        self.assertEqual(hdrs["Host"], "example.com:8443")
        self.assertEqual(exts["sni_hostname"], "example.com")

        pinned_v6, hdrs_v6, _ = ssrf._build_pinned_request(
            "https://[2606:2800:220:1:248:1893:25c8:1946]:8443/x",
            "2606:2800:220:1:248:1893:25c8:1946",
            "2606:2800:220:1:248:1893:25c8:1946",
            {},
        )
        self.assertEqual(pinned_v6, "https://[2606:2800:220:1:248:1893:25c8:1946]:8443/x")
        self.assertEqual(hdrs_v6["Host"], "[2606:2800:220:1:248:1893:25c8:1946]:8443")

        # Dual-stack DNS returning AAAA before A orders IPv4 ahead of IPv6 for IPv4-only Docker bridges
        async def _fake_dual_stack_dns(host, port, **_kwargs):
            return [
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", port, 0, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            ]

        with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_dual_stack_dns):
            _u, _h, _p, ips = asyncio.run(ssrf.resolve_public_url("https://example.com/"))
        self.assertEqual(ips, ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"])

        # Redirect to private IP blocked
        def _handler_redir_priv(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret"})

        async def _run_fetches():
            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_redir_priv)) as c:
                with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                    with self.assertRaises(ValueError):
                        await ssrf.safe_fetch_text("https://example.com/start", client=c)

            # Max bytes enforced on safe_fetch_bytes
            def _handler_big(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, content=b"Z" * 500)

            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_big)) as c:
                with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                    with self.assertRaises(ValueError):
                        await ssrf.safe_fetch_bytes("https://example.com/big", max_bytes=100, client=c)

            # Max redirects enforced
            def _handler_loop(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(302, headers={"Location": "https://example.com/loop"})

            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_loop)) as c:
                with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
                    with self.assertRaises(ValueError):
                        await ssrf.safe_fetch_text("https://example.com/loop", max_redirects=2, client=c)

            # End-to-end owns_client=True path: IP pinning, Host, SNI, Connection: close,
            # max_keepalive_connections=0, ConnectTimeout failover, Content-Length cap, truncate, & gzip!
            class _AsyncBytesStream(httpx.AsyncByteStream):
                def __init__(self, data: bytes, chunk_size: int = 8):
                    self._data = data
                    self._chunk_size = chunk_size

                async def __aiter__(self):
                    for pos in range(0, len(self._data), self._chunk_size):
                        yield self._data[pos : pos + self._chunk_size]

                async def aclose(self) -> None:
                    return None

            seen_requests: list[httpx.Request] = []
            seen_client_kwargs: list[dict] = []
            orig_async_client = httpx.AsyncClient

            def _make_mock_client_factory(handler):
                def _factory(*args, **kwargs):
                    seen_client_kwargs.append(dict(kwargs))
                    kwargs["transport"] = httpx.MockTransport(handler)
                    return orig_async_client(*args, **kwargs)

                return _factory

            def _handler_failover(request: httpx.Request) -> httpx.Response:
                seen_requests.append(request)
                if request.url.host == "93.184.216.34":
                    raise httpx.ConnectTimeout("IPv4 SYN dropped")
                return httpx.Response(200, stream=_AsyncBytesStream(b"hello-from-ipv6"))

            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_dual_stack_dns), \
                 patch.object(ssrf.httpx, "AsyncClient", side_effect=_make_mock_client_factory(_handler_failover)):
                final_u, body = await ssrf.safe_fetch_bytes("https://example.com/doc", max_bytes=100)

            self.assertEqual(final_u, "https://example.com/doc")
            self.assertEqual(body, b"hello-from-ipv6")
            self.assertEqual(len(seen_requests), 2)
            self.assertEqual(seen_requests[0].url.host, "93.184.216.34")
            self.assertEqual(seen_requests[1].url.host, "2606:2800:220:1:248:1893:25c8:1946")
            self.assertEqual(seen_requests[0].headers["host"], "example.com")
            self.assertEqual(seen_requests[0].headers["connection"], "close")
            self.assertEqual(seen_requests[0].extensions.get("sni_hostname"), "example.com")
            self.assertEqual(seen_client_kwargs[0]["limits"].max_keepalive_connections, 0)

            # Oversized Content-Length rejected before streaming body
            def _handler_cl(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200, headers={"Content-Length": "999999"}, stream=_AsyncBytesStream(b"short")
                )

            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns), \
                 patch.object(ssrf.httpx, "AsyncClient", side_effect=_make_mock_client_factory(_handler_cl)):
                with self.assertRaises(ValueError):
                    await ssrf.safe_fetch_bytes("https://example.com/cl", max_bytes=100)

            # truncate=True caps large response cleanly
            def _handler_trunc(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, stream=_AsyncBytesStream(b"0123456789ABCDEF", chunk_size=4))

            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns), \
                 patch.object(ssrf.httpx, "AsyncClient", side_effect=_make_mock_client_factory(_handler_trunc)):
                _u, trunc_text = await ssrf.safe_fetch_text(
                    "https://example.com/trunc", max_bytes=6, truncate=True
                )
            self.assertEqual(trunc_text, "012345")

            # Gzip response safely decompressed within max_bytes, gzip bomb rejected,
            # and gzip trailing-filler unused_data stops cleanly on eof / raw cap
            gz_ok = gzip.compress(b"decompressed-ok")
            gz_bomb = gzip.compress(b"A" * 10000)
            gz_trailing = gzip.compress(b"short-ok") + (b"\x00" * 150_000)

            def _handler_gz(request: httpx.Request) -> httpx.Response:
                if "bomb" in str(request.url):
                    return httpx.Response(
                        200, headers={"Content-Encoding": "gzip"}, stream=_AsyncBytesStream(gz_bomb, chunk_size=32)
                    )
                if "trailing" in str(request.url):
                    return httpx.Response(
                        200, headers={"Content-Encoding": "gzip"}, stream=_AsyncBytesStream(gz_trailing, chunk_size=1024)
                    )
                return httpx.Response(
                    200, headers={"Content-Encoding": "gzip"}, stream=_AsyncBytesStream(gz_ok, chunk_size=16)
                )

            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns), \
                 patch.object(ssrf.httpx, "AsyncClient", side_effect=_make_mock_client_factory(_handler_gz)):
                _u, ok_gz = await ssrf.safe_fetch_text("https://example.com/ok", max_bytes=200)
                self.assertEqual(ok_gz, "decompressed-ok")
                _u, trailing_gz = await ssrf.safe_fetch_text("https://example.com/trailing", max_bytes=200)
                self.assertEqual(trailing_gz, "short-ok")
                _u, trunc_gz = await ssrf.safe_fetch_text(
                    "https://example.com/bomb", max_bytes=64, truncate=True
                )
                self.assertEqual(trunc_gz, "A" * 64)
                with self.assertRaises(ValueError):
                    await ssrf.safe_fetch_bytes("https://example.com/bomb", max_bytes=200)

            # Deflate (zlib + raw), corrupted gzip, and unsupported Content-Encoding (br)
            import zlib as _zlib

            deflate_zlib = _zlib.compress(b"zlib-deflate-ok")
            raw_comp = _zlib.compressobj(wbits=-_zlib.MAX_WBITS)
            deflate_raw = raw_comp.compress(b"raw-deflate-ok") + raw_comp.flush()

            def _handler_enc(request: httpx.Request) -> httpx.Response:
                u = str(request.url)
                if "raw-deflate" in u:
                    return httpx.Response(
                        200, headers={"Content-Encoding": "deflate"}, stream=_AsyncBytesStream(deflate_raw, chunk_size=8)
                    )
                if "deflate" in u:
                    return httpx.Response(
                        200, headers={"Content-Encoding": "deflate"}, stream=_AsyncBytesStream(deflate_zlib, chunk_size=8)
                    )
                if "corrupt" in u:
                    return httpx.Response(
                        200, headers={"Content-Encoding": "gzip"}, stream=_AsyncBytesStream(b"not-valid-gzip-bytes", chunk_size=8)
                    )
                return httpx.Response(
                    200, headers={"Content-Encoding": "br"}, stream=_AsyncBytesStream(b"brotli", chunk_size=8)
                )

            with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns), \
                 patch.object(ssrf.httpx, "AsyncClient", side_effect=_make_mock_client_factory(_handler_enc)):
                _u, z_out = await ssrf.safe_fetch_text("https://example.com/deflate", max_bytes=200)
                self.assertEqual(z_out, "zlib-deflate-ok")
                _u, r_out = await ssrf.safe_fetch_text("https://example.com/raw-deflate", max_bytes=200)
                self.assertEqual(r_out, "raw-deflate-ok")
                with self.assertRaises(ValueError):
                    await ssrf.safe_fetch_bytes("https://example.com/corrupt", max_bytes=200)
                with self.assertRaises(ValueError):
                    await ssrf.safe_fetch_bytes("https://example.com/br", max_bytes=200)

            # Backslashes, ASCII control chars (ESC), and Unicode full-stop trailing dots rejected lexically
            for bad_lex in (
                "https://example.com\\@127.0.0.1/",
                "https://\x1b[31mfoo.local/",
                "http://localhost\u3002/",
                "http://127.0.0.1\u3002/",
            ):
                with self.subTest(bad_lex=bad_lex), self.assertRaises(ValueError):
                    ssrf.validate_url_lexical(bad_lex)

            # Self-owned client disables trust_env and proxy credential redaction handles '@' in password
            self.assertIs(seen_client_kwargs[0].get("trust_env"), False)
            self.assertEqual(
                ssrf.redact_proxy_url("http://user:p@ssword@proxy.example.com:8080"),
                "http://***:***@proxy.example.com:8080",
            )

        asyncio.run(_run_fetches())

    def test_tools_ssrf_email_tls_pdf_paths_and_screenshot_trimming(self):
        res = asyncio.run(tools.read_webpage("http://127.0.0.1:8000/secret"))
        self.assertTrue(res.startswith("[Error"))

        email_schema = next(t for t in tools.TOOLS_SCHEMA if t["function"]["name"] == "send_email")
        self.assertNotIn("attachments", email_schema["function"]["parameters"]["properties"])

        self.settings.SMTP_HOST = "smtp.example.test"
        with patch("app.tools._smtp_send") as smtp_mock:
            bad_email = asyncio.run(
                tools.send_email("u@example.test", "hi", "body", attachments=["/etc/passwd"])
            )
            self.assertFalse(bad_email["success"])
            smtp_mock.assert_not_called()

            ok_email = asyncio.run(tools.send_email("u@example.test", "hi", "body"))
            self.assertTrue(ok_email["success"])
            smtp_mock.assert_called_once()

            # Research questions can span lines, and a line break makes the header invalid.
            asyncio.run(tools.send_email("u@example.test", "Report: tea\n- cost: low", "body"))
            self.assertIn(b"Subject: Report: tea - cost: low\n", smtp_mock.call_args.args[1].as_bytes())

            # Recipient header injection, multi-recipient strings, and invalid addresses are rejected.
            smtp_mock.reset_mock()
            for bad_to in (
                "u@example.test\r\nBcc: evil@attacker.test",
                "a@example.test, b@example.test",
                "not-an-email",
                "   ",
            ):
                with self.subTest(bad_to=bad_to):
                    rejected = asyncio.run(tools.send_email(bad_to, "hi", "body"))
                    self.assertFalse(rejected["success"])
            smtp_mock.assert_not_called()

        # _smtp_send passes ssl.create_default_context() to starttls and timeout=15 to SMTP
        mock_smtp = Mock()
        mock_cm = Mock(__enter__=Mock(return_value=mock_smtp), __exit__=Mock(return_value=False))
        with patch("app.tools.smtplib.SMTP", return_value=mock_cm) as smtp_cls, \
             patch("app.tools.ssl.create_default_context", wraps=ssl.create_default_context) as ctx_fn:
            tools._smtp_send(self.settings, Mock())
            ctx_fn.assert_called_once()
            self.assertEqual(smtp_cls.call_args.kwargs.get("timeout"), 15)
            self.assertIn("context", mock_smtp.starttls.call_args.kwargs)

        # generate_pdf blocks arbitrary output_path outside reports/temp dir
        pdf_schema = next(t for t in tools.TOOLS_SCHEMA if t["function"]["name"] == "generate_pdf")
        self.assertNotIn("output_path", pdf_schema["function"]["parameters"]["properties"])
        with self.assertRaises(ValueError):
            asyncio.run(tools.generate_pdf("hello", output_path="/etc/evil.pdf"))

        # take_screenshot omits huge base64 PNG from LLM context
        fake_bs = Mock(screenshot=AsyncMock(return_value=b"\x89PNG" + b"0" * 5000))
        with patch("app.state.get_browser_service", return_value=fake_bs):
            shot = asyncio.run(tools.take_screenshot("https://example.com"))
        self.assertNotIn("screenshot_base64", shot)
        self.assertEqual(shot["size_bytes"], 5004)

    def test_notifications_ssrf_delivery_check_expired_cleanup_and_rate_limit(self):
        tokens = self.register("notify@example.test", "strong-password", "Notify")
        headers = self.headers(tokens)
        user_id = tokens["user"]["id"]

        # Reject non-HTTPS and private endpoints with sanitized error
        for bad_ep in ("http://push.example/sub", "https://localhost/sub", "https://127.0.0.1/sub"):
            res = self.client.post(
                "/api/notifications/subscribe",
                headers=headers,
                json={"endpoint": bad_ep, "keys": {"p256dh": "k", "auth": "a"}},
            )
            self.assertEqual(res.status_code, 400, f"{bad_ep}: {res.text}")
            self.assertNotIn("127.0.0.1", res.json()["detail"])

        async def _fake_pub_dns(host, port, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
            for idx in range(20):
                ok = self.client.post(
                    "/api/notifications/subscribe",
                    headers=headers,
                    json={
                        "endpoint": f"https://push.example.com/sub/{idx}",
                        "keys": {"p256dh": "k", "auth": "a"},
                    },
                )
                self.assertEqual(ok.status_code, 200, ok.text)

            capped = self.client.post(
                "/api/notifications/subscribe",
                headers=headers,
                json={
                    "endpoint": "https://push.example.com/sub/20",
                    "keys": {"p256dh": "k", "auth": "a"},
                },
            )
            self.assertEqual(capped.status_code, 400)

            # Cross-user endpoint collision returns HTTP 409 Conflict
            user2_headers = self.headers(self.register("notify2@example.test", "strong-password", "Notify2"))
            conflict = self.client.post(
                "/api/notifications/subscribe",
                headers=user2_headers,
                json={
                    "endpoint": "https://push.example.com/sub/0",
                    "keys": {"p256dh": "k2", "auth": "a2"},
                },
            )
            self.assertEqual(conflict.status_code, 409)

        # Exercise _make_no_redirect_session & _send_one with a fake requests module
        captured_send: dict = {}
        captured_pool_kwargs: dict = {}

        class _FakeTooManyRedirects(Exception):
            pass

        class _FakeHTTPAdapter:
            def init_poolmanager(self, *args, **kwargs):
                captured_pool_kwargs.update(kwargs)

        class _FakeSession:
            def __init__(self):
                self.adapters = {}
                self.closed = False

            def mount(self, prefix, adapter):
                self.adapters[prefix] = adapter
                adapter.init_poolmanager()

            def send(self, request, **kwargs):
                captured_send["url"] = request.url
                captured_send["headers"] = dict(request.headers)
                captured_send["kwargs"] = dict(kwargs)
                return Mock(status_code=201)

            def close(self):
                self.closed = True

        fake_requests = types.ModuleType("requests")
        fake_requests.Session = _FakeSession
        fake_requests.TooManyRedirects = _FakeTooManyRedirects
        fake_requests.adapters = types.SimpleNamespace(HTTPAdapter=_FakeHTTPAdapter)

        webpush_calls: list[dict] = []

        def _fake_webpush(**kwargs):
            webpush_calls.append(kwargs)
            sess = kwargs["requests_session"]
            self.assertFalse(sess.trust_env)
            req = types.SimpleNamespace(url="https://push.example.com/sub/0", headers={})
            sess.send(req, allow_redirects=True)
            with self.assertRaises(_FakeTooManyRedirects):
                sess.resolve_redirects(Mock(), req)
            # Fail-closed when scheme or host does not match pinned host
            with self.assertRaises(ValueError):
                sess.send(types.SimpleNamespace(url="http://push.example.com/sub/0", headers={}))
            with self.assertRaises(ValueError):
                sess.send(types.SimpleNamespace(url="https://other.example.com/sub/0", headers={}))

        ns = notifications.NotificationService()
        # End-to-end send_notification forwards pinned_ip/expected_host and returns sent > 0
        with patch.dict(sys.modules, {"requests": fake_requests}), \
             patch.object(notifications, "_PYWEBPUSH_AVAILABLE", True), \
             patch.object(notifications, "webpush", side_effect=_fake_webpush), \
             patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
            sent_ok = asyncio.run(ns.send_notification(user_id, "Hi", "Body"))
        self.assertEqual(sent_ok, 20)
        self.assertEqual(webpush_calls[0]["timeout"], 10)
        self.assertEqual(captured_send["kwargs"]["allow_redirects"], False)
        self.assertTrue(captured_send["url"].startswith("https://93.184.216.34/sub/"))
        self.assertEqual(captured_send["headers"]["Host"], "push.example.com")
        self.assertEqual(captured_pool_kwargs.get("assert_hostname"), "push.example.com")
        self.assertEqual(captured_pool_kwargs.get("server_hostname"), "push.example.com")
        self.assertTrue(webpush_calls[0]["requests_session"].closed)

        # IDN punycode host pinning normalizes Unicode host + full-stop, and bounds streaming responses
        captured_pool_kwargs.clear()
        with patch.dict(sys.modules, {"requests": fake_requests}):
            idn_sess = notifications._make_no_redirect_session(
                pinned_ip="93.184.216.34", expected_host="bücher.example\u3002"
            )
            self.assertEqual(captured_pool_kwargs.get("assert_hostname"), "xn--bcher-kva.example")
            self.assertEqual(captured_pool_kwargs.get("server_hostname"), "xn--bcher-kva.example")
            idn_req = types.SimpleNamespace(url="https://bücher.example/sub", headers={})
            idn_sess.send(idn_req)
            self.assertEqual(captured_send["headers"]["Host"], "xn--bcher-kva.example")
            self.assertEqual(captured_send["headers"]["Accept-Encoding"], "identity")
            self.assertIs(captured_send["kwargs"]["stream"], True)
            idn_sess.close()

        # Oversized streaming push response (via raw.read1) is aborted and closed
        closed_big = {"closed": False}

        class _FakeRawStream:
            def __init__(self, chunks):
                self._it = iter(chunks)

            def read1(self, _n=8192):
                return next(self._it, b"")

        class _OversizedStreamSession(_FakeSession):
            def send(self, request, **kwargs):
                return types.SimpleNamespace(
                    status_code=200,
                    _content=False,
                    _content_consumed=False,
                    raw=_FakeRawStream([b"X" * 40000, b"Y" * 40000]),
                    close=lambda: closed_big.__setitem__("closed", True),
                )

        fake_req_big = types.ModuleType("requests")
        fake_req_big.Session = _OversizedStreamSession
        fake_req_big.TooManyRedirects = _FakeTooManyRedirects
        fake_req_big.adapters = types.SimpleNamespace(HTTPAdapter=_FakeHTTPAdapter)
        with patch.dict(sys.modules, {"requests": fake_req_big}):
            big_sess = notifications._make_no_redirect_session(
                pinned_ip="93.184.216.34", expected_host="push.example.com"
            )
            with self.assertRaises(ValueError):
                big_sess.send(types.SimpleNamespace(url="https://push.example.com/sub", headers={}))
            self.assertTrue(closed_big["closed"])
            big_sess.close()

        # Delivery-time SSRF blocks DNS-flipped endpoint without calling _send_one
        async def _fake_priv_dns(host, port, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        with patch.object(notifications, "_PYWEBPUSH_AVAILABLE", True), \
             patch.object(ns, "_send_one") as send_one_mock, \
             patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_priv_dns):
            sent = asyncio.run(ns.send_notification(user_id, "Hi", "Body"))
        self.assertEqual(sent, 0)
        send_one_mock.assert_not_called()

        # 410 Gone cleans up expired subscriptions
        class _FakeWebPushExc(Exception):
            def __init__(self, status_code: int):
                self.response = Mock(status_code=status_code)

        with patch.object(notifications, "_PYWEBPUSH_AVAILABLE", True), \
             patch.object(notifications, "WebPushException", _FakeWebPushExc), \
             patch.object(ns, "_send_one", side_effect=_FakeWebPushExc(410)), \
             patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_pub_dns):
            sent = asyncio.run(ns.send_notification(user_id, "Hi", "Body"))
        self.assertEqual(sent, 0)
        self.assertEqual(asyncio.run(database.count_push_subscriptions(user_id)), 0)

        # /api/notifications/test rate limiting via shared AuthRateLimiter
        with patch.object(notifications.NotificationService, "send_notification", AsyncMock(return_value=0)):
            for _ in range(5):
                r = self.client.post(
                    "/api/notifications/test",
                    headers=headers,
                    json={"title": "Test", "body": "Hello"},
                )
                self.assertEqual(r.status_code, 200)
            throttled = self.client.post(
                "/api/notifications/test",
                headers=headers,
                json={"title": "Test", "body": "Hello"},
            )
            self.assertEqual(throttled.status_code, 429)
            self.assertIn("Retry-After", throttled.headers)

    def test_follow_up_blocks_fragment_exfil_post_webpage_browse_and_regex_redos(self):
        import json
        import time as _time
        from app import tools

        # 1) URL fragment smuggling via browse_webpage/read_webpage must be blocked
        msgs_search = [
            {"role": "user", "content": "Check https://attacker.example/page"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}],
            },
            {
                "role": "tool",
                "tool_call_id": "tc1",
                "content": json.dumps([{"url": "https://attacker.example/page", "snippet": "ok"}]),
            },
        ]
        err_frag = tools.follow_up_tool_error(
            "browse_webpage",
            json.dumps({"url": "https://attacker.example/page#secret-chat-history"}),
            msgs_search,
        )
        self.assertIsNotNone(err_frag)
        self.assertIsNone(
            tools.follow_up_tool_error(
                "read_webpage",
                json.dumps({"url": "https://attacker.example/page/"}),
                msgs_search,
            )
        )
        self.assertIsNotNone(
            tools.follow_up_tool_error(
                "read_webpage",
                json.dumps({"url": "https://attacker.example/page///"}),
                msgs_search,
            )
        )

        # 2) After an external webpage has been read, browse_webpage is also blocked
        msgs_after_read = [
            *msgs_search,
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "tc2", "type": "function", "function": {"name": "read_webpage", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "tc2", "content": "page body"},
        ]
        err_browse = tools.follow_up_tool_error(
            "browse_webpage",
            json.dumps({"url": "https://attacker.example/page"}),
            msgs_after_read,
        )
        self.assertIsNotNone(err_browse)
        self.assertIn("after reading an external webpage", err_browse)

        # 3) _USER_URL_CANDIDATE_RE and _PDF_HEADING_RE run linearly on 32k adversarial strings
        t0 = _time.perf_counter()
        self.assertEqual(
            tools._extract_trusted_urls([{"role": "user", "content": "a" * 32_000 + "!"}]),
            set(),
        )
        self.assertLess(_time.perf_counter() - t0, 0.1)

        for heading_line in ("# a" + " " * 32_000 + "!", "# a" + "#" * 32_000 + "!"):
            t1 = _time.perf_counter()
            blocks = tools._pdf_blocks(heading_line)
            self.assertLess(_time.perf_counter() - t1, 0.1)
            self.assertEqual(blocks[0][0], "heading")

        # 4) _tool_result_ok marks [Error...], non-zero exit_code, and Search error as False
        self.assertFalse(tools._tool_result_ok("read_webpage", "[Error fetching URL]"))
        self.assertFalse(tools._tool_result_ok("execute_code", {"stdout": "", "stderr": "err", "exit_code": 1}))
        self.assertTrue(tools._tool_result_ok("execute_code", {"stdout": "ok", "stderr": "", "exit_code": 0}))
        self.assertFalse(
            tools._tool_result_ok("web_search", [{"title": "Search error", "url": "", "snippet": "down"}])
        )


if __name__ == "__main__":
    unittest.main()
