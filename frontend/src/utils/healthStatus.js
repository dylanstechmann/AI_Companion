/**
 * Pure normalization, polling backoff, and transition-announcement helpers for
 * GET /api/health (SQLite + ChromaDB semantic memory recall observability).
 * Kept DOM-free so all severity and backoff paths can be unit-tested in Node.
 */

export const HEALTH_POLL_BASE_MS = 30_000;
export const HEALTH_POLL_MAX_MS = 120_000;
export const HEALTH_MIN_AUTO_REFRESH_MS = 3_000;

const VALID_DB_STATUSES = new Set(['ok', 'error']);
const VALID_CHROMA_STATUSES = new Set(['ok', 'busy', 'degraded', 'uninitialised', 'error']);

function memoryBadgeForStatus(chromadbStatus) {
  switch (chromadbStatus) {
    case 'ok':
      return { label: 'Healthy', tone: 'success' };
    case 'busy':
      return { label: 'Busy', tone: 'warning' };
    case 'degraded':
      return { label: 'Degraded', tone: 'warning' };
    case 'uninitialised':
      return { label: 'Uninitialized', tone: 'muted' };
    case 'error':
      return { label: 'Error', tone: 'danger' };
    default:
      return { label: 'Unavailable', tone: 'danger' };
  }
}

function makeAriaLabel(statusLabel) {
  return `System status: ${statusLabel}. Open System Health in Settings`;
}

/**
 * Normalize a /api/health response (HTTP 200 or HTTP 503 JSON) or network failure
 * into a structured operator snapshot with zero sensitive/internal details.
 */
export function normalizeHealthSnapshot({
  ok = null,
  httpStatus = null,
  payload = null,
  networkError = false,
  checkedAt = null,
} = {}) {
  const safeCheckedAt =
    typeof checkedAt === 'number' && Number.isFinite(checkedAt) ? checkedAt : null;

  if (ok === null && !networkError && httpStatus === null && !payload) {
    return {
      severity: 'checking',
      databaseStatus: 'unknown',
      chromadbStatus: 'unknown',
      memoryRecallAvailable: null,
      gpuAvailable: null,
      sttMode: null,
      httpStatus: null,
      checkedAt: null,
      statusLabel: 'Checking…',
      backendBadge: { label: 'Checking…', tone: 'muted' },
      memoryBadge: { label: 'Checking…', tone: 'muted' },
      summary: 'Checking backend storage and semantic memory health…',
      ariaLabel: makeAriaLabel('Checking'),
    };
  }

  const obj =
    payload && typeof payload === 'object' && !Array.isArray(payload) ? payload : null;

  if (networkError || (!ok && !obj)) {
    const summary =
      typeof httpStatus === 'number' && Number.isFinite(httpStatus)
        ? `Backend returned HTTP ${httpStatus} without a health report. Check server logs.`
        : 'Cannot reach the Companion backend. Check your connection or server status.';
    return {
      severity: 'offline',
      databaseStatus: 'unknown',
      chromadbStatus: 'unknown',
      memoryRecallAvailable: false,
      gpuAvailable: null,
      sttMode: null,
      httpStatus: typeof httpStatus === 'number' ? httpStatus : null,
      checkedAt: safeCheckedAt,
      statusLabel: 'Offline',
      backendBadge: { label: 'Unreachable', tone: 'danger' },
      memoryBadge: { label: 'Unavailable', tone: 'danger' },
      summary,
      ariaLabel: makeAriaLabel('Offline'),
    };
  }

  const rawDb =
    typeof obj?.database_status === 'string' ? obj.database_status.trim().toLowerCase() : '';
  const databaseStatus = VALID_DB_STATUSES.has(rawDb) ? rawDb : 'unknown';

  const rawChroma =
    typeof obj?.chromadb_status === 'string' ? obj.chromadb_status.trim().toLowerCase() : '';
  const chromadbStatus = VALID_CHROMA_STATUSES.has(rawChroma) ? rawChroma : 'unknown';

  const gpuAvailable = typeof obj?.gpu_available === 'boolean' ? obj.gpu_available : null;
  const sttMode =
    typeof obj?.stt_mode === 'string' && obj.stt_mode.trim() ? obj.stt_mode.trim() : null;

  const derivedRecall =
    chromadbStatus === 'ok' || chromadbStatus === 'busy'
      ? true
      : chromadbStatus === 'unknown'
        ? null
        : false;
  const memoryRecallAvailable =
    typeof obj?.memory_recall_available === 'boolean'
      ? obj.memory_recall_available
      : derivedRecall;

  const httpSuffix =
    typeof httpStatus === 'number' && Number.isFinite(httpStatus) ? ` (HTTP ${httpStatus})` : '';

  if (databaseStatus === 'error') {
    return {
      severity: 'offline',
      databaseStatus,
      chromadbStatus,
      memoryRecallAvailable,
      gpuAvailable,
      sttMode,
      httpStatus: typeof httpStatus === 'number' ? httpStatus : null,
      checkedAt: safeCheckedAt,
      statusLabel: 'DB error',
      backendBadge: { label: 'Database error', tone: 'danger' },
      memoryBadge: memoryBadgeForStatus(chromadbStatus),
      summary: `Backend database (SQLite) probe failed${httpSuffix}. Chat and history may be unavailable until SQLite recovers.`,
      ariaLabel: makeAriaLabel('DB error'),
    };
  }

  if (chromadbStatus === 'error') {
    const backendHealthy = databaseStatus === 'ok';
    return {
      severity: 'offline',
      databaseStatus,
      chromadbStatus,
      memoryRecallAvailable: false,
      gpuAvailable,
      sttMode,
      httpStatus: typeof httpStatus === 'number' ? httpStatus : null,
      checkedAt: safeCheckedAt,
      statusLabel: 'Memory error',
      backendBadge: backendHealthy
        ? { label: 'Healthy', tone: 'success' }
        : { label: 'Error', tone: 'danger' },
      memoryBadge: { label: 'Error', tone: 'danger' },
      summary: `Semantic memory (ChromaDB) reported an error${httpSuffix}. Backend API is reachable, but memory recall is failing.`,
      ariaLabel: makeAriaLabel('Memory error'),
    };
  }

  if (!ok || obj?.status === 'error') {
    return {
      severity: 'offline',
      databaseStatus,
      chromadbStatus,
      memoryRecallAvailable,
      gpuAvailable,
      sttMode,
      httpStatus: typeof httpStatus === 'number' ? httpStatus : null,
      checkedAt: safeCheckedAt,
      statusLabel: 'Offline',
      backendBadge:
        databaseStatus === 'ok'
          ? { label: 'Healthy', tone: 'success' }
          : { label: 'Error', tone: 'danger' },
      memoryBadge: memoryBadgeForStatus(chromadbStatus),
      summary: `Backend health check failed${httpSuffix}. Check server logs.`,
      ariaLabel: makeAriaLabel('Offline'),
    };
  }

  if (chromadbStatus === 'busy') {
    return {
      severity: 'busy',
      databaseStatus,
      chromadbStatus,
      memoryRecallAvailable: memoryRecallAvailable ?? true,
      gpuAvailable,
      sttMode,
      httpStatus: typeof httpStatus === 'number' ? httpStatus : 200,
      checkedAt: safeCheckedAt,
      statusLabel: 'Memory busy',
      backendBadge: { label: 'Healthy', tone: 'success' },
      memoryBadge: { label: 'Busy', tone: 'warning' },
      summary:
        'Chat works normally; semantic memory (ChromaDB) is busy handling another request.',
      ariaLabel: makeAriaLabel('Memory busy'),
    };
  }

  if (chromadbStatus === 'degraded' || (chromadbStatus === 'ok' && memoryRecallAvailable === false)) {
    return {
      severity: 'degraded',
      databaseStatus,
      chromadbStatus,
      memoryRecallAvailable: false,
      gpuAvailable,
      sttMode,
      httpStatus: typeof httpStatus === 'number' ? httpStatus : 200,
      checkedAt: safeCheckedAt,
      statusLabel: 'Memory degraded',
      backendBadge: { label: 'Healthy', tone: 'success' },
      memoryBadge: { label: 'Degraded', tone: 'warning' },
      summary:
        'Chat works normally, but semantic memory (ChromaDB) recall is degraded.',
      ariaLabel: makeAriaLabel('Memory degraded'),
    };
  }

  if (chromadbStatus === 'uninitialised') {
    return {
      severity: 'degraded',
      databaseStatus,
      chromadbStatus,
      memoryRecallAvailable: false,
      gpuAvailable,
      sttMode,
      httpStatus: typeof httpStatus === 'number' ? httpStatus : 200,
      checkedAt: safeCheckedAt,
      statusLabel: 'Memory off',
      backendBadge: { label: 'Healthy', tone: 'success' },
      memoryBadge: { label: 'Uninitialized', tone: 'muted' },
      summary:
        'Chat works normally; semantic memory (ChromaDB) is not initialized.',
      ariaLabel: makeAriaLabel('Memory off'),
    };
  }

  if (chromadbStatus === 'ok') {
    return {
      severity: 'healthy',
      databaseStatus: databaseStatus === 'unknown' ? 'ok' : databaseStatus,
      chromadbStatus,
      memoryRecallAvailable: true,
      gpuAvailable,
      sttMode,
      httpStatus: typeof httpStatus === 'number' ? httpStatus : 200,
      checkedAt: safeCheckedAt,
      statusLabel: 'Connected',
      backendBadge: { label: 'Healthy', tone: 'success' },
      memoryBadge: { label: 'Healthy', tone: 'success' },
      summary:
        'Backend storage (SQLite) and semantic memory (ChromaDB) are healthy.',
      ariaLabel: makeAriaLabel('Connected'),
    };
  }

  return {
    severity: 'degraded',
    databaseStatus,
    chromadbStatus,
    memoryRecallAvailable,
    gpuAvailable,
    sttMode,
    httpStatus: typeof httpStatus === 'number' ? httpStatus : 200,
    checkedAt: safeCheckedAt,
    statusLabel: 'Memory unknown',
    backendBadge: { label: 'Healthy', tone: 'success' },
    memoryBadge: { label: 'Unknown', tone: 'warning' },
    summary:
      'Backend is connected, but semantic memory status could not be determined.',
    ariaLabel: makeAriaLabel('Memory unknown'),
  };
}

export const INITIAL_HEALTH_SNAPSHOT = Object.freeze(normalizeHealthSnapshot({ ok: null }));

/**
 * Compute the next sequential poll delay. Uses normal 30s cadence when reachable
 * and caps exponential backoff (30s -> 60s -> 120s) on offline/unreachable states.
 */
export function getNextHealthPollDelayMs({
  severity = 'healthy',
  consecutiveFailures = 0,
  baseMs = HEALTH_POLL_BASE_MS,
  maxMs = HEALTH_POLL_MAX_MS,
} = {}) {
  const safeBase =
    typeof baseMs === 'number' && Number.isFinite(baseMs) && baseMs > 0
      ? baseMs
      : HEALTH_POLL_BASE_MS;
  const safeMax =
    typeof maxMs === 'number' && Number.isFinite(maxMs) && maxMs >= safeBase
      ? maxMs
      : safeBase;

  if (severity !== 'offline' || typeof consecutiveFailures !== 'number' || consecutiveFailures <= 1) {
    return safeBase;
  }
  const exponent = Math.min(4, Math.trunc(consecutiveFailures) - 1);
  return Math.min(safeMax, safeBase * (2 ** exponent));
}

/**
 * Gate automatic visibility/reconnect refreshes so rapid tab switches never
 * hammer /api/health, while manual force refreshes run immediately.
 */
export function shouldRunHealthRefresh({
  lastAttemptAt = 0,
  now = Date.now(),
  minIntervalMs = HEALTH_MIN_AUTO_REFRESH_MS,
  force = false,
} = {}) {
  if (force) return true;
  if (typeof lastAttemptAt !== 'number' || !Number.isFinite(lastAttemptAt) || lastAttemptAt <= 0) {
    return true;
  }
  return now - lastAttemptAt >= minIntervalMs;
}

/**
 * Build a screen-reader status announcement only on meaningful state transitions.
 * Suppresses initial checking -> healthy mount noise and repeated identical polls.
 */
export function getStatusTransitionAnnouncement(prevSnapshot, nextSnapshot) {
  if (!nextSnapshot || nextSnapshot.severity === 'checking') return '';
  const prevSeverity = prevSnapshot?.severity || 'checking';
  const prevLabel = prevSnapshot?.statusLabel || '';

  if (prevSeverity === 'checking') {
    if (nextSnapshot.severity === 'healthy') return '';
    return `System status: ${nextSnapshot.statusLabel}. ${nextSnapshot.summary}`;
  }

  if (prevSeverity === nextSnapshot.severity && prevLabel === nextSnapshot.statusLabel) {
    return '';
  }

  if (nextSnapshot.severity === 'healthy') {
    return 'System status recovered: Connected.';
  }
  return `System status: ${nextSnapshot.statusLabel}. ${nextSnapshot.summary}`;
}
