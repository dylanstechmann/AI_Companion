import { validateCheckoutUrl } from './streamAndUi.js';

/**
 * Persistence helpers for an in-flight credit-pack purchase.
 *
 * The record lives in sessionStorage so a closed payment modal can restore the
 * pending invoice on reopen. Only non-sensitive invoice metadata is stored:
 * never tokens, secrets, or raw provider payloads.
 */

export const PENDING_PAYMENT_KEY = 'ai_companion.pending_payment';
export const PENDING_PAYMENT_MAX_AGE_MS = 24 * 60 * 60 * 1000;
export const PENDING_PAYMENT_MAX_FUTURE_SKEW_MS = 5 * 60 * 1000;
export const INVOICE_ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/;

const PAID_STATUSES = new Set(['paid', 'confirmed', 'complete', 'completed', 'settled']);
const TERMINAL_FAILURE_STATUSES = new Set([
  'failed',
  'expired',
  'canceled',
  'cancelled',
  'not_found',
  'error',
  'invalid',
  'voided',
]);
const VALID_METHODS = new Set(['stripe', 'paypal', 'btcpay']);
const INVOICE_ID_KEYS = ['session_id', 'order_id', 'invoice_id', 'id'];
const TERMINAL_INVOICE_HTTP_STATUSES = new Set([400, 404, 410, 422]);

export function isValidInvoiceId(value) {
  return typeof value === 'string' && INVOICE_ID_PATTERN.test(value);
}

export function extractInvoiceId(payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return null;
  for (const key of INVOICE_ID_KEYS) {
    const value = payload[key];
    if (typeof value !== 'string') continue;
    const trimmed = value.trim();
    if (isValidInvoiceId(trimmed)) return trimmed;
  }
  return null;
}

/**
 * Invoice lookups that answer with a definitive client error can never become
 * valid by retrying. Transient/auth statuses (401, 403, 408, 429, ...) may
 * succeed later, so their persisted record is kept for the next reopen.
 */
export function isTerminalInvoiceHttpStatus(status) {
  return typeof status === 'number' && TERMINAL_INVOICE_HTTP_STATUSES.has(status);
}

/**
 * Non-OK HTTP statuses that may recover on retry (auth refresh, timeout,
 * rate limit, or transient 5xx). Definitive 4xx errors return false.
 */
export function isRecoverableInvoiceHttpStatus(status) {
  return (
    typeof status === 'number' &&
    Number.isFinite(status) &&
    status >= 400 &&
    !TERMINAL_INVOICE_HTTP_STATUSES.has(status)
  );
}

/**
 * Decide whether a pending payment record should stay persisted in
 * sessionStorage and remain manually re-checkable in the modal.
 */
export function shouldRetainPendingInvoice({ outcome, httpStatus, timedOut } = {}) {
  if (timedOut === true) return true;
  if (outcome === 'paid' || outcome === 'terminal') return false;
  if (httpStatus !== undefined && httpStatus !== null) {
    return isRecoverableInvoiceHttpStatus(httpStatus);
  }
  return true;
}

/**
 * Parse an HTTP Retry-After header (delta-seconds or HTTP-date) into a
 * bounded polling delay in milliseconds.
 */
export function parseRetryAfterMs(
  headerValue,
  fallbackMs = 4000,
  maxMs = 60_000,
  now = Date.now()
) {
  const safeFallback =
    typeof fallbackMs === 'number' && Number.isFinite(fallbackMs) && fallbackMs > 0
      ? fallbackMs
      : 4000;
  const safeMax =
    typeof maxMs === 'number' && Number.isFinite(maxMs) && maxMs >= safeFallback
      ? maxMs
      : safeFallback;

  if (headerValue === null || headerValue === undefined) return safeFallback;
  const trimmed = String(headerValue).trim();
  if (!trimmed) return safeFallback;

  if (/^\d+(?:\.\d+)?$/.test(trimmed)) {
    const ms = Math.ceil(Number(trimmed) * 1000);
    if (!Number.isFinite(ms)) return safeFallback;
    return Math.min(safeMax, Math.max(safeFallback, ms));
  }

  const parsedDateMs = Date.parse(trimmed);
  if (Number.isFinite(parsedDateMs)) {
    const deltaMs = parsedDateMs - now;
    return Math.min(safeMax, Math.max(safeFallback, deltaMs));
  }

  return safeFallback;
}

/**
 * Compute how long visibility-change resume must wait before polling again,
 * preserving any active 429 Retry-After backoff window.
 */
export function getVisibilityResumeDelayMs(retryAfterUntilMs, now = Date.now()) {
  if (typeof retryAfterUntilMs !== 'number' || !Number.isFinite(retryAfterUntilMs)) return 0;
  return Math.max(0, retryAfterUntilMs - now);
}

/**
 * Format distinct, actionable user-facing copy for terminal invoice statuses.
 */
export function formatInvoiceStatusMessage(status, method) {
  const normalized = typeof status === 'string' ? status.trim().toLowerCase() : '';
  const provider = typeof method === 'string' ? method.trim().toLowerCase() : '';

  if (normalized === 'expired') {
    if (provider === 'btcpay') {
      return 'This invoice expired before payment settled. Start a new purchase to generate a new invoice.';
    }
    return 'This checkout session expired before payment completed. Start a new purchase to get a fresh link.';
  }
  if (normalized === 'failed' || normalized === 'error' || normalized === 'invalid') {
    return 'Payment did not complete. No credits were added — check your payment provider or try again.';
  }
  if (normalized === 'canceled' || normalized === 'cancelled' || normalized === 'voided') {
    return 'Payment was cancelled. You can choose a pack and try again whenever you are ready.';
  }
  if (normalized === 'not_found') {
    return 'Could not find that payment invoice. Start a new purchase if you still need credits.';
  }
  const label = normalized ? normalized.replace(/_/g, ' ') : 'did not complete';
  return `Payment ${label}. You can choose another pack or try again.`;
}

export function classifyInvoiceStatus(status) {
  if (typeof status !== 'string') return 'pending';
  const normalized = status.trim().toLowerCase();
  if (PAID_STATUSES.has(normalized)) return 'paid';
  if (TERMINAL_FAILURE_STATUSES.has(normalized)) return 'terminal';
  return 'pending';
}

/**
 * Ensure the selected pack ID still exists in the loaded pack list, falling
 * back to the first available pack when server packs omit the prior selection.
 */
export function resolveSelectedPack(packs, currentPackId) {
  if (!Array.isArray(packs) || packs.length === 0) return null;
  const matched = packs.find((pack) => pack && pack.id === currentPackId);
  if (matched) return matched.id;
  const first = packs.find((pack) => pack && typeof pack.id === 'string' && pack.id);
  return first ? first.id : null;
}

function resolveStorage(storage) {
  if (storage !== undefined) return storage;
  try {
    return globalThis.sessionStorage || null;
  } catch {
    return null;
  }
}

function safeGetItem(storage, key) {
  if (!storage || typeof storage.getItem !== 'function') return null;
  try {
    return storage.getItem(key);
  } catch {
    return null;
  }
}

function safeRemoveItem(storage, key) {
  if (!storage || typeof storage.removeItem !== 'function') return;
  try {
    storage.removeItem(key);
  } catch {
    // Storage disabled or blocked: persistence is best-effort only.
  }
}

function normalizeUserId(value) {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed ? trimmed : null;
  }
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  return null;
}

function normalizeRecord(record, now) {
  if (!record || typeof record !== 'object' || Array.isArray(record)) return null;

  const invoiceId = typeof record.invoiceId === 'string' ? record.invoiceId.trim() : '';
  if (!isValidInvoiceId(invoiceId)) return null;

  const userId = normalizeUserId(record.userId);
  if (userId === null) return null;

  const createdAt = record.createdAt;
  if (typeof createdAt !== 'number' || !Number.isFinite(createdAt) || createdAt <= 0) return null;
  if (createdAt - now > PENDING_PAYMENT_MAX_FUTURE_SKEW_MS) return null;
  if (now - createdAt > PENDING_PAYMENT_MAX_AGE_MS) return null;

  return {
    invoiceId,
    checkoutUrl: validateCheckoutUrl(record.checkoutUrl),
    mock: record.mock === true,
    packId: typeof record.packId === 'string' && record.packId ? record.packId : null,
    method: VALID_METHODS.has(record.method) ? record.method : null,
    createdAt,
    userId,
  };
}

/**
 * Read the persisted pending payment for `userId`. Corrupt, foreign, expired,
 * or malformed records are removed and yield null. An unsafe checkout URL is
 * dropped while a valid invoice ID is still returned.
 */
export function readPendingPayment(storage, userId, now = Date.now()) {
  const target = resolveStorage(storage);
  const raw = safeGetItem(target, PENDING_PAYMENT_KEY);
  if (!raw) return null;

  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    safeRemoveItem(target, PENDING_PAYMENT_KEY);
    return null;
  }

  const record = normalizeRecord(parsed, now);
  if (!record) {
    safeRemoveItem(target, PENDING_PAYMENT_KEY);
    return null;
  }

  if (userId === null || userId === undefined || String(record.userId) !== String(userId)) {
    safeRemoveItem(target, PENDING_PAYMENT_KEY);
    return null;
  }

  return record;
}

/**
 * Persist the pending payment record. Returns false and does nothing when the
 * record is invalid; storage failures (disabled storage, quota) are swallowed.
 */
export function writePendingPayment(record, storage, now = Date.now()) {
  const target = resolveStorage(storage);
  if (!record || typeof record !== 'object' || Array.isArray(record)) return false;
  const normalized = normalizeRecord(
    { ...record, createdAt: record.createdAt === undefined || record.createdAt === null ? now : record.createdAt },
    now
  );
  if (!normalized) return false;
  if (!target || typeof target.setItem !== 'function') return false;

  const payload = {
    invoiceId: normalized.invoiceId,
    checkoutUrl: normalized.checkoutUrl,
    mock: normalized.mock,
    packId: normalized.packId,
    method: normalized.method,
    createdAt: normalized.createdAt,
    userId: normalized.userId,
  };

  try {
    target.setItem(PENDING_PAYMENT_KEY, JSON.stringify(payload));
    return true;
  } catch {
    return false;
  }
}

export function clearPendingPayment(storage) {
  safeRemoveItem(resolveStorage(storage), PENDING_PAYMENT_KEY);
}

/**
 * Remove the persisted record only when it still belongs to `expectedInvoiceId`.
 * A stale poll for an older invoice therefore cannot delete a newer record.
 */
export function clearPendingPaymentIfMatches(expectedInvoiceId, storage) {
  const target = resolveStorage(storage);
  const expected = typeof expectedInvoiceId === 'string' ? expectedInvoiceId.trim() : '';
  if (!isValidInvoiceId(expected)) return;

  const raw = safeGetItem(target, PENDING_PAYMENT_KEY);
  if (!raw) return;

  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return;
  }
  if (!parsed || typeof parsed !== 'object') return;

  const storedId = typeof parsed.invoiceId === 'string' ? parsed.invoiceId.trim() : '';
  if (storedId !== expected) return;

  safeRemoveItem(target, PENDING_PAYMENT_KEY);
}
