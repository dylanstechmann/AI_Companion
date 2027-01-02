from __future__ import annotations

import asyncio
import io
import json
import socket
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import aiosqlite
from fastapi.testclient import TestClient
import httpx
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import avatar3d_service, avatar_generator, browser, config, database, payments, research, schemas, ssrf, state
from app import llm, tools
from tests.helpers import AppRouteTestCase


class CoreRoutesAndStorageTests(AppRouteTestCase):
    def make_settings(self, temp_dir: Path) -> config.Settings:
        return config.Settings(
            _env_file=None,
            APP_ENV="development",
            APP_BASE_URL="https://app.example.test",
            JWT_SECRET=self.TEST_SECRET,
            ALLOW_REGISTRATION=False,
            ALLOW_DEMO_LOGIN=False,
            DATABASE_PATH=str(temp_dir / "core.sqlite3"),
            DATA_DIR=str(temp_dir / "data"),
            MAX_UPLOAD_BYTES=128,
            CORS_ORIGINS="http://localhost:3000",
        )

    def setUp(self) -> None:
        super().setUp()
        asyncio.run(database.seed_defaults())

    def test_get_messages_supports_legacy_and_newest_pagination_with_bounds(self):
        tokens = self.register_and_fund()
        headers = self.headers(tokens)

        async def _seed_messages():
            for i in range(1, 61):
                await database.add_message(1, "user", f"msg-{i}")

        asyncio.run(_seed_messages())

        recent = asyncio.run(database.get_messages(1, limit=50))
        self.assertEqual(len(recent), 50)
        self.assertEqual(recent[0]["content"], "msg-11")
        self.assertEqual(recent[-1]["content"], "msg-60")

        self.assertEqual(self.client.get("/api/characters/1/messages?limit=0", headers=headers).status_code, 422)
        self.assertEqual(self.client.get("/api/characters/1/messages?limit=201", headers=headers).status_code, 422)
        self.assertEqual(self.client.get("/api/characters/1/messages?order=invalid", headers=headers).status_code, 422)
        legacy = self.client.get("/api/characters/1/messages?limit=10&order=legacy", headers=headers)
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual([m["content"] for m in legacy.json()], [f"msg-{i}" for i in range(1, 11)])

        legacy_next = self.client.get("/api/characters/1/messages?limit=10&offset=10&order=legacy", headers=headers)
        self.assertEqual([m["content"] for m in legacy_next.json()], [f"msg-{i}" for i in range(11, 21)])

        res = self.client.get("/api/characters/1/messages?limit=10", headers=headers)
        self.assertEqual(res.status_code, 200)
        contents = [m["content"] for m in res.json()]
        self.assertEqual(contents, [f"msg-{i}" for i in range(51, 61)])

        explicit_newest = self.client.get("/api/characters/1/messages?limit=10&order=newest", headers=headers)
        self.assertEqual(explicit_newest.status_code, 200)
        self.assertEqual([m["content"] for m in explicit_newest.json()], contents)

    def test_atomic_deduct_user_credits_prevents_negative_balance_under_concurrency(self):
        tokens = self.register_and_fund(credits=50.0)
        user_id = tokens["user"]["id"]

        async def _race():
            return await asyncio.gather(
                *(database.deduct_user_credits(user_id, 10.0) for _ in range(20))
            )

        outcomes = asyncio.run(_race())
        self.assertEqual(sum(1 for ok in outcomes if ok), 5)
        self.assertEqual(sum(1 for ok in outcomes if not ok), 15)
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 0.0)

        # PaymentService.reserve_usage prevents concurrent TOCTOU bypass (balance for 1 call -> 1 wins, 4 get 402)
        asyncio.run(database.add_user_credits(user_id, 1.5))
        ps = payments.get_payment_service()

        async def _race_reserve():
            async def _attempt():
                try:
                    await ps.reserve_usage(user_id, "chat_message_gpt4")
                    return "reserved"
                except Exception as exc:
                    return getattr(exc, "status_code", str(exc))
            return await asyncio.gather(*(_attempt() for _ in range(5)))

        reserve_outcomes = asyncio.run(_race_reserve())
        self.assertEqual(reserve_outcomes.count("reserved"), 1)
        self.assertEqual(reserve_outcomes.count(402), 4)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(user_id)), 0.4, places=2)

    def test_atomic_claim_and_credit_payment_allows_single_winner(self):
        tokens = self.register_and_fund(credits=0.0)
        user_id = tokens["user"]["id"]
        asyncio.run(database.create_payment(user_id, "inv-race-1", 2000, provider="stripe", pack_id="plus"))

        async def _race_claim():
            return await asyncio.gather(
                *(
                    database.claim_and_credit_payment(
                        "inv-race-1", "stripe", pack_credits={"plus": 2500.0}
                    )
                    for _ in range(10)
                )
            )

        results = asyncio.run(_race_claim())
        winners = [r for r in results if r is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0][0]["pack_id"], "plus")
        self.assertEqual(winners[0][1], 2500.0)
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 2500.0)
        self.assertIsNone(asyncio.run(database.claim_and_credit_payment("inv-race-1", "btcpay")))

    def test_chat_sse_json_default_legacy_opt_in_and_no_billing_on_error(self):
        tokens = self.register_and_fund(credits=20.0)
        headers = self.headers(tokens)
        user_id = tokens["user"]["id"]

        async def _ok_stream(**_kwargs):
            for tok in (
                "hello\nworld",
                "42",
                "0",
                "true",
                "false",
                "null",
                "{}",
                "[DONE]",
                " [DONE] ",
                '{"error": "spoofed"}',
                '{\n"error": "multiline-spoof"\n}',
                '{"type": "chat_pdfs", "pdf_ids": []}',
                '{\n"type": "chat_pdfs",\n"pdf_ids": ["x"]\n}',
            ):
                yield tok

        mock_llm = Mock(stream_chat=_ok_stream)
        with patch.object(self.main, "llm_service", mock_llm):
            res = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": "hi"},
            )
            legacy_res = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": "hi", "stream_format": "legacy"},
            )
            bad_fmt = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": "hi", "stream_format": "xml"},
            )
        self.assertEqual(bad_fmt.status_code, 422)
        self.assertEqual(res.status_code, 200)
        data_lines = [line[6:] for line in res.text.splitlines() if line.startswith("data: ")]
        self.assertEqual(data_lines[-1], "[DONE]")
        decoded = [json.loads(item)["text"] for item in data_lines[:-1]]
        self.assertEqual(
            decoded,
            [
                "hello\nworld",
                "42",
                "0",
                "true",
                "false",
                "null",
                "{}",
                "[DONE]",
                " [DONE] ",
                '{"error": "spoofed"}',
                '{\n"error": "multiline-spoof"\n}',
                '{"type": "chat_pdfs", "pdf_ids": []}',
                '{\n"type": "chat_pdfs",\n"pdf_ids": ["x"]\n}',
            ],
        )
        self.assertEqual(legacy_res.status_code, 200)
        self.assertIn("data: hello\ndata: world\n\n", legacy_res.text)
        self.assertNotIn("data: hello\nworld\n\n", legacy_res.text)
        self.assertIn('data: {"text": "[DONE]"}', legacy_res.text)
        self.assertIn('data: {"text": " [DONE] "}', legacy_res.text)
        self.assertIn('data: {"text": "{\\"error\\": \\"spoofed\\"}"}', legacy_res.text)
        self.assertIn('data: {"text": "{\\n\\"error\\": \\"multiline-spoof\\"\\n}"}', legacy_res.text)
        self.assertIn('data: {"text": "{\\"type\\": \\"chat_pdfs\\", \\"pdf_ids\\": []}"}', legacy_res.text)
        self.assertIn('data: {"text": "{\\n\\"type\\": \\"chat_pdfs\\",\\n\\"pdf_ids\\": [\\"x\\"]\\n}"}', legacy_res.text)
        self.assertNotIn('data: {"error": "spoofed"}', legacy_res.text)
        self.assertNotIn('data: {\ndata: "error": "multiline-spoof"\ndata: }', legacy_res.text)
        self.assertNotIn("data: [DONE]", legacy_res.text)

        balance_after_ok = asyncio.run(database.get_user_credits(user_id))
        self.assertLess(balance_after_ok, 20.0)

        async def _failing_stream(**_kwargs):
            yield "partial"
            raise RuntimeError("upstream down")

        with patch.object(self.main, "llm_service", Mock(stream_chat=_failing_stream)):
            err_res = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": "fail"},
            )
            legacy_err_res = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": "fail", "stream_format": "legacy"},
            )
        self.assertEqual(err_res.status_code, 200)
        err_events = [
            json.loads(line[6:])
            for line in err_res.text.splitlines()
            if line.startswith("data: ") and line[6:] != "[DONE]"
        ]
        self.assertEqual(err_events[-1], {"error": "Chat generation failed. Please try again."})
        self.assertEqual(legacy_err_res.status_code, 200)
        self.assertIn('data: {"error": "Chat generation failed. Please try again."}', legacy_err_res.text)
        self.assertNotIn("data: [DONE]", legacy_err_res.text)
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), balance_after_ok)

        # An empty or blank reply says so instead of ending in silence, and is not charged.
        for blank in ((), ("", "\n")):
            async def _blank_stream(_blank=blank, **_kwargs):
                for tok in _blank:
                    yield tok

            with self.subTest(blank=blank), patch.object(self.main, "llm_service", Mock(stream_chat=_blank_stream)):
                blank_res = self.client.post(
                    "/api/chat", headers=headers, json={"character_id": 1, "message": "hi"}
                )
                frames = [line[6:] for line in blank_res.text.splitlines() if line.startswith("data: ")]
                self.assertEqual(frames[-1], "[DONE]")
                self.assertIn("came back empty", json.loads(frames[-2])["error"])
                self.assertEqual(asyncio.run(database.get_user_credits(user_id)), balance_after_ok)

    def test_chat_pdf_stream_history_and_download_are_owner_scoped(self):
        self.settings.OPENROUTER_API_KEY = "test-provider-key"
        owner = self.register_and_fund(email="pdf-owner@example.test", credits=10.0)
        other = self.register_and_fund(email="pdf-other@example.test")
        owner_headers, other_headers = self.headers(owner), self.headers(other)
        pdf_bytes = b"%PDF-1.4\nChat PDF fixture\n%%EOF\n"

        async def _stream(delta, finish_reason):
            yield types.SimpleNamespace(
                choices=[types.SimpleNamespace(delta=delta, finish_reason=finish_reason)]
            )

        tool_call = types.SimpleNamespace(
            id="pdf-call",
            index=0,
            function=types.SimpleNamespace(
                name="generate_pdf",
                arguments=json.dumps({
                    "html_content": "# Notes",
                    "output_path": "unused.pdf",
                    "user_id": other["user"]["id"],
                }),
            ),
        )
        completions = AsyncMock(side_effect=[
            _stream(types.SimpleNamespace(tool_calls=[tool_call]), "tool_calls"),
            _stream(types.SimpleNamespace(content=None), "stop"),
        ])
        fake_openai = types.ModuleType("openai")
        fake_openai.AsyncOpenAI = Mock(return_value=Mock(
            chat=Mock(completions=Mock(create=completions)), close=AsyncMock()
        ))
        with patch.dict(sys.modules, {"openai": fake_openai}):
            service = llm.LLMService(memory=Mock(recall=AsyncMock(return_value=[]), store=AsyncMock()))

        def _render(text: str, dest: io.BytesIO) -> None:
            self.assertEqual(text, "# Notes")
            self.assertIsInstance(dest, io.BytesIO)
            dest.write(pdf_bytes)

        with patch.object(self.main, "llm_service", service), patch.object(tools, "_build_pdf", side_effect=_render):
            res = self.client.post(
                "/api/chat", headers=owner_headers, json={"character_id": 1, "message": "Make a PDF"}
            )
        self.assertEqual(res.status_code, 200, res.text)
        frames = [line[6:] for line in res.text.splitlines() if line.startswith("data: ")]
        self.assertEqual(frames[-1], "[DONE]")
        text_event, file_event = [json.loads(frame) for frame in frames[:-1]]
        self.assertEqual(text_event, {"text": "Your PDF is ready."})
        self.assertEqual(file_event["type"], "chat_pdfs")
        self.assertEqual(file_event["text"], "")
        [pdf_id] = file_event["pdf_ids"]
        self.assertRegex(pdf_id, r"^[0-9a-f]{32}$")
        tool_reply = json.loads(completions.call_args.kwargs["messages"][-1]["content"])
        self.assertIs(tool_reply["success"], True)
        self.assertNotIn("unused.pdf", json.dumps(tool_reply))
        self.assertNotIn(pdf_id, json.dumps(tool_reply))
        self.assertFalse((self.data_dir / "reports").exists())
        cost = payments.OPERATION_COSTS[payments.classify_chat_action(self.settings.LLM_MODEL)]
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(owner["user"]["id"])), 10.0 - cost)

        # A new request restores the attachment without a model key or a generation call.
        self.settings.OPENROUTER_API_KEY = ""
        history = "/api/characters/1/messages?limit=1"
        owner_reply = self.client.get(history, headers=owner_headers).json()[0]
        other_reply = self.client.get(history, headers=other_headers).json()[0]
        self.assertEqual(owner_reply["content"], "Your PDF is ready.")
        self.assertEqual(owner_reply["pdf_ids"], [pdf_id])
        self.assertEqual(other_reply["id"], owner_reply["id"])  # Shared chat, private attachment.
        self.assertEqual(other_reply["pdf_ids"], [])
        self.assertEqual(self.client.get(
            "/api/characters/1/messages?limit=1&offset=1", headers=owner_headers
        ).json()[0]["pdf_ids"], [])

        url = f"/api/chat/pdfs/{pdf_id}"
        self.assertEqual(self.client.get(url).status_code, 401)
        forbidden = self.client.get(url, headers=other_headers)
        unknown = self.client.get("/api/chat/pdfs/" + ("0" * 32), headers=owner_headers)
        self.assertEqual((forbidden.status_code, forbidden.json()), (404, unknown.json()))
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(self.client.get("/api/chat/pdfs/notes.pdf", headers=owner_headers).status_code, 404)
        pdf = self.client.get(url, headers=owner_headers)
        self.assertEqual((pdf.status_code, pdf.content), (200, pdf_bytes))
        self.assertEqual(pdf.headers["content-type"], "application/pdf")
        self.assertEqual(pdf.headers["content-disposition"], f'attachment; filename="companion-{pdf_id[:8]}.pdf"')
        self.assertIn("no-store", pdf.headers["cache-control"])
        self.assertEqual(pdf.headers["x-content-type-options"], "nosniff")

    def test_chat_pdf_save_failure_does_not_emit_download_or_charge(self):
        self.settings.OPENROUTER_API_KEY = "test-provider-key"
        owner = self.register_and_fund(email="pdf-save-fail@example.test", credits=10.0)
        headers = self.headers(owner)
        user_id = owner["user"]["id"]

        async def _stream(delta, finish_reason):
            yield types.SimpleNamespace(
                choices=[types.SimpleNamespace(delta=delta, finish_reason=finish_reason)]
            )

        tool_call = types.SimpleNamespace(
            id="pdf-save-call",
            index=0,
            function=types.SimpleNamespace(
                name="generate_pdf",
                arguments=json.dumps({"html_content": "# Notes"}),
            ),
        )
        completions = AsyncMock(side_effect=[
            _stream(types.SimpleNamespace(tool_calls=[tool_call]), "tool_calls"),
            _stream(types.SimpleNamespace(content=None), "stop"),
        ])
        fake_openai = types.ModuleType("openai")
        fake_openai.AsyncOpenAI = Mock(return_value=Mock(
            chat=Mock(completions=Mock(create=completions)), close=AsyncMock()
        ))
        with patch.dict(sys.modules, {"openai": fake_openai}):
            service = llm.LLMService(memory=Mock(recall=AsyncMock(return_value=[]), store=AsyncMock()))

        with (
            patch.object(self.main, "llm_service", service),
            patch.object(
                tools, "_build_pdf", side_effect=lambda _text, dest: dest.write(b"%PDF-1.4\n")
            ),
            patch.object(llm, "save_chat_turn", AsyncMock(side_effect=RuntimeError("simulated database failure"))),
        ):
            res = self.client.post(
                "/api/chat", headers=headers, json={"character_id": 1, "message": "Make a PDF"}
            )
        self.assertEqual(res.status_code, 200, res.text)
        frames = [line[6:] for line in res.text.splitlines() if line.startswith("data: ")]
        self.assertEqual(frames[-1], "[DONE]")
        events = [json.loads(frame) for frame in frames[:-1]]
        self.assertEqual(events, [{"error": "Chat generation failed. Please try again."}])
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 10.0)
        history = self.client.get("/api/characters/1/messages", headers=headers).json()
        self.assertEqual(history, [])

        async def _count_pdfs() -> int:
            async with aiosqlite.connect(self.settings.DATABASE_PATH) as conn:
                cursor = await conn.execute("SELECT COUNT(*) FROM chat_pdfs")
                row = await cursor.fetchone()
                return int(row[0])

        self.assertEqual(asyncio.run(_count_pdfs()), 0)

    def test_chat_pdf_insert_failure_rolls_back_assistant_message(self):
        owner = self.register_and_fund(email="pdf-rollback@example.test")
        user_id = owner["user"]["id"]

        async def _insert_without_attachment_table() -> list[dict]:
            async with aiosqlite.connect(self.settings.DATABASE_PATH) as conn:
                await conn.execute("DROP TABLE chat_pdfs")
                await conn.commit()
            with self.assertRaises(aiosqlite.OperationalError):
                await database.add_message(
                    1, "assistant", "reply", pdfs=[b"%PDF-1.4\n"], pdf_owner_id=user_id
                )
            return await database.get_messages(1)

        self.assertEqual(asyncio.run(_insert_without_attachment_table()), [])

    def test_v4_database_migrates_chat_pdfs_without_losing_existing_rows(self):
        user = self.register_and_fund()
        user_id = user["user"]["id"]
        headers = self.headers(user)

        async def _upgrade() -> str:
            await database.add_message(1, "user", "Before the upgrade")
            await database.create_research_job("existing-job", user_id, "kept", 0)
            async with aiosqlite.connect(self.settings.DATABASE_PATH) as conn:
                await conn.execute("DROP TABLE chat_pdfs")
                await conn.execute("PRAGMA user_version = 4")
                await conn.commit()
            await database.init_db()
            reply = await database.add_message(
                1, "assistant", "After the upgrade", pdfs=[b"%PDF-1.4\n"], pdf_owner_id=user_id
            )
            await database.init_db()
            return reply["pdf_ids"][0]

        pdf_id = asyncio.run(_upgrade())
        history = self.client.get("/api/characters/1/messages", headers=headers).json()
        self.assertEqual([(msg["content"], msg["pdf_ids"]) for msg in history], [
            ("Before the upgrade", []), ("After the upgrade", [pdf_id])
        ])
        self.assertEqual(self.client.get(f"/api/chat/pdfs/{pdf_id}", headers=headers).status_code, 200)
        self.assertEqual(asyncio.run(database.get_research_job("existing-job", user_id))["query"], "kept")
        self.assertEqual(asyncio.run(database.get_user_credits(user_id)), 100.0)

    def test_chat_request_image_accepts_base64_data_uri_and_rejects_svg_or_js(self):
        req = schemas.ChatRequest(
            character_id=1,
            message="look",
            image="data:image/png;base64,iVBORw0KGgo=",
        )
        self.assertTrue(req.image.startswith("data:image/png;base64,"))

        for bad in (
            "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=",
            "javascript:alert(1)",
            "file:///etc/passwd",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                schemas.ChatRequest(character_id=1, message="look", image=bad)

    def test_upload_limits_svg_rejection_caption_normalization_and_orphan_cleanup(self):
        tokens = self.register_and_fund(credits=20.0)
        headers = self.headers(tokens)

        # Oversized STT upload -> 413
        with patch.object(self.main, "stt_service", Mock(transcribe=AsyncMock())):
            stt_res = self.client.post(
                "/api/stt",
                headers=headers,
                files={"file": ("big.webm", io.BytesIO(b"x" * 200), "audio/webm")},
            )
        self.assertEqual(stt_res.status_code, 413)

        # Invalid character_id -> 404 before reading/billing
        with patch.object(self.main, "llm_service", Mock(stream_chat=AsyncMock())):
            missing_char = self.client.post(
                "/api/chat/image",
                headers=headers,
                data={"character_id": "9999", "message": "look"},
                files={"file": ("img.png", io.BytesIO(b"x" * 200), "image/png")},
            )
        self.assertEqual(missing_char.status_code, 404)

        # Disallowed MIME (image/svg+xml) -> 400
        with patch.object(self.main, "llm_service", Mock(stream_chat=AsyncMock())):
            svg_res = self.client.post(
                "/api/chat/image",
                headers=headers,
                data={"character_id": "1", "message": "look"},
                files={"file": ("bad.svg", io.BytesIO(b"<svg/>"), "image/svg+xml")},
            )
        self.assertEqual(svg_res.status_code, 400)

        # Oversized image upload -> 413
        with patch.object(self.main, "llm_service", Mock(stream_chat=AsyncMock())):
            big_img = self.client.post(
                "/api/chat/image",
                headers=headers,
                data={"character_id": "1", "message": "look"},
                files={"file": ("img.png", io.BytesIO(b"x" * 200), "image/png")},
            )
        self.assertEqual(big_img.status_code, 413)

        # Valid small image upload with blank caption normalizes caption and passes persist_image_url
        seen_kwargs = {}

        async def _img_stream(character_id, message, image_url=None, persist_image_url=None):
            seen_kwargs.update(
                character_id=character_id,
                message=message,
                image_url=image_url,
                persist_image_url=persist_image_url,
            )
            yield "nice picture"

        with patch.object(self.main, "llm_service", Mock(stream_chat=_img_stream)):
            ok_img = self.client.post(
                "/api/chat/image",
                headers=headers,
                data={"character_id": "1", "message": "   "},
                files={"file": ("pic.png", io.BytesIO(b"\x89PNG\r\n\x1a\n1234"), "image/png")},
            )
            self.assertEqual(ok_img.status_code, 200)
            self.assertEqual(seen_kwargs["message"], "What's in this image?")
            self.assertIn('data: {"text": "nice picture"}', ok_img.text)
            self.assertIn("data: [DONE]", ok_img.text)

            legacy_img = self.client.post(
                "/api/chat/image",
                headers=headers,
                data={"character_id": "1", "message": "describe", "stream_format": "legacy"},
                files={"file": ("pic_legacy.png", io.BytesIO(b"\x89PNG\r\n\x1a\n1234"), "image/png")},
            )
            bad_fmt_img = self.client.post(
                "/api/chat/image",
                headers=headers,
                data={"character_id": "1", "message": "describe", "stream_format": "invalid"},
                files={"file": ("pic_bad.png", io.BytesIO(b"\x89PNG\r\n\x1a\n1234"), "image/png")},
            )
        self.assertEqual(bad_fmt_img.status_code, 422)
        self.assertEqual(legacy_img.status_code, 200)
        self.assertIn("data: nice picture\n\n", legacy_img.text)
        self.assertNotIn("data: [DONE]", legacy_img.text)
        self.assertEqual(seen_kwargs["message"], "describe")
        self.assertTrue(seen_kwargs["image_url"].startswith("data:image/png;base64,"))
        saved_files = list((self.data_dir / "uploads").glob("*.png"))
        self.assertEqual(len(saved_files), 2)
        upload_url = seen_kwargs["persist_image_url"]
        self.assertTrue(upload_url.startswith("/api/uploads/"))

        self.assertEqual(self.client.get(upload_url).status_code, 401)
        fetched = self.client.get(upload_url, headers=headers)
        self.assertEqual(fetched.status_code, 200)
        self.assertEqual(fetched.content, b"\x89PNG\r\n\x1a\n1234")
        self.assertEqual(self.client.get("/api/uploads/%2e%2e%2fcore.sqlite3", headers=headers).status_code, 404)

        # Pre-output failure unlinks orphaned upload file AND refunds reserved credits
        bal_before_fail = asyncio.run(database.get_user_credits(tokens["user"]["id"]))

        async def _fail_before_yield(character_id, message, image_url=None, persist_image_url=None):
            raise RuntimeError("boom before first chunk")
            yield "never"  # pragma: no cover

        with patch.object(self.main, "llm_service", Mock(stream_chat=_fail_before_yield)):
            self.client.post(
                "/api/chat/image",
                headers=headers,
                data={"character_id": "1", "message": "fail"},
                files={"file": ("pic2.png", io.BytesIO(b"\x89PNG\r\n\x1a\n5678"), "image/png")},
            )
        self.assertEqual(len(list((self.data_dir / "uploads").glob("*.png"))), 2)
        self.assertAlmostEqual(
            asyncio.run(database.get_user_credits(tokens["user"]["id"])),
            bal_before_fail,
            places=2,
        )

        # Mid-stream failure (after >=1 chunk) also refunds and unlinks unpersisted upload file
        async def _fail_mid_stream(character_id, message, image_url=None, persist_image_url=None):
            yield "partial"
            raise RuntimeError("upstream reset mid-stream")

        with patch.object(self.main, "llm_service", Mock(stream_chat=_fail_mid_stream)):
            self.client.post(
                "/api/chat/image",
                headers=headers,
                data={"character_id": "1", "message": "midfail"},
                files={"file": ("pic3.png", io.BytesIO(b"\x89PNG\r\n\x1a\n9999"), "image/png")},
            )
        self.assertEqual(len(list((self.data_dir / "uploads").glob("*.png"))), 2)
        self.assertAlmostEqual(
            asyncio.run(database.get_user_credits(tokens["user"]["id"])),
            bal_before_fail,
            places=2,
        )

    def _post_until_hang_up(self, request: httpx.Request, hang_up: asyncio.Event) -> None:
        """Send *request* through the real ASGI app and disconnect once *hang_up* is set."""
        body = request.read()

        async def _run() -> None:
            pending_body = [{"type": "http.request", "body": body, "more_body": False}]

            async def _receive():
                if pending_body:
                    return pending_body.pop()
                await hang_up.wait()
                return {"type": "http.disconnect"}

            async def _send(_message):
                pass

            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": request.method,
                "scheme": "http",
                "path": request.url.path,
                "raw_path": request.url.raw_path,
                "query_string": b"",
                "root_path": "",
                "headers": [(k.lower(), v) for k, v in request.headers.raw],
                "client": ("127.0.0.1", 50000),
                "server": ("127.0.0.1", 8000),
            }
            await asyncio.wait_for(self.main.app(scope, _receive, _send), timeout=10)

        asyncio.run(_run())

    def test_hanging_up_mid_reply_keeps_the_turn_and_its_image_and_charges_once(self):
        tokens = self.register_and_fund(email="hangup@example.test", credits=100.0)
        headers = self.headers(tokens)
        uid = tokens["user"]["id"]
        self.settings.OPENROUTER_API_KEY = "test-provider-key"
        words = ["Nice ", "photo"]
        hang_ups = [asyncio.Event(), asyncio.Event()]

        async def _stalling_model(**_request):
            hang_up = next(event for event in hang_ups if not event.is_set())

            async def _stream():
                for word in words:
                    yield types.SimpleNamespace(
                        choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content=word), finish_reason=None)]
                    )
                # Being asked for more means that every word above was already sent.
                hang_up.set()
                await asyncio.Event().wait()

            return _stream()

        client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=_stalling_model))
        )
        with patch.dict(sys.modules, {"openai": Mock(AsyncOpenAI=Mock(return_value=client))}):
            service = llm.LLMService(memory=Mock(recall=AsyncMock(return_value=[]), store=AsyncMock()))

        def _image_request(message: str) -> httpx.Request:
            return httpx.Request(
                "POST",
                "http://127.0.0.1:8000/api/chat/image",
                headers=headers,
                data={"character_id": "1", "message": message},
                files={"file": ("pic.png", b"\x89PNG\r\n\x1a\n1234", "image/png")},
            )

        with patch.object(self.main, "llm_service", service):
            balance = asyncio.run(database.get_user_credits(uid))
            self._post_until_hang_up(_image_request("look"), hang_ups[0])
            after_reply = asyncio.run(database.get_user_credits(uid))
            words.clear()
            self._post_until_hang_up(_image_request("and this"), hang_ups[1])

        saved = asyncio.run(database.get_messages(1))
        self.assertEqual(
            [(m["role"], m["content"]) for m in saved],
            [("user", "look"), ("assistant", "Nice photo"), ("user", "and this")],
        )
        # Both saved messages still have a picture to show.
        for message in (saved[0], saved[2]):
            self.assertEqual(self.client.get(message["image_url"], headers=headers).status_code, 200)
        # The reply that was heard is charged; the one that never started is not.
        self.assertLess(after_reply, balance)
        self.assertEqual(asyncio.run(database.get_user_credits(uid)), after_reply)

    def test_billable_routes_commit_on_success_and_refund_on_upstream_failure(self):
        tokens = self.register_and_fund(email="billing@example.test", credits=100.0)
        headers = self.headers(tokens)
        uid = tokens["user"]["id"]
        self.settings.OPENROUTER_API_KEY = "test-provider-key"
        self.settings.TTS_API_KEY = "tts-key"
        self.settings.IMAGE_API_KEY = "img-key"

        # 1) /api/stt: failure refunds, busy returns 503 + refunds, success commits 0.3
        bal = asyncio.run(database.get_user_credits(uid))
        with patch.object(self.main, "stt_service", Mock(transcribe=AsyncMock(side_effect=RuntimeError("stt down")))):
            r_fail = self.client.post(
                "/api/stt", headers=headers, files={"file": ("a.webm", io.BytesIO(b"audio"), "audio/webm")}
            )
        self.assertEqual(r_fail.status_code, 502)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), bal, places=2)

        with patch.object(
            self.main,
            "stt_service",
            Mock(transcribe=AsyncMock(side_effect=RuntimeError("Local STT engine is busy draining a previous request"))),
        ):
            r_busy = self.client.post(
                "/api/stt", headers=headers, files={"file": ("a.webm", io.BytesIO(b"audio"), "audio/webm")}
            )
        self.assertEqual(r_busy.status_code, 503)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), bal, places=2)

        with patch.object(self.main, "stt_service", Mock(transcribe=AsyncMock(return_value={"text": "hi", "duration_seconds": 0.1}))):
            r_ok = self.client.post(
                "/api/stt", headers=headers, files={"file": ("a.webm", io.BytesIO(b"audio"), "audio/webm")}
            )
        self.assertEqual(r_ok.status_code, 200)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), bal - 0.3, places=2)

        # 2) /api/tts: failure refunds, success commits 0.8
        bal = asyncio.run(database.get_user_credits(uid))
        fake_tts_fail = Mock(audio=Mock(speech=Mock(create=AsyncMock(side_effect=RuntimeError("tts down")))))
        with patch.object(state, "get_tts_client", AsyncMock(return_value=fake_tts_fail)):
            self.assertEqual(self.client.post("/api/tts", headers=headers, json={"text": "hello"}).status_code, 502)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), bal, places=2)

        fake_tts_ok = Mock(audio=Mock(speech=Mock(create=AsyncMock(return_value=Mock(content=b"MP3")))))
        with patch.object(state, "get_tts_client", AsyncMock(return_value=fake_tts_ok)):
            self.assertEqual(self.client.post("/api/tts", headers=headers, json={"text": "hello"}).status_code, 200)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), bal - 0.8, places=2)

        # 3) /api/characters/1/generate-avatar & generate-3d-avatar: failure refunds, success commits 4.4
        self.settings.IMAGE_API_KEY = "img-key"
        self.settings.RPM_API_KEY = "rpm-key"
        bal = asyncio.run(database.get_user_credits(uid))
        with patch("app.routers.characters.get_avatar_generator", return_value=Mock(generate=AsyncMock(side_effect=RuntimeError("img down")))):
            self.assertEqual(self.client.post("/api/characters/1/generate-avatar", headers=headers).status_code, 500)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), bal, places=2)

        with patch("app.routers.characters.get_avatar_generator", return_value=Mock(generate=AsyncMock(return_value="/api/avatars/a.png"))):
            self.assertEqual(self.client.post("/api/characters/1/generate-avatar", headers=headers).status_code, 200)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), bal - 4.4, places=2)

        bal = asyncio.run(database.get_user_credits(uid))
        with patch("app.avatar3d_service.get_avatar3d_service", return_value=Mock(generate_avatar_from_description=AsyncMock(side_effect=RuntimeError("rpm down")))):
            self.assertEqual(self.client.post("/api/characters/1/generate-3d-avatar", headers=headers, json={}).status_code, 500)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), bal, places=2)

        with patch(
            "app.avatar3d_service.get_avatar3d_service",
            return_value=Mock(
                generate_avatar_from_description=AsyncMock(
                    return_value={
                        "avatar_url": "https://models.readyplayer.me/rpm.glb",
                        "thumbnail_url": "https://models.readyplayer.me/rpm.png",
                        "avatar_id": "rpm",
                    }
                )
            ),
        ):
            self.assertEqual(self.client.post("/api/characters/1/generate-3d-avatar", headers=headers, json={}).status_code, 200)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), bal - 4.4, places=2)

        # 4) /api/agent/research (detached ResearchJobRunner): failure refunds, success commits 2.2
        bal = asyncio.run(database.get_user_credits(uid))

        async def _exercise_research_route():
            transport = httpx.ASGITransport(app=self.main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                with patch(
                    "app.routers.tools.ResearchAgent",
                    return_value=Mock(run=AsyncMock(side_effect=RuntimeError("res fail")), close=AsyncMock()),
                ):
                    r_fail = await ac.post("/api/agent/research", headers=headers, json={"query": "ai"})
                self.assertEqual(r_fail.status_code, 200)
                await self.main.app.state.research_runner.drain()
                bal_after_fail = await database.get_user_credits(uid)

                with patch(
                    "app.routers.tools.ResearchAgent",
                    return_value=Mock(run=AsyncMock(return_value={"report": "ok"}), close=AsyncMock()),
                ):
                    r_ok = await ac.post("/api/agent/research", headers=headers, json={"query": "ai"})
                self.assertEqual(r_ok.status_code, 200)
                await self.main.app.state.research_runner.drain()
                bal_after_ok = await database.get_user_credits(uid)
                return bal_after_fail, bal_after_ok

        bal_after_fail, bal_after_ok = asyncio.run(_exercise_research_route())
        self.assertAlmostEqual(bal_after_fail, bal, places=2)
        self.assertAlmostEqual(bal_after_ok, bal - 2.2, places=2)

        # 5) /api/agents/orchestrate: 0 completed tasks refunds 2.2; >=1 completed commits 2.2
        bal = asyncio.run(database.get_user_credits(uid))

        async def _orch_all_failed(_q):
            yield {"type": "plan", "tasks": [{"id": 0}]}
            yield {"type": "task_failed", "task_id": 0, "error": "upstream 500"}
            yield {"type": "final_result", "text": "[Error]"}

        with patch("app.orchestrator.AgentOrchestrator", return_value=Mock(run=_orch_all_failed, close=AsyncMock())):
            r_ofail = self.client.post("/api/agents/orchestrate", headers=headers, json={"query": "do x"})
        self.assertEqual(r_ofail.status_code, 200)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), bal, places=2)

        async def _orch_ok(_q):
            yield {"type": "plan", "tasks": [{"id": 0}]}
            yield {"type": "task_completed", "task_id": 0, "result": "done"}
            yield {"type": "final_result", "text": "done"}

        with patch("app.orchestrator.AgentOrchestrator", return_value=Mock(run=_orch_ok, close=AsyncMock())):
            r_ook = self.client.post("/api/agents/orchestrate", headers=headers, json={"query": "do x"})
        self.assertEqual(r_ook.status_code, 200)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), bal - 2.2, places=2)

        # 6) ClosingStreamingResponse deterministically closes body_iterator BEFORE fallback refund on send() disconnect
        from app.http_utils import ClosingStreamingResponse

        events_order: list[str] = []

        class _FakeReservation:
            settled = False

            async def commit(self):
                self.settled = True
                events_order.append("commit")

            async def refund(self):
                self.settled = True
                events_order.append("refund")

        async def _disconnect_exercise():
            res_mid = _FakeReservation()

            async def _gen():
                try:
                    yield "data: chunk1\n\n"
                    yield "data: chunk2\n\n"
                finally:
                    events_order.append("gen_finally")
                    await res_mid.commit()

            cleanup_calls: list[str] = []
            resp = ClosingStreamingResponse(
                _gen(),
                reservation=res_mid,
                on_unsettled_cleanup=lambda: cleanup_calls.append("mid"),
                media_type="text/event-stream",
            )
            send_calls = 0

            async def _fake_receive():
                await asyncio.sleep(10)
                return {"type": "http.disconnect"}

            async def _fake_send(msg):
                nonlocal send_calls
                send_calls += 1
                if send_calls == 2:
                    raise OSError("client disconnected mid-send")

            with self.assertRaises(OSError):
                await resp({"type": "http"}, _fake_receive, _fake_send)

            # Pre-iteration disconnect runs on_unsettled_cleanup BEFORE fallback refund
            res_pre = _FakeReservation()

            async def _never_started():
                yield "never"  # pragma: no cover

            resp_pre = ClosingStreamingResponse(
                _never_started(),
                reservation=res_pre,
                on_unsettled_cleanup=lambda: (cleanup_calls.append("pre"), events_order.append("cleanup_pre")),
                media_type="text/event-stream",
            )

            async def _fail_start(_msg):
                raise OSError("disconnected before body")

            with self.assertRaises(OSError):
                await resp_pre({"type": "http"}, _fake_receive, _fail_start)
            return res_mid.settled, res_pre.settled, cleanup_calls

        mid_settled, pre_settled, cleanup_calls = asyncio.run(_disconnect_exercise())
        self.assertTrue(mid_settled)
        self.assertTrue(pre_settled)
        self.assertEqual(cleanup_calls, ["pre"])
        self.assertEqual(events_order, ["gen_finally", "commit", "cleanup_pre", "refund"])

    def test_first_run_without_openrouter_key_keeps_health_and_auth_available(self):
        self.settings.OPENROUTER_API_KEY = ""
        fake_oai = types.ModuleType("openai")
        fake_oai.AsyncOpenAI = Mock(side_effect=RuntimeError("missing provider key"))
        fake_chroma = types.ModuleType("chromadb")
        fake_chroma.PersistentClient = Mock(
            return_value=Mock(heartbeat=Mock(return_value=1))
        )

        with patch.dict(sys.modules, {"openai": fake_oai, "chromadb": fake_chroma}):
            with TestClient(self.main.app) as live_client:
                health = live_client.get("/api/health")
                self.assertEqual(health.status_code, 200)
                self.assertEqual(health.json()["database_status"], "ok")
                self.assertEqual(health.json()["chromadb_status"], "ok")
                options = live_client.get("/api/auth/options")
                self.assertEqual(options.status_code, 200)
                self.assertEqual(options.json(), {"registration_enabled": False, "demo_enabled": False})
                blocked = live_client.get("/api/characters")
                self.assertEqual(blocked.status_code, 401)
                self.assertEqual(blocked.headers["WWW-Authenticate"], "Bearer")

                account = {"email": "first-run@example.test", "password": "first-run-password"}
                self.assertEqual(live_client.post("/api/auth/register", json=account).status_code, 403)
                self.assertEqual(live_client.post("/api/auth/demo").status_code, 403)
                with patch.object(self.settings, "ALLOW_REGISTRATION", True):
                    account_response = live_client.post("/api/auth/register", json=account)
                self.assertEqual(account_response.status_code, 200)
                self.assertFalse(live_client.get("/api/auth/options").json()["registration_enabled"])

                login = live_client.post("/api/auth/login", json=account)
                self.assertEqual(login.status_code, 200)
                headers = self.headers(login.json())
                self.assertEqual(live_client.get("/api/characters", headers=headers).status_code, 200)
                user_id = account_response.json()["user"]["id"]
                asyncio.run(database.add_user_credits(user_id, 10.0))

                runner = self.main.app.state.research_runner
                provider_requests = (
                    ("/api/chat", {"json": {"character_id": 1, "message": "Hello"}}),
                    ("/api/chat/image", {"files": {"file": ("photo.png", b"\x89PNG", "image/png")}}),
                    ("/api/memory/search", {"json": {"character_id": 1, "query": "Hello"}}),
                    ("/api/agent/research", {"json": {"query": "Hello"}}),
                    ("/api/agents/orchestrate", {"json": {"query": "Hello"}}),
                )
                with (
                    patch.object(
                        payments.PaymentService,
                        "usage_reservation",
                        autospec=True,
                        side_effect=payments.PaymentService.usage_reservation,
                    ) as reserve_credits,
                    patch.object(runner, "try_reserve_slot", wraps=runner.try_reserve_slot) as reserve_slot,
                ):
                    for path, body in provider_requests:
                        with self.subTest(path=path):
                            unauthorized = live_client.post(path, **body)
                            self.assertEqual(unauthorized.status_code, 401)
                            self.assertEqual(unauthorized.headers.get("WWW-Authenticate"), "Bearer")
                            response = live_client.post(path, headers=headers, **body)
                            self.assertEqual(response.status_code, 503, response.text)
                            self.assertIn("OPENROUTER_API_KEY", response.json()["detail"])

                reserve_credits.assert_not_called()
                reserve_slot.assert_not_called()
                self.assertFalse((self.data_dir / "uploads").exists())

        fake_oai.AsyncOpenAI.assert_not_called()

    def test_memory_search_requires_a_non_blank_openrouter_key(self):
        headers = self.headers(self.register())
        search = AsyncMock(return_value=[{"text": "likes tea"}])
        body = {"character_id": 1, "query": "tea"}
        with patch.object(self.main, "memory_manager", Mock(search=search)):
            self.settings.OPENROUTER_API_KEY = "   "
            blocked = self.client.post("/api/memory/search", headers=headers, json=body)
            self.assertEqual(blocked.status_code, 503, blocked.text)
            search.assert_not_awaited()
            self.settings.OPENROUTER_API_KEY = "test-provider-key"
            allowed = self.client.post("/api/memory/search", headers=headers, json=body)
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(allowed.json(), {"results": [{"text": "likes tea"}]})
        search.assert_awaited_once_with(character_id=1, query="tea", top_k=5)

    def _run_research(self, headers: dict, outcome: dict | Exception, **body) -> dict:
        """Run one job whose agent returns or raises *outcome*, then return the owner's view of it."""

        async def _exercise() -> dict:
            release = asyncio.Event()

            async def _run(**_kwargs):
                await release.wait()  # Hold the job open until it has been seen unfinished.
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

            transport = httpx.ASGITransport(app=self.main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                with patch("app.routers.tools.ResearchAgent", return_value=Mock(run=_run, close=AsyncMock())):
                    started = await ac.post(
                        "/api/agent/research", headers=headers, json={"query": "tea history", **body}
                    )
                    self.assertEqual(started.status_code, 200, started.text)
                    url = f"/api/agent/research/{started.json()['job_id']}"
                    pending = await ac.get(url, headers=headers)
                    self.assertEqual(pending.status_code, 200, pending.text)
                    self.assertIn(pending.json()["status"], ("queued", "running"))
                    self.assertIsNone(pending.json()["report"])
                    self.assertIsNone(pending.json()["finished_at"])
                    release.set()
                    await self.main.app.state.research_runner.drain()
                return (await ac.get(url, headers=headers)).json()

        return asyncio.run(_exercise())

    def test_research_report_is_saved_for_its_owner_only(self):
        self.settings.OPENROUTER_API_KEY = "test-provider-key"
        owner = self.register_and_fund(email="research-owner@example.test", credits=10.0)
        other = self.register_and_fund(email="research-other@example.test", credits=10.0)

        job = self._run_research(
            self.headers(owner),
            {"report": "Tea began in China.", "email_sent": False},
            email="owner@example.test",
        )
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["query"], "tea history")
        self.assertEqual(job["report"], "Tea began in China.")
        self.assertIs(job["email_sent"], False)
        self.assertIsNone(job["error"])
        self.assertIsNotNone(job["finished_at"])
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(owner["user"]["id"])), 7.8, places=2)

        url = f"/api/agent/research/{job['job_id']}"
        self.assertEqual(self.client.get(url).status_code, 401)
        for tokens, path in ((other, url), (owner, "/api/agent/research/unknown-job")):
            hidden = self.client.get(path, headers=self.headers(tokens))
            self.assertEqual(hidden.status_code, 404)
            self.assertNotIn("Tea began", hidden.text)

    def test_research_without_a_saved_report_returns_credits(self):
        self.settings.OPENROUTER_API_KEY = "test-provider-key"
        tokens = self.register_and_fund(email="research-refund@example.test", credits=10.0)
        headers, uid = self.headers(tokens), tokens["user"]["id"]

        job = self._run_research(headers, RuntimeError("secret upstream detail"))
        self.assertEqual(job["status"], "failed")
        self.assertIsNone(job["report"])
        self.assertTrue(job["error"])
        self.assertNotIn("secret upstream detail", json.dumps(job))
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), 10.0, places=2)

        # The one failure a person can act on is named.
        unsourced = self._run_research(headers, research.NoSourcesError("secret upstream detail"))
        self.assertIn("No web sources", unsourced["error"])
        self.assertNotIn("secret upstream detail", json.dumps(unsourced))
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), 10.0, places=2)

        # A finished report that cannot be stored must not be charged for.
        with patch.object(database, "complete_research_job", AsyncMock(side_effect=RuntimeError("disk full"))):
            unsaved = self._run_research(headers, {"report": "lost"})
        self.assertEqual(unsaved["status"], "failed")
        self.assertIsNone(unsaved["report"])
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), 10.0, places=2)
        self.assertEqual(asyncio.run(database.get_usage_history(uid)), [])

    def test_research_history_pdf_and_deletion_belong_to_the_owner(self):
        self.settings.OPENROUTER_API_KEY = "test-provider-key"
        owner = self.headers(self.register_and_fund(email="history-owner@example.test", credits=10.0))
        other = self.headers(self.register_and_fund(email="history-other@example.test", credits=10.0))
        done = self._run_research(owner, {"report": "# Tea", "email_sent": None})
        failed = self._run_research(owner, RuntimeError("boom"))
        self._run_research(other, {"report": "Someone else's report"})

        history = self.client.get("/api/agent/research", headers=owner).json()
        self.assertEqual(history["cost_credits"], payments.OPERATION_COSTS["web_research"])
        self.assertEqual(
            [(job["job_id"], job["status"]) for job in history["jobs"]],
            [(failed["job_id"], "failed"), (done["job_id"], "completed")],
        )
        self.assertNotIn("report", history["jobs"][1])

        async def _fake_pdf(text):
            return f"%PDF {text}".encode()

        url = f"/api/agent/research/{done['job_id']}"
        with patch("app.routers.tools.render_pdf_bytes", side_effect=_fake_pdf) as make_pdf:
            pdf = self.client.get(f"{url}/pdf", headers=owner)
            self.assertEqual((pdf.status_code, pdf.content), (200, b"%PDF # Tea"))
            self.assertEqual(pdf.headers["content-type"], "application/pdf")
            self.assertIn("attachment", pdf.headers["content-disposition"])
            self.assertEqual(pdf.headers["cache-control"], "private, no-store")
            self.assertEqual(pdf.headers["x-content-type-options"], "nosniff")
            no_report = self.client.get(f"/api/agent/research/{failed['job_id']}/pdf", headers=owner)
            self.assertEqual(no_report.status_code, 409)

            for method, path in (("GET", "/api/agent/research"), ("GET", f"{url}/pdf"), ("DELETE", url)):
                with self.subTest(method=method, path=path):
                    self.assertEqual(self.client.request(method, path).status_code, 401)
                    if path != "/api/agent/research":
                        self.assertEqual(self.client.request(method, path, headers=other).status_code, 404)
            make_pdf.assert_called_once()

        # Research requests reject blank queries and malformed/header-injected emails.
        for bad_research in (
            {"query": "   "},
            {"query": "tea history", "email": "not-an-email"},
            {"query": "tea history", "email": "u@example.test\r\nBcc: evil@attacker.test"},
            {"query": "tea history", "email": "a@example.test, b@example.test"},
        ):
            with self.subTest(bad_research=bad_research):
                self.assertEqual(
                    self.client.post("/api/agent/research", headers=owner, json=bad_research).status_code,
                    422,
                )
        self.assertIsNone(schemas.ResearchRequest(query="tea history", email="   ").email)

        self.assertEqual(self.client.get(url, headers=owner).json()["report"], "# Tea")
        self.assertEqual(self.client.delete(url, headers=owner).status_code, 200)
        self.assertEqual(self.client.get(url, headers=owner).status_code, 404)
        self.assertEqual(self.client.delete(url, headers=owner).status_code, 404)

    def test_research_history_supports_pagination_and_rejects_invalid_bounds(self):
        tokens = self.register_and_fund(email="history-pages@example.test", credits=10.0)
        headers, uid = self.headers(tokens), tokens["user"]["id"]

        async def _seed() -> None:
            for i in range(5):
                await database.create_research_job(f"page-job-{i:02d}", uid, f"topic {i}", 1.0)
                await database.complete_research_job(f"page-job-{i:02d}", f"# Report {i}", None)

        asyncio.run(_seed())

        first = self.client.get("/api/agent/research?limit=2&offset=0", headers=headers)
        self.assertEqual(first.status_code, 200)
        first_body = first.json()
        self.assertEqual([j["job_id"] for j in first_body["jobs"]], ["page-job-04", "page-job-03"])
        self.assertTrue(first_body["has_more"])

        second = self.client.get("/api/agent/research?limit=2&offset=2", headers=headers)
        self.assertEqual(second.status_code, 200)
        second_body = second.json()
        self.assertEqual([j["job_id"] for j in second_body["jobs"]], ["page-job-02", "page-job-01"])
        self.assertTrue(second_body["has_more"])

        third = self.client.get("/api/agent/research?limit=2&offset=4", headers=headers)
        self.assertEqual(third.status_code, 200)
        third_body = third.json()
        self.assertEqual([j["job_id"] for j in third_body["jobs"]], ["page-job-00"])
        self.assertFalse(third_body["has_more"])

        for bad in ("?limit=0", "?limit=101", "?offset=-1"):
            with self.subTest(query=bad):
                self.assertEqual(self.client.get(f"/api/agent/research{bad}", headers=headers).status_code, 422)

    def test_unfinished_research_cannot_be_deleted_because_it_holds_credits(self):
        tokens = self.register_and_fund(email="history-busy@example.test", credits=10.0)
        headers, uid = self.headers(tokens), tokens["user"]["id"]

        async def _start() -> None:
            reservation = await payments.get_payment_service().usage_reservation(uid, "web_research").acquire()
            await database.create_research_job("busy-job", uid, "tea", reservation.cost)

        asyncio.run(_start())
        url = "/api/agent/research/busy-job"
        self.assertEqual(self.client.delete(url, headers=headers).status_code, 409)
        self.assertEqual(asyncio.run(database.fail_research_jobs("stopped")), 1)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), 10.0, places=2)
        self.assertEqual(self.client.delete(url, headers=headers).status_code, 200)

    def test_interrupted_research_returns_credits_exactly_once(self):
        tokens = self.register_and_fund(email="research-stop@example.test", credits=10.0)
        uid = tokens["user"]["id"]

        def _balance() -> float:
            return round(asyncio.run(database.get_user_credits(uid)), 2)

        async def _reserve():
            return await payments.get_payment_service().usage_reservation(uid, "web_research").acquire()

        async def _stop_server_mid_job() -> list[dict]:
            async def _never_finishes(**_kwargs):
                await asyncio.sleep(60)

            runner = research.ResearchJobRunner()
            job_ids = []
            for _ in range(2):
                self.assertTrue(runner.try_reserve_slot())
                job_ids.append(
                    await runner.submit(
                        user_id=uid,
                        query="stopped",
                        email=None,
                        reservation=await _reserve(),
                        agent_factory=lambda: Mock(run=_never_finishes, close=AsyncMock()),
                    )
                )
                if len(job_ids) == 1:  # Leave the second task cancelled before its first step.
                    while (await database.get_research_job(job_ids[0], uid))["status"] != "running":
                        await asyncio.sleep(0.01)
            self.assertAlmostEqual(await database.get_user_credits(uid), 5.6, places=2)
            await runner.close()
            return [await database.get_research_job(job_id, uid) for job_id in job_ids]

        for job in asyncio.run(_stop_server_mid_job()):
            self.assertEqual((job["status"], job["report"]), ("failed", None))
            self.assertIn("shutdown", job["error"])
        self.assertEqual(_balance(), 10.0)

        # A killed process cannot settle anything itself, so the next startup must.
        async def _kill_server_mid_job() -> None:
            for job_id in ("killed-queued", "killed-running", "finished"):
                await database.create_research_job(job_id, uid, job_id, (await _reserve()).cost)
            await database.start_research_job("killed-running")
            await database.complete_research_job("finished", "kept", None)

        asyncio.run(_kill_server_mid_job())
        self.assertEqual(_balance(), 3.4)
        fake_chroma = types.ModuleType("chromadb")
        fake_chroma.PersistentClient = Mock(return_value=Mock(heartbeat=Mock(return_value=1)))
        for restart in (1, 2):
            with self.subTest(restart=restart), patch.dict(sys.modules, {"chromadb": fake_chroma}):
                with TestClient(self.main.app) as server:
                    jobs = {
                        job_id: server.get(f"/api/agent/research/{job_id}", headers=self.headers(tokens)).json()
                        for job_id in ("killed-queued", "killed-running", "finished")
                    }
                for job_id in ("killed-queued", "killed-running"):
                    self.assertEqual(jobs[job_id]["status"], "failed")
                    self.assertIn("restart", jobs[job_id]["error"])
                self.assertEqual((jobs["finished"]["status"], jobs["finished"]["report"]), ("completed", "kept"))
                self.assertEqual(_balance(), 7.8)  # Only the finished report is paid for.

        with self.assertRaises(RuntimeError):  # A refunded job cannot also deliver a report.
            asyncio.run(database.complete_research_job("killed-running", "late", None))

    def test_v3_database_gains_research_jobs_without_losing_data(self):
        tokens = self.register_and_fund(email="upgrade@example.test", credits=12.5)
        uid = tokens["user"]["id"]
        asyncio.run(database.add_message(1, "user", "keep me"))

        async def _downgrade_to_v3() -> None:
            async with aiosqlite.connect(self.settings.DATABASE_PATH) as db:
                await db.execute("DROP TABLE research_jobs")
                await db.execute("PRAGMA user_version = 3")
                await db.commit()

        asyncio.run(_downgrade_to_v3())
        for _ in range(2):  # Running the upgrade again must be harmless.
            asyncio.run(database.init_db())
        asyncio.run(database.create_research_job("upgraded-job", uid, "works", 2.2))
        self.assertEqual(asyncio.run(database.get_research_job("upgraded-job", uid))["status"], "queued")
        self.assertEqual(asyncio.run(database.get_user_credits(uid)), 12.5)
        self.assertEqual([m["content"] for m in asyncio.run(database.get_messages(1))], ["keep me"])

    def test_lifespan_startup_teardown_runtime_config_500_request_id_and_compat_schemas(self):
        # 1) Full FastAPI lifespan startup & shutdown wiring
        self.settings.OPENROUTER_API_KEY = "test-provider-key"
        fake_oai = types.ModuleType("openai")
        fake_oai.AsyncOpenAI = lambda **_kw: Mock(close=AsyncMock())
        fake_chroma = types.ModuleType("chromadb")
        fake_chroma.PersistentClient = lambda **_kw: Mock(heartbeat=Mock(return_value=1))

        with patch.dict(sys.modules, {"openai": fake_oai, "chromadb": fake_chroma}):
            with TestClient(self.main.app, raise_server_exceptions=False) as live_client:
                self.assertTrue(self.main.app.state.lifespan_active)
                self.assertIsNotNone(self.main.app.state.llm_service)
                self.assertIsNotNone(self.main.app.state.memory_manager)
                self.assertIsNotNone(self.main.app.state.code_sandbox)

                # Unhandled 500 still returns structured JSON with X-Request-ID preserved
                tokens = self.register_and_fund(email="life@example.test", credits=10.0)
                headers = self.headers(tokens)
                with patch("app.routers.characters.get_all_characters", AsyncMock(side_effect=RuntimeError("boom"))):
                    err_res = live_client.get(
                        "/api/characters",
                        headers={**headers, "X-Request-ID": "trace-500-ok"},
                    )
                self.assertEqual(err_res.status_code, 500)
                self.assertEqual(err_res.headers.get("x-request-id"), "trace-500-ok")
                self.assertEqual(err_res.json()["detail"], "Internal server error.")

                # PUT /api/config stores runtime override on app.state without mutating Settings
                # and POST /api/stt honors the runtime override (returning 501 when cloud STT key is unset)
                self.assertEqual(self.settings.STT_MODE, "local")
                self.settings.STT_API_KEY = ""
                upd = live_client.put("/api/config", headers=headers, json={"stt_mode": "cloud"})
                self.assertEqual(upd.status_code, 200)
                self.assertEqual(upd.json()["stt_mode"], "cloud")
                self.assertEqual(self.settings.STT_MODE, "local")
                stt_cloud_res = live_client.post(
                    "/api/stt",
                    headers=headers,
                    files={"file": ("clip.webm", io.BytesIO(b"audio"), "audio/webm")},
                )
                self.assertEqual(stt_cloud_res.status_code, 501)

            # After lifespan exit, shared state is cleanly reset
            self.assertFalse(self.main.app.state.lifespan_active)
            self.assertIsNone(self.main.app.state.code_sandbox)
            self.assertIsNone(self.main.app.state.skill_manager)
            self.assertIsNone(self.main.app.state.stt_mode_override)

        # 2) Compatibility schemas & legacy non-ASCII avatar serving
        self.assertEqual(schemas.RegisterRequest(email="a@b.test", password="password123", display_name=None).display_name, "")
        self.assertEqual(schemas.AuthUserResponse(id=1, email="a@b.test", display_name=None).display_name, "")
        self.assertIsNone(schemas.Avatar3DGenerateRequest(gender="").gender)
        self.assertEqual(schemas.Avatar3DGenerateRequest(gender="Female").gender, "female")
        self.assertEqual(config.Settings(_env_file=None, LOG_LEVEL="debug").LOG_LEVEL, "DEBUG")

        avatars_dir = self.data_dir / "avatars"
        avatars_dir.mkdir(parents=True, exist_ok=True)
        (avatars_dir / "renée_12345678.png").write_bytes(b"\x89PNG")
        legacy_av = self.client.get("/api/avatars/ren%C3%A9e_12345678.png")
        self.assertEqual(legacy_av.status_code, 200)
        self.assertEqual(legacy_av.content, b"\x89PNG")

    def test_credit_gating_returns_402_across_billable_endpoints(self):
        tokens = self.register_and_fund(email="broke@example.test", credits=0.0)
        headers = self.headers(tokens)
        self.settings.OPENROUTER_API_KEY = "test-provider-key"
        self.settings.TTS_API_KEY = "tts-key"
        self.settings.IMAGE_API_KEY = "img-key"
        self.settings.RPM_API_KEY = "rpm-key"

        with patch.object(self.main, "llm_service", Mock(stream_chat=AsyncMock())), \
             patch.object(self.main, "stt_service", Mock(transcribe=AsyncMock())):
            self.assertEqual(
                self.client.post("/api/chat", headers=headers, json={"character_id": 1, "message": "hi"}).status_code,
                402,
            )
            self.assertEqual(
                self.client.post(
                    "/api/chat/image",
                    headers=headers,
                    data={"character_id": "1", "message": "hi"},
                    files={"file": ("p.png", io.BytesIO(b"\x89PNG"), "image/png")},
                ).status_code,
                402,
            )
            self.assertEqual(
                self.client.post(
                    "/api/stt",
                    headers=headers,
                    files={"file": ("a.webm", io.BytesIO(b"1234"), "audio/webm")},
                ).status_code,
                402,
            )
            self.assertEqual(
                self.client.post("/api/tts", headers=headers, json={"text": "hi"}).status_code,
                402,
            )
            self.assertEqual(
                self.client.post("/api/agent/research", headers=headers, json={"query": "ai"}).status_code,
                402,
            )
            self.assertEqual(
                self.client.post("/api/agents/orchestrate", headers=headers, json={"query": "plan"}).status_code,
                402,
            )
            self.assertEqual(
                self.client.post("/api/characters/1/generate-avatar", headers=headers).status_code,
                402,
            )
            self.assertEqual(
                self.client.post("/api/characters/1/generate-3d-avatar", headers=headers, json={}).status_code,
                402,
            )

    def test_tts_and_cloud_stt_require_dedicated_api_keys_with_501(self):
        tokens = self.register_and_fund(credits=20.0)
        headers = self.headers(tokens)
        self.settings.OPENROUTER_API_KEY = "sk-or-only-key"
        self.settings.TTS_API_KEY = ""

        res = self.client.post(
            "/api/tts",
            headers=headers,
            json={"text": "hello world", "voice": "alloy"},
        )
        self.assertEqual(res.status_code, 501)

        self.settings.STT_MODE = "cloud"
        self.settings.STT_API_KEY = ""
        with patch.object(self.main, "stt_service", Mock(transcribe=AsyncMock())):
            stt_res = self.client.post(
                "/api/stt",
                headers=headers,
                files={"file": ("clip.webm", io.BytesIO(b"audio"), "audio/webm")},
            )
        self.assertEqual(stt_res.status_code, 501)

    def test_avatar_3d_url_seeded_and_updatable(self):
        tokens = self.register_and_fund()
        headers = self.headers(tokens)
        chars = self.client.get("/api/characters", headers=headers).json()
        by_name = {c["name"]: c for c in chars}
        self.assertEqual(by_name["Greg"]["avatar_3d_url"], "/avatars/greg_3d.glb")
        self.assertEqual(by_name["Tiffany"]["avatar_3d_url"], "/avatars/tiffany_3d.glb")
        self.assertEqual(by_name["Friendly AI"]["avatar_3d_url"], "/avatars/friendly_ai_3d.glb")

        updated = self.client.put(
            f"/api/characters/{by_name['Greg']['id']}",
            headers=headers,
            json={"avatar_3d_url": "/avatars/custom_3d.glb"},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["avatar_3d_url"], "/avatars/custom_3d.glb")

    def test_generate_3d_avatar_forwards_none_when_gender_omitted(self):
        self.settings.RPM_API_KEY = "rpm-key"
        tokens = self.register_and_fund(credits=20.0)
        headers = self.headers(tokens)

        mock_service = Mock()
        mock_service.generate_avatar_from_description = AsyncMock(
            return_value={
                "avatar_url": "https://models.readyplayer.me/female.glb",
                "thumbnail_url": "https://models.readyplayer.me/female.png",
                "avatar_id": "female",
            }
        )

        with patch("app.avatar3d_service.get_avatar3d_service", return_value=mock_service):
            res = self.client.post(
                "/api/characters/2/generate-3d-avatar",
                headers=headers,
                json={"description": "A woman with dark hair"},
            )

        self.assertEqual(res.status_code, 200, res.text)
        mock_service.generate_avatar_from_description.assert_awaited_once_with(
            "A woman with dark hair",
            gender=None,
        )

    def test_generate_3d_avatar_stock_fallback_is_free_without_rpm_key(self):
        self.settings.RPM_API_KEY = ""
        tokens = self.register_and_fund(credits=0.0)
        headers = self.headers(tokens)

        res = self.client.post(
            "/api/characters/1/generate-3d-avatar",
            headers=headers,
            json={"description": "A woman with dark hair"},
        )

        self.assertEqual(res.status_code, 200, res.text)
        payload = res.json()
        self.assertEqual(payload["avatar_url"], avatar3d_service.DEFAULT_FEMALE_AVATAR_URL)
        self.assertEqual(payload["avatar_id"], avatar3d_service.DEFAULT_FEMALE_AVATAR_ID)
        self.assertEqual(
            payload["thumbnail_url"],
            f"https://models.readyplayer.me/{avatar3d_service.DEFAULT_FEMALE_AVATAR_ID}.png",
        )
        self.assertAlmostEqual(
            asyncio.run(database.get_user_credits(tokens["user"]["id"])), 0.0, places=2
        )
        char = asyncio.run(database.get_character(1))
        self.assertEqual(char["avatar_3d_url"], avatar3d_service.DEFAULT_FEMALE_AVATAR_URL)

    def test_balance_endpoint_returns_integer_and_exact_credits(self):
        tokens = self.register_and_fund(credits=4.4)
        res = self.client.get("/api/payments/balance", headers=self.headers(tokens))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"balance_sats": 4, "credits": 4, "credits_exact": 4.4})

    def test_request_id_cors_health_and_openapi_contracts(self):
        health = self.client.get("/api/health", headers={"X-Request-ID": "req-123"})
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.headers.get("x-request-id"), "req-123")
        self.assertEqual(health.json()["database_status"], "ok")

        bad_req_id = self.client.get("/api/health", headers={"X-Request-ID": "bad\nheader"})
        self.assertNotEqual(bad_req_id.headers.get("x-request-id"), "bad\nheader")
        self.assertTrue(bad_req_id.headers.get("x-request-id"))

        # CORS allows configured origin, exposes X-Request-ID/Retry-After, and rejects unknown origins
        cors_ok = self.client.options(
            "/api/auth/options",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "X-Request-ID",
            },
        )
        self.assertEqual(cors_ok.headers.get("access-control-allow-origin"), "http://localhost:3000")
        self.assertIsNone(cors_ok.headers.get("access-control-allow-credentials"))

        cors_bad = self.client.options(
            "/api/auth/options",
            headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
        )
        self.assertIsNone(cors_bad.headers.get("access-control-allow-origin"))

        # Health 503 when DB fails reports truthful chromadb_status alongside database_status="error"
        fake_mm = Mock(astatus=AsyncMock(return_value="ok"))
        with patch.object(self.main, "memory_manager", fake_mm), \
             patch.object(database, "check_db_health", AsyncMock(return_value=False)):
            unhealthy = self.client.get("/api/health")
        self.assertEqual(unhealthy.status_code, 503)
        self.assertEqual(unhealthy.json()["database_status"], "error")
        self.assertEqual(unhealthy.json()["chromadb_status"], "ok")

        # Degraded or contended Chroma recall does not make the whole API unready.
        for chroma_status in ("degraded", "busy"):
            degraded_mm = Mock(astatus=AsyncMock(return_value=chroma_status))
            with patch.object(self.main, "memory_manager", degraded_mm):
                degraded = self.client.get("/api/health")
            self.assertEqual(degraded.status_code, 200)
            self.assertEqual(degraded.json()["status"], "ok")
            self.assertEqual(degraded.json()["chromadb_status"], chroma_status)

        # The real lock-contention branch reports busy without failing health, and
        # cold-start ok does not emit a false "recovered" log.
        import threading
        from app import memory

        cold_probe = object.__new__(memory.MemoryManager)
        cold_probe._chroma_lock = threading.Lock()
        cold_probe._health_status_lock = threading.Lock()
        cold_probe._last_health_status = None
        cold_probe._client = Mock(heartbeat=Mock(return_value=1))
        with self.assertNoLogs(memory.logger, level="INFO"):
            self.assertEqual(cold_probe.status(), "ok")

        busy_probe = object.__new__(memory.MemoryManager)
        busy_probe._chroma_lock = threading.Lock()
        busy_probe._client = Mock(heartbeat=Mock(return_value=1))
        busy_probe._chroma_lock.acquire()

        async def _check_busy_probe():
            try:
                self.assertEqual(await busy_probe.astatus(), "busy")
            finally:
                busy_probe._chroma_lock.release()
            with self.assertLogs(memory.logger, level="INFO") as rec_logs:
                self.assertEqual(await busy_probe.astatus(), "ok")
            self.assertTrue(any("recovered | previous=busy" in msg for msg in rec_logs.output))

        asyncio.run(_check_busy_probe())

        # A real Chroma probe error (or an unexpected status string clamped to error) still fails health.
        for bad_status in ("error", "unexpected_garbage"):
            error_mm = Mock(astatus=AsyncMock(return_value=bad_status))
            with patch.object(self.main, "memory_manager", error_mm):
                chroma_error = self.client.get("/api/health")
            self.assertEqual(chroma_error.status_code, 503)
            self.assertEqual(chroma_error.json()["chromadb_status"], "error")

        # OpenAPI HTTPBearer + strict schemas + Literal enums for order / stream_format
        openapi = self.client.get("/openapi.json").json()
        schemes = openapi["components"]["securitySchemes"]
        self.assertIn("HTTPBearer", schemes)
        msg_params = {
            p["name"]: p["schema"]
            for p in openapi["paths"]["/api/characters/{character_id}/messages"]["get"]["parameters"]
        }
        self.assertEqual(set(msg_params["order"]["enum"]), {"legacy", "newest"})
        chat_img_body = openapi["paths"]["/api/chat/image"]["post"]["requestBody"]["content"][
            "multipart/form-data"
        ]["schema"]
        if "$ref" in chat_img_body:
            ref_name = chat_img_body["$ref"].rsplit("/", 1)[-1]
            chat_img_body = openapi["components"]["schemas"][ref_name]
        self.assertEqual(set(chat_img_body["properties"]["stream_format"]["enum"]), {"legacy", "json"})
        for path in ("/api/auth/login", "/api/skills", "/api/payments/stripe/checkout", "/api/notifications/subscribe"):
            req_body = openapi["paths"][path]["post"]["requestBody"]
            schema_ref = req_body["content"]["application/json"]["schema"]["$ref"]
            self.assertTrue(schema_ref.startswith("#/components/schemas/"))

    def test_close_shared_services_tears_down_all_singletons(self):
        fake_stt = Mock(close=AsyncMock())
        fake_llm = Mock(close=AsyncMock())
        fake_tts = Mock(close=AsyncMock())
        fake_browser = Mock(close=AsyncMock())
        fake_av3d = Mock(close=AsyncMock())
        fake_pay = Mock(close=AsyncMock())
        fake_avgen = Mock(close=AsyncMock())

        self.main.app.state.stt_service = fake_stt
        self.main.app.state.llm_service = fake_llm
        self.main.app.state.tts_client = fake_tts
        self.main.app.state.browser_service = None

        with patch.object(browser, "_browser_service", fake_browser), \
             patch.object(avatar3d_service, "_service", fake_av3d), \
             patch.object(payments, "_payment_service", fake_pay), \
             patch.object(avatar_generator, "_generator", fake_avgen):
            asyncio.run(state.close_shared_services(self.main.app))

        fake_stt.close.assert_awaited_once()
        fake_llm.close.assert_awaited_once()
        fake_tts.close.assert_awaited_once()
        fake_browser.close.assert_awaited_once()
        fake_av3d.close.assert_awaited_once()
        fake_pay.close.assert_awaited_once()
        fake_avgen.close.assert_awaited_once()

    def test_ssrf_guard_blocks_private_and_alternate_ips(self):
        async def _fake_getaddrinfo_public(host, port, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        async def _fake_getaddrinfo_private(host, port, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port))]

        for blocked in (
            "http://localhost/admin",
            "http://localhost./admin",
            "http://db.internal/x",
            "http://printer.local/x",
            "http://127.0.0.1/x",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.64.0.1/x",
            "http://224.0.0.1/x",
            "http://2130706433/x",
            "http://0x7f000001/x",
            "http://[::1]/x",
            "http://[::ffff:127.0.0.1]/x",
            "file:///etc/passwd",
            "https://user:pass@example.com/",
        ):
            with self.subTest(url=blocked), self.assertRaises(ValueError):
                asyncio.run(ssrf.validate_public_url(blocked))

        with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_getaddrinfo_private):
            with self.assertRaises(ValueError):
                asyncio.run(ssrf.validate_public_url("https://rebind.example.com/"))

        with patch("asyncio.BaseEventLoop.getaddrinfo", side_effect=_fake_getaddrinfo_public):
            self.assertEqual(
                asyncio.run(ssrf.validate_public_url("https://example.com/path")),
                "https://example.com/path",
            )

    def test_push_subscription_ownership_and_v3_legacy_migration(self):
        u1 = self.register_and_fund(email="u1@example.test")
        u2 = self.register_and_fund(email="u2@example.test")
        uid1 = u1["user"]["id"]
        uid2 = u2["user"]["id"]

        asyncio.run(database.add_push_subscription(uid1, "https://push.example/sub1", "k1", "a1"))
        asyncio.run(database.add_push_subscription(uid1, "https://push.example/sub1", "k2", "a2"))
        subs = asyncio.run(database.get_push_subscriptions(uid1))
        self.assertEqual(subs[0]["p256dh"], "k2")
        self.assertEqual(asyncio.run(database.count_push_subscriptions(uid1)), 1)

        with self.assertRaises(PermissionError):
            asyncio.run(database.add_push_subscription(uid2, "https://push.example/sub1", "k3", "a3"))

        # Legacy DB migration sets PRAGMA user_version=3 and backfills default avatars + legacy payments
        legacy_path = self.temp_dir / "legacy.sqlite3"

        async def _create_legacy():
            async with aiosqlite.connect(legacy_path) as db:
                await db.execute(
                    "CREATE TABLE characters (id INTEGER PRIMARY KEY, name TEXT, description TEXT, system_prompt TEXT, is_default BOOLEAN, created_at TIMESTAMP)"
                )
                await db.execute(
                    "INSERT INTO characters (name, description, system_prompt, is_default, created_at) VALUES ('Greg', 'd', 'p', 1, '2025-01-01')"
                )
                await db.execute(
                    "CREATE TABLE messages (id INTEGER PRIMARY KEY, character_id INTEGER, role TEXT, content TEXT, image_url TEXT, created_at TIMESTAMP)"
                )
                await db.execute(
                    "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT UNIQUE, password_hash TEXT, display_name TEXT, created_at TIMESTAMP, is_active BOOLEAN DEFAULT 1)"
                )
                await db.execute(
                    "INSERT INTO users (id, email, password_hash, display_name, created_at) VALUES (1, 'old@example.test', 'h', 'Old', '2025-01-01')"
                )
                await db.execute(
                    "CREATE TABLE payments (id INTEGER PRIMARY KEY, user_id INTEGER, invoice_id TEXT UNIQUE, amount_sats INTEGER, status TEXT, created_at TIMESTAMP, paid_at TIMESTAMP)"
                )
                await db.execute(
                    "INSERT INTO payments (user_id, invoice_id, amount_sats, status, created_at) VALUES (1, 'cs_live_legacy1', 2000, 'pending', '2025-01-01')"
                )
                await db.execute(
                    "INSERT INTO payments (user_id, invoice_id, amount_sats, status, created_at) VALUES (1, 'CS123456789012345', 500, 'pending', '2025-01-01')"
                )
                await db.execute(
                    "INSERT INTO payments (user_id, invoice_id, amount_sats, status, created_at) VALUES (1, 'csAbCdEfGhIjKlMnOpQrSt', 500, 'pending', '2025-01-01')"
                )
                await db.commit()

        asyncio.run(_create_legacy())
        self.settings.DATABASE_PATH = str(legacy_path)
        asyncio.run(database.init_db())

        async def _verify_migrated():
            async with aiosqlite.connect(legacy_path) as db:
                ver = await (await db.execute("PRAGMA user_version")).fetchone()
                cols = {r[1] for r in await (await db.execute("PRAGMA table_info(payments)")).fetchall()}
                char_row = await (await db.execute("SELECT avatar_3d_url FROM characters WHERE name = 'Greg'")).fetchone()
                pay_row = await (await db.execute("SELECT provider, pack_id FROM payments WHERE invoice_id = 'cs_live_legacy1'")).fetchone()
                paypal_row = await (await db.execute("SELECT provider FROM payments WHERE invoice_id = 'CS123456789012345'")).fetchone()
                btc_row = await (await db.execute("SELECT provider FROM payments WHERE invoice_id = 'csAbCdEfGhIjKlMnOpQrSt'")).fetchone()
                indexes = {r[0] for r in await (await db.execute("SELECT name FROM sqlite_master WHERE type='index'")).fetchall()}
                return ver[0], cols, char_row[0], pay_row, paypal_row[0], btc_row[0], indexes

        version, pay_cols, greg_3d, legacy_pay, paypal_prov, btc_prov, indexes = asyncio.run(_verify_migrated())
        self.assertEqual(version, database.SCHEMA_VERSION)
        self.assertIn("provider", pay_cols)
        self.assertIn("pack_id", pay_cols)
        self.assertEqual(greg_3d, "/avatars/greg_3d.glb")
        self.assertEqual(legacy_pay, ("stripe", "plus"))
        self.assertEqual(paypal_prov, "unknown")
        self.assertEqual(btc_prov, "unknown")
        self.assertIn("idx_payments_user_created", indexes)
        self.assertIn("idx_usage_logs_user_created", indexes)
        self.assertIn("idx_push_subscriptions_user", indexes)
        self.assertIn("idx_research_jobs_user_created", indexes)
        self.assertIn("idx_messages_image_url", indexes)

        # v7 -> v9 corrective migration repairs pre-v2 PayPal/BTCPay rows misclassified as 'stripe'
        # while keeping real Stripe Checkout sessions ('cs_*') and mock sessions ('stripe-mock-*').
        async def _verify_v9_provider_repair():
            async with aiosqlite.connect(self.settings.DATABASE_PATH) as conn:
                await conn.execute(
                    """
                    INSERT INTO payments (invoice_id, user_id, provider, amount_sats, status, created_at)
                    VALUES
                        ('CS999PAYPAL', 1, 'stripe', 100, 'pending', '2026-01-01T00:00:00+00:00'),
                        ('csBTCPAY123', 1, 'stripe', 100, 'pending', '2026-01-01T00:00:00+00:00'),
                        ('cs_live_real', 1, 'stripe', 100, 'pending', '2026-01-01T00:00:00+00:00'),
                        ('stripe-mock-1', 1, 'stripe', 100, 'pending', '2026-01-01T00:00:00+00:00')
                    """
                )
                await conn.execute("PRAGMA user_version = 7")
                await conn.commit()
            await database.init_db()
            async with aiosqlite.connect(self.settings.DATABASE_PATH) as conn:
                cur = await conn.execute(
                    "SELECT invoice_id, provider FROM payments ORDER BY invoice_id"
                )
                return dict(await cur.fetchall())

        repaired = asyncio.run(_verify_v9_provider_repair())
        self.assertEqual(repaired["CS999PAYPAL"], "unknown")
        self.assertEqual(repaired["csBTCPAY123"], "unknown")
        self.assertEqual(repaired["cs_live_real"], "stripe")
        self.assertEqual(repaired["stripe-mock-1"], "stripe")

    def test_research_runner_slot_limits_rollback_and_timeout_refund(self):
        self.settings.OPENROUTER_API_KEY = "test-provider-key"
        tokens = self.register_and_fund(email="runner-limits@example.test", credits=10.0)
        uid = tokens["user"]["id"]
        headers = self.headers(tokens)
        zero_headers = self.headers(self.register_and_fund(email="runner-zero@example.test", credits=0.0))

        runner = research.ResearchJobRunner(max_pending=1, job_timeout=0.05)
        self.main.app.state.research_runner = runner

        # 402 insufficient credits releases reserved queue slot cleanly.
        self.assertEqual(
            self.client.post("/api/agent/research", headers=zero_headers, json={"query": "q"}).status_code,
            402,
        )
        self.assertEqual(runner.pending_count, 0)

        # DB failure during submit releases slot and refunds credits.
        with patch.object(database, "create_research_job", AsyncMock(side_effect=RuntimeError("db down"))):
            res = self.client.post("/api/agent/research", headers=headers, json={"query": "q"})
        self.assertEqual(res.status_code, 500)
        self.assertEqual(runner.pending_count, 0)
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), 10.0, places=2)

        # Saturated queue returns 429; timed-out job fails, closes agent, refunds credits, frees slot.
        async def _stall(*_a, **_kw):
            await asyncio.sleep(5)

        stalled_agent = Mock(
            run=AsyncMock(side_effect=_stall),
            close=AsyncMock(),
        )

        async def _exercise_timeout() -> str:
            transport = httpx.ASGITransport(app=self.main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                with patch("app.routers.tools.ResearchAgent", return_value=stalled_agent):
                    self.assertTrue(runner.try_reserve_slot())
                    sat = await ac.post("/api/agent/research", headers=headers, json={"query": "full"})
                    self.assertEqual(sat.status_code, 429)
                    runner.release_slot()

                    started = await ac.post("/api/agent/research", headers=headers, json={"query": "slow"})
                    self.assertEqual(started.status_code, 200)
                    job_id = started.json()["job_id"]
                    await runner.drain()
                    return job_id

        job_id = asyncio.run(_exercise_timeout())

        job = asyncio.run(database.get_research_job(job_id, uid))
        self.assertEqual(job["status"], "failed")
        self.assertEqual(runner.pending_count, 0)
        stalled_agent.close.assert_awaited_once()
        self.assertAlmostEqual(asyncio.run(database.get_user_credits(uid)), 10.0, places=2)

    def test_avatar_501_vs_502_chat_upload_resolution_and_tts_blank_voice(self):
        self.settings.OPENROUTER_API_KEY = "test-provider-key"
        self.settings.TTS_API_KEY = "tts-key"
        self.settings.IMAGE_API_KEY = ""
        tokens = self.register_and_fund(email="compat@example.test", credits=20.0)
        headers = self.headers(tokens)

        # Unconfigured IMAGE_API_KEY returns static 501 before billing.
        res501 = self.client.post("/api/characters/1/generate-avatar", headers=headers)
        self.assertEqual(res501.status_code, 501)

        # Upstream ValueError returns sanitized 502 without leaking str(exc).
        self.settings.IMAGE_API_KEY = "img-key"
        with patch(
            "app.routers.characters.get_avatar_generator",
            return_value=Mock(generate=AsyncMock(side_effect=ValueError("secret internal ip 10.0.0.1"))),
        ):
            res502 = self.client.post("/api/characters/1/generate-avatar", headers=headers)
        self.assertEqual(res502.status_code, 502)
        self.assertNotIn("10.0.0.1", res502.json()["detail"])

        # POST /api/chat with /api/uploads/{filename} resolves to data URI for model, keeps path for DB.
        uploads_dir = Path(self.settings.DATA_DIR) / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        fname = "b" * 32 + ".png"
        (uploads_dir / fname).write_bytes(b"\x89PNG\r\n\x1a\n")
        seen_kwargs: dict = {}

        async def _capture_stream(**kwargs):
            seen_kwargs.update(kwargs)
            yield "Looks good."

        with patch.object(self.main, "llm_service", Mock(stream_chat=_capture_stream)):
            chat_res = self.client.post(
                "/api/chat",
                headers=headers,
                json={"character_id": 1, "message": "Check image", "image": f"/api/uploads/{fname}"},
            )
        self.assertEqual(chat_res.status_code, 200)
        self.assertTrue(seen_kwargs["image_url"].startswith("data:image/png;base64,"))
        self.assertEqual(seen_kwargs["persist_image_url"], f"/api/uploads/{fname}")

        # POST /api/chat rejects invalid/traversal, missing, and oversized /api/uploads/ references
        # before invoking stream_chat.
        oversized_name = "d" * 32 + ".png"
        (uploads_dir / oversized_name).write_bytes(b"x" * (self.settings.MAX_UPLOAD_BYTES + 1))
        uncalled_stream = Mock(side_effect=AssertionError("stream_chat must not be called"))
        with patch.object(self.main, "llm_service", Mock(stream_chat=uncalled_stream)):
            for bad_img, expected_status in (
                ("/api/uploads/../core.sqlite3", 400),
                ("/api/uploads/bad.svg", 400),
                (f"/api/uploads/{'c' * 32}.png", 404),
                (f"/api/uploads/{oversized_name}", 413),
            ):
                with self.subTest(bad_img=bad_img):
                    bad_res = self.client.post(
                        "/api/chat",
                        headers=headers,
                        json={"character_id": 1, "message": "Check", "image": bad_img},
                    )
                    self.assertEqual(bad_res.status_code, expected_status)
        uncalled_stream.assert_not_called()

        # POST /api/chat/image enforces max_length=32_000 on message form field.
        oversized = self.client.post(
            "/api/chat/image",
            headers=headers,
            data={"character_id": "1", "message": "x" * 32_001},
            files={"file": ("p.png", io.BytesIO(b"\x89PNG"), "image/png")},
        )
        self.assertEqual(oversized.status_code, 422)

        # POST /api/tts accepts blank voice and falls back to settings.TTS_VOICE.
        fake_tts = Mock(audio=Mock(speech=Mock(create=AsyncMock(return_value=Mock(content=b"ID3")))))
        with patch.object(state, "get_tts_client", AsyncMock(return_value=fake_tts)):
            tts_res = self.client.post("/api/tts", headers=headers, json={"text": "hi", "voice": ""})
        self.assertEqual(tts_res.status_code, 200)
        self.assertEqual(fake_tts.audio.speech.create.await_args.kwargs["voice"], self.settings.TTS_VOICE)

    def test_chat_billable_tool_work_commits_credits_on_pre_prose_disconnect_and_empty_prose(self):
        self.settings.OPENROUTER_API_KEY = "test-provider-key"
        tokens = self.register_and_fund(email="billable-tools@example.test", credits=10.0)
        headers = self.headers(tokens)
        uid = tokens["user"]["id"]

        # 1) Client hangs up after billable tool runs but before any prose token -> credits committed.
        hang_up = asyncio.Event()
        search_mock = AsyncMock(return_value=[{"url": "https://example.com/a", "snippet": "ok"}])
        call_num = 0

        async def _tool_then_stall(**_request):
            nonlocal call_num
            call_num += 1
            if call_num == 1:
                async def _step1():
                    tc = types.SimpleNamespace(
                        index=0,
                        id="tc-1",
                        function=types.SimpleNamespace(
                            name="web_search", arguments='{"query":"tea"}'
                        ),
                    )
                    yield types.SimpleNamespace(
                        choices=[types.SimpleNamespace(delta=types.SimpleNamespace(tool_calls=[tc]), finish_reason="tool_calls")]
                    )
                return _step1()

            async def _step2():
                hang_up.set()
                await asyncio.Event().wait()
                yield  # pragma: no cover

            return _step2()

        client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=_tool_then_stall))
        )
        with patch.dict(sys.modules, {"openai": Mock(AsyncOpenAI=Mock(return_value=client))}):
            service = llm.LLMService(memory=Mock(recall=AsyncMock(return_value=[]), store=AsyncMock()))

        req = httpx.Request(
            "POST",
            "http://127.0.0.1:8000/api/chat",
            headers=headers,
            json={"character_id": 1, "message": "search tea"},
        )
        with patch.object(self.main, "llm_service", service), \
             patch.dict(tools.TOOL_DISPATCH, {"web_search": search_mock}):
            self._post_until_hang_up(req, hang_up)
        search_mock.assert_awaited_once()
        after_disconnect = asyncio.run(database.get_user_credits(uid))
        self.assertLess(after_disconnect, 10.0)

        # 2) Normal completion after billable tool work with 0 visible prose chunks -> commits credits.
        async def _billable_empty_stream(**kwargs):
            kwargs["on_billable_work"]()
            if False:
                yield ""  # pragma: no cover

        with patch.object(self.main, "llm_service", Mock(stream_chat=_billable_empty_stream)):
            res = self.client.post(
                "/api/chat", headers=headers, json={"character_id": 1, "message": "run tool"}
            )
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("not charged", res.text)
        self.assertLess(asyncio.run(database.get_user_credits(uid)), after_disconnect)

    def test_health_no_store_headers_and_memory_recall_truth_table(self):
        # 1) Truth table across all 5 chromadb_status values (plus unexpected string clamped to error).
        cases = (
            ("ok", 200, "ok", "ok", True),
            ("busy", 200, "ok", "busy", True),
            ("degraded", 200, "ok", "degraded", False),
            ("uninitialised", 200, "ok", "uninitialised", False),
            ("error", 503, "error", "error", False),
            ("unexpected_garbage", 503, "error", "error", False),
        )
        for probe_value, expected_http, expected_status, expected_chroma, expected_recall in cases:
            with self.subTest(probe_value=probe_value):
                fake_mm = Mock(astatus=AsyncMock(return_value=probe_value))
                with patch.object(self.main, "memory_manager", fake_mm):
                    res = self.client.get("/api/health")
                self.assertEqual(res.status_code, expected_http)
                self.assertEqual(res.headers.get("cache-control"), "no-store")
                body = res.json()
                self.assertEqual(body["status"], expected_status)
                self.assertEqual(body["database_status"], "ok")
                self.assertEqual(body["chromadb_status"], expected_chroma)
                self.assertIs(body["memory_recall_available"], expected_recall)

        # 2) Uninitialised when memory_manager is None returns 200 with no-store and recall False.
        with patch.object(self.main, "memory_manager", None):
            uninit_res = self.client.get("/api/health")
        self.assertEqual(uninit_res.status_code, 200)
        self.assertEqual(uninit_res.headers.get("cache-control"), "no-store")
        uninit_body = uninit_res.json()
        self.assertEqual(uninit_body["status"], "ok")
        self.assertEqual(uninit_body["database_status"], "ok")
        self.assertEqual(uninit_body["chromadb_status"], "uninitialised")
        self.assertIs(uninit_body["memory_recall_available"], False)

        # 3) DB failure returns 503 with Cache-Control: no-store and does not leak exception details.
        fake_ok_mm = Mock(astatus=AsyncMock(return_value="ok"))
        with patch.object(self.main, "memory_manager", fake_ok_mm), \
             patch.object(database, "check_db_health", AsyncMock(side_effect=RuntimeError("secret-db-path"))):
            db_err_res = self.client.get("/api/health")
        self.assertEqual(db_err_res.status_code, 503)
        self.assertEqual(db_err_res.headers.get("cache-control"), "no-store")
        self.assertNotIn("secret-db-path", db_err_res.text)
        db_err_body = db_err_res.json()
        self.assertEqual(db_err_body["status"], "error")
        self.assertEqual(db_err_body["database_status"], "error")
        self.assertEqual(db_err_body["chromadb_status"], "ok")
        self.assertIs(db_err_body["memory_recall_available"], True)

        with patch.object(self.main, "memory_manager", None), \
             patch.object(database, "check_db_health", AsyncMock(side_effect=TimeoutError("db hung"))):
            db_timeout_res = self.client.get("/api/health")
        self.assertEqual(db_timeout_res.status_code, 503)
        self.assertEqual(db_timeout_res.headers.get("cache-control"), "no-store")
        self.assertEqual(db_timeout_res.json()["database_status"], "error")
        self.assertEqual(db_timeout_res.json()["chromadb_status"], "uninitialised")
        self.assertIs(db_timeout_res.json()["memory_recall_available"], False)

        # 4) OpenAPI schema preserves HealthResponse with additive memory_recall_available.
        openapi = self.client.get("/openapi.json").json()
        health_200 = openapi["paths"]["/api/health"]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        self.assertEqual(health_200["$ref"], "#/components/schemas/HealthResponse")
        health_props = openapi["components"]["schemas"]["HealthResponse"]["properties"]
        self.assertEqual(health_props["memory_recall_available"]["type"], "boolean")
        self.assertIs(health_props["memory_recall_available"]["default"], True)

    def test_health_probes_run_in_parallel(self):
        from app.routers import system

        async def _verify_parallel() -> None:
            db_started = asyncio.Event()
            chroma_started = asyncio.Event()

            async def _db_probe() -> bool:
                db_started.set()
                await asyncio.wait_for(chroma_started.wait(), timeout=1.0)
                return True

            async def _chroma_probe() -> str:
                chroma_started.set()
                await asyncio.wait_for(db_started.wait(), timeout=1.0)
                return "ok"

            fake_mm = Mock(astatus=_chroma_probe)
            req = types.SimpleNamespace(app=self.main.app)
            with patch.object(self.main, "memory_manager", fake_mm), \
                 patch.object(database, "check_db_health", _db_probe):
                res = await system.health_check(req)

            self.assertTrue(db_started.is_set())
            self.assertTrue(chroma_started.is_set())
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.headers.get("cache-control"), "no-store")
            payload = json.loads(res.body)
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["database_status"], "ok")
            self.assertEqual(payload["chromadb_status"], "ok")
            self.assertIs(payload["memory_recall_available"], True)
            self.assertEqual(system._inflight_health_probes, {})

        asyncio.run(_verify_parallel())

    def test_health_single_flight_coalescing_and_shielded_cancellation(self):
        from app.routers import system

        async def _verify_coalescing_and_shield() -> None:
            req = types.SimpleNamespace(app=self.main.app)

            # Part A: 5 concurrent callers share 1 in-flight probe; next call probes fresh (no stale cache).
            db_entered = asyncio.Event()
            chroma_entered = asyncio.Event()
            release_batch = asyncio.Event()
            db_calls = 0
            chroma_calls = 0

            async def _gated_db() -> bool:
                nonlocal db_calls
                db_calls += 1
                if db_calls == 1:
                    db_entered.set()
                    await release_batch.wait()
                return True

            async def _gated_chroma() -> str:
                nonlocal chroma_calls
                chroma_calls += 1
                if chroma_calls == 1:
                    chroma_entered.set()
                    await release_batch.wait()
                    return "ok"
                return "degraded"

            fake_mm = Mock(astatus=_gated_chroma)
            with patch.object(self.main, "memory_manager", fake_mm), \
                 patch.object(database, "check_db_health", _gated_db):
                tasks = [asyncio.create_task(system.health_check(req)) for _ in range(5)]
                await asyncio.wait_for(
                    asyncio.gather(db_entered.wait(), chroma_entered.wait()),
                    timeout=1.0,
                )
                await asyncio.sleep(0)
                self.assertEqual(db_calls, 1)
                self.assertEqual(chroma_calls, 1)
                self.assertEqual(len(system._inflight_health_probes), 1)

                release_batch.set()
                responses = await asyncio.wait_for(asyncio.gather(*tasks), timeout=1.0)

                self.assertEqual(len(responses), 5)
                for res in responses:
                    self.assertEqual(res.status_code, 200)
                    self.assertEqual(res.headers.get("cache-control"), "no-store")
                    body = json.loads(res.body)
                    self.assertEqual(body["chromadb_status"], "ok")
                    self.assertIs(body["memory_recall_available"], True)
                self.assertEqual(system._inflight_health_probes, {})

                # Sequential call after completion must execute a fresh live probe (zero TTL caching).
                follow_up = await system.health_check(req)
                self.assertEqual(db_calls, 2)
                self.assertEqual(chroma_calls, 2)
                self.assertEqual(follow_up.status_code, 200)
                self.assertEqual(follow_up.headers.get("cache-control"), "no-store")
                follow_body = json.loads(follow_up.body)
                self.assertEqual(follow_body["chromadb_status"], "degraded")
                self.assertIs(follow_body["memory_recall_available"], False)
                self.assertEqual(system._inflight_health_probes, {})

            # Part B: Cancelling one coalesced caller must NOT cancel the shared probe for peers.
            shield_entered = asyncio.Event()
            release_shield = asyncio.Event()
            shield_db_calls = 0
            shield_chroma_calls = 0

            async def _shield_db() -> bool:
                nonlocal shield_db_calls
                shield_db_calls += 1
                shield_entered.set()
                await release_shield.wait()
                return True

            async def _shield_chroma() -> str:
                nonlocal shield_chroma_calls
                shield_chroma_calls += 1
                await release_shield.wait()
                return "busy"

            shield_mm = Mock(astatus=_shield_chroma)
            with patch.object(self.main, "memory_manager", shield_mm), \
                 patch.object(database, "check_db_health", _shield_db):
                caller_1 = asyncio.create_task(system.health_check(req))
                caller_2 = asyncio.create_task(system.health_check(req))
                await asyncio.wait_for(shield_entered.wait(), timeout=1.0)
                await asyncio.sleep(0)

                caller_1.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await caller_1

                release_shield.set()
                res_2 = await asyncio.wait_for(caller_2, timeout=1.0)

                self.assertEqual(shield_db_calls, 1)
                self.assertEqual(shield_chroma_calls, 1)
                self.assertEqual(res_2.status_code, 200)
                self.assertEqual(res_2.headers.get("cache-control"), "no-store")
                body_2 = json.loads(res_2.body)
                self.assertEqual(body_2["status"], "ok")
                self.assertEqual(body_2["database_status"], "ok")
                self.assertEqual(body_2["chromadb_status"], "busy")
                self.assertIs(body_2["memory_recall_available"], True)
                self.assertEqual(system._inflight_health_probes, {})

            # Part C: Solo caller cancellation still cleans up the background shielded task cleanly.
            solo_entered = asyncio.Event()
            release_solo = asyncio.Event()

            async def _solo_db() -> bool:
                solo_entered.set()
                await release_solo.wait()
                return True

            async def _solo_chroma() -> str:
                await release_solo.wait()
                return "ok"

            solo_mm = Mock(astatus=_solo_chroma)
            with patch.object(self.main, "memory_manager", solo_mm), \
                 patch.object(database, "check_db_health", _solo_db):
                solo_caller = asyncio.create_task(system.health_check(req))
                await asyncio.wait_for(solo_entered.wait(), timeout=1.0)
                solo_caller.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await solo_caller

                pending = list(system._inflight_health_probes.values())
                self.assertEqual(len(pending), 1)
                release_solo.set()
                await asyncio.wait_for(asyncio.gather(*pending), timeout=1.0)
                self.assertEqual(system._inflight_health_probes, {})

        asyncio.run(_verify_coalescing_and_shield())


if __name__ == "__main__":
    unittest.main()
