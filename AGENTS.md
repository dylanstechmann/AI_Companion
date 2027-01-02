# Agent instructions — AI_Companion

Open this repo only when the user named it. It is a self-hosted voice/memory companion, not part of the regenerative-medicine stack. Do not import hypothesis cards, protocols, or compound scores.

## Do not

- Commit `.env`, API keys, `data/`, or Chroma stores.
- Claim features or endpoints exist without reading the corresponding module first.
- Widen the code-execution sandbox or bind services off localhost.
- Add medical, dosing, or crisis-counseling behavior, including role-playing treatment.
- Add built-in hotline or emergency-contact referrals to the app's prompts or UI. Intentional product decision: AI Companion is a conversational companion, not a crisis-intervention service; it keeps the no-medical-advice/crisis-counseling boundary without 988/hotline/emergency-referral boilerplate. Do not restore referrals without an explicit owner request.

## First commands

```bash
test -f .env.example && echo example_present
# Requires a local .env file (copy .env.example to .env first if absent):
docker compose config
```

Run the test suite that already exists. Do not invent a greenfield app on top of this one.

## Improve, in this order

1. List README claims that have no corresponding module. Fix the README or implement one missing health/auth check, not both in a vague way.
2. Confirm registration stays off by default and APIs require a bearer token, matching `docs/AUTHENTICATION.md`.
3. One vertical slice per session (health route, or token refresh, or a single test). No Phase 2+3 dump.

## Done when

The change is covered by a test or a documented manual check, and no secret is in the diff.

## Agent tooling (portable across harnesses)

<!-- agent-toolbox:installed -->

This repo vendors its agent tooling (no secrets inside) so Claude Code,
Cline, Codex, OpenCode, Kilo Code, Kimi Code and Grok share one setup:

- `.mcp.json` — project MCP servers:
  `web` (Exa, Brave, Jina, Firecrawl), `github` (read-only, token via
  `gh auth token`), `context7` (library docs), `playwright` (browser), and
  `blender` (Blender MCP on `localhost:9876`; needs the addon running).
- `opencode.json` — the same servers for OpenCode;
  `AGENT_TOOLS.md` has merge snippets for Codex / Cline / Kilo Code and
  CLI fallbacks for Kimi / Grok.
- `.claude/skills/` — project skills: `web-research`, `secrets-guard`.
- Keys: `~/.config/ai-keys.env` via the `agentkeys` loader — never in git,
  MCP config or chat. Run `secrets-guard` (`--staged`) before committing.
