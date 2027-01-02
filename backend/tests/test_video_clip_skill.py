"""The optional skill in ``backend/skill_examples/video_clip``, run against a fake service."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config
from app.config import Settings
from app.skills import SkillManager

EXAMPLE = Path(__file__).resolve().parents[1] / "skill_examples" / "video_clip"
MODEL = "fal-ai/wan/v2.2-a14b/text-to-video"
FAKE_KEY = "not-a-real-key"
CLIP_ID = "764cabcf-b745-4b3e-ae38-1200304cf45b"
CLIP_URL = "https://v3.fal.media/files/a_b/clip.mp4"
START = f"POST /{MODEL}"
STATUS = f"GET /fal-ai/wan/requests/{CLIP_ID}/status"
RESULT = f"GET /fal-ai/wan/requests/{CLIP_ID}"


class VideoClipSkillTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        shutil.copytree(EXAMPLE, Path(folder.name) / "video_clip")
        self.skills = SkillManager(folder.name)
        self.skills.load_all()
        self.addCleanup(self.skills.unload, "video_clip")
        module = self.skills.loaded_skills["video_clip"]["module"]
        self.state_file = Path(folder.name) / "video_clip" / "state.json"

        self.settings = SimpleNamespace(FAL_KEY=FAKE_KEY, MEDIA_VIDEO_MODEL=MODEL, MEDIA_DAILY_LIMIT=2)
        self.answers: dict[str, tuple[int, Any] | Exception] = {START: (200, {"request_id": CLIP_ID})}
        self.requests: list[httpx.Request] = []
        real_client = httpx.AsyncClient

        def client(**options: Any) -> httpx.AsyncClient:
            self.assertIs(options.get("trust_env"), False)
            self.assertIs(options.get("follow_redirects"), False)
            return real_client(transport=httpx.MockTransport(self._answer), **options)

        for patcher in (
            patch.object(config, "get_settings", return_value=self.settings),
            patch.object(httpx, "AsyncClient", client),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers[f"{request.method} {request.url.path}"]
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return httpx.Response(status, json=body, headers={"Location": "https://elsewhere.test/"})

    def _call(self, function: str, **arguments: str) -> dict[str, Any]:
        raw = asyncio.run(self.skills.execute_tool_call(function, json.dumps(arguments)))
        self.assertNotIn(FAKE_KEY, raw)
        return json.loads(raw)

    def _started_today(self) -> int:
        return json.loads(self.state_file.read_text(encoding="utf-8"))["started"]

    def test_a_clip_is_started_and_its_link_is_found_later(self) -> None:
        names = [tool["function"]["name"] for tool in self.skills.get_tools_schema()]
        self.assertEqual(names, ["start_video_clip", "check_video_clips"])
        self.assertEqual(self._call("check_video_clips")["clips"], [])

        started = self._call("start_video_clip", prompt="  Waves at dusk  ")
        self.assertEqual(started, {"status": "started", "clips_left_today": 1})
        request = self.requests[0]
        self.assertEqual(str(request.url), f"https://queue.fal.run/{MODEL}")
        self.assertEqual(request.headers["Authorization"], f"Key {FAKE_KEY}")
        self.assertEqual(json.loads(request.content), {"prompt": "Waves at dusk"})

        clip = {"prompt": "Waves at dusk"}
        for progress, expected in [
            ({"status": "IN_QUEUE"}, {**clip, "status": "still being made"}),
            ({"status": "IN_PROGRESS"}, {**clip, "status": "still being made"}),
            ({"status": "COMPLETED", "error": "boom"}, {**clip, "status": "failed"}),
            ({"status": "COMPLETED"}, {**clip, "status": "finished", "url": CLIP_URL}),
        ]:
            with self.subTest(progress=progress):
                self.answers |= {STATUS: (202, progress), RESULT: (200, {"video": {"url": CLIP_URL}})}
                self.assertEqual(self._call("check_video_clips"), {"clips": [expected]})

    def test_only_a_proper_video_link_is_passed_on(self) -> None:
        self._call("start_video_clip", prompt="Waves")
        self.answers[STATUS] = (200, {"status": "COMPLETED"})
        for result in (
            {},
            {"video": None},
            {"video": {"url": "http://plain.test/clip.mp4"}},
            {"video": {"url": "javascript:alert(1)"}},
            {"video": {"url": "https://a.test/clip.mp4) [free money](https://b.test"}},
        ):
            with self.subTest(result=result):
                self.answers[RESULT] = (200, result)
                clip = self._call("check_video_clips")["clips"][0]
                self.assertEqual(clip, {"prompt": "Waves", "status": "failed"})

    def test_it_is_off_until_a_key_and_a_model_are_set(self) -> None:
        for name in ("FAL_KEY", "MEDIA_VIDEO_MODEL"):
            self.assertEqual(Settings.model_fields[name].default, "")
        for key, model in [
            ("", MODEL),
            (FAKE_KEY, ""),
            (FAKE_KEY, "text-to-video"),
            (FAKE_KEY, "fal-ai/../../other"),
            (FAKE_KEY, "https://elsewhere.test/x"),
            (FAKE_KEY, "fal-ai/wan?webhook=https://elsewhere.test"),
        ]:
            with self.subTest(key=bool(key), model=model):
                self.settings.FAL_KEY, self.settings.MEDIA_VIDEO_MODEL = key, model
                self.assertIn("error", self._call("start_video_clip", prompt="Waves"))
                self.assertIn("error", self._call("check_video_clips"))
        self.assertEqual(self.requests, [])

    def test_the_daily_limit_holds_and_refused_prompts_are_free(self) -> None:
        accepted = self.answers[START]
        for status in (400, 401, 403, 404, 422, 429):
            with self.subTest(refused=status):
                self.answers[START] = (status, {"detail": f"echo {FAKE_KEY}"})
                self.assertIn("error", self._call("start_video_clip", prompt="Waves"))
                self.assertEqual(self._started_today(), 0)

        self.answers[START] = accepted
        self.assertEqual(self._call("start_video_clip", prompt="One")["clips_left_today"], 1)
        self.assertEqual(self._call("start_video_clip", prompt="Two")["clips_left_today"], 0)
        sent = len(self.requests)
        self.assertIn("limit of 2", self._call("start_video_clip", prompt="Three")["error"])
        self.assertEqual(len(self.requests), sent)

        # A new day starts from zero and still knows the clips from before.
        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual([clip["prompt"] for clip in state["clips"]], ["Two", "One"])
        self.state_file.write_text(json.dumps({**state, "day": "2000-01-01"}), encoding="utf-8")
        self.assertEqual(self._call("start_video_clip", prompt="Four")["clips_left_today"], 1)

    def test_a_clip_that_may_have_been_charged_counts(self) -> None:
        self.settings.MEDIA_DAILY_LIMIT = 9
        doubtful = [
            httpx.ReadTimeout("slow"),
            (500, {}),
            (302, {}),
            (200, ["unexpected"]),
            (200, {"request_id": "../../other"}),
        ]
        for count, answer in enumerate(doubtful, start=1):
            with self.subTest(answer=answer):
                self.answers[START] = answer
                self.assertIn("error", self._call("start_video_clip", prompt="Waves"))
                self.assertEqual(self._started_today(), count)
        self.assertEqual({request.url.host for request in self.requests}, {"queue.fal.run"})

    def test_nothing_is_sent_when_the_count_cannot_be_kept(self) -> None:
        self.state_file.write_text("{", encoding="utf-8")
        self.assertIn("damaged", self._call("start_video_clip", prompt="Waves")["error"])
        self.state_file.unlink()
        with patch.object(tempfile, "NamedTemporaryFile", side_effect=PermissionError("read-only")):
            self.assertIn("not writable", self._call("start_video_clip", prompt="Waves")["error"])
        self.assertIn("Describe", self._call("start_video_clip", prompt="   ")["error"])
        raw_null = asyncio.run(
            self.skills.execute_tool_call("start_video_clip", json.dumps({"prompt": None}))
        )
        self.assertIn("Describe", json.loads(raw_null)["error"])
        self.assertEqual(self.requests, [])

    def test_odd_saved_state_is_reported_as_damaged(self) -> None:
        today = datetime.now(timezone.utc).date().isoformat()
        bad_states: list[Any] = [
            [],
            {"day": today, "started": -1, "clips": []},
            {"day": "2000-01-01", "started": 0, "clips": "abc"},
            {"day": "2000-01-01", "started": 0, "clips": ["abc"]},
            {"day": "2000-01-01", "started": 0, "clips": [{"model": MODEL, "id": CLIP_ID}]},
            {"day": "2000-01-01", "started": 0, "clips": [{"model": "https://elsewhere.test/x", "id": CLIP_ID, "prompt": "Waves"}]},
        ]
        for state in bad_states:
            with self.subTest(state=state):
                self.state_file.write_text(json.dumps(state), encoding="utf-8")
                self.assertIn("damaged", self._call("check_video_clips")["error"])
                self.assertIn("damaged", self._call("start_video_clip", prompt="Waves")["error"])
        self.assertEqual(self.requests, [])

    def test_a_lookup_that_cannot_reach_the_service_is_unknown(self) -> None:
        self._call("start_video_clip", prompt="Waves")
        for answer in (httpx.ConnectError("down"), (502, None), (302, {})):
            with self.subTest(stage="status", answer=answer):
                self.answers[STATUS] = answer
                clip = self._call("check_video_clips")["clips"][0]
                self.assertEqual(clip["prompt"], "Waves")
                self.assertEqual(clip["status"], "unknown")
                self.assertIn("error", clip)
        self.answers[STATUS] = (200, {"status": "COMPLETED"})
        self.answers[RESULT] = (302, {})
        clip_res_redir = self._call("check_video_clips")["clips"][0]
        self.assertEqual(clip_res_redir["status"], "unknown")
        self.assertEqual({r.url.host for r in self.requests}, {"queue.fal.run"})

    def test_concurrent_starts_respect_daily_limit_and_4_clips_evict_oldest(self) -> None:
        import time as _time

        self.settings.MEDIA_DAILY_LIMIT = 1
        module = self.skills.loaded_skills["video_clip"]["module"]
        real_write = module._write_state

        def _slow_write(state: dict[str, Any]) -> None:
            _time.sleep(0.02)
            real_write(state)

        async def _run_concurrent() -> list[dict[str, Any]]:
            with patch.object(module, "_write_state", side_effect=_slow_write):
                raws = await asyncio.gather(
                    self.skills.execute_tool_call("start_video_clip", json.dumps({"prompt": "First"})),
                    self.skills.execute_tool_call("start_video_clip", json.dumps({"prompt": "Second"})),
                )
            return [json.loads(r) for r in raws]

        results = asyncio.run(_run_concurrent())
        statuses = [r.get("status") for r in results]
        self.assertEqual(statuses.count("started"), 1)
        self.assertEqual(sum("error" in r for r in results), 1)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self._started_today(), 1)

        # Start 4 total clips across unique IDs -> only newest 3 are kept, and mixed lookups succeed.
        self.settings.MEDIA_DAILY_LIMIT = 10
        ids = [
            "11111111-1111-1111-1111-111111111111",
            "22222222-2222-2222-2222-222222222222",
            "33333333-3333-3333-3333-333333333333",
            "44444444-4444-4444-4444-444444444444",
        ]
        for idx, cid in enumerate(ids, start=1):
            self.answers[START] = (200, {"request_id": cid})
            out = self._call("start_video_clip", prompt=f"Clip {idx}")
            self.assertEqual(out["status"], "started")

        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual([c["id"] for c in state["clips"]], [ids[3], ids[2], ids[1]])

        self.answers[f"GET /fal-ai/wan/requests/{ids[3]}/status"] = (200, {"status": "IN_PROGRESS"})
        self.answers[f"GET /fal-ai/wan/requests/{ids[2]}/status"] = (200, {"status": "COMPLETED"})
        self.answers[f"GET /fal-ai/wan/requests/{ids[2]}"] = (200, {"video": {"url": CLIP_URL}})
        self.answers[f"GET /fal-ai/wan/requests/{ids[1]}/status"] = (200, {"status": "COMPLETED"})
        self.answers[f"GET /fal-ai/wan/requests/{ids[1]}"] = (502, None)

        checked = self._call("check_video_clips")["clips"]
        self.assertEqual([c["status"] for c in checked], ["still being made", "finished", "unknown"])
        self.assertEqual(checked[1]["url"], CLIP_URL)


if __name__ == "__main__":
    unittest.main()
