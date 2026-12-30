const retryButton = document.getElementById('retry-btn');
const retryStatus = document.getElementById('retry-status');
const openedDirectly = window.location.pathname === '/offline.html';
const destination = openedDirectly ? '/' : window.location.href;
const BASE_POLL_MS = 5000;
const MAX_POLL_MS = 30000;
let currentDelayMs = BASE_POLL_MS;
let pollTimer = null;
let stopped = false;
let isChecking = false;
let manualPending = false;

function setStatusText(text) {
  if (retryStatus.textContent !== text) {
    retryStatus.textContent = text;
  }
}

function updateNetworkStatus() {
  document.getElementById('net-status').innerHTML = navigator.onLine
    ? '<span class="dot green"></span> Connected'
    : '<span class="dot red"></span> Disconnected';
}

function clearPollTimer() {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }
}

function scheduleNextPoll() {
  clearPollTimer();
  if (stopped || document.hidden || !navigator.onLine) return;
  pollTimer = window.setTimeout(() => {
    pollTimer = null;
    if (!stopped && !document.hidden && navigator.onLine) {
      return checkConnection(false);
    }
    return undefined;
  }, currentDelayMs);
}

async function fetchWithTimeout(url, timeoutMs) {
  const controller = new AbortController();
  const deadline = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { cache: 'no-store', signal: controller.signal });
  } finally {
    window.clearTimeout(deadline);
  }
}

async function checkConnection(manual = true) {
  updateNetworkStatus();
  if (stopped) return;
  if (isChecking) {
    if (manual) {
      manualPending = true;
      currentDelayMs = BASE_POLL_MS;
      clearPollTimer();
      retryButton.disabled = true;
      setStatusText('Checking the Companion server…');
    }
    return;
  }

  isChecking = true;
  manualPending = false;
  if (manual) {
    currentDelayMs = BASE_POLL_MS;
    clearPollTimer();
    retryButton.disabled = true;
    setStatusText('Checking the Companion server…');
  }

  let isManual = manual;
  try {
    const health = await fetchWithTimeout('/api/health', 5000);
    if (health.ok && (await health.json()).status === 'ok') {
      // The API may recover before the frontend when routed separately.
      const page = await fetchWithTimeout(destination, 5000);
      if (page.ok && page.headers.get('content-type')?.startsWith('text/html')) {
        stopped = true;
        clearPollTimer();
        // Assigning the current URL with a fragment can keep this offline document open.
        if (openedDirectly) window.location.replace(destination);
        else window.location.reload();
        return;
      }
    }
  } catch {
    // A timeout, network error or invalid health response is a failed check.
  } finally {
    isManual = manual || manualPending;
    manualPending = false;
    isChecking = false;
    if (isManual) {
      retryButton.disabled = false;
    }
  }
  if (isManual || !retryStatus.textContent) {
    setStatusText('Companion server unavailable. Try again shortly.');
  }
  if (!isManual) {
    currentDelayMs = Math.min(currentDelayMs * 2, MAX_POLL_MS);
  }
  scheduleNextPoll();
}

retryButton.addEventListener('click', () => checkConnection(true));
window.addEventListener('online', () => {
  currentDelayMs = BASE_POLL_MS;
  return checkConnection(true);
});
window.addEventListener('offline', () => {
  clearPollTimer();
  updateNetworkStatus();
});
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    clearPollTimer();
  } else if (navigator.onLine && !stopped) {
    currentDelayMs = BASE_POLL_MS;
    void checkConnection(true);
  }
});
updateNetworkStatus();
scheduleNextPoll();
