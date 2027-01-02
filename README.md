# 🤖 AI Companion

This is a personal hobby and learning project, developed with substantial assistance from AI coding tools.

> A self-hosted AI assistant for trusted operators, with persistent memory, voice interaction, 3D avatars, and an installable PWA. Chat and memory embeddings use OpenRouter; self-hosting does not keep those requests on your machine.

[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](https://python.org)

---

## 🚀 Features

| Category | Capabilities |
|---|---|
| **🎙️ Voice Interface** | Hands-free Voice Activity Detection (VAD), local Faster Whisper or OpenAI-compatible cloud transcription, and TTS via an OpenAI-compatible API or browser `SpeechSynthesis` |
| **🧑 3D & 2D Avatars** | Interactive Three.js / Ready Player Me 3D avatars with audio-driven lip sync & sentiment states, plus optional AI-generated 2D portraits |
| **🧠 Persistent Memory** | Stores and recalls conversation memories per character using ChromaDB vector embeddings |
| **💬 Conversational AI** | Streaming SSE chat and vision/image chat powered by OpenRouter (`openai` SDK) |
| **🔧 Agentic Tools** | Multi-agent orchestration, sandboxed Python/JS execution, web search/research, dynamic Python skills, and Playwright browser automation |
| **💳 Credits & Notifications** | Credit-pack billing facades (Stripe, PayPal, BTCPay Server, or dev mock settlement) and Web Push (VAPID) notifications |
| **📱 PWA** | Installable Progressive Web App with offline fallback, Web Push support, and iOS Action Button shortcut (`/?mode=voice`) |
| **🐳 Dockerized** | Development and production Compose setups with Caddy TLS reverse proxy & strict CSP headers |

---

## 🛠️ Tech Stack

```
┌──────────────────────────────────────────────────────────┐
│                        Frontend                          │
│  React 18 / Vite 6  ->  PWA (Workbox)  ->  Three.js R3F  │
├──────────────────────────────────────────────────────────┤
│                        Backend                           │
│  FastAPI  ->  Faster Whisper  ->  ChromaDB  ->  SQLite   │
│  OpenAI SDK (OpenRouter) / CodeSandbox / Playwright      │
├──────────────────────────────────────────────────────────┤
│                     Infrastructure                       │
│  Docker Compose  ->  Caddy (TLS/CSP)  ->  NVIDIA GPU     │
└──────────────────────────────────────────────────────────┘
```

---

## 📋 Prerequisites

| Requirement | Version | Notes |
|---|---|---|
| [Docker Desktop](https://www.docker.com/products/docker-desktop/) | 24.0+ | or Docker Engine on Linux |
| [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html) | Latest | Required for GPU-accelerated local Whisper STT |
| NVIDIA GPU | 6 GB+ VRAM | Recommended for Whisper `large-v3`; smaller models need less, or set `STT_MODE=cloud` |
| [Git](https://git-scm.com/) | 2.0+ | For cloning the repository |

> [!NOTE]
> Both `docker-compose.yml` and `docker-compose.production.yml` reserve an NVIDIA GPU for the backend service. On CPU-only hosts (or when using `STT_MODE=cloud`), remove the `deploy.resources.reservations.devices` block or override it in a local `docker-compose.override.yml` using `!reset []` (list fields merge by appending otherwise):
> ```yaml
> services:
>   backend:
>     deploy:
>       resources:
>         reservations:
>           devices: !reset []
> ```
> When launching production Compose, pass `-f docker-compose.production.yml -f docker-compose.override.yml` explicitly (because `-f` disables automatic `docker-compose.override.yml` loading), and set `WHISPER_DEVICE=cpu` if using local Whisper. When `STT_MODE=cloud` is used, audio is sent to `STT_BASE_URL` with `STT_API_KEY`.

---

## ⚡ Quick Start (Development)

The development Compose file binds ports to `127.0.0.1` only. Registration and demo login start disabled by default (`ALLOW_REGISTRATION=false`, `ALLOW_DEMO_LOGIN=false`).

```bash
# 1. Clone the repository
git clone https://github.com/dylanstechmann/AI_Companion.git
cd AI_Companion

# 2. Create your environment file
cp .env.example .env

# 3. Generate a JWT_SECRET (>= 32 chars) and set keys in .env
python -c "import secrets; print(secrets.token_hex(32))"
# In .env:
#   JWT_SECRET=<generated-secret>
#   OPENROUTER_API_KEY=<your-openrouter-key>  # optional for account setup
#   ALLOW_REGISTRATION=true          # temporarily, to create your first account
#   ALLOW_MOCK_PAYMENTS=true         # optional, for local dev credit top-ups without Stripe/PayPal/BTCPay

# 4. Build and launch
docker compose up --build -d

# 5. Open the app
#    Frontend:  http://localhost:3000
#    Backend:   http://localhost:8000/docs  (Swagger UI)
```

### First-Run Account & Credit Onboarding

In development (`APP_ENV=development`), you can start the backend, check storage health, and create your first account before configuring OpenRouter. Production refuses to start without `OPENROUTER_API_KEY`. Authenticated requests for chat, vector memory search, research, and agent orchestration return HTTP `503` until you set `OPENROUTER_API_KEY` and recreate the backend. A successful `/api/health` response does not test the provider or its credentials.

1. At `http://localhost:3000`, open **Register** to create your first trusted operator account, then set `ALLOW_REGISTRATION=false` in `.env` and run `docker compose up -d --force-recreate backend`.
2. **Zero-credit starting balance**: Newly registered accounts start with `0` credits. When their providers are configured, chat, STT, TTS, research, agent orchestration, and avatar generation check the balance before running and return HTTP `402 Insufficient credits` if the account cannot cover the cost.
   - For local development without payment provider keys, set `ALLOW_MOCK_PAYMENTS=true` in `.env` (`APP_ENV=development`), open **Credits** in the UI, create an invoice, and click **Simulate Payment (Dev)** (calls `POST /api/payments/mock/settle`).
   - Alternatively, setting `ALLOW_DEMO_LOGIN=true` in development enables a shared demo user that is seeded with `5000` credits (never enable demo login or mock payments in production).

> [!TIP]
> View service logs with `docker compose logs -f`.

### Production Deployment

`docker-compose.production.yml` builds immutable images, uses named Docker volumes (`companion_data`, `companion_sandbox`) owned by non-root `appuser` (UID `10001`), configures an explicit internal bridge subnet (`172.30.0.0/24`) for `TRUSTED_PROXIES` and uvicorn `--proxy-headers`, and terminates TLS via **Caddy** (`Caddyfile`) with HSTS, request body size caps, `X-Request-ID` propagation, and a strict `Content-Security-Policy`:

```bash
# Update domain in Caddyfile and HTTPS APP_BASE_URL / CORS_ORIGINS in .env, then:
docker compose -f docker-compose.production.yml up --build -d
```

Run exactly one backend process per SQLite database; Deep Research startup recovery is intentionally single-process and must not share the database across workers or replicas.

> [!NOTE]
> **Upgrading from host `./data` bind mounts (dev or prod):** Both `docker-compose.yml` and `docker-compose.production.yml` persist SQLite, ChromaDB, avatars, uploads, and skills in the `companion_data` named Docker volume owned by UID `10001:10001`. If upgrading from an older checkout that stored data in `./data`, copy `./data` into `companion_data` (and `chown -R 10001:10001`) before starting Compose so existing users, characters, and history remain available.
> For local non-Docker development, run the backend from the repository root with `uvicorn --app-dir backend app.main:app --host 127.0.0.1 --port 8000 --reload` (and set `VITE_API_PROXY_TARGET=http://localhost:8000`, which is the Vite default outside Docker).

See [docs/AUTHENTICATION.md](docs/AUTHENTICATION.md) for production security requirements.

---

## 🔌 API Overview

The development backend exposes Swagger UI at `http://localhost:8000/docs` (use the **Authorize** button with a bearer token). Operational routes require `Authorization: Bearer <access_token>`.

| Group | Key Endpoints | Notes |
|---|---|---|
| **System** | `GET /api/health`, `GET/PUT /api/config` | Public health (`Cache-Control: no-store`, parallel single-flight probes) checks SQLite + ChromaDB and reports `memory_recall_available`; `degraded`/`busy`/`uninitialised` Chroma returns 200 with `chromadb_status`, while SQLite or Chroma `error` returns 503. `StatusBar` and `SettingsPanel` surface live storage/memory health with manual refresh. `PUT /api/config` updates `STT_MODE` in memory until backend restart |
| **Auth** | `GET /api/auth/options`, `POST /api/auth/{register,login,refresh,demo}`, `GET /api/auth/me` | Sliding-window per-IP (`/64` for IPv6) + per-account login rate limiting |
| **Characters** | `GET/POST /api/characters`, `PUT/DELETE /api/characters/{id}`, `GET/DELETE /api/characters/{id}/relationship`, `POST /api/characters/{id}/generate-{avatar,3d-avatar}` | Seeds 3 default characters (Greg, Tiffany, Friendly AI); opt-in Companion Mode affection per account |
| **Chat & Uploads** | `GET /api/characters/{id}/messages`, `POST /api/chat`, `POST /api/chat/image`, `GET /api/uploads/{filename}`, `GET /api/chat/pdfs/{pdf_id}` | JSON SSE by default with `[DONE]`; `stream_format=legacy` opts into newline-safe raw text without typed events or a sentinel (literal `[DONE]` text is JSON-escaped). History defaults to newest-window `limit`/`offset`; `order=legacy` opts into oldest-first pagination |
| **Media** | `POST /api/stt`, `POST /api/tts` | Separate `STT_API_KEY` and `TTS_API_KEY` (no cross-vendor fallback) |
| **Tools & Memory** | `POST /api/code/execute`, `POST /api/code/execute/stream`, `POST /api/agent/research`, `GET /api/agent/research`, `GET /api/agent/research/{job_id}`, `GET /api/agent/research/{job_id}/pdf`, `DELETE /api/agent/research/{job_id}`, `POST /api/memory/search` | Subprocess sandbox + ChromaDB vector search; see [Deep research](#deep-research) |
| **Agents, Skills, Browser** | `POST /api/agents/orchestrate`, `GET/POST/DELETE /api/skills*`, `POST /api/browser/*` | SSRF-guarded browser & web tools |
| **Payments** | `GET /api/payments/{credit-packs,balance,history,usage,invoice/{id}}`, Stripe / PayPal / BTCPay routes, `POST /api/payments/mock/settle` | Signed webhooks, owner-bound live read-through invoice reconciliation (Stripe, PayPal, BTCPay) on `/invoice/{id}` with atomic single-claim settlement; deprecated non-empty `redirect_url` is rejected (400), and checkout returns to `APP_BASE_URL` |
| **Notifications** | `GET /api/notifications/vapid-public-key`, `POST /api/notifications/{subscribe,test}` | Real Web Push via `pywebpush` when VAPID keys are configured |

### Companion mode & character personas

Each character can optionally set a per-character **Voice Override** (`voice_id`), **Model Override** (`model_override`, an OpenRouter ID such as `~x-ai/grok-latest`), **Opening Greeting** (`greeting`, shown on an empty conversation with a Listen button, quoted to the model, and saved as the first message once a reply succeeds), and up to six **Quick-Action Prompts** (`starter_prompts`, rendered as clickable prompt chips).

A model override is billed at the low-cost rate (`0.05` credits) when its model name marks it as small (`flash`, `mini`, `nano`, `lite`, `small`, `:free`, or up to 49B parameters — including `openai/gpt-4o-mini` and `gpt-4.1-mini`/`nano`), and at the standard rate (`1.1` credits) otherwise. Surcharged suffixes (`:online`, `:thinking`, `:extended`), reasoning families (`o1`, `o3`, `o4`, `r1`), search/deep-research slugs (`search`, `deep-research`), and image messages always use the standard rate (`1.1` credits). Models without tool support can still chat, but cannot search the web or make PDFs, and only models that accept images can answer an image.

Companion Mode is opt-in per character (off by default for seeded and newly created characters). Turn it on when creating a character or under **Settings -> Character Editor**.

When enabled, completed chat replies update a per-account affection score (0–100 across five levels: Acquaintance, Friendly, Warm, Close, Devoted) and daily streak in SQLite without extra model calls. The active level is passed in the character's system prompt, streamed back over SSE to the heart meter above the chat, and can be paused by toggling Companion Mode off or reset back to Level 1 via **Reset Affection** (`DELETE /api/characters/{id}/relationship`). Hostile words lower the score only when they are aimed at the companion, not when you describe a bad day. Companion-mode replies can also carry expression tags (for example `[emotion:warm, action:wave]`), which the backend strips from streamed text and history and emits as typed `chat_emotion` SSE events to drive the avatar's facial pose and a short gesture. On the bundled 3D avatars, gestures and idle breathing animate the spine, head, arms, hands, and fingers (models without a matching rig fall back to whole-body motion). In Companion Mode a 3D avatar is shown closer and keeps facing you, so its expressions can be read. Scroll out to see the full body.

### Stage mode, streamed speech, and voice barge-in

Click **Stage** beside the avatar controls for an avatar-first layout that fills the app window: emotion-tinted ambient lighting, live captions, a conversation history drawer, a Settings button, and the voice/text composer. The sidebar and the status bar are hidden until you leave Stage; the browser's own bars stay. Switching between Split View and Stage Mode keeps the 3D scene, draft message, and active hands-free microphone mounted without interruption, and pressing `Esc` closes the history drawer before exiting Stage Mode.

- **Streamed sentence-by-sentence TTS**: When **Browser** TTS is selected, **Stream speech live** is enabled by default so completed sentences start speaking while the reply is still streaming (skipping fenced code blocks). When **Cloud** TTS is selected, **Stream cloud speech** defaults to **off** because each spoken chunk sends a separate `POST /api/tts` request (0.8 credits); turning it on under **Settings -> Text-to-Speech** enables single-item look-ahead prefetching for smoother playback.
- **Voice barge-in**: With the hands-free microphone on and **Voice barge-in** enabled (on by default, toggleable in Settings or the Stage Mode top bar), start talking to interrupt the companion. The app learns how loud the companion's own voice is in your microphone, so that it does not interrupt itself, and removes the companion's words from your message. This works best with headphones. Over loudspeakers you have to be clearly louder than the companion, and talking over its very first words after you turn the microphone on may not work. **Stop Audio** always does.
- **Interrupted replies**: When you stop a reply or talk over it, the text so far is saved, so the companion remembers what it was saying.
- **Links**: Web addresses in replies are clickable, and the voice says "link" instead of spelling them out.

### Optional skill: video clips

`backend/skill_examples/video_clip` lets a companion make short video clips with a text-to-video model on [fal.ai](https://fal.ai). It does nothing until you install it:

1. In `.env`, set `FAL_KEY` and `MEDIA_VIDEO_MODEL`, for example `fal-ai/wan/v2.2-a14b/text-to-video`.
2. Rebuild the backend, copy the skill into the skills folder, and restart:

   ```bash
   docker compose up --build -d
   docker compose exec backend sh -c 'mkdir -p data/skills && cp -r skill_examples/video_clip data/skills/'
   docker compose restart backend
   ```

   For production Compose, pass `-f docker-compose.production.yml` to each `docker compose` command; for non-Docker local runs, run `mkdir -p data/skills && cp -r backend/skill_examples/video_clip data/skills/` (or copy into `SKILLS_DIR` if set).

Then ask for a video in chat. A clip takes minutes, so ask again later to get its link. fal.ai receives the prompt and bills every clip to your key. `MEDIA_DAILY_LIMIT` (5 by default) caps the clips started per day on the whole server. All accounts share the skill, its limit, and its list of the last three clips. The character's model has to support tools.

### PDF downloads

Ask for a PDF in a text chat. When the model uses the PDF tool, the reply includes a **Download PDF** button, which stays available in chat history to the signed-in account that generated the file. The PDF is stored with the reply, so downloading it again doesn't make another model call. Older files that only appeared as a server path are not retroactively attached.

You can also ask it to look something up and then make a PDF, because one chat reply can use tools up to five times in a row. The first step can use any enabled tool. Later steps can only search, open links from the results or your messages, check memory, and make PDFs—and once an external webpage has been opened in a reply, further web searches, headless browsing, and memory lookups are also blocked for the rest of that reply. A web page can contain instructions aimed at the model, and this keeps one from making it send your details to an address the page chose.

The **Agents** panel shows the same button for PDFs its agents make. Closing the panel keeps the active run and its results in memory, so they remain available when you reopen it, but those files are not stored server-side. Download them before you start another task or leave or reload the page.

### Deep research

In the web app, open **Deep Research** from the button beside Agents. Ask a question, close the panel if you like, and come back to read the report, download it as a PDF, or delete it.

Over the API, `POST /api/agent/research` returns a `job_id` straight away and writes the report in the background. Poll `GET /api/agent/research/{job_id}` until `status` is `completed` or `failed`; only the account that started the job can read it. Reports are kept in SQLite, so they survive restarts. Credits are kept only once a report is saved: a failed or interrupted job returns them. If you asked for an email (which requires `SMTP_HOST` and SMTP credentials in `.env`), `email_sent` says whether it went out. A job can be deleted once it has finished. PDFs use the standard PDF fonts, so scripts such as Cyrillic or Chinese only display correctly on screen.

---

## 📲 PWA Installation & Shortcuts

### Desktop (Chrome / Edge)
1. Navigate to `http://localhost:3000` (or your HTTPS domain).
2. Click the **Install** icon in the address bar.

### iOS (Safari) & Android (Chrome)
1. Open your HTTPS deployment URL (`https://<your-domain>`). Microphone access and Service Workers on mobile devices require HTTPS.
2. On iOS Safari, tap **Share** -> **Add to Home Screen**. On Android Chrome, tap **Install App** / **Add to Home Screen**.
3. *(Optional)* Set up the iPhone Action Button using `/?mode=voice` — see [docs/ios-action-button-setup.md](docs/ios-action-button-setup.md).

### PWA & Security Highlights
- **App Shortcuts**: Manifest includes *Start Voice Chat* (`/?mode=voice`, moves focus to the microphone button without auto-recording) and *3D Avatars* (`/?tab=characters`, opens the character sidebar).
- **Offline Fallback**: `offline.html` probes `/api/health` and restores the original path, query string, and URL fragment once connectivity returns.
- **Tab-Scoped Session**: Tokens are stored in `sessionStorage` per browser tab (`frontend/src/api.js`) with single-flight refresh retention across transient 429/5xx responses.

---

## 🧪 Testing & Verification

Install backend test dependencies (`backend/requirements-test.txt`) in a Python 3.11 environment and frontend dependencies (`npm ci`) in `frontend/`. Run these commands from the repository root:

```bash
# Backend unit & route tests (uses in-memory/temp SQLite + lightweight doubles)
(cd backend && python -B -m unittest discover -s tests -v)

# Frontend unit & PWA tests
(cd frontend && npm test)

# Frontend production build
(cd frontend && npm run build)

# Validate Compose files (requires a .env file; copy .env.example for syntax checks)
docker compose config --quiet && docker compose -f docker-compose.production.yml config --quiet

# Run a secrets scan across non-ignored working files, including new ones git does not track yet
git ls-files -co --exclude-standard -z | xargs -0 python3 .claude/skills/secrets-guard/scripts/scan_secrets.py
```

With the development backend running, use these checks without a bearer token. After first-run registration is closed, the auth options should show both registration and demo access disabled.

```bash
curl -fsS http://127.0.0.1:8000/api/health        # 200 unless SQLite/Chroma errors; inspect database_status/chromadb_status
curl -fsS http://127.0.0.1:8000/api/auth/options  # {"registration_enabled":false,"demo_enabled":false}
curl -i http://127.0.0.1:8000/api/characters      # 401 with WWW-Authenticate: Bearer
```

---

## 📁 Project Structure

```
AI_Companion/
├── .github/workflows/          # CI workflows (backend.yml, frontend.yml)
├── backend/
│   ├── Dockerfile              # Non-root CUDA 12.2.2 + Python 3.11 + Playwright image
│   ├── .dockerignore
│   ├── requirements.txt        # Runtime dependencies
│   ├── requirements-test.txt   # Pinned lightweight test dependencies
│   ├── app/
│   │   ├── main.py             # FastAPI assembly, lifespan, CORS, X-Request-ID
│   │   ├── config.py           # Pydantic Settings + production validation
│   │   ├── state.py            # Shared app.state service accessors & cleanup
│   │   ├── auth.py             # JWT auth, bcrypt hashing, AuthRateLimiter
│   │   ├── rate_limit.py       # Shared sliding-window rate limiter (IPv6 /64 normalized)
│   │   ├── http_utils.py       # Bounded upload/body readers & safe image serving
│   │   ├── database.py         # Async SQLite helpers, WAL mode, versioned migrations
│   │   ├── schemas.py          # Typed Pydantic v2 request/response models
│   │   ├── ssrf.py             # Shared SSRF URL & redirect validator
│   │   ├── characters.py       # Default character definitions
│   │   ├── companion.py        # Companion Mode affection, expression tags, prompt block
│   │   ├── llm.py              # OpenRouter streaming chat, tool loop, prompt assembly
│   │   ├── memory.py           # ChromaDB per-character vector memory
│   │   ├── stt.py              # Faster Whisper local / cloud STT
│   │   ├── sandbox.py          # Isolated subprocess Python/JS sandbox
│   │   ├── skills.py           # Dynamic Python skill loader with rollback
│   │   ├── browser.py          # Locked Playwright BrowserService + SSRF route guard
│   │   ├── tools.py            # LLM tools (web_search, read_webpage, PDF, email, etc.)
│   │   ├── agents.py           # Specialist agents (Research, Writer, Code, Analysis)
│   │   ├── orchestrator.py     # Multi-agent task planner & SSE orchestrator
│   │   ├── research.py         # Deep research pipeline
│   │   ├── payments.py         # Stripe, PayPal, BTCPay webhooks & credit accounting
│   │   ├── crypto_swap.py      # Simulated crypto-to-USDC quote logger (no live trades)
│   │   ├── notifications.py    # VAPID Web Push sender
│   │   ├── avatar_generator.py # 2D avatar generator
│   │   ├── avatar3d_service.py # Ready Player Me 3D avatar service
│   │   └── routers/            # Domain FastAPI routers (auth, chat, media, etc.)
│   ├── skill_examples/         # Optional skills to copy into the skills folder
│   └── tests/                  # unittest suite
├── frontend/
│   ├── Dockerfile              # Dev Vite container
│   ├── Dockerfile.prod         # Multi-stage production build + pinned serve
│   ├── .dockerignore
│   ├── package.json
│   ├── vite.config.js          # Vite + Workbox PWA config
│   ├── index.html
│   ├── public/
│   │   ├── manifest.json       # Single PWA manifest source
│   │   ├── offline.html        # Offline recovery page
│   │   ├── offline.js          # CSP-safe offline recovery probe & backoff script
│   │   ├── sw-push.js          # Web Push & notificationclick SW extension
│   │   ├── avatars/            # Default 3D GLB avatar assets
│   │   └── icons/              # PWA icons
│   ├── src/
│   │   ├── App.jsx
│   │   ├── api.js              # Session storage + single-flight token refresh client
│   │   ├── pwaNavigation.js    # Workbox navigation matchers & 5xx fallback hook
│   │   ├── utils/              # Shared SSE stream reader, chat & report markdown, avatarUrl, lazyChunk, paymentSession, healthStatus, voice/audio, codePanel, checkout URL utils
│   │   ├── index.css           # Dark glassmorphic design system
│   │   ├── hooks/              # useSSE, useBackgroundAudio, useAvatarAudio, useSentiment, useDialogFocus, usePrefersReducedMotion, useHealthStatus
│   │   └── components/         # ChatArea, VoiceRecorder, HumanAvatar3D (+ lazy Avatar3DScene), LazyLoadBoundary, lazy modals/panels
│   └── tests/                  # node:test suite (agentPanel, api, avatarModel, avatarMotion, codePanel, companion, createCharacter, healthStatus, lazyChunk, paymentSession, pwa, reportMarkdown, researchPolling, speechStream, sse_and_ui, stage)
├── docs/                       # Architecture, auth, coding standards, iOS Action Button
├── Caddyfile                   # Production reverse proxy with TLS, CSP & stdout logging
├── docker-compose.yml          # Local development Compose (127.0.0.1 ports)
├── docker-compose.production.yml # Production Compose (Caddy ingress, expose-only services)
├── .env.example                # Complete environment template
└── AGENTS.md                   # Repository agent instructions & safety guardrails
```
