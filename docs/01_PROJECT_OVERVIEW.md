# AI Companion — Project Overview

This is a personal hobby and learning project built with substantial AI coding assistance.

## Vision
A self-hosted AI companion platform for trusted operators featuring:
- Real-time voice conversation with AI characters (hands-free Voice Activity Detection + Faster Whisper STT + streamed TTS & echo-resistant voice barge-in)
- Opt-in Companion Mode (per-account affection tiers, daily streaks, expression tags) and per-character voice, model, opening greeting, and quick-action prompt overrides
- Avatar-first Stage Mode with ambient emotion lighting, live captions, and a collapsible history drawer
- Vision/image understanding with authenticated disk-backed upload storage
- Long-term memory per character (ChromaDB vector store)
- Multi-step tool use (web search, SSRF-guarded webpage reading, sandboxed code execution, downloadable account-scoped chat PDFs, email)
- Multi-agent orchestration & persistent Deep Research jobs/reports (`ResearchPanel`)
- Dynamic Python skills loader (plus optional `video_clip` example skill) and SSRF-guarded Playwright browser automation
- Articulated 3D Ready Player Me / Three.js avatars with audio-reactive lip-sync, skeletal motion/gestures, and sentiment states
- User authentication (JWT), credit-pack billing facades (Stripe, PayPal, BTCPay) with signed webhooks and live invoice reconciliation, and Web Push (VAPID)
- Installable PWA with offline recovery and iOS Action Button shortcut (`/?mode=voice`)

## Tech Stack

| Layer | Technology | Notes |
|---|---|---|
| Backend | Python 3.11, FastAPI, Uvicorn | Async, JSON SSE by default with newline-safe legacy opt-in, domain routers |
| LLM | OpenRouter API (`openai` SDK) | Configurable via `LLM_MODEL` (default `openai/gpt-4o`) and per-character `model_override` |
| STT | `faster-whisper` (local GPU) or cloud (`STT_API_KEY`) | Switchable via `STT_MODE` |
| TTS | OpenAI-compatible `/api/tts` (`TTS_API_KEY`) or browser `SpeechSynthesis` | Never falls back to `OPENROUTER_API_KEY` |
| Memory | ChromaDB (persistent) | Per-character vector collections |
| Database | SQLite via `aiosqlite` | WAL mode, versioned `PRAGMA user_version` migrations |
| Frontend | React 18, Vite 6, Three.js / R3F, Vanilla CSS | PWA with Workbox & Web Push service worker |
| Reverse Proxy | Caddy 2 (`Caddyfile`) | Production HTTPS, HSTS, strict CSP, stdout JSON logs |
| Infrastructure | Docker Compose, NVIDIA CUDA 12.2.2 | Non-root backend container with GPU pass-through |

## Architecture

```
Caddy (Prod TLS + CSP, ports 80/443)
   ├── /api/*  ──▶  Backend (FastAPI, internal port 8000)
   │                  ├── Routers: system, auth, characters, chat, media,
   │                  │            tools, agents, skills, browser, payments, notifications
   │                  ├── Services: LLMService, Companion, STTService, MemoryManager, CodeSandbox,
   │                  │             SkillManager, BrowserService, AgentOrchestrator, ResearchJobRunner, PaymentService
   │                  └── Storage:  SQLite (companion.db + uploads/ + avatars/ + skills/), ChromaDB, sandbox/
   └── /*      ──▶  Frontend (React + Vite PWA, internal port 3000)
                      ├── Components: ChatArea (Split + Stage), VoiceRecorder, HumanAvatar3D, CompanionMeter,
                      │               ChatPdfDownload, Sidebar, SettingsPanel, ResearchPanel, AgentPanel,
                      │               SkillsPanel, BrowserView, Modals
                      └── Hooks/API:  apiFetch (tab-scoped sessionStorage + single-flight refresh),
                                      useSSE, useBackgroundAudio, useAvatarAudio, useSentiment, useDialogFocus, usePrefersReducedMotion, useHealthStatus
```

## Default Characters

1. **Greg** — Witty, direct Grok-like personality (`/avatars/greg_3d.glb`).
2. **Tiffany** — Analytical, empathetic, structured thinker (`/avatars/tiffany_3d.glb`).
3. **Friendly AI** — Flexible, adaptable default assistant (`/avatars/friendly_ai_3d.glb`).

## Running the Project

See [README.md](../README.md) and [AUTHENTICATION.md](AUTHENTICATION.md) for local development and production Compose instructions.
