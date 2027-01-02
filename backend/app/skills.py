"""
AI Companion – Skill / Plugin System
=====================================
A lightweight plugin architecture that lets users **and the AI itself** create
reusable tool definitions at runtime. Each *skill* is a self-contained
directory under ``skills_dir`` containing ``skill.json`` and ``handler.py``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import logging
from pathlib import Path
import re
import shutil
import sys
import threading
import time
from typing import Any, Optional

from app import config
from app.http_utils import sanitize_log_value

logger = logging.getLogger(__name__)

_SKILL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
SKILL_IMPORT_TIMEOUT_SECONDS = 30.0


class SkillManager:
    """Discover, load, and execute user/AI-defined skills."""

    def __init__(self, skills_dir: Optional[Path | str] = None) -> None:
        if skills_dir is None:
            skills_dir = config.get_settings().resolved_skills_dir()
        self.skills_dir = Path(skills_dir).resolve()
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        self.loaded_skills: dict[str, dict[str, Any]] = {}
        self._state_lock = threading.RLock()
        self._skill_locks: dict[str, threading.Lock] = {}
        logger.info("SkillManager ready – skills_dir=%s", self.skills_dir)

    def _get_skill_lock(self, skill_name: str) -> threading.Lock:
        with self._state_lock:
            lock = self._skill_locks.get(skill_name)
            if lock is None:
                lock = threading.Lock()
                self._skill_locks[skill_name] = lock
            return lock

    def _resolve_skill_dir(self, skill_name: str) -> Path:
        """Validate *skill_name* and ensure its directory resolves inside ``skills_dir``."""
        if not isinstance(skill_name, str) or not _SKILL_NAME_RE.match(skill_name):
            raise ValueError(f"Invalid skill name: {skill_name!r}")
        base = self.skills_dir.resolve()
        target = (base / skill_name).resolve()
        if target.parent != base:
            raise ValueError(f"Invalid skill path traversal: {skill_name!r}")
        return target

    # ------------------------------------------------------------------
    # Discovery & loading
    # ------------------------------------------------------------------

    def discover(self) -> list[dict[str, Any]]:
        """Scan ``skills_dir`` for valid subdirectories containing ``skill.json``."""
        discovered: list[dict[str, Any]] = []
        if not self.skills_dir.is_dir():
            return discovered

        for child in sorted(self.skills_dir.iterdir()):
            if not child.is_dir() or not _SKILL_NAME_RE.match(child.name):
                continue
            manifest = child / "skill.json"
            if not manifest.is_file():
                continue
            try:
                metadata = json.loads(manifest.read_text(encoding="utf-8"))
                if not isinstance(metadata, dict):
                    logger.warning("skill.json in %s is not a JSON object – skipping.", child)
                    continue
                metadata.setdefault("name", child.name)
                discovered.append(metadata)
            except (json.JSONDecodeError, OSError):
                logger.warning("Failed to parse skill.json in %s – skipping.", child)
        return discovered

    @staticmethod
    def _reserved_builtin_tools() -> set[str]:
        from app.tools import TOOL_DISPATCH  # noqa: PLC0415

        return set(TOOL_DISPATCH.keys())

    def load(
        self,
        skill_name: str,
        *,
        cancelled: Optional[threading.Event] = None,
    ) -> bool:
        """Load a single skill by name after path validation."""
        if cancelled is not None and cancelled.is_set():
            return False
        skill_path = self._resolve_skill_dir(skill_name)
        manifest_path = skill_path / "skill.json"
        handler_path = skill_path / "handler.py"

        if not manifest_path.is_file():
            logger.warning("Skill %r has no skill.json – cannot load.", skill_name)
            return False
        if not handler_path.is_file():
            logger.warning("Skill %r has no handler.py – cannot load.", skill_name)
            return False

        try:
            metadata = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.error("Could not read skill.json for %r: %s", skill_name, exc)
            return False

        if not isinstance(metadata, dict):
            logger.error("skill.json for %r is not a JSON object – aborting load.", skill_name)
            return False

        metadata.setdefault("name", skill_name)
        declared_funcs = metadata.get("functions", []) or []
        if not isinstance(declared_funcs, list):
            logger.error("skill.json 'functions' for %r is not a list – aborting load.", skill_name)
            return False

        reserved = self._reserved_builtin_tools()
        for func_def in declared_funcs:
            func_name = func_def.get("name") if isinstance(func_def, dict) else None
            if isinstance(func_name, str) and func_name and func_name in reserved:
                logger.error(
                    "Skill %r declares function %r which collides with a built-in tool – aborting load.",
                    skill_name,
                    func_name,
                )
                return False

        module_name = f"_skill_{skill_name}"
        spec = importlib.util.spec_from_file_location(module_name, handler_path)
        if spec is None or spec.loader is None:
            logger.error("Could not build import spec for %r.", skill_name)
            return False

        module = importlib.util.module_from_spec(spec)
        with self._state_lock:
            sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            with self._state_lock:
                if sys.modules.get(module_name) is module:
                    sys.modules.pop(module_name, None)
            logger.exception("Failed to import handler.py for %r.", skill_name)
            return False

        functions: dict[str, Any] = {}
        for func_def in declared_funcs:
            if not isinstance(func_def, dict):
                logger.warning(
                    "Skill %r declares a non-object function entry – skipping entry.",
                    skill_name,
                )
                continue
            func_name = func_def.get("name")
            if not isinstance(func_name, str) or not func_name:
                logger.warning(
                    "Skill %r declares a function without a name – skipping entry.",
                    skill_name,
                )
                continue
            callable_obj = getattr(module, func_name, None)
            if callable_obj is None or not callable(callable_obj):
                logger.error(
                    "Skill %r declares function %r but handler.py does not "
                    "expose it – aborting load.",
                    skill_name,
                    func_name,
                )
                with self._state_lock:
                    if sys.modules.get(module_name) is module:
                        sys.modules.pop(module_name, None)
                return False
            functions[func_name] = callable_obj

        with self._state_lock:
            if cancelled is not None and cancelled.is_set():
                if sys.modules.get(module_name) is module:
                    sys.modules.pop(module_name, None)
                logger.info("Aborted publishing timed-out skill %r.", skill_name)
                return False
            self.loaded_skills[skill_name] = {
                "metadata": metadata,
                "module": module,
                "functions": functions,
            }
        logger.info(
            "Loaded skill %r with %d function(s): %s",
            skill_name,
            len(functions),
            ", ".join(functions) or "(none)",
        )
        return True

    def load_all(self) -> None:
        """Discover and load every valid skill found in ``skills_dir``."""
        for metadata in self.discover():
            name = metadata.get("name")
            if not name or not _SKILL_NAME_RE.match(str(name)):
                continue
            with self._state_lock:
                already_loaded = name in self.loaded_skills
            if already_loaded:
                continue
            try:
                with self._get_skill_lock(name):
                    self.load(name)
            except ValueError:
                logger.warning("Skipping invalid skill %r.", name)

    def unload(self, skill_name: str) -> None:
        """Remove a skill from the loaded set (does not delete files)."""
        self._resolve_skill_dir(skill_name)
        with self._state_lock:
            entry = self.loaded_skills.pop(skill_name, None)
            if entry is not None:
                module = entry.get("module")
                if module is not None:
                    mod_name = getattr(module, "__name__", "")
                    if sys.modules.get(mod_name) is module:
                        sys.modules.pop(mod_name, None)
        if entry is not None:
            logger.info("Unloaded skill %r.", skill_name)
        else:
            logger.warning("unload: skill %r was not loaded.", skill_name)

    # ------------------------------------------------------------------
    # Schema / introspection
    # ------------------------------------------------------------------

    def get_tools_schema(self) -> list[dict[str, Any]]:
        """Return the OpenAI function-calling schema for all loaded skills."""
        with self._state_lock:
            entries = list(self.loaded_skills.values())
        schemas: list[dict[str, Any]] = []
        for entry in entries:
            metadata = entry["metadata"]
            for func_def in metadata.get("functions", []) or []:
                if not isinstance(func_def, dict):
                    continue
                func_name = func_def.get("name")
                if not isinstance(func_name, str) or not func_name:
                    # load() already logged the offending skill entry once.
                    continue
                schemas.append(
                    {
                        "type": "function",
                        "function": {
                            "name": func_name,
                            "description": func_def.get("description", ""),
                            "parameters": func_def.get(
                                "parameters",
                                {"type": "object", "properties": {}},
                            ),
                        },
                    }
                )
        return schemas

    def get_skill_info(self, skill_name: str) -> dict[str, Any]:
        """Return metadata for *skill_name* after validating path boundaries."""
        skill_dir = self._resolve_skill_dir(skill_name)
        with self._state_lock:
            entry = self.loaded_skills.get(skill_name)
            if entry is not None:
                return dict(entry["metadata"])
        manifest = skill_dir / "skill.json"
        if not manifest.is_file():
            return {}
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            logger.exception("Could not read skill info for %r.", skill_name)
            return {}

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    @staticmethod
    def _declared_params(entry: dict[str, Any], function_name: str) -> Optional[set[str]]:
        metadata = entry.get("metadata") or {}
        for func_def in metadata.get("functions", []) or []:
            if not isinstance(func_def, dict):
                continue
            if func_def.get("name") == function_name:
                params = func_def.get("parameters")
                if isinstance(params, dict):
                    props = params.get("properties")
                    if isinstance(props, dict):
                        return set(props.keys())
                return None
        return None

    async def execute(
        self,
        skill_name: str,
        function_name: str,
        args: dict[str, Any] | None = None,
    ) -> Any:
        """Invoke *function_name* on skill *skill_name* with schema-filtered *args*."""
        self._resolve_skill_dir(skill_name)
        if args is not None and not isinstance(args, dict):
            raise ValueError("Skill arguments must be a JSON object.")

        with self._state_lock:
            entry = self.loaded_skills.get(skill_name)
            if entry is None:
                raise KeyError(f"Skill {skill_name!r} is not loaded.")
            func = entry["functions"].get(function_name)
            if func is None:
                raise KeyError(
                    f"Skill {skill_name!r} does not expose function {function_name!r}."
                )
            allowed_params = self._declared_params(entry, function_name)

        raw_kwargs = args or {}
        kwargs = (
            {k: v for k, v in raw_kwargs.items() if k in allowed_params}
            if allowed_params is not None
            else dict(raw_kwargs)
        )
        logger.info(
            "Executing skill %r / function %r",
            skill_name,
            function_name,
        )
        return await func(**kwargs)

    async def execute_tool_call(
        self,
        function_name: str,
        raw_args: str | dict[str, Any],
        *,
        timeout: float = 60.0,
        max_output_chars: int = 16_000,
    ) -> Optional[str]:
        """Resolve *function_name* across loaded skills and execute with bounds."""
        with self._state_lock:
            items = list(self.loaded_skills.items())
        for skill_name, skill_info in items:
            if function_name not in skill_info.get("functions", {}):
                continue
            if isinstance(raw_args, dict):
                parsed_args: Any = raw_args
            else:
                try:
                    parsed_args = json.loads(raw_args or "{}")
                except json.JSONDecodeError:
                    parsed_args = None
            if not isinstance(parsed_args, dict):
                logger.warning(
                    "Skill tool received invalid JSON arguments | skill=%s function=%s",
                    sanitize_log_value(skill_name, 64),
                    sanitize_log_value(function_name, 64),
                )
                return json.dumps({"error": "Tool arguments must be a JSON object."})

            t0 = time.perf_counter()
            ok = False
            try:
                result = await asyncio.wait_for(
                    self.execute(skill_name, function_name, parsed_args),
                    timeout=timeout,
                )
                ok = not (
                    isinstance(result, dict)
                    and (bool(result.get("error")) or result.get("success") is False)
                )
                serialized = json.dumps(result, default=str)
                if len(serialized) > max_output_chars:
                    serialized = serialized[:max_output_chars] + "... [truncated]"
                return serialized
            except (asyncio.TimeoutError, TimeoutError):
                logger.warning(
                    "Skill tool timed out | skill=%s function=%s timeout=%.1fs",
                    sanitize_log_value(skill_name, 64),
                    sanitize_log_value(function_name, 64),
                    timeout,
                )
                return json.dumps({"error": f"Skill function {function_name} timed out."})
            except Exception as exc:
                logger.exception(
                    "Skill tool raised an exception | skill=%r function=%r",
                    skill_name,
                    function_name,
                )
                return json.dumps({"error": str(exc)})
            finally:
                logger.info(
                    "Skill tool finished | skill=%s function=%s elapsed=%.3fs ok=%s",
                    sanitize_log_value(skill_name, 64),
                    sanitize_log_value(function_name, 64),
                    time.perf_counter() - t0,
                    ok,
                )
        return None

    # ------------------------------------------------------------------
    # Creation / deletion
    # ------------------------------------------------------------------

    async def create_skill(
        self,
        name: str,
        description: str,
        code: str,
        functions_schema: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Create or update a skill on disk without blocking the event loop."""
        cancelled = threading.Event()
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    self._create_skill_sync,
                    name,
                    description,
                    code,
                    functions_schema,
                    cancelled,
                ),
                timeout=SKILL_IMPORT_TIMEOUT_SECONDS,
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            cancelled.set()
            logger.warning(
                "Skill creation timed out during import | skill=%s timeout=%.1fs",
                sanitize_log_value(name, 64),
                SKILL_IMPORT_TIMEOUT_SECONDS,
            )
            raise ValueError(f"Skill {name!r} timed out while loading.") from exc

    def _create_skill_sync(
        self,
        name: str,
        description: str,
        code: str,
        functions_schema: list[dict[str, Any]],
        cancelled: Optional[threading.Event] = None,
    ) -> dict[str, Any]:
        """Create or update a skill on disk and load it atomically (rolling back on failure)."""
        skill_dir = self._resolve_skill_dir(name)
        safe_name = skill_dir.name
        reserved = self._reserved_builtin_tools()
        for func_def in functions_schema or []:
            fname = func_def.get("name") if isinstance(func_def, dict) else None
            if isinstance(fname, str) and fname and fname in reserved:
                logger.warning(
                    "Skill creation blocked: function %r conflicts with a built-in tool | skill=%s",
                    sanitize_log_value(fname, 64),
                    sanitize_log_value(safe_name, 64),
                )
                raise ValueError(
                    f"Skill function name {fname!r} conflicts with a built-in tool."
                )

        with self._get_skill_lock(safe_name):
            if cancelled is not None and cancelled.is_set():
                raise ValueError(f"Skill {safe_name!r} timed out while loading.")
            existed = skill_dir.exists()
            with self._state_lock:
                was_loaded = safe_name in self.loaded_skills
            manifest_path = skill_dir / "skill.json"
            handler_path = skill_dir / "handler.py"
            prev_manifest = manifest_path.read_bytes() if manifest_path.is_file() else None
            prev_handler = handler_path.read_bytes() if handler_path.is_file() else None

            skill_dir.mkdir(parents=True, exist_ok=True)

            metadata = {
                "name": safe_name,
                "description": description,
                "version": "1.0.0",
                "author": "ai-companion",
                "functions": functions_schema,
                "triggers": [],
                "requirements": [],
            }

            try:
                manifest_path.write_text(
                    json.dumps(metadata, indent=2), encoding="utf-8"
                )
                handler_path.write_text(code, encoding="utf-8")

                if was_loaded:
                    self.unload(safe_name)

                load_params = inspect.signature(self.load).parameters
                load_ok = (
                    self.load(safe_name, cancelled=cancelled)
                    if "cancelled" in load_params
                    else self.load(safe_name)
                )
                if not load_ok:
                    if cancelled is not None and cancelled.is_set():
                        raise ValueError(f"Skill {safe_name!r} timed out while loading.")
                    raise ValueError(f"Skill {safe_name!r} failed to load.")

                if cancelled is not None and cancelled.is_set():
                    self.unload(safe_name)
                    raise ValueError(f"Skill {safe_name!r} timed out while loading.")
            except Exception as exc:
                with self._state_lock:
                    currently_loaded = safe_name in self.loaded_skills
                if currently_loaded:
                    self.unload(safe_name)
                if not existed:
                    shutil.rmtree(skill_dir, ignore_errors=True)
                else:
                    if prev_manifest is not None:
                        manifest_path.write_bytes(prev_manifest)
                    else:
                        manifest_path.unlink(missing_ok=True)
                    if prev_handler is not None:
                        handler_path.write_bytes(prev_handler)
                    else:
                        handler_path.unlink(missing_ok=True)
                    if was_loaded:
                        self.load(safe_name)
                if isinstance(exc, ValueError):
                    raise
                raise ValueError(f"Failed to create skill {safe_name!r}.") from exc

            logger.info("Created skill %r at %s.", safe_name, skill_dir)
            return metadata

    def delete_skill(
        self,
        skill_name: str,
        *,
        lock_timeout: Optional[float] = None,
    ) -> bool:
        """Delete a skill's directory and unload it from memory."""
        skill_dir = self._resolve_skill_dir(skill_name)
        safe_name = skill_dir.name
        skill_lock = self._get_skill_lock(safe_name)

        if lock_timeout is None:
            acquired = skill_lock.acquire()
        else:
            acquired = skill_lock.acquire(timeout=lock_timeout)
        if not acquired:
            raise TimeoutError(f"Skill {safe_name!r} is currently busy.")

        try:
            with self._state_lock:
                is_loaded = safe_name in self.loaded_skills
            if is_loaded:
                self.unload(safe_name)

            if not skill_dir.is_dir():
                logger.warning("delete_skill: %r does not exist.", skill_name)
                return False

            try:
                shutil.rmtree(skill_dir)
                logger.info("Deleted skill %r.", skill_name)
                return True
            except OSError as exc:
                logger.error("Could not delete skill %r: %s", skill_name, exc)
                return False
        finally:
            skill_lock.release()
