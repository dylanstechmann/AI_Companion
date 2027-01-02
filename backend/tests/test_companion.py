"""Unit, migration, concurrency, and route tests for Companion Mode & affection."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
import types
from typing import get_args
import unittest
from unittest.mock import AsyncMock, Mock, patch

import aiosqlite

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import companion, config, database, llm, payments, schemas
from tests.helpers import AppRouteTestCase


def _fake_stream_chunk(text: str | None = None, finish_reason: str | None = None):
    delta = types.SimpleNamespace(content=text, tool_calls=None, reasoning_details=None)
    choice = types.SimpleNamespace(delta=delta, finish_reason=finish_reason)
    return types.SimpleNamespace(choices=[choice])


class _ProviderRefusal(Exception):
    """An OpenRouter refusal shaped like the SDK's ``APIStatusError``."""

    def __init__(self, message: str, status_code: int = 404) -> None:
        super().__init__(f"Error code: {status_code} - {{'error': {{'message': '{message}'}}}}")
        self.status_code = status_code


class _FakeLLMClient:
    """Minimal AsyncOpenAI stand-in that records requests, then streams text or raises."""

    def __init__(self, replies: list[str | list[str] | Exception]) -> None:
        self.replies = list(replies)
        self.requests: list[dict] = []
        self.chat = types.SimpleNamespace(
            completions=types.SimpleNamespace(create=self._create)
        )

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        reply = self.replies.pop(0) if self.replies else "Hello!"
        if isinstance(reply, Exception):
            raise reply
        chunks = reply if isinstance(reply, list) else ([reply] if reply else [])

        async def _gen():
            for chunk in chunks:
                if chunk:
                    yield _fake_stream_chunk(text=chunk)
            yield _fake_stream_chunk(finish_reason="stop")

        return _gen()

    async def close(self) -> None:
        return None


class CompanionScoringUnitTests(unittest.TestCase):
    def test_level_thresholds_and_clamping(self):
        expected = [
            (-5, 1, "Acquaintance", 20),
            (0, 1, "Acquaintance", 20),
            (19, 1, "Acquaintance", 20),
            (20, 2, "Friendly", 40),
            (39, 2, "Friendly", 40),
            (40, 3, "Warm", 60),
            (59, 3, "Warm", 60),
            (60, 4, "Close", 80),
            (79, 4, "Close", 80),
            (80, 5, "Devoted", None),
            (100, 5, "Devoted", None),
            (150, 5, "Devoted", None),
        ]
        for score, level, label, next_score in expected:
            with self.subTest(score=score):
                tier = companion.affection_level_info(score)
                self.assertEqual(tier.level, level)
                self.assertEqual(tier.label, label)
                self.assertEqual(tier.next_level_score, next_score)

    def test_warm_neutral_spam_hostile_and_negation_scoring(self):
        base_time = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)

        # Short spam without warm cues gives 0 delta.
        spam = companion.score_interaction(".", current_score=10, now=base_time)
        self.assertEqual(spam["delta"], 0)
        self.assertEqual(spam["affection_score"], 10)

        # Short heart cue still counts as warm.
        heart = companion.score_interaction("<3", current_score=10, now=base_time)
        self.assertGreater(heart["delta"], 0)

        # Neutral short message gives +1; warm thoughtful message gives more.
        neutral = companion.score_interaction("Hello there", current_score=10, now=base_time)
        self.assertEqual(neutral["delta"], 1)

        warm = companion.score_interaction(
            "Thank you so much for always being wonderful and kind to talk to every single day!",
            current_score=10,
            now=base_time,
        )
        self.assertGreaterEqual(warm["delta"], 3)
        self.assertLessEqual(warm["delta"], companion.MAX_TURN_DELTA)

        # Hostile message reduces score and can drop a level.
        rude = companion.score_interaction(
            "Shut up, you are useless and annoying.",
            current_score=21,
            now=base_time,
        )
        self.assertLess(rude["delta"], 0)
        self.assertEqual(rude["affection_level"], 1)
        self.assertTrue(rude["leveled_down"])

        # Crossing 19 -> 20 triggers leveled_up=True; 0 and 100 clamp actual_delta cleanly.
        promoted = companion.score_interaction("Hello there", current_score=19, now=base_time)
        self.assertEqual(promoted["affection_score"], 20)
        self.assertEqual(promoted["affection_level"], 2)
        self.assertTrue(promoted["leveled_up"])

        at_floor = companion.score_interaction("You are useless", current_score=0, now=base_time)
        self.assertEqual((at_floor["affection_score"], at_floor["delta"]), (0, 0))

        at_ceil = companion.score_interaction("Thank you so much <3", current_score=100, now=base_time)
        self.assertEqual((at_ceil["affection_score"], at_ceil["delta"]), (100, 0))

        # Negation prevents false hostility or cross-canceling unrelated warm words.
        not_hate = companion.score_interaction("I don't hate you at all.", current_score=10, now=base_time)
        self.assertGreater(not_hate["delta"], 0)

        unrelated_neg = companion.score_interaction(
            "I don't like Mondays, thanks for listening.",
            current_score=10,
            now=base_time,
        )
        self.assertEqual(unrelated_neg["delta"], 2)

        neg_warm = companion.score_interaction(
            "I do not love this idea.",
            current_score=10,
            now=base_time,
        )
        self.assertEqual(neg_warm["delta"], 1)

    def test_only_hostility_aimed_at_the_companion_lowers_affection(self):
        for message in (
            "My day was terrible and I feel worthless",
            "I feel so stupid today",
            "I hate Mondays",
            "My boss is an idiot",
            "The worst part of my week is over",
            "Terrible.",
            "I'll tell you a terrible joke",
            "I wish the pain would go away",
            "My ex wouldn't leave me alone",
            "Shut up and kiss me",
            "Go away with me this weekend",
            "You're not boring at all",
            "I don't think you're stupid",
            "I could never hate you",
            "You're terrible haha",
        ):
            with self.subTest(message=message):
                self.assertGreater(companion.score_interaction(message, current_score=30)["delta"], 0)

        for message in (
            "You're boring",
            "you\u2019re the worst",
            "You're such a pathetic idiot",
            "Are you stupid?",
            "I hate you",
            "You suck",
            "Go away",
            "Stupid bot",
            "Idiot!",
        ):
            with self.subTest(message=message):
                self.assertLess(companion.score_interaction(message, current_score=30)["delta"], 0)

        neutral = companion.score_interaction("What kind of music do you like?", current_score=30)
        self.assertEqual(neutral["delta"], 1)

    def test_daily_streak_progression_and_reset(self):
        day1 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
        first = companion.score_interaction("Hello!", current_score=0, now=day1)
        self.assertEqual(first["streak_days"], 1)
        self.assertEqual(first["delta"], 1)

        same_day = companion.score_interaction(
            "Still here",
            current_score=first["affection_score"],
            current_streak=first["streak_days"],
            last_interaction_at=first["last_interaction_at"],
            now=day1 + timedelta(hours=3),
        )
        self.assertEqual(same_day["streak_days"], 1)
        self.assertEqual(same_day["delta"], 1)

        next_day = companion.score_interaction(
            "Back again",
            current_score=same_day["affection_score"],
            current_streak=same_day["streak_days"],
            last_interaction_at=same_day["last_interaction_at"],
            now=day1 + timedelta(days=1),
        )
        self.assertEqual(next_day["streak_days"], 2)
        self.assertEqual(next_day["delta"], 2)  # +1 base +1 streak bonus

        after_gap = companion.score_interaction(
            "Missed a few days",
            current_score=next_day["affection_score"],
            current_streak=next_day["streak_days"],
            last_interaction_at=next_day["last_interaction_at"],
            now=day1 + timedelta(days=4),
        )
        self.assertEqual(after_gap["streak_days"], 1)
        self.assertEqual(after_gap["delta"], 1)

    def test_directive_reflects_level_and_streak(self):
        directive = companion.build_companion_directive(
            {"affection_score": 65, "streak_days": 4, "interaction_count": 12}
        )
        self.assertIn("4/5 (Close", directive)
        self.assertIn("65/100", directive)
        self.assertIn("4 day(s)", directive)
        self.assertIn("[emotion:warm]", directive)

    def test_expression_tag_filter_handles_split_chunks_aliases_and_preserves_normal_brackets(self):
        # Split across small deltas with aliases and reversed order.
        filt = companion.ExpressionTagFilter()
        chunks = ["[", "action", ":twirl, ", "mood:affec", "tionate]", " ", "Good to see you!"]
        visible = []
        found = []
        for ch in chunks:
            out, expr = filt.feed(ch)
            if out:
                visible.append(out)
            if expr:
                found.append(expr)
        tail, expr = filt.flush()
        if tail:
            visible.append(tail)
        if expr:
            found.append(expr)
        self.assertEqual("".join(visible), "Good to see you!")
        self.assertEqual(found, [("warm", "spin")])

        # Non-tag bracket prefixes must pass through completely intact.
        for sample in (
            "[1] First citation",
            "[Note] Keep this literal",
            "[OpenRouter](https://openrouter.ai) docs",
            "[unclosed bracket text",
        ):
            with self.subTest(sample=sample):
                f = companion.ExpressionTagFilter()
                out_parts = []
                exprs = []
                for piece in (sample[:5], sample[5:12], sample[12:]):
                    o, e = f.feed(piece)
                    if o:
                        out_parts.append(o)
                    if e:
                        exprs.append(e)
                t, e = f.flush()
                if t:
                    out_parts.append(t)
                if e:
                    exprs.append(e)
                self.assertEqual("".join(out_parts), sample)
                self.assertEqual(exprs, [])

        # Narration and code are the model's own words, so they are never removed.
        for sample in ("[Action: she leans closer] Hi", "**Hi** and `x[0]` and *you*"):
            with self.subTest(sample=sample):
                self.assertEqual(self._filter([sample]), (sample, []))

        # Tag-only reply yields empty visible text.
        empty_filt = companion.ExpressionTagFilter()
        o, e1 = empty_filt.feed("[emotion:warm]   ")
        t, e2 = empty_filt.flush()
        self.assertEqual((o + t).strip(), "")
        self.assertEqual(e1 or e2, ("warm", None))


    @staticmethod
    def _filter(chunks: list[str]) -> tuple[str, list[tuple[str, str | None]]]:
        """Run *chunks* through a fresh filter and return the visible text and expressions."""
        tag_filter = companion.ExpressionTagFilter()
        steps = [tag_filter.feed(chunk) for chunk in chunks] + [tag_filter.flush()]
        return "".join(text for text, _ in steps), [expr for _, expr in steps if expr]

    def test_expression_tags_never_reach_the_visible_reply(self):
        cases = {
            "\n[emotion:warm] Hi": ("Hi", ("warm", None)),
            "[emotion:warm]\n\nHi": ("Hi", ("warm", None)),
            "**[emotion:happy]** Hi": ("Hi", ("happy", None)),
            "**[emotion:happy] Hi!**": ("**Hi!**", ("happy", None)),
            "[emotion:happy; action:wave] Hi": ("Hi", ("happy", "wave")),
            "[emotion:happy action:wave] Hi": ("Hi", ("happy", "wave")),
            "[Emotion = Happy] Hi": ("Hi", ("happy", None)),
            "[mood: playful and teasing] Hi": ("Hi", ("playful", None)),
            "[emotion:warm] [action:wave] Hi": ("Hi", ("warm", "wave")),
            "[action:wave] Hi": ("Hi", ("neutral", "wave")),
            "[emotion:happy, action:juggle] Hi": ("Hi", ("happy", None)),
            "[emotion:bewildered] Hi": ("Hi", None),
            "[emotion:warm] Hi.\n\n[emotion:playful, action:spin] Bye.": ("Hi.\n\nBye.", ("playful", "spin")),
            "Hi. [emotion:warm]": ("Hi. ", ("warm", None)),
            "Hello.[emotion:warm] How are you?": ("Hello. How are you?", ("warm", None)),
            "Wait[emotion:playful] there": ("Wait there", ("playful", None)),
            "*emphasis*[emotion:warm] next": ("*emphasis* next", ("warm", None)),
            "Hi.[emotion:warm] [action:wave] There": ("Hi. There", ("warm", "wave")),
            "[emotion: playful and very affectionate today, mood: warm and gentle, action:wave] Hi!": (
                "Hi!",
                ("warm", "wave"),
            ),
        }
        for reply, (visible, last_expression) in cases.items():
            for size in (1, 3, 7, len(reply)):
                with self.subTest(reply=reply, size=size):
                    text, found = self._filter([reply[i : i + size] for i in range(0, len(reply), size)])
                    self.assertEqual(text, visible)
                    self.assertEqual(found[-1] if found else None, last_expression)

    def test_expression_names_match_across_backend_api_and_frontend(self):
        fields = schemas.ChatEmotionEvent.model_fields
        action_literal = next(arg for arg in get_args(fields["action"].annotation) if arg is not type(None))
        self.assertEqual(get_args(fields["emotion"].annotation), companion.ALLOWED_EMOTIONS)
        self.assertEqual(get_args(action_literal), companion.ALLOWED_ACTIONS)

        source = (
            Path(__file__).resolve().parents[2] / "frontend" / "src" / "utils" / "companion.js"
        ).read_text(encoding="utf-8")
        for name, expected in (
            ("ALLOWED_EMOTIONS", companion.ALLOWED_EMOTIONS),
            ("ALLOWED_ACTIONS", companion.ALLOWED_ACTIONS),
        ):
            block = re.search(rf"{name} = Object\.freeze\(\[(.*?)\]\)", source, re.DOTALL)
            self.assertIsNotNone(block)
            self.assertEqual(tuple(re.findall(r"'([a-z]+)'", block.group(1))), expected)

    def test_model_override_is_billed_by_its_own_name(self):
        flash, standard = "chat_message_flash", "chat_message_gpt4"
        for model, tier in (
            ("~x-ai/grok-latest", standard),
            ("openai/gpt-5.5-pro", standard),
            ("google/gemini-3-pro", standard),
            ("google/gemini-3.8-flash", flash),
            ("openai/gpt-4o-mini", flash),
            ("openai/gpt-4.1-mini", flash),
            ("openai/gpt-4.1-nano", flash),
            ("openai/gpt-5.4-mini", flash),
            ("thedrummer/cydonia-24b-v4.1", flash),
            ("meta/some-large-model:free", flash),
            ("meta/llama-4-405b", standard),
            ("google/gemini-2.5-flash:online", standard),
            ("meta-llama/llama-3.1-8b-instruct:online", standard),
            ("openai/o3-mini", standard),
            ("openai/o3-mini-high", standard),
        ):
            with self.subTest(model=model):
                self.assertEqual(payments.classify_chat_action(model, is_override=True), tier)
        # Server default model classification bills flagships and surcharges as standard.
        self.assertEqual(payments.classify_chat_action("openai/gpt-4o"), standard)
        self.assertEqual(payments.classify_chat_action("openai/gpt-4o-mini"), flash)
        self.assertEqual(payments.classify_chat_action("openai/gpt-4o-mini-search-preview", is_override=True), standard)
        self.assertEqual(payments.classify_chat_action("openai/gpt-5"), standard)
        self.assertEqual(payments.classify_chat_action("google/gemini-2.5-pro"), standard)
        self.assertEqual(payments.classify_chat_action("some/other-model"), flash)

    def test_expression_tag_filter_resists_redos_and_4plus_wrappers(self):
        import time as _time

        # Adversarial unclosed AND closed (<=160 char) bracket payloads must run in linear time (< 0.1s).
        for payload in (
            "[" + "emotion: a   " * 18 + "!",
            "[" + "emotion: a / " * 18 + "!",
            "[" + "emotion: a   " * 10 + "!]",
            "[" + "emotion: a / " * 10 + "!]",
            "[emotion: " + "a " * 60 + "!]",
        ):
            filt = companion.ExpressionTagFilter()
            t0 = _time.perf_counter()
            vis, _ = filt.feed(payload)
            tail, _ = filt.flush()
            elapsed = _time.perf_counter() - t0
            self.assertLess(elapsed, 0.1)
            self.assertEqual(vis + tail, payload)

        # 4+ markdown wrappers immediately after a tag must not leak the raw tag.
        for chunks, expected_text in (
            (["**[emotion:warm]****Hello**"], "**Hello**"),
            (["**[em", "otion:warm]**", "**Hello**"], "**Hello**"),
            (["[emotion:warm]****"], "****"),
        ):
            filt = companion.ExpressionTagFilter()
            out = ""
            exprs = []
            for ch in chunks:
                v, e = filt.feed(ch)
                out += v
                if e:
                    exprs.append(e)
            v, e = filt.flush()
            out += v
            if e:
                exprs.append(e)
            self.assertEqual(out, expected_text)
            self.assertIn(("warm", None), exprs)


class CompanionModeRouteTests(AppRouteTestCase):
    def make_settings(self, temp_dir: Path) -> config.Settings:
        return config.Settings(
            _env_file=None,
            APP_ENV="development",
            APP_BASE_URL="https://app.example.test",
            JWT_SECRET=self.TEST_SECRET,
            ALLOW_REGISTRATION=False,
            ALLOW_DEMO_LOGIN=False,
            OPENROUTER_API_KEY="test-openrouter-key",
            DATABASE_PATH=str(temp_dir / "companion.sqlite3"),
            DATA_DIR=str(temp_dir / "data"),
            CORS_ORIGINS="http://localhost:3000",
        )

    def setUp(self) -> None:
        super().setUp()
        asyncio.run(database.seed_defaults())

    def _make_llm_service(self, replies: list[str]):
        fake_client = _FakeLLMClient(replies)
        fake_openai = types.SimpleNamespace(AsyncOpenAI=lambda **kwargs: fake_client)
        memory = Mock(recall=AsyncMock(return_value=[]), store=AsyncMock())
        with patch.dict(sys.modules, {"openai": fake_openai}):
            service = llm.LLMService(memory=memory)
        return service, fake_client

    @staticmethod
    def _parse_sse(body: str) -> list[dict | str]:
        events: list[dict | str] = []
        for line in body.splitlines():
            if not line.startswith("data: "):
                continue
            payload = line[6:]
            if payload == "[DONE]":
                events.append("[DONE]")
            else:
                events.append(json.loads(payload))
        return events

    def test_opt_in_default_and_toggle_preserves_progress(self):
        tokens = self.register_and_fund()
        headers = self.headers(tokens)
        user_id = tokens["user"]["id"]

        chars = self.client.get("/api/characters", headers=headers).json()
        self.assertTrue(chars)
        for char in chars:
            self.assertFalse(char["companion_mode"])
            self.assertEqual(char["relationship"]["affection_level"], 1)
            self.assertEqual(char["relationship"]["affection_score"], 0)

        # Create a character with companion_mode explicitly enabled.
        created = self.client.post(
            "/api/characters",
            headers=headers,
            json={
                "name": "Nova",
                "description": "Warm conversational companion",
                "system_prompt": "You are Nova, a warm companion.",
                "companion_mode": True,
            },
        )
        self.assertEqual(created.status_code, 201)
        char_id = created.json()["id"]
        self.assertTrue(created.json()["companion_mode"])

        # Advance affection, toggle companion_mode off then on, and confirm progress stays.
        asyncio.run(database.record_companion_interaction(char_id, user_id, "Thank you, you are amazing!"))
        turned_off = self.client.put(
            f"/api/characters/{char_id}",
            headers=headers,
            json={"companion_mode": False},
        )
        self.assertEqual(turned_off.status_code, 200)
        self.assertFalse(turned_off.json()["companion_mode"])
        self.assertGreater(turned_off.json()["relationship"]["affection_score"], 0)

        turned_on = self.client.put(
            f"/api/characters/{char_id}",
            headers=headers,
            json={"companion_mode": True},
        )
        self.assertEqual(turned_on.status_code, 200)
        self.assertTrue(turned_on.json()["companion_mode"])
        self.assertEqual(
            turned_on.json()["relationship"]["affection_score"],
            turned_off.json()["relationship"]["affection_score"],
        )

    def test_chat_sse_updates_affection_only_when_companion_mode_is_on_and_reply_nonempty(self):
        tokens = self.register_and_fund(credits=50.0)
        headers = self.headers(tokens)
        user_id = tokens["user"]["id"]

        # 1) Non-companion character: no companion directive, no affection event, score stays 0.
        service, fake_client = self._make_llm_service(["Regular reply."])
        with patch.object(self.main, "llm_service", service):
            res = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": "Thank you so much, you are awesome!"},
            )
        self.assertEqual(res.status_code, 200)
        events = self._parse_sse(res.text)
        self.assertFalse(any(isinstance(e, dict) and e.get("type") == "chat_affection" for e in events))
        self.assertNotIn("Companion Mode", fake_client.requests[0]["messages"][0]["content"])
        self.assertEqual(
            asyncio.run(database.get_character_relationship(1, user_id))["affection_score"],
            0,
        )

        # 2) Enable companion mode on character 1 and chat twice.
        toggle = self.client.put("/api/characters/1", headers=headers, json={"companion_mode": True})
        self.assertEqual(toggle.status_code, 200)

        service2, fake_client2 = self._make_llm_service(["So glad to hear that!", "Always here."])
        with patch.object(self.main, "llm_service", service2):
            r1 = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": "Thanks, you are wonderful and kind!"},
            )
            r2 = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": "Glad to chat again!"},
            )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)

        ev1 = self._parse_sse(r1.text)
        aff1 = [e for e in ev1 if isinstance(e, dict) and e.get("type") == "chat_affection"]
        self.assertEqual(len(aff1), 1)
        self.assertEqual(aff1[0]["text"], "")
        self.assertEqual(aff1[0]["character_id"], 1)
        self.assertGreater(aff1[0]["delta"], 0)
        self.assertEqual(aff1[0]["interaction_count"], 1)
        self.assertEqual(ev1[-1], "[DONE]")

        # First system prompt has Companion Mode + non-clinical boundary; second sees updated score.
        sys1 = fake_client2.requests[0]["messages"][0]["content"]
        sys2 = fake_client2.requests[1]["messages"][0]["content"]
        self.assertIn("[Companion Mode — Relationship Context]", sys1)
        self.assertIn(llm.CRISIS_BOUNDARY_DIRECTIVE, sys1)
        self.assertIn("affection 0/100", sys1)
        self.assertIn(f"affection {aff1[0]['affection_score']}/100", sys2)
        self.assertNotIn("wonderful and kind", sys1)

        # 3) Blank reply must not change affection or emit chat_affection.
        before_blank = self.client.get("/api/characters/1/relationship", headers=headers).json()
        blank_service, _ = self._make_llm_service(["   "])
        with patch.object(self.main, "llm_service", blank_service):
            r_blank = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": "Thank you so much!"},
            )
        blank_events = self._parse_sse(r_blank.text)
        self.assertTrue(any(isinstance(e, dict) and "came back empty" in e.get("error", "") for e in blank_events))
        self.assertFalse(any(isinstance(e, dict) and e.get("type") == "chat_affection" for e in blank_events))
        after_blank = self.client.get("/api/characters/1/relationship", headers=headers).json()
        self.assertEqual(after_blank, before_blank)

    def test_relationship_is_isolated_per_account_and_resettable(self):
        alice = self.register_and_fund(email="alice@example.test")
        bob = self.register_and_fund(email="bob@example.test")
        alice_h = self.headers(alice)
        bob_h = self.headers(bob)

        asyncio.run(database.record_companion_interaction(1, alice["user"]["id"], "Thank you, you're wonderful!"))
        alice_rel = self.client.get("/api/characters/1/relationship", headers=alice_h).json()
        bob_rel = self.client.get("/api/characters/1/relationship", headers=bob_h).json()
        self.assertGreater(alice_rel["affection_score"], 0)
        self.assertEqual(bob_rel["affection_score"], 0)
        self.assertEqual(bob_rel["interaction_count"], 0)

        # Resetting Bob's relationship leaves Alice's untouched.
        self.assertEqual(self.client.delete("/api/characters/1/relationship", headers=bob_h).status_code, 200)
        self.assertEqual(
            self.client.get("/api/characters/1/relationship", headers=alice_h).json()["affection_score"],
            alice_rel["affection_score"],
        )

        # Resetting Alice's relationship returns Level 1 / 0.
        reset = self.client.delete("/api/characters/1/relationship", headers=alice_h)
        self.assertEqual(reset.status_code, 200)
        self.assertEqual(reset.json()["affection_score"], 0)
        self.assertEqual(reset.json()["affection_level"], 1)
        self.assertEqual(reset.json()["interaction_count"], 0)

        # Auth and 404 boundaries.
        self.assertEqual(self.client.get("/api/characters/1/relationship").status_code, 401)
        self.assertEqual(self.client.delete("/api/characters/1/relationship").status_code, 401)
        self.assertEqual(self.client.get("/api/characters/999/relationship", headers=alice_h).status_code, 404)
        self.assertEqual(self.client.delete("/api/characters/999/relationship", headers=alice_h).status_code, 404)

    def test_concurrent_companion_updates_do_not_lose_increments(self):
        tokens = self.register_and_fund()
        user_id = tokens["user"]["id"]

        async def _burst() -> dict:
            await asyncio.gather(
                *(
                    database.record_companion_interaction(1, user_id, f"hello number {i}")
                    for i in range(8)
                )
            )
            return await database.get_character_relationship(1, user_id)

        rel = asyncio.run(_burst())
        self.assertEqual(rel["interaction_count"], 8)
        self.assertEqual(rel["affection_score"], 8)

    def test_persona_fields_validation_and_round_trip(self):
        tokens = self.register_and_fund()
        headers = self.headers(tokens)

        created = self.client.post(
            "/api/characters",
            headers=headers,
            json={
                "name": "Mina",
                "description": "Playful voice companion",
                "system_prompt": "You are Mina.",
                "companion_mode": True,
                "voice_id": "nova",
                "model_override": "x-ai/grok-4",
                "greeting": "Hey! Ready to unwind?",
                "starter_prompts": ["How is your day?", "Tell me a story", ""],
            },
        )
        self.assertEqual(created.status_code, 201)
        data = created.json()
        self.assertEqual(data["voice_id"], "nova")
        self.assertEqual(data["model_override"], "x-ai/grok-4")
        self.assertEqual(data["greeting"], "Hey! Ready to unwind?")
        self.assertEqual(data["starter_prompts"], ["How is your day?", "Tell me a story"])

        # OpenRouter's "latest" aliases are valid, and a prompt is always a single line.
        edited = self.client.put(
            f"/api/characters/{data['id']}",
            headers=headers,
            json={"model_override": "~x-ai/grok-latest", "starter_prompts": ["Tell me\n a  story"]},
        )
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(edited.json()["model_override"], "~x-ai/grok-latest")
        self.assertEqual(edited.json()["starter_prompts"], ["Tell me a story"])

        # Every saved voice override must also be accepted by the TTS endpoint.
        self.assertEqual(len(schemas.TTSRequest(text="Hi", voice="v" * 128).voice), 128)

        # Clearing overrides works cleanly via PUT.
        cleared = self.client.put(
            f"/api/characters/{data['id']}",
            headers=headers,
            json={"voice_id": "", "model_override": "", "greeting": "", "starter_prompts": []},
        )
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()["voice_id"], "")
        self.assertEqual(cleared.json()["model_override"], "")
        self.assertEqual(cleared.json()["greeting"], "")
        self.assertEqual(cleared.json()["starter_prompts"], [])

        # Validation rejects bad model overrides, blank required fields, too many chips, overlong chips, or control chars.
        for bad_payload in (
            {"name": "   "},
            {"system_prompt": "  \n\t  "},
            {"model_override": "not-a-valid-model"},
            {"model_override": "https://evil.test/model"},
            {"model_override": "provider/bad..model"},
            {"voice_id": "nova\nbad"},
            {"starter_prompts": [f"chip {i}" for i in range(7)]},
            {"starter_prompts": ["" for _ in range(51)]},
            {"starter_prompts": ["x" * 121]},
            {"starter_prompts": [" " * 501]},
        ):
            with self.subTest(bad_payload=bad_payload):
                res = self.client.put(
                    f"/api/characters/{data['id']}",
                    headers=headers,
                    json=bad_payload,
                )
                self.assertEqual(res.status_code, 422)

        blank_create = self.client.post(
            "/api/characters",
            headers=headers,
            json={"name": "   ", "system_prompt": "You are valid."},
        )
        self.assertEqual(blank_create.status_code, 422)

    def test_model_override_routes_and_bills_and_expression_tags_emit_clean_sse(self):
        tokens = self.register_and_fund(credits=50.0)
        headers = self.headers(tokens)
        user_id = tokens["user"]["id"]

        # 1) Non-companion character preserves literal [emotion:...] text without stripping.
        plain_service, plain_client = self._make_llm_service(["[emotion:happy] Literal docs"])
        with patch.object(self.main, "llm_service", plain_service):
            plain_res = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": "Show an example tag"},
            )
        plain_events = self._parse_sse(plain_res.text)
        plain_text = "".join(e["text"] for e in plain_events if isinstance(e, dict) and "text" in e)
        self.assertEqual(plain_text, "[emotion:happy] Literal docs")
        self.assertFalse(any(isinstance(e, dict) and e.get("type") == "chat_emotion" for e in plain_events))
        self.assertEqual(plain_client.requests[0]["model"], "openai/gpt-4o")

        # 2) Companion character with flash model_override uses override model, flash billing (0.05),
        #    emits chat_emotion, and strips the raw tag from SSE text and saved SQLite history.
        upd = self.client.put(
            "/api/characters/1",
            headers=headers,
            json={"companion_mode": True, "model_override": "google/gemini-2.0-flash-001"},
        )
        self.assertEqual(upd.status_code, 200)
        before_balance = asyncio.run(database.get_user_credits(user_id))

        comp_service, comp_client = self._make_llm_service(
            [["[emotion:play", "ful, action:sp", "in] ", "Watch this!"]]
        )
        with patch.object(self.main, "llm_service", comp_service):
            comp_res = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": "Show me a trick!"},
            )
        self.assertEqual(comp_res.status_code, 200)
        self.assertEqual(comp_client.requests[0]["model"], "google/gemini-2.0-flash-001")

        comp_events = self._parse_sse(comp_res.text)
        emo_events = [e for e in comp_events if isinstance(e, dict) and e.get("type") == "chat_emotion"]
        aff_events = [e for e in comp_events if isinstance(e, dict) and e.get("type") == "chat_affection"]
        visible_text = "".join(e["text"] for e in comp_events if isinstance(e, dict) and "text" in e)
        self.assertEqual(len(emo_events), 1)
        self.assertEqual(emo_events[0]["emotion"], "playful")
        self.assertEqual(emo_events[0]["action"], "spin")
        self.assertEqual(emo_events[0]["text"], "")
        self.assertEqual(visible_text, "Watch this!")
        self.assertEqual(len(aff_events), 1)

        after_balance = asyncio.run(database.get_user_credits(user_id))
        self.assertAlmostEqual(
            before_balance - after_balance,
            payments.OPERATION_COSTS["chat_message_flash"],
            places=2,
        )

        history = self.client.get("/api/characters/1/messages", headers=headers).json()
        self.assertEqual(history[-1]["content"], "Watch this!")

        legacy_service, _ = self._make_llm_service([["[emotion:playful] ", "Watch this!"]])
        with patch.object(self.main, "llm_service", legacy_service):
            legacy_res = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "stream_format": "legacy", "message": "Show me a trick!"},
            )
        self.assertEqual(legacy_res.status_code, 200)
        self.assertIn("data: Watch this!", legacy_res.text)
        self.assertNotIn('"type":"chat_emotion"', legacy_res.text)
        self.assertNotIn('"type":"chat_affection"', legacy_res.text)

        # 2b) Image messages on /api/chat always bill the standard rate, even with a flash model override.
        before_img_bal = asyncio.run(database.get_user_credits(user_id))
        img_service, _ = self._make_llm_service(["[emotion:warm] Nice picture!"])
        with patch.object(self.main, "llm_service", img_service):
            img_res = self.client.post(
                "/api/chat",
                headers=headers,
                json={
                    "character_id": 1,
                    "message": "What is this?",
                    "image": "data:image/png;base64,aGk=",
                },
            )
        self.assertEqual(img_res.status_code, 200)
        after_img_bal = asyncio.run(database.get_user_credits(user_id))
        self.assertAlmostEqual(
            before_img_bal - after_img_bal,
            payments.OPERATION_COSTS["chat_message_gpt4"],
            places=2,
        )

        # 3) Tag-only reply (no prose after tag) refunds credits and does not advance affection.
        before_tag_only_bal = asyncio.run(database.get_user_credits(user_id))
        before_tag_only_rel = self.client.get("/api/characters/1/relationship", headers=headers).json()
        tag_only_service, _ = self._make_llm_service(["[emotion:warm]   "])
        with patch.object(self.main, "llm_service", tag_only_service):
            empty_res = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": "Hello again"},
            )
        empty_events = self._parse_sse(empty_res.text)
        self.assertTrue(any(isinstance(e, dict) and "came back empty" in e.get("error", "") for e in empty_events))
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), before_tag_only_bal)
        self.assertEqual(
            self.client.get("/api/characters/1/relationship", headers=headers).json(),
            before_tag_only_rel,
        )

    def _chat(self, service, headers: dict, message: str = "Hello", **override) -> list[dict | str]:
        """Post one chat turn to character 1 through *service* and return its SSE events."""
        with patch.object(self.main, "llm_service", service):
            res = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": message, **override},
            )
        self.assertEqual(res.status_code, 200)
        return self._parse_sse(res.text)

    def test_model_without_tool_support_still_answers(self):
        headers = self.headers(self.register_and_fund(credits=50.0))
        service, client = self._make_llm_service(
            [_ProviderRefusal("No endpoints found that support tool use."), "Hi there!"]
        )
        events = self._chat(service, headers)
        self.assertEqual("".join(e.get("text", "") for e in events if isinstance(e, dict)), "Hi there!")
        self.assertFalse(any(isinstance(e, dict) and e.get("error") for e in events))
        self.assertIn("tools", client.requests[0])
        self.assertNotIn("tools", client.requests[1])
        self.assertNotIn("tool_choice", client.requests[1])
        self.assertEqual(client.requests[0]["messages"], client.requests[1]["messages"])

        # Any other refusal is not retried.
        other, other_client = self._make_llm_service([_ProviderRefusal("Rate limited", 429), "unused"])
        self.assertTrue(any(isinstance(e, dict) and e.get("error") for e in self._chat(other, headers)))
        self.assertEqual(len(other_client.requests), 1)

    def test_unusable_model_override_is_explained_and_refunded(self):
        tokens = self.register_and_fund(credits=50.0)
        headers = self.headers(tokens)
        pixel = "data:image/png;base64,aGk="
        cases = (
            ("No endpoints found that support image input", 404, {"image": pixel}, "can't read images"),
            ("x-ai/grok-0 is not a valid model ID", 400, {}, "isn't available on OpenRouter"),
            ("No endpoints found for x-ai/grok-0.", 404, {}, "isn't available on OpenRouter"),
        )
        for has_override in (True, False):
            self.client.put(
                "/api/characters/1",
                headers=headers,
                json={"model_override": "x-ai/grok-0" if has_override else ""},
            )
            for reason, status, extra, expected in cases:
                with self.subTest(reason=reason, has_override=has_override):
                    before = asyncio.run(database.get_user_credits(tokens["user"]["id"]))
                    service, _ = self._make_llm_service([_ProviderRefusal(reason, status)])
                    events = self._chat(service, headers, **extra)
                    errors = [e["error"] for e in events if isinstance(e, dict) and "error" in e]
                    self.assertEqual(len(errors), 1)
                    self.assertIn(expected if has_override else "Please try again", errors[0])
                    self.assertNotIn(reason, errors[0])
                    self.assertEqual(asyncio.run(database.get_user_credits(tokens["user"]["id"])), before)

    def test_greeting_is_known_to_the_model_and_kept_in_history(self):
        headers = self.headers(self.register_and_fund(credits=50.0))
        greeting = "Hey! Ready to unwind?"
        self.client.put("/api/characters/1", headers=headers, json={"greeting": greeting})

        # A reply that fails leaves the conversation unopened.
        failed, _ = self._make_llm_service([_ProviderRefusal("Boom", 500)])
        self._chat(failed, headers)
        self.assertEqual(self.client.get("/api/characters/1/messages", headers=headers).json(), [])

        service, client = self._make_llm_service(["Great, let's!", "Sure."])
        self._chat(service, headers, "Yes, how?")
        self._chat(service, headers, "And then?")
        history = self.client.get("/api/characters/1/messages", headers=headers).json()
        self.assertEqual(
            [(m["role"], m["content"]) for m in history],
            [
                ("assistant", greeting),
                ("user", "Yes, how?"),
                ("assistant", "Great, let's!"),
                ("user", "And then?"),
                ("assistant", "Sure."),
            ],
        )
        for request in client.requests:
            self.assertIn(f"You opened this conversation by saying: {greeting}", request["messages"][0]["content"])
            # Some models reject a history that opens with the assistant.
            self.assertEqual(request["messages"][1]["role"], "user")
        self.assertEqual([m["role"] for m in client.requests[1]["messages"]], ["system", "user", "assistant", "user"])

        # A greeting added/edited or cleared later is not claimed to have opened an older conversation,
        # and the message array still starts with a user turn after system.
        self.client.put("/api/characters/1", headers=headers, json={"greeting": "Brand new greeting"})
        later, later_client = self._make_llm_service(["Ok."])
        self._chat(later, headers, "Hm?")
        self.assertNotIn("Brand new greeting", later_client.requests[0]["messages"][0]["content"])
        self.assertIn(f"You opened this conversation by saying: {greeting}", later_client.requests[0]["messages"][0]["content"])
        self.assertEqual(later_client.requests[0]["messages"][1]["role"], "user")

        self.client.put("/api/characters/1", headers=headers, json={"greeting": ""})
        cleared, cleared_client = self._make_llm_service(["Still ok."])
        self._chat(cleared, headers, "Cleared?")
        self.assertEqual(cleared_client.requests[0]["messages"][1]["role"], "user")

        # A truncated 50-message history window starting on an assistant turn drops that leading
        # assistant turn without mislabeling it as the opening greeting.
        window = [
            {"role": "assistant" if i % 2 == 0 else "user", "content": f"msg-{i}"}
            for i in range(50)
        ]
        built = llm.LLMService.build_messages(
            character={"system_prompt": "You are Greg.", "greeting": ""},
            recent_messages=window,
            memories=[],
            user_message="next",
        )
        self.assertNotIn("You opened this conversation by saying:", built[0]["content"])
        self.assertEqual(built[1]["role"], "user")
        self.assertEqual(built[1]["content"], "msg-1")

    def test_v5_database_migrates_to_v7_without_losing_rows(self):
        tokens = self.register_and_fund()
        user_id = tokens["user"]["id"]
        headers = self.headers(tokens)

        async def _downgrade_and_upgrade() -> tuple[int, dict]:
            await database.add_message(1, "user", "Pre-v6 message")
            await database.create_research_job("v5-job", user_id, "kept research", 0)
            async with aiosqlite.connect(self.settings.DATABASE_PATH) as conn:
                await conn.execute("DROP TABLE character_relationships")
                for col in ("starter_prompts", "greeting", "model_override", "voice_id", "companion_mode"):
                    await conn.execute(f"ALTER TABLE characters DROP COLUMN {col}")
                await conn.execute("PRAGMA user_version = 5")
                await conn.commit()

            await database.init_db()
            # Re-running init_db must be idempotent.
            await database.init_db()

            updated = await database.record_companion_interaction(1, user_id, "Thanks for sticking around!")
            async with aiosqlite.connect(self.settings.DATABASE_PATH) as conn:
                ver = (await (await conn.execute("PRAGMA user_version")).fetchone())[0]
            return ver, updated

        version, updated = asyncio.run(_downgrade_and_upgrade())
        self.assertEqual(version, database.SCHEMA_VERSION)
        self.assertGreater(updated["affection_score"], 0)
        chars = self.client.get("/api/characters", headers=headers).json()
        self.assertFalse(chars[0]["companion_mode"])
        self.assertEqual(chars[0]["voice_id"], "")
        self.assertEqual(chars[0]["model_override"], "")
        self.assertEqual(chars[0]["greeting"], "")
        self.assertEqual(chars[0]["starter_prompts"], [])
        self.assertEqual(chars[0]["relationship"]["affection_score"], updated["affection_score"])
        history = self.client.get("/api/characters/1/messages", headers=headers).json()
        self.assertEqual([m["content"] for m in history], ["Pre-v6 message"])
        self.assertEqual(asyncio.run(database.get_research_job("v5-job", user_id))["query"], "kept research")

    def test_multipart_image_chat_model_error_cleans_upload_and_refunds(self):
        tokens = self.register_and_fund(credits=10.0)
        user_id = tokens["user"]["id"]
        headers = self.headers(tokens)

        self.client.put(
            "/api/characters/1",
            headers=headers,
            json={"model_override": "text-only/no-vision"},
        )
        err = RuntimeError("No endpoints found that support image input")
        err.status_code = 404  # type: ignore[attr-defined]
        fake_service, _ = self._make_llm_service([err])

        with patch.object(self.main, "llm_service", fake_service):
            res = self.client.post(
                "/api/chat/image",
                headers=headers,
                data={"character_id": "1", "message": "Describe this"},
                files={"file": ("shot.png", b"\x89PNG\r\n\x1a\nfake", "image/png")},
            )
        self.assertEqual(res.status_code, 200)
        self.assertIn("can't read images", res.text)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(user_id)), 10.0, places=2)
        uploads_dir = Path(self.settings.DATA_DIR) / "uploads"
        self.assertEqual(list(uploads_dir.glob("*")) if uploads_dir.exists() else [], [])

    def test_delete_character_guards_defaults_cascades_and_cleans_uploads(self):
        tokens = self.register_and_fund(credits=10.0)
        user_id = tokens["user"]["id"]
        headers = self.headers(tokens)

        # Default characters cannot be deleted; missing characters return 404.
        self.assertEqual(self.client.delete("/api/characters/1", headers=headers).status_code, 403)
        self.assertEqual(self.client.delete("/api/characters/99999", headers=headers).status_code, 404)

        created = self.client.post(
            "/api/characters",
            headers=headers,
            json={
                "name": "Temp Persona",
                "description": "Short lived",
                "system_prompt": "Be brief.",
                "companion_mode": True,
            },
        )
        self.assertEqual(created.status_code, 201)
        char_id = created.json()["id"]

        uploads_dir = Path(self.settings.DATA_DIR) / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        fname = "a" * 32 + ".png"
        shared_fname = "b" * 32 + ".png"
        upload_file = uploads_dir / fname
        shared_file = uploads_dir / shared_fname
        upload_file.write_bytes(b"\x89PNG")
        shared_file.write_bytes(b"\x89PNG")

        async def _seed() -> str:
            await database.add_message(char_id, "user", "hi", f"/api/uploads/{fname}")
            await database.add_message(char_id, "user", "shared", f"/api/uploads/{shared_fname}")
            await database.add_message(1, "user", "still used", f"/api/uploads/{shared_fname}")
            reply = await database.add_message(
                char_id, "assistant", "pdf ready", pdfs=[b"%PDF-1.4"], pdf_owner_id=user_id
            )
            await database.record_companion_interaction(char_id, user_id, "Thank you!")
            return reply["pdf_ids"][0]

        pdf_id = asyncio.run(_seed())
        self.assertEqual(self.client.delete(f"/api/characters/{char_id}", headers=headers).status_code, 200)
        self.assertIsNone(asyncio.run(database.get_character(char_id)))
        self.assertEqual(asyncio.run(database.get_messages(char_id)), [])
        self.assertIsNone(asyncio.run(database.get_chat_pdf(pdf_id, user_id)))
        self.assertFalse(upload_file.exists())
        self.assertTrue(shared_file.exists(), "shared upload still referenced by character 1 must remain")

        async def _count_rel() -> int:
            async with aiosqlite.connect(self.settings.DATABASE_PATH) as conn:
                cur = await conn.execute(
                    "SELECT COUNT(*) FROM character_relationships WHERE character_id = ?",
                    (char_id,),
                )
                return int((await cur.fetchone())[0])

        self.assertEqual(asyncio.run(_count_rel()), 0)


if __name__ == "__main__":
    unittest.main()
