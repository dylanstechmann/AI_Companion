# AI Companion — Coding Standards and Conventions

Conventions for contributors and coding agents working on this repository.

---

## General Rules

1. Preserve existing comments and docstrings unless directly related to your change.
2. Keep edits scoped cleanly to the task; avoid unrelated refactors.
3. Keep LF (`\n`) line endings (enforced by `.gitattributes`).
4. Never commit `.env`, API keys, `data/`, `sandbox/`, or live credentials; run the secrets scan under [Verification Commands](#verification-commands) before committing.
5. Follow the non-clinical interaction boundaries in `AGENTS.md` when changing prompts or UI.

---

## Non-clinical interaction boundary (intentional)

- AI Companion is intentionally a conversational companion, not a crisis-intervention service.
- Prompts keep `CRISIS_BOUNDARY_DIRECTIVE` in `backend/app/llm.py` (no role-playing treatment, medical advice, or crisis counseling) but intentionally include no built-in 988/hotline/emergency-contact referrals in prompts or UI.
- The no-referral prompt behavior is locked by `backend/tests/test_llm_agents.py::test_chat_prompt_keeps_non_clinical_boundary_without_referrals`; if the product decision changes, update docs + test together.

---

## Backend Conventions (Python / FastAPI)

### Module & Router Structure
- New backend modules must have module-level docstrings, `from __future__ import annotations`, and type annotations.
- Routes live in domain modules under `backend/app/routers/` and are mounted in `backend/app/main.py`.
- All request and response contracts should use strict Pydantic v2 models in `backend/app/schemas.py` (`response_model=...` + Python return type annotations).

### Settings & Paths
- Load configuration through `from app import config; settings = config.get_settings()` (via module attribute so test patching applies).
- Add new environment variables to both `backend/app/config.py` and `.env.example`.
- Use `settings.resolved_sandbox_dir()`, `settings.resolved_skills_dir()`, and `settings.DATA_DIR` rather than hardcoding `/app/*` paths so non-Docker local runs and tests remain portable.

### Database
- All DB operations are async via `aiosqlite` using helpers in `backend/app/database.py` (parameterized queries only; no f-strings in SQL).
- Schema changes use versioned `PRAGMA user_version` migrations in `init_db()`.
- Use atomic conditional updates (e.g., `deduct_user_credits`, `claim_and_credit_payment`) for balances and state transitions.

### Streaming & Error Handling
- Chat SSE uses JSON text envelopes by default and ends with `data: [DONE]\n\n`. `stream_format=legacy` opts into newline-safe raw text (one `data:` line per source line, no typed events, literal `[DONE]` text JSON-escaped, EOF termination). Errors remain JSON. Agent SSE remains JSON-framed.
- Never leak `str(exc)` or stack traces in HTTP error responses; log full exceptions with `logger.exception(...)` and return sanitized user-facing messages.
- Do not log PII (plaintext emails, prompts, proxy credentials) or raw `X-Forwarded-For` values.

### Security Boundaries
- Validate all external HTTP(S) targets through `backend/app/ssrf.py` (`validate_public_url` / `safe_fetch_text`).
- Keep `CodeSandbox` subprocess environments scrubbed (`PATH`, `HOME`, `TMPDIR`, `LANG` on POSIX plus minimal Windows system/temp vars on `nt`), process-group and rlimit isolated via `preexec_fn` (`os.setsid()`, `RLIMIT_CPU`, `RLIMIT_FSIZE`, `RLIMIT_AS`, `RLIMIT_NOFILE`, falling back to `start_new_session=True` when `resource` is unavailable), output-capped, and drained cleanly on timeout/cancellation. Tune with `SANDBOX_MAX_MEMORY_BYTES` (2 GiB default for Python address space), `SANDBOX_MAX_JAVASCRIPT_MEMORY_BYTES` (8 GiB default for V8 reservations), and `SANDBOX_MAX_OPEN_FILES` (64 default); JavaScript additionally uses `NODE_OPTIONS=--max-old-space-size=128`.
- Never expose filesystem paths or arbitrary kwargs from LLM tool calls.

---

## Frontend Conventions (React / Vanilla CSS)

### Components & Accessibility
- Keep components in `frontend/src/components/` and shared hooks in `frontend/src/hooks/`.
- Use semantic `<button>` elements for interactive controls, bind `<label htmlFor="...">` + `id`, provide `role="dialog" aria-modal="true"` and `Escape` handling on modals/drawers, and maintain WCAG AA contrast and `:focus-visible` outlines.
- Never use `dangerouslySetInnerHTML` for chat or user content; render inline formatting via pure React elements (`splitInlineMarkdown`).

### Styling
- Use vanilla CSS with the custom properties and shared classes in `frontend/src/index.css` (do not introduce Tailwind utility classes).
- Support `prefers-reduced-motion: reduce`.

### API Calls & State
- Use `apiFetch` and `readErrorDetail` from `frontend/src/api.js` for all authenticated `/api/*` requests so tab-scoped `sessionStorage` bearer tokens and single-flight refresh retention work consistently.
- Clean up `AbortController`s, intervals, `blob:` object URLs, and any cloned Three.js materials created by a component on unmount or character change (leave shared `useGLTF`-cached geometries and textures intact so remounted avatars reuse them safely).
- Use `lucide-react` for icons.

---

## Verification Commands

```bash
# Backend tests
cd backend && python -B -m unittest discover -s tests -v

# Frontend tests & build
cd frontend && npm test && npm run build

# Secrets scan (tracked and new files)
git ls-files -co --exclude-standard -z | xargs -0 python3 .claude/skills/secrets-guard/scripts/scan_secrets.py
```
