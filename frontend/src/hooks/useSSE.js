import { apiFetch, readErrorDetail } from '../api.js';
import { runSSEStream } from '../utils/streamAndUi.js';
import { useState, useEffect, useCallback, useRef } from 'react';

/**
 * useSSE — Shared Server-Sent Events hook for streaming chat text ('chat')
 * or structured JSON event streams ('json', e.g. AgentPanel / CodePanel).
 */
export default function useSSE() {
  const [isStreaming, setIsStreaming] = useState(false);
  const [error, setError] = useState(null);
  const abortControllerRef = useRef(null);

  const clearError = useCallback(() => {
    setError(null);
  }, []);

  const close = useCallback(() => {
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
    setIsStreaming(false);
  }, []);

  const startStream = useCallback((url, body, onChunk, onComplete, options = {}) => {
    close();
    setError(null);
    setIsStreaming(true);

    const { mode = 'chat', onError, errorFallback } = options;
    const abortController = new AbortController();
    abortControllerRef.current = abortController;

    const isCurrent = () =>
      abortControllerRef.current === abortController && !abortController.signal.aborted;

    runSSEStream({
      fetchFn: apiFetch,
      readErrorDetailFn: readErrorDetail,
      url,
      body,
      mode,
      abortController,
      isCurrent,
      onChunk,
      onComplete: (meta) => {
        if (abortControllerRef.current !== abortController) return;
        abortControllerRef.current = null;
        setIsStreaming(false);
        onComplete?.(meta);
      },
      onError: (msg, meta) => {
        if (abortControllerRef.current !== abortController) return;
        abortControllerRef.current = null;
        setError(msg);
        setIsStreaming(false);
        onError?.(msg, meta);
      },
      errorFallback,
    }).then((outcome) => {
      if (abortControllerRef.current === abortController) {
        abortControllerRef.current = null;
        if (outcome.status === 'aborted' || outcome.status === 'superseded') {
          setIsStreaming(false);
        }
      }
    });
  }, [close]);

  useEffect(() => {
    return () => {
      close();
    };
  }, [close]);

  return { startStream, isStreaming, error, clearError, close };
}
