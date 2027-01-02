# AI Companion — Codebase Map

This document maps the repository layout and primary data flows.

## Directory Structure

```
AI_Companion/
├── .env.example                      # Environment template (copy to .env)
├── .github/workflows/                # CI: backend.yml & frontend.yml
├── Caddyfile                         # Production reverse proxy (TLS, CSP, stdout logs)
├── docker-compose.yml                # Dev orchestration (127.0.0.1 ports, --reload)
├── docker-compose.production.yml     # Prod orchestration (Caddy + internal expose)
├── AGENTS.md                         # Agent guidelines & interaction boundaries
├── docs/                             # Project overview, auth, coding standards, iOS guide
│
├── backend/
│   ├── Dockerfile                    # Non-root appuser, CUDA 12.2.2, Python 3.11, Playwright
│   ├── .dockerignore
│   ├── requirements.txt              # Runtime Python packages
│   ├── requirements-test.txt         # Pinned lightweight test dependencies
│   ├── app/
│   │   ├── main.py                   # FastAPI app, lifespan, CORS, X-Request-ID, router mounting
│   │   ├── config.py                 # Pydantic Settings + production validators
│   │   ├── state.py                  # Shared app.state accessors & graceful shutdown cleanup
│   │   ├── auth.py                   # JWT creation/refresh, bcrypt, trusted-proxy IP & AuthRateLimiter
│   │   ├── rate_limit.py             # Shared sliding-window rate limiter (IPv6 /64 normalized)
│   │   ├── http_utils.py             # Bounded upload/body readers, log sanitization & safe image serving
│   │   ├── database.py               # Async SQLite (WAL, PRAGMA user_version, atomic credits/claims)
│   │   ├── schemas.py                # Pydantic v2 request & response schemas
│   │   ├── ssrf.py                   # Shared public-URL & hop-by-hop redirect SSRF validator
│   │   ├── characters.py             # Default character seeds
│   │   ├── companion.py              # Opt-in Companion Mode affection tiers, scoring, expression tag parser & directive
│   │   ├── stt.py                    # Speech-to-text (local Faster Whisper + cloud STT)
│   │   ├── llm.py                    # OpenRouter streaming chat, tool dispatch, prompt assembly
│   │   ├── memory.py                 # ChromaDB vector memory per character
│   │   ├── sandbox.py                # Scrubbed-env subprocess sandbox (killpg, pipe drain, cap)
│   │   ├── skills.py                 # Dynamic Python skill loader with name regex & rollback
│   │   ├── browser.py                # Shared locked Playwright BrowserService + SSRF route guard
│   │   ├── tools.py                  # Async tools (web_search, read_webpage, PDF, email, etc.)
│   │   ├── agents.py                 # Specialist agents (Research, Writer, Code, Analysis)
│   │   ├── orchestrator.py           # Multi-agent planner & SSE orchestrator
│   │   ├── research.py               # Deep research pipeline & background job runner
│   │   ├── payments.py               # Stripe, PayPal, BTCPay webhooks & credit packs
│   │   ├── crypto_swap.py            # Simulated crypto-to-USDC spot-rate logger (no live trades)
│   │   ├── notifications.py          # VAPID Web Push sender
│   │   ├── avatar_generator.py       # 2D image avatar generator (IMAGE_API_KEY)
│   │   ├── avatar3d_service.py       # Ready Player Me 3D avatar generator
│   │   └── routers/                  # Modular domain routers:
│   │       ├── system.py             # /api/health, /api/config
│   │       ├── auth.py               # /api/auth/*
│   │       ├── characters.py         # /api/characters/*
│   │       ├── chat.py               # Chat, history, uploads, and chat PDF downloads
│   │       ├── media.py              # /api/stt, /api/tts
│   │       ├── tools.py              # /api/code/execute*, /api/agent/research*, /api/memory/search
│   │       ├── agents.py             # /api/agents/orchestrate
│   │       ├── skills.py             # /api/skills*
│   │       ├── browser.py            # /api/browser/*
│   │       ├── payments.py           # /api/payments/*
│   │       └── notifications.py      # /api/notifications/*
│   ├── skill_examples/               # Optional skills to copy into the skills folder (video_clip)
│   └── tests/                        # unittest suite
│
└── frontend/
    ├── Dockerfile                    # Dev Vite image
    ├── Dockerfile.prod               # Multi-stage build + pinned serve@14.2.4
    ├── .dockerignore
    ├── package.json                  # React 18, Vite 6, Three.js / R3F, lucide-react
    ├── index.html                    # Entry HTML + single /manifest.json link
    ├── vite.config.js                # Vite + Workbox PWA config + /api dev proxy
    ├── public/
    │   ├── manifest.json             # Single PWA manifest (shortcuts: /?mode=voice, /?tab=characters)
    │   ├── offline.html              # Offline health probe & URL/fragment restoration
    │   ├── offline.js                # CSP-safe offline recovery probe & exponential backoff script
    │   ├── sw-push.js                # Web Push & notificationclick handler
    │   ├── avatars/                  # Default GLB 3D avatars
    │   └── icons/                    # PWA icons
    ├── src/
    │   ├── main.jsx
    │   ├── index.css                 # Dark glassmorphic design system & responsive layout
    │   ├── App.jsx                   # Root layout, auth state, character & panel state
    │   ├── api.js                    # Tab-scoped sessionStorage & single-flight refresh client
    │   ├── pwaNavigation.js          # Workbox navigation matcher & 5xx fallback hook
    │   ├── utils/                    # SSE stream reader, markdown/PDF, companion, avatarUrl, avatar motion, lazyChunk, Stage captions, streamed speech/barge-in, voiceSettings, audioPlayback, paymentSession, codePanel, healthStatus utils
    │   ├── components/               # UI components, LazyLoadBoundary, HumanAvatar3D (+ lazy Avatar3DScene) & lazy accessible modals/drawers
    │   └── hooks/                    # useSSE, useBackgroundAudio, useAvatarAudio, useSentiment, useDialogFocus, usePrefersReducedMotion, useHealthStatus
    └── tests/                        # node:test suite (agentPanel, api, avatarModel, avatarMotion, codePanel, companion, createCharacter, healthStatus, lazyChunk, paymentSession, pwa, reportMarkdown, researchPolling, speechStream, sse_and_ui, stage)
```

## Key Data Flows

### Text & Image Chat Flow
1. Frontend checks tab-scoped session (`apiFetch`) and streams `POST /api/chat` (JSON) or `POST /api/chat/image` (multipart upload capped at `MAX_UPLOAD_BYTES`).
2. For image uploads, the backend validates MIME type, persists the image under `DATA_DIR/uploads/{uuid}.{ext}`, passes a transient data URI to `LLMService.stream_chat()`, and persists `/api/uploads/{filename}` (never raw base64) in SQLite.
3. `LLMService.stream_chat()` loads recent messages, recalls relevant memories, routes the request to `character.model_override` when set (with billing tier classified against that effective model), and (when `companion_mode` is enabled on the character) loads the signed-in account's `character_relationships` row. `build_messages()` combines the character prompt, the greeting that opened the conversation (quoted, because some models reject a history that starts with the assistant), optional server-generated companion relationship and expression-tag directive, and the app's non-clinical boundary while keeping recalled memories in an untrusted reference message outside the system prompt.
4. `_stream_reply()` runs the tools a response asks for and sends the results back, for at most `_MAX_TOOL_STEPS` steps or `_TOOL_TIME_BUDGET_SECONDS`; the last request sets `tool_choice` to `none`. Every request carries the tool list and any `reasoning_details` the model returned, because some providers reject a follow-up without them. A model that refuses tools outright is asked again without them; other refusals of a character's own model become a `ChatModelError` with a message the user can act on. After the first step, `tools.follow_up_tool_error()` allows only tools that cannot send chat details to an address a web page chose. When `companion_mode` is enabled, `ExpressionTagFilter` strips `[emotion:..., action:...]` tags anywhere in the reply, including unknown values, and emits typed `chat_emotion` SSE events without storing the raw tags in chat history.
5. Content chunks use `data: {"text": "..."}\n\n` by default. `stream_format=legacy` opts into raw text with each physical line `data:`-prefixed so embedded newlines cannot escape the event; literal `[DONE]` text is emitted as a JSON text envelope, typed PDF/affection/emotion events are JSON-mode only, and legacy streams end by connection close rather than a `[DONE]` sentinel. Errors emit `data: {"error": "..."}\n\n`; JSON streams terminate with `data: [DONE]\n\n`. When the client hangs up mid-reply, the user message and the text so far are saved without advancing affection.
6. `ChatArea.jsx` parses SSE envelopes safely (preserving numeric/boolean JSON tokens), renders inline markdown (`**bold**`, `` `code` ``, `http(s)` links) with pure React elements (no `dangerouslySetInnerHTML`), displays optional per-character greetings and quick-action prompt chips, applies per-character `voice_id` overrides for TTS, streams completed sentences through `utils/speechStream.js` (`createSentenceStreamSplitter` + `createSpeechQueue`, auto-on for browser TTS and opt-in with single-item look-ahead prefetch for cloud TTS), supports an avatar-first Stage Mode that fills the app window, with a collapsible history drawer and live captions while keeping `HumanAvatar3D` and `VoiceRecorder` mounted, wires echo-resistant voice barge-in (`createEchoTracker` and `evaluateBargeIn` in `VoiceRecorder.jsx`, `removeCompanionEcho` for the transcript) to interrupt active generation/speech, drives `HumanAvatar3D` poses/actions from typed `chat_emotion` events (`utils/avatarModel.js` copies the GLB together with its skeleton, and `utils/avatarMotion.js` holds the poses and gestures), updates the opt-in `CompanionMeter` on typed `chat_affection` events, and fetches `/api/uploads/*` images through `apiFetch()` into tracked `blob:` URLs revoked on cleanup.
7. In authenticated text chat, `generate_pdf` stages PDF bytes in memory. SQLite saves them in `chat_pdfs` in the same transaction as the assistant message. The stream emits `{"type":"chat_pdfs","text":"","pdf_ids":[...]}` (and, for companion-mode characters, `{"type":"chat_affection","text":"",...}` after an atomic `record_companion_interaction()` update) before `[DONE]`, and history includes those IDs only for the generating account. The same account can fetch `GET /api/chat/pdfs/{pdf_id}` through `apiFetch()`; the model does not receive paths or download IDs.

### Agent Orchestration Flow
1. `POST /api/agents/orchestrate` plans tasks, runs the agents, merges their results, and streams each step as a JSON event.
2. `generate_pdf` stages bytes on the agent, as in chat. Runs are not stored, so `task_completed` carries them as base64 in `pdfs`. `AgentPanel.jsx` is lazy-loaded on first open (`hasOpenedAgents`) and then stays mounted while hidden (closing or switching panels only hides it), so closing or switching panels does not cancel the stream or discard local results/PDFs; explicit Cancel aborts the stream and marks unfinished tasks failed. Results remain unstored and do not survive page reload or logout.

### Deep Research Flow
1. `POST /api/agent/research` reserves credits, records a `research_jobs` row with their cost, and returns its `job_id`.
2. `ResearchJobRunner` runs the job in the background and saves the report before the credits are kept.
3. `database.fail_research_jobs()` marks a job failed and returns its credits in one transaction, so they are returned exactly once. Errors and shutdowns settle their own job; startup settles any job a killed process left behind. This assumes one backend process per database, as both Compose files run.
4. `GET /api/agent/research` lists the account's jobs newest first (paginated via optional `limit` and `offset` with a `has_more` flag), `GET /api/agent/research/{job_id}` returns progress and the report, and `/pdf` renders it in memory with `tools.render_pdf_bytes()`. Other accounts get `404`.
5. `DELETE /api/agent/research/{job_id}` only removes finished jobs, because an unfinished row still holds the credits to return.
6. `ResearchPanel.jsx` polls sequentially (via `utils/researchPolling.js`) while a job is unfinished without overlapping slow requests, supports loading older pages, and renders reports through `utils/reportMarkdown.js`. Reports quote untrusted pages, so they are never treated as HTML and only `http(s)` links are clickable.

### Authentication & Billing Flow
- `require_api_user` protects all `/api/*` routes except explicit public endpoints in `PUBLIC_ENDPOINTS`.
- `POST /api/auth/refresh` preserves `HTTPException` (`401`) for invalid/expired tokens while surfacing unexpected backend errors as HTTP `500` so `api.js` retains the tab session across transient outages.
- `PaymentService` verifies Stripe and BTCPay webhooks via HMAC signatures (fail-closed when secrets are unset), binds PayPal order capture and invoice reads to `payment["user_id"] == user["id"]`, performs live read-through reconciliation on `GET /api/payments/invoice/{invoice_id}` for pending Stripe Checkout Sessions, PayPal orders (auto-capturing on `APPROVED`), and BTCPay invoices (with a 2s per-invoice upstream cooldown and 30 req/60s per-user rate limit), and uses single-transaction `database.claim_and_credit_payment()` / `fail_payment()` transitions so credits are minted atomically at most once. `PaymentModal.jsx` and `utils/paymentSession.js` persist pending invoices per user in tab `sessionStorage`, resume immediate polling on tab visibility or modal reopen, back off on `429 Retry-After`, and expose manual **Check Status Now** recovery after timeouts or transient errors without auto-reopening checkout.

### System Health & Recall Visibility Flow
- `GET /api/health` is public (`Cache-Control: no-store`), runs bounded SQLite and ChromaDB probes in parallel with single-flight in-flight coalescing (`asyncio.shield`), returns HTTP `200` with `memory_recall_available` when SQLite is healthy and ChromaDB is `ok`/`busy`/`degraded`/`uninitialised`, and returns HTTP `503` when SQLite or ChromaDB reports `error`.
- `App.jsx` owns a single `useHealthStatus` hook (normalized via `utils/healthStatus.js`) that parses JSON on both `200` and `503`, pauses while hidden or offline, backs off exponentially when unreachable, resets backoff on `online`, and feeds both the clickable `StatusBar` indicator and the `SettingsPanel` System Health readout (SQLite + ChromaDB badges and manual **Refresh Status**).
- `vite.config.js` splits long-lived vendor bundles via `utils/lazyChunk.js` (`vendor-react` eager; `vendor-three` and `vendor-r3f` async-only and excluded from Workbox SW precache), while `Avatar3DScene`, `CodePanel`, and secondary modals/drawers lazy-load behind `LazyLoadBoundary` with retryable chunk recovery.
