// One session per browser tab. Credentials never go into URLs or cross-origin requests.
const STORAGE_KEY = 'ai-companion-session';
const listeners = new Set();
let session = loadSession();
let activeRefresh = null;

function loadSession() {
  try {
    const saved = JSON.parse(globalThis.sessionStorage?.getItem(STORAGE_KEY) || 'null');
    return saved?.access_token && saved?.user ? saved : null;
  } catch {
    return null;
  }
}

export function getSession() { return session; }

export function setSession(value) {
  session = value;
  try {
    if (value) globalThis.sessionStorage?.setItem(STORAGE_KEY, JSON.stringify(value));
    else globalThis.sessionStorage?.removeItem(STORAGE_KEY);
  } catch { /* Storage may be disabled; keep an in-memory session. */ }
  listeners.forEach((listener) => listener(session));
}

export function subscribeSession(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/**
 * Safely extract an error message from an HTTP Response without throwing
 * SyntaxError when a gateway (e.g. Caddy/Nginx) returns an HTML 502/503 page.
 */
export async function readErrorDetail(res, fallback = 'Request failed') {
  if (!res) return fallback;
  const requestId = res.headers?.get?.('x-request-id');
  if (requestId && res.status >= 400) {
    console.warn(`API error HTTP ${res.status} (request_id=${requestId})`);
  }
  const statusFallback = res.status ? `${fallback} (HTTP ${res.status})` : fallback;
  let text = '';
  try {
    text = await res.text();
  } catch {
    return statusFallback;
  }
  const trimmed = text.trim();
  if (!trimmed) return statusFallback;

  const contentType = res.headers?.get?.('content-type') || '';
  if (contentType.includes('application/json') || trimmed.startsWith('{') || trimmed.startsWith('[')) {
    try {
      const parsed = JSON.parse(trimmed);
      if (parsed && typeof parsed === 'object') {
        if (typeof parsed.detail === 'string' && parsed.detail.trim()) return parsed.detail.trim();
        if (Array.isArray(parsed.detail) && parsed.detail.length > 0) {
          const msgs = parsed.detail
            .map((item) => String(item?.msg || item?.message || item).replace(/^Value error, /, ''))
            .filter(Boolean);
          if (msgs.length > 0) return msgs.join('; ');
        }
        if (typeof parsed.message === 'string' && parsed.message.trim()) return parsed.message.trim();
        if (typeof parsed.error === 'string' && parsed.error.trim()) return parsed.error.trim();
      }
    } catch {
      // Fall through to plain-text/status handling.
    }
  }

  if (trimmed.startsWith('<')) {
    return statusFallback;
  }
  return trimmed.length > 300 ? `${trimmed.slice(0, 300)}...` : trimmed;
}

async function refreshSession(previous) {
  if (activeRefresh && activeRefresh.session === previous) {
    await activeRefresh.promise;
    return;
  }

  const pending = (async () => {
    const response = await fetch('/api/auth/refresh', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ refresh_token: previous.refresh_token }),
      cache: 'no-store',
    });
    // Never restore a session after logout or overwrite a newer login.
    if (session !== previous) return;
    if (!response.ok) {
      const requestId = response.headers?.get?.('x-request-id');
      console.warn(
        `Session refresh failed with HTTP ${response.status}${requestId ? ` (request_id=${requestId})` : ''}`
      );
      if (response.status === 429 || response.status >= 500) return;
      setSession(null);
      return;
    }
    const next = await response.json();
    if (session === previous) setSession(next?.access_token && next?.user ? next : null);
  })();

  const entry = { session: previous, promise: pending };
  activeRefresh = entry;
  try {
    await pending;
  } finally {
    if (activeRefresh === entry) activeRefresh = null;
  }
}

export async function apiFetch(input, options = {}) {
  const url = new URL(input, globalThis.location.origin);
  const isApi = url.origin === globalThis.location.origin && url.pathname.startsWith('/api/');
  const isPublicAuth = /^\/api\/auth\/(login|register|refresh|demo|options)\/?$/.test(url.pathname);
  const headers = new Headers(options.headers);
  const previous = session;
  const attachToken = isApi && !isPublicAuth && previous?.access_token && !headers.has('Authorization');
  if (attachToken) headers.set('Authorization', `Bearer ${previous.access_token}`);
  const request = { ...options, headers, ...(isApi ? { cache: 'no-store' } : {}) };
  let response = await fetch(input, request);
  if (response.status !== 401 || !attachToken) return response;

  if (session === previous) {
    if (previous.refresh_token) await refreshSession(previous);
    else setSession(null);
  }
  // A request started under an older login must never be replayed for a new user.
  if (!session || session === previous || session.user.id !== previous.user.id) return response;
  const retriedSession = session;
  headers.set('Authorization', `Bearer ${retriedSession.access_token}`);
  response = await fetch(input, { ...request, headers });
  if (response.status === 401 && session === retriedSession) setSession(null);
  return response;
}
