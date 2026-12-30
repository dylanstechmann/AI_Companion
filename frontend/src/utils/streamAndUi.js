import { parseChatPdfIds } from './chatPdf.js';
import { parseChatAffectionEvent, parseChatEmotionEvent } from './companion.js';
import { parseInline } from './reportMarkdown.js';

/**
 * Shared runtime helpers for SSE streaming, safe inline markdown tokenization,
 * and external checkout URL validation.
 */

/**
 * Parse a single SSE `data:` payload without losing numeric, boolean, null,
 * or literal `{}` tokens, while still extracting envelope objects and errors.
 */
export function parseSSEChunkData(rawData) {
  const normalized = typeof rawData === 'string' ? rawData.replace(/\r$/, '') : '';
  if (normalized === '[DONE]') {
    return { done: true, text: '' };
  }
  try {
    const parsed = JSON.parse(normalized);
    if (parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed)) {
      if (parsed.error) {
        return { done: false, error: String(parsed.error), text: '' };
      }
      if (parsed.type === 'chat_pdfs') {
        return { done: false, text: '', pdfIds: parseChatPdfIds(parsed.pdf_ids) };
      }
      if (parsed.type === 'chat_affection') {
        return { done: false, text: '', affection: parseChatAffectionEvent(parsed) };
      }
      if (parsed.type === 'chat_emotion') {
        return { done: false, text: '', emotion: parseChatEmotionEvent(parsed) };
      }
      if ('text' in parsed || 'content' in parsed || 'delta' in parsed) {
        const value = parsed.text ?? parsed.content ?? parsed.delta ?? '';
        return { done: false, text: value == null ? '' : String(value) };
      }
      return { done: false, text: normalized };
    }
    return { done: false, text: normalized };
  } catch {
    return { done: false, text: normalized };
  }
}

/**
 * Consume an SSE `Response` stream line by line, normalizing CRLF line endings,
 * flushing trailing bytes from `TextDecoder` on EOF, and cancelling the reader
 * cleanly when `onData` returns `false` (early stop / `[DONE]` / error).
 *
 * Returns `{ receivedDone: boolean, stoppedEarly: boolean }`.
 */
export async function readSSEStream(response, { onData, signal } = {}) {
  if (!response?.body?.getReader) {
    throw new Error('Streaming response body is unavailable.');
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  const pendingChunks = [];
  let receivedDone = false;
  let stoppedEarly = false;

  const processLines = (lines) => {
    for (const rawLine of lines) {
      if (signal?.aborted) {
        stoppedEarly = true;
        return false;
      }
      const line = rawLine.replace(/\r$/, '');
      if (!line.startsWith('data:')) continue;
      const payload = line.startsWith('data: ') ? line.slice(6) : line.slice(5);
      if (payload === '[DONE]') {
        receivedDone = true;
        stoppedEarly = true;
        return false;
      }
      const keepGoing = onData?.(payload);
      if (keepGoing === false) {
        stoppedEarly = true;
        return false;
      }
    }
    return true;
  };

  let streamDone = false;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        streamDone = true;
        const tail = decoder.decode();
        if (tail) pendingChunks.push(tail);
        if (pendingChunks.length > 0) {
          const combined = pendingChunks.join('');
          pendingChunks.length = 0;
          if (combined) processLines(combined.split('\n'));
        }
        break;
      }

      const decoded = decoder.decode(value, { stream: true });
      if (!decoded) continue;
      // Avoid O(N^2) splitting across large multi-MB SSE lines (e.g. base64 agent PDFs):
      // only join accumulated chunks when the newly arrived chunk actually contains a newline.
      if (!decoded.includes('\n')) {
        pendingChunks.push(decoded);
        continue;
      }
      pendingChunks.push(decoded);
      const combined = pendingChunks.join('');
      const lines = combined.split('\n');
      const remainder = lines.pop() || '';
      pendingChunks.length = 0;
      if (remainder) pendingChunks.push(remainder);
      if (!processLines(lines)) {
        break;
      }
    }
  } finally {
    if (!streamDone) {
      reader.cancel().catch(() => {});
    } else if (typeof reader.releaseLock === 'function') {
      try {
        reader.releaseLock();
      } catch {
        // Already released
      }
    }
  }

  return { receivedDone, stoppedEarly };
}

/**
 * Pure SSE request runner backing useSSE() so stream lifecycle edge cases
 * (server error precedence over abort, premature EOF, FormData, JSON mode,
 * supersession) can be unit-tested in Node.
 */
export async function runSSEStream({
  fetchFn,
  readErrorDetailFn,
  url,
  body,
  mode = 'chat',
  abortController,
  isCurrent,
  onChunk,
  onComplete,
  onError,
  errorFallback,
  warn = console.warn,
}) {
  const isFormData = typeof FormData !== 'undefined' && body instanceof FormData;
  const fetchOptions = {
    method: 'POST',
    body: isFormData ? body : JSON.stringify(body),
    signal: abortController.signal,
  };
  if (!isFormData) {
    fetchOptions.headers = { 'Content-Type': 'application/json' };
  }

  const reportError = (msg, requestId) => {
    if (requestId) {
      warn(`SSE stream error on ${url} (request_id=${requestId}): ${msg}`);
    } else {
      warn(`SSE stream error on ${url}: ${msg}`);
    }
    onError?.(msg, { requestId });
  };

  try {
    const response = await fetchFn(url, fetchOptions);
    if (!isCurrent()) return { status: 'superseded' };
    const requestId = response.headers?.get?.('x-request-id') || '';
    if (!response.ok) {
      const detail = await readErrorDetailFn(
        response,
        errorFallback || `Stream failed: ${response.status}`,
      );
      const err = new Error(detail);
      err.requestId = requestId;
      throw err;
    }

    let streamError = null;
    const { receivedDone } = await readSSEStream(response, {
      signal: abortController.signal,
      onData: (rawData) => {
        if (!isCurrent()) return false;
        if (mode === 'json') {
          try {
            const event = JSON.parse(rawData);
            if (event && typeof event === 'object') {
              if (event.type === 'error' || event.type === 'task_failed' || event.error) {
                const errMsg = event.error || event.message || event.type;
                if (requestId) {
                  warn(`SSE JSON event error on ${url} (request_id=${requestId}): ${errMsg}`);
                } else {
                  warn(`SSE JSON event error on ${url}: ${errMsg}`);
                }
              }
              onChunk?.(event);
            }
          } catch {
            warn(
              requestId
                ? `Ignoring malformed JSON SSE line on ${url} (request_id=${requestId})`
                : `Ignoring malformed JSON SSE line on ${url}`,
            );
          }
          return true;
        }

        const parsed = parseSSEChunkData(rawData);
        if (parsed.done) return false;
        if (parsed.error) {
          streamError = parsed.error;
          abortController.abort();
          return false;
        }
        if (parsed.pdfIds) {
          onChunk?.({ pdfIds: parsed.pdfIds });
        } else if ('affection' in parsed) {
          if (parsed.affection) onChunk?.({ affection: parsed.affection });
          else warn(`Ignoring invalid chat_affection SSE payload on ${url}${requestId ? ` (request_id=${requestId})` : ''}`);
        } else if ('emotion' in parsed) {
          if (parsed.emotion) onChunk?.({ emotion: parsed.emotion });
          else warn(`Ignoring invalid chat_emotion SSE payload on ${url}${requestId ? ` (request_id=${requestId})` : ''}`);
        } else {
          onChunk?.({ text: parsed.text });
        }
        return true;
      },
    });

    if (streamError) {
      reportError(streamError, requestId);
      return { status: 'error', error: streamError, requestId };
    }
    if (abortController.signal.aborted) {
      return { status: 'aborted', requestId };
    }
    if (!receivedDone) {
      const msg = 'Connection interrupted before the stream finished.';
      reportError(msg, requestId);
      return { status: 'error', error: msg, requestId };
    }

    onComplete?.({ requestId });
    return { status: 'completed', requestId };
  } catch (err) {
    if (err?.name === 'AbortError' || abortController.signal.aborted) {
      return { status: 'aborted' };
    }
    abortController.abort();
    reportError(err?.message || 'Streaming error', err?.requestId || '');
    return { status: 'error', error: err?.message || 'Streaming error' };
  }
}

/**
 * Tokenize a single chat line into safe segments for pure React rendering
 * (`text`, `bold`, `code`, `link`) without ever invoking HTML parsing.
 * Delegates to the shared tokenizer in reportMarkdown.js (with italic disabled for chat).
 */
export function splitInlineMarkdown(line) {
  return parseInline(line, { italic: false, preserveBoldValue: true });
}

/**
 * Whether the message list should jump to its newest message after an update.
 *
 * True unless someone has scrolled up to read. `previousHeight` is how tall the list was before
 * the update, so a long history or message that just arrived does not count as scrolling up.
 * Use 0 when no position is worth keeping, such as for a list that was hidden until now.
 */
export function shouldFollowChat({ previousHeight, scrollTop, clientHeight }) {
  return previousHeight - scrollTop - clientHeight <= 140;
}

/**
 * Validate external payment checkout URLs before window.open or <a href>.
 */
export function validateCheckoutUrl(rawUrl, currentOrigin = globalThis.location?.origin) {
  if (!rawUrl || typeof rawUrl !== 'string') return null;
  try {
    const parsed = new URL(rawUrl, currentOrigin || undefined);
    if (parsed.protocol === 'https:') return parsed.href;
    if (
      currentOrigin &&
      parsed.origin === currentOrigin &&
      (parsed.protocol === 'http:' || parsed.protocol === 'https:')
    ) {
      return parsed.href;
    }
    return null;
  } catch {
    return null;
  }
}
