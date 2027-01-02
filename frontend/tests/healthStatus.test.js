import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import {
  HEALTH_MIN_AUTO_REFRESH_MS,
  HEALTH_POLL_BASE_MS,
  HEALTH_POLL_MAX_MS,
  INITIAL_HEALTH_SNAPSHOT,
  getNextHealthPollDelayMs,
  getStatusTransitionAnnouncement,
  normalizeHealthSnapshot,
  shouldRunHealthRefresh,
} from '../src/utils/healthStatus.js';

const hookSource = readFileSync(new URL('../src/hooks/useHealthStatus.js', import.meta.url), 'utf8');
const appSource = readFileSync(new URL('../src/App.jsx', import.meta.url), 'utf8');
const statusBarSource = readFileSync(new URL('../src/components/StatusBar.jsx', import.meta.url), 'utf8');
const settingsPanelSource = readFileSync(new URL('../src/components/SettingsPanel.jsx', import.meta.url), 'utf8');

test('normalizeHealthSnapshot maps initial checking and all 200 ChromaDB states', () => {
  assert.equal(INITIAL_HEALTH_SNAPSHOT.severity, 'checking');
  assert.equal(INITIAL_HEALTH_SNAPSHOT.statusLabel, 'Checking…');
  assert.equal(INITIAL_HEALTH_SNAPSHOT.backendBadge.tone, 'muted');
  assert.equal(INITIAL_HEALTH_SNAPSHOT.memoryBadge.tone, 'muted');

  const ok = normalizeHealthSnapshot({
    ok: true,
    httpStatus: 200,
    payload: {
      status: 'ok',
      database_status: 'ok',
      chromadb_status: 'ok',
      memory_recall_available: true,
      gpu_available: true,
      stt_mode: 'local',
    },
    checkedAt: 1000,
  });
  assert.equal(ok.severity, 'healthy');
  assert.equal(ok.statusLabel, 'Connected');
  assert.equal(ok.memoryRecallAvailable, true);
  assert.equal(ok.gpuAvailable, true);
  assert.deepEqual(ok.backendBadge, { label: 'Healthy', tone: 'success' });
  assert.deepEqual(ok.memoryBadge, { label: 'Healthy', tone: 'success' });

  const busy = normalizeHealthSnapshot({
    ok: true,
    httpStatus: 200,
    payload: {
      status: 'ok',
      database_status: 'ok',
      chromadb_status: 'busy',
      memory_recall_available: true,
      gpu_available: false,
      stt_mode: 'cloud',
    },
  });
  assert.equal(busy.severity, 'busy');
  assert.equal(busy.statusLabel, 'Memory busy');
  assert.equal(busy.memoryRecallAvailable, true);
  assert.deepEqual(busy.memoryBadge, { label: 'Busy', tone: 'warning' });
  assert.match(busy.summary, /chat works normally/i);

  const degraded = normalizeHealthSnapshot({
    ok: true,
    httpStatus: 200,
    payload: {
      status: 'ok',
      database_status: 'ok',
      chromadb_status: 'degraded',
      memory_recall_available: false,
      gpu_available: false,
    },
  });
  assert.equal(degraded.severity, 'degraded');
  assert.equal(degraded.statusLabel, 'Memory degraded');
  assert.equal(degraded.memoryRecallAvailable, false);
  assert.deepEqual(degraded.memoryBadge, { label: 'Degraded', tone: 'warning' });

  const uninit = normalizeHealthSnapshot({
    ok: true,
    httpStatus: 200,
    payload: {
      status: 'ok',
      database_status: 'ok',
      chromadb_status: 'uninitialised',
      memory_recall_available: false,
    },
  });
  assert.equal(uninit.severity, 'degraded');
  assert.equal(uninit.statusLabel, 'Memory off');
  assert.equal(uninit.memoryRecallAvailable, false);
  assert.deepEqual(uninit.memoryBadge, { label: 'Uninitialized', tone: 'muted' });

  const unknownChroma = normalizeHealthSnapshot({
    ok: true,
    httpStatus: 200,
    payload: {
      status: 'ok',
      database_status: 'ok',
      chromadb_status: 'mystery_value',
    },
  });
  assert.equal(unknownChroma.severity, 'degraded');
  assert.equal(unknownChroma.statusLabel, 'Memory unknown');
  assert.deepEqual(unknownChroma.memoryBadge, { label: 'Unknown', tone: 'warning' });
});

test('normalizeHealthSnapshot distinguishes HTTP 503 DB error, Chroma error, non-JSON 5xx, and network offline', () => {
  const chromaErr = normalizeHealthSnapshot({
    ok: false,
    httpStatus: 503,
    payload: {
      status: 'error',
      database_status: 'ok',
      chromadb_status: 'error',
      memory_recall_available: false,
      gpu_available: true,
    },
  });
  assert.equal(chromaErr.severity, 'offline');
  assert.equal(chromaErr.statusLabel, 'Memory error');
  assert.equal(chromaErr.memoryRecallAvailable, false);
  assert.equal(chromaErr.gpuAvailable, true);
  assert.deepEqual(chromaErr.backendBadge, { label: 'Healthy', tone: 'success' });
  assert.deepEqual(chromaErr.memoryBadge, { label: 'Error', tone: 'danger' });
  assert.match(chromaErr.summary, /HTTP 503/);

  const dbErr = normalizeHealthSnapshot({
    ok: false,
    httpStatus: 503,
    payload: {
      status: 'error',
      database_status: 'error',
      chromadb_status: 'ok',
      memory_recall_available: true,
    },
  });
  assert.equal(dbErr.severity, 'offline');
  assert.equal(dbErr.statusLabel, 'DB error');
  assert.deepEqual(dbErr.backendBadge, { label: 'Database error', tone: 'danger' });
  assert.deepEqual(dbErr.memoryBadge, { label: 'Healthy', tone: 'success' });

  const gateway502 = normalizeHealthSnapshot({
    ok: false,
    httpStatus: 502,
    payload: null,
  });
  assert.equal(gateway502.severity, 'offline');
  assert.equal(gateway502.statusLabel, 'Offline');
  assert.deepEqual(gateway502.backendBadge, { label: 'Unreachable', tone: 'danger' });
  assert.match(gateway502.summary, /HTTP 502/);

  const netErr = normalizeHealthSnapshot({ ok: false, networkError: true });
  assert.equal(netErr.severity, 'offline');
  assert.equal(netErr.statusLabel, 'Offline');
  assert.equal(netErr.memoryRecallAvailable, false);
  assert.deepEqual(netErr.backendBadge, { label: 'Unreachable', tone: 'danger' });
  assert.deepEqual(netErr.memoryBadge, { label: 'Unavailable', tone: 'danger' });
});

test('getNextHealthPollDelayMs uses 30s baseline and caps exponential backoff on offline failures', () => {
  assert.equal(getNextHealthPollDelayMs({ severity: 'healthy', consecutiveFailures: 0 }), HEALTH_POLL_BASE_MS);
  assert.equal(getNextHealthPollDelayMs({ severity: 'degraded', consecutiveFailures: 3 }), HEALTH_POLL_BASE_MS);
  assert.equal(getNextHealthPollDelayMs({ severity: 'offline', consecutiveFailures: 1 }), 30_000);
  assert.equal(getNextHealthPollDelayMs({ severity: 'offline', consecutiveFailures: 2 }), 60_000);
  assert.equal(getNextHealthPollDelayMs({ severity: 'offline', consecutiveFailures: 3 }), HEALTH_POLL_MAX_MS);
  assert.equal(getNextHealthPollDelayMs({ severity: 'offline', consecutiveFailures: 10 }), HEALTH_POLL_MAX_MS);
});

test('shouldRunHealthRefresh throttles automatic refreshes while honoring manual force refreshes', () => {
  const now = 100_000;
  assert.equal(shouldRunHealthRefresh({ lastAttemptAt: 0, now }), true);
  assert.equal(shouldRunHealthRefresh({ lastAttemptAt: now - 1000, now }), false);
  assert.equal(shouldRunHealthRefresh({ lastAttemptAt: now - HEALTH_MIN_AUTO_REFRESH_MS, now }), true);
  assert.equal(shouldRunHealthRefresh({ lastAttemptAt: now - 500, now, force: true }), true);
});

test('getStatusTransitionAnnouncement suppresses initial checking -> healthy noise and identical ticks', () => {
  const healthy = normalizeHealthSnapshot({
    ok: true,
    httpStatus: 200,
    payload: { status: 'ok', database_status: 'ok', chromadb_status: 'ok' },
  });
  const busy = normalizeHealthSnapshot({
    ok: true,
    httpStatus: 200,
    payload: { status: 'ok', database_status: 'ok', chromadb_status: 'busy' },
  });
  const offline = normalizeHealthSnapshot({ ok: false, networkError: true });

  assert.equal(getStatusTransitionAnnouncement(INITIAL_HEALTH_SNAPSHOT, healthy), '');
  assert.equal(getStatusTransitionAnnouncement(healthy, healthy), '');
  assert.match(getStatusTransitionAnnouncement(INITIAL_HEALTH_SNAPSHOT, busy), /Memory busy/);
  assert.match(getStatusTransitionAnnouncement(healthy, offline), /Offline/);
  assert.equal(getStatusTransitionAnnouncement(offline, healthy), 'System status recovered: Connected.');
  assert.equal(getStatusTransitionAnnouncement(busy, busy), '');
});

test('useHealthStatus, App, StatusBar, and SettingsPanel wire shared health state cleanly', () => {
  // Hook parses JSON regardless of res.ok (so HTTP 503 database/chroma details survive),
  // uses sequential timers (never setInterval), handles visibility/online/offline, and cleans up.
  assert.doesNotMatch(hookSource, /setInterval\(/);
  assert.match(hookSource, /apiFetch\('\/api\/health'/);
  assert.match(hookSource, /await res\.text\(\)/);
  assert.match(hookSource, /JSON\.parse\(trimmed\)/);
  assert.match(hookSource, /addEventListener\('visibilitychange'/);
  assert.match(hookSource, /addEventListener\('online'/);
  assert.match(hookSource, /addEventListener\('offline'/);
  assert.match(hookSource, /consecutiveFailuresRef\.current = 0/);
  // Stale aborted requests must not clear inFlightRef or isRefreshing for a newer check.
  assert.match(
    hookSource,
    /finally \{\s*if \(abortRef\.current === controller\) \{\s*abortRef\.current = null;\s*inFlightRef\.current = false;\s*if \(mountedRef\.current\) \{\s*setIsRefreshing\(false\);\s*\}\s*\}\s*\}/
  );

  // App owns the single shared useHealthStatus hook and passes it to StatusBar & SettingsPanel.
  assert.match(appSource, /useHealthStatus\(\{ enabled: Boolean\(user\) \}\)/);
  assert.match(appSource, /onOpenSystemHealth=\{openSystemHealth\}/);
  assert.match(appSource, /onRefreshHealth=\{refreshHealth\}/);
  assert.match(appSource, /initialSection=\{settingsInitialSection\}/);

  // StatusBar has no duplicate /api/health polling and keeps the button outside the sr-only live region.
  assert.doesNotMatch(statusBarSource, /\/api\/health/);
  assert.match(
    statusBarSource,
    /<span className="sr-only" role="status" aria-live="polite">[\s\S]*?<\/span>[\s\S]*?<button[\s\S]*?status-item-btn/
  );
  assert.match(statusBarSource, /getStatusTransitionAnnouncement\(/);

  // SettingsPanel has no duplicate /api/health fetch, scrolls with reduced-motion respect,
  // and keeps Refresh Status button outside role="status" aria-live="polite".
  assert.doesNotMatch(settingsPanelSource, /\/api\/health/);
  assert.match(settingsPanelSource, /behavior: prefersReducedMotion \? 'auto' : 'smooth'/);
  assert.match(settingsPanelSource, /Backend &amp; Database \(SQLite\)/);
  assert.match(settingsPanelSource, /Semantic Memory \(ChromaDB\)/);
  assert.match(
    settingsPanelSource,
    /aria-disabled=\{isRefreshingHealth\}[\s\S]*?Refresh Status[\s\S]*?<\/button>[\s\S]*?<p className="settings-hint" role="status" aria-live="polite"/
  );
});
