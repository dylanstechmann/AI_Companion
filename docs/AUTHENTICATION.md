# Authentication and trusted accounts

Operational API routes require an `Authorization: Bearer <access_token>` header.
This includes chat and code streams, browser controls, skills, character history,
configuration, credit operations, and notification subscriptions. The frontend
sends the token through its shared API client and refreshes an expired access
token once (retaining the session across transient 429/5xx backend errors).
Sessions are retained in `sessionStorage` for the current browser tab; **Sign
out** clears that tab's credentials. Existing stateless tokens remain valid until
expiration.

This is a shared instance for trusted operators. Registered users can run code,
load Python skills in the backend process, and access shared characters and
conversation history. They can also edit any character, including which
OpenRouter model it runs on the server's key. Authentication does not provide per-user data isolation
or a sandbox for untrusted code. Do not invite untrusted users.

PDF attachments made in text chat are only listed and downloadable by the
account that generated them. Deep Research jobs/reports (`GET/DELETE
/api/agent/research*`) and opt-in Companion Mode affection progress
(`character_relationships`) are likewise scoped per account. Characters and
conversation history remain shared across trusted operators.

## Create the first account locally

1. Copy `.env.example` to `.env` and generate a JWT secret, for example with
   `python -c "import secrets; print(secrets.token_hex(32))"`. Save it in `.env`.
2. Keep `APP_ENV=development` and set `ALLOW_REGISTRATION=true` temporarily.
   The development Compose file publishes ports on `127.0.0.1` only.
3. Start the development app, open `http://localhost:3000`, select **Register**,
   and create your account. Newly registered accounts start with `0` credits;
   for local development without payment provider keys, you can set
   `ALLOW_MOCK_PAYMENTS=true` to use the **Simulate Payment (Dev)** option in the
   Credits modal.
4. Set `ALLOW_REGISTRATION=false` and recreate the backend. Existing accounts
   can still log in. Keep `ALLOW_DEMO_LOGIN=false` for ordinary use.

Setting `ALLOW_DEMO_LOGIN=true` explicitly enables a shared development demo
account with operational access (seeded with 5000 credits). It is never
selected automatically. Disabling it rejects access/refresh tokens previously
issued for that demo account.

## Production

The production Compose file sets `APP_ENV=production`, disables registration,
demo access, and mock payments (`ALLOW_MOCK_PAYMENTS=false`), and configures
`TRUSTED_PROXIES=127.0.0.1,::1,172.30.0.0/24` to match the dedicated internal
Docker network (`companion_net`) between Caddy and uvicorn (`--proxy-headers
--forwarded-allow-ips 172.30.0.0/24`) so per-IP rate limits isolate individual
clients instead of collapsing onto Caddy's bridge IP. Startup fails without a
generated `JWT_SECRET` of at least 32 characters (short or `change-me*`
placeholder keys are rejected in every mode), an explicit non-wildcard
`CORS_ORIGINS`, and a public HTTPS `APP_BASE_URL` (non-HTTPS or localhost
values are rejected in production). Production startup also requires a non-blank
`OPENROUTER_API_KEY`; only development can start without one. Run exactly one
backend process per SQLite database: Deep Research startup recovery settles
queued/running jobs left by a previous process, so multiple workers or replicas
sharing that database can incorrectly fail each other's jobs. A blank
development secret is generated once per process and tokens stop working after
restart.

### Bootstrapping a fresh production deployment

Because `ALLOW_REGISTRATION=false` is enforced when `APP_ENV=production`, create
your operator account before launching production: either register locally using
`docker-compose.yml` (so the account is created inside `companion_data`) and
reuse or copy that `companion_data` volume (owned by UID `10001:10001`) into
production, or run a one-off local registration against the target SQLite file
before starting `docker-compose.production.yml`.

Autonomous LLM/agent calls to `execute_code` and `send_email` are disabled by
default (`SANDBOX_ALLOW_LLM_TOOL=false`, `SANDBOX_ALLOW_LLM_EMAIL_TOOL=false`).
Note that `CodeSandbox` runs subprocesses inside the backend container under the
same `appuser` UID as uvicorn — treat all authenticated users as trusted
operators (full hostile multi-tenant untrusted code execution requires moving
`CodeSandbox` to a dedicated network-isolated container). Similarly,
`BrowserService` enforces lexical/DNS SSRF checks, blocked Service Workers,
WebSocket checks, and validated redirects, while full isolation against TTL=0
DNS rebinding or hostile browser payloads requires running Chromium behind an
egress-filtering proxy or isolated network namespace.

Protect remote access with HTTPS (`Caddyfile` + `docker-compose.production.yml`).
The public API exceptions are `/api/health`, `/api/auth/{options,register,login,refresh,demo}`
(gated by configuration and rate-limited), `/api/payments/credit-packs`,
`/api/notifications/vapid-public-key`, and payment webhook endpoints (which
verify provider HMAC signatures and fail closed when unconfigured). Generated
`/api/avatars/{filename}` images are public; uploaded chat images under
`/api/uploads/{filename}` require a valid bearer token. Note that `Caddyfile`
only proxies `/api/*` to the backend, so FastAPI's `/docs` and `/openapi.json`
routes are exposed on localhost in development but not externally behind Caddy.

## Verification

The backend regression suite exercises the real FastAPI routes, JWT
implementation, SQLite migrations/atomicity, and security guards using a
temporary SQLite database and lightweight test doubles where optional heavy
packages are absent.

From `backend`, install `requirements-test.txt`, then run
`python -B -m unittest discover -s tests -v`. From `frontend`, run
`npm test` and `npm run build`.
