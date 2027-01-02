import { useCallback, useEffect, useRef, useState } from 'react';
import { apiFetch } from '../api.js';
import {
  HEALTH_MIN_AUTO_REFRESH_MS,
  INITIAL_HEALTH_SNAPSHOT,
  getNextHealthPollDelayMs,
  normalizeHealthSnapshot,
  shouldRunHealthRefresh,
} from '../utils/healthStatus.js';

/**
 * Shared visibility- and network-aware /api/health poller owned by App.jsx.
 *
 * Uses sequential timers (never overlapping), parses JSON on both HTTP 200 and
 * HTTP 503 responses, backs off when unreachable, pauses when hidden/offline,
 * and exposes a manual refreshHealth() callback shared by StatusBar & SettingsPanel.
 */
export default function useHealthStatus({ enabled = true } = {}) {
  const [health, setHealth] = useState(null);
  const [healthSnapshot, setHealthSnapshot] = useState(INITIAL_HEALTH_SNAPSHOT);
  const [isRefreshing, setIsRefreshing] = useState(false);

  const mountedRef = useRef(true);
  const enabledRef = useRef(enabled);
  const timerRef = useRef(null);
  const abortRef = useRef(null);
  const inFlightRef = useRef(false);
  const lastAttemptAtRef = useRef(0);
  const consecutiveFailuresRef = useRef(0);
  const prevSeverityRef = useRef('checking');

  enabledRef.current = enabled;

  const clearTimer = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const abortInFlight = useCallback(() => {
    if (abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
    }
    inFlightRef.current = false;
  }, []);

  const runCheckRef = useRef(null);

  const scheduleNext = useCallback((delayMs) => {
    clearTimer();
    if (!enabledRef.current || !mountedRef.current) return;
    if (typeof document !== 'undefined' && document.hidden) return;
    if (typeof navigator !== 'undefined' && navigator.onLine === false) return;

    timerRef.current = setTimeout(() => {
      timerRef.current = null;
      void runCheckRef.current?.({ force: false });
    }, delayMs);
  }, [clearTimer]);

  const runCheck = useCallback(async ({ force = false } = {}) => {
    if (!enabledRef.current || !mountedRef.current) return;
    if (!force && typeof document !== 'undefined' && document.hidden) return;

    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      clearTimer();
      consecutiveFailuresRef.current += 1;
      const offlineSnap = normalizeHealthSnapshot({
        ok: false,
        networkError: true,
        checkedAt: Date.now(),
      });
      prevSeverityRef.current = offlineSnap.severity;
      setHealth(null);
      setHealthSnapshot(offlineSnap);
      return;
    }

    if (inFlightRef.current) return;

    const now = Date.now();
    if (!shouldRunHealthRefresh({ lastAttemptAt: lastAttemptAtRef.current, now, force })) {
      if (timerRef.current === null) {
        const remaining = Math.max(0, HEALTH_MIN_AUTO_REFRESH_MS - (now - lastAttemptAtRef.current));
        scheduleNext(remaining);
      }
      return;
    }

    clearTimer();
    inFlightRef.current = true;
    lastAttemptAtRef.current = now;
    setIsRefreshing(true);

    const controller = new AbortController();
    abortRef.current = controller;

    try {
      const res = await apiFetch('/api/health', { signal: controller.signal });
      if (!mountedRef.current || controller.signal.aborted) return;

      const requestId = res.headers?.get?.('x-request-id') || '';
      let payload = null;
      try {
        const rawText = await res.text();
        const trimmed = rawText.trim();
        if (trimmed.startsWith('{')) {
          payload = JSON.parse(trimmed);
        }
      } catch {
        // Non-JSON gateway error (e.g. HTML 502/503 page)
      }
      if (!mountedRef.current || controller.signal.aborted) return;

      const snapshot = normalizeHealthSnapshot({
        ok: res.ok,
        httpStatus: res.status,
        payload,
        checkedAt: Date.now(),
      });

      if (snapshot.severity === 'offline') {
        consecutiveFailuresRef.current += 1;
        if (prevSeverityRef.current !== 'offline') {
          const detail = payload
            ? ` db=${payload.database_status || '?'} chroma=${payload.chromadb_status || '?'}`
            : '';
          console.warn(
            `Health check degraded (HTTP ${res.status}${detail}${requestId ? ` request_id=${requestId}` : ''})`
          );
        }
      } else {
        consecutiveFailuresRef.current = 0;
      }

      prevSeverityRef.current = snapshot.severity;
      setHealth(payload);
      setHealthSnapshot(snapshot);
      scheduleNext(
        getNextHealthPollDelayMs({
          severity: snapshot.severity,
          consecutiveFailures: consecutiveFailuresRef.current,
        })
      );
    } catch (err) {
      if (err?.name === 'AbortError' || !mountedRef.current) return;

      consecutiveFailuresRef.current += 1;
      if (prevSeverityRef.current !== 'offline') {
        console.warn(`Health check failed (network error): ${err.message || err}`);
      }
      const snapshot = normalizeHealthSnapshot({
        ok: false,
        networkError: true,
        checkedAt: Date.now(),
      });
      prevSeverityRef.current = snapshot.severity;
      setHealth(null);
      setHealthSnapshot(snapshot);
      scheduleNext(
        getNextHealthPollDelayMs({
          severity: 'offline',
          consecutiveFailures: consecutiveFailuresRef.current,
        })
      );
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
        inFlightRef.current = false;
        if (mountedRef.current) {
          setIsRefreshing(false);
        }
      }
    }
  }, [clearTimer, scheduleNext]);

  runCheckRef.current = runCheck;

  const refreshHealth = useCallback(() => {
    void runCheck({ force: true });
  }, [runCheck]);

  useEffect(() => {
    mountedRef.current = true;
    if (!enabled) {
      clearTimer();
      abortInFlight();
      lastAttemptAtRef.current = 0;
      consecutiveFailuresRef.current = 0;
      prevSeverityRef.current = 'checking';
      setHealth(null);
      setHealthSnapshot(INITIAL_HEALTH_SNAPSHOT);
      setIsRefreshing(false);
      return undefined;
    }

    const handleVisibilityChange = () => {
      if (document.hidden) {
        clearTimer();
      } else {
        void runCheck({ force: false });
      }
    };

    const handleOnline = () => {
      consecutiveFailuresRef.current = 0;
      lastAttemptAtRef.current = 0;
      if (typeof document === 'undefined' || !document.hidden) {
        void runCheck({ force: true });
      }
    };

    const handleOffline = () => {
      clearTimer();
      abortInFlight();
      const offlineSnap = normalizeHealthSnapshot({
        ok: false,
        networkError: true,
        checkedAt: Date.now(),
      });
      prevSeverityRef.current = offlineSnap.severity;
      setHealth(null);
      setHealthSnapshot(offlineSnap);
      setIsRefreshing(false);
    };

    if (typeof document === 'undefined' || !document.hidden) {
      void runCheck({ force: true });
    }

    document.addEventListener('visibilitychange', handleVisibilityChange);
    window.addEventListener('online', handleOnline);
    window.addEventListener('offline', handleOffline);

    return () => {
      mountedRef.current = false;
      clearTimer();
      abortInFlight();
      document.removeEventListener('visibilitychange', handleVisibilityChange);
      window.removeEventListener('online', handleOnline);
      window.removeEventListener('offline', handleOffline);
    };
  }, [enabled, runCheck, clearTimer, abortInFlight]);

  return {
    health,
    healthSnapshot,
    isRefreshing,
    refreshHealth,
  };
}
