/**
 * Pure, DOM-free playback runners for Web Audio and browser SpeechSynthesis.
 * Extracted from useBackgroundAudio.js so timeout, watchdog, abort, and
 * settlement behavior can be unit-tested deterministically in Node.
 */

import { SPEECH_POLL_MS, createSpeechWatchdog, sanitizeSpeechText } from './speechStream.js';

export const AUDIO_RESUME_TIMEOUT_MS = 1500;
export const AUDIO_END_WATCHDOG_SLACK_MS = 3000;

/**
 * Resume a suspended AudioContext with a bounded timeout so expired browser
 * user-activation gestures never deadlock streamed audio queues.
 */
export async function resumeAudioContextWithTimeout(
  ctx,
  {
    timeoutMs = AUDIO_RESUME_TIMEOUT_MS,
    setTimer = setTimeout,
    clearTimer = clearTimeout,
  } = {},
) {
  if (!ctx) return false;
  if (ctx.state === 'running') return true;
  if ((ctx.state !== 'suspended' && ctx.state !== 'interrupted') || typeof ctx.resume !== 'function') {
    return false;
  }

  let timer = null;
  try {
    const resumePromise = Promise.resolve(ctx.resume()).catch(() => {});
    const timeoutPromise = new Promise((resolve) => {
      timer = setTimer(() => {
        timer = null;
        resolve('timeout');
      }, timeoutMs);
    });
    await Promise.race([resumePromise, timeoutPromise]);
  } finally {
    if (timer !== null) {
      clearTimer(timer);
      timer = null;
    }
  }
  return ctx.state === 'running';
}

/**
 * Play a decoded AudioBuffer on a Web Audio source node with AbortSignal and
 * duration-watchdog protection so playback always settles cleanly.
 */
export function playAudioBufferWithGuard({
  source,
  durationSeconds = 0,
  signal = null,
  waitForEnd = false,
  slackMs = AUDIO_END_WATCHDOG_SLACK_MS,
  setTimer = setTimeout,
  clearTimer = clearTimeout,
  onSettled = null,
  onTimeout = null,
}) {
  let settled = false;
  let timer = null;
  let resolveEnd = null;

  const stopSourceQuietly = () => {
    source.onended = null;
    try {
      source.stop();
    } catch {
      // Source may already be stopped
    }
  };

  const cleanup = () => {
    if (timer !== null) {
      clearTimer(timer);
      timer = null;
    }
    if (signal) {
      signal.removeEventListener('abort', handleAbort);
    }
  };

  const settle = (reason) => {
    if (settled) return;
    settled = true;
    cleanup();
    onSettled?.(reason);
    resolveEnd?.(reason);
  };

  const handleAbort = () => {
    stopSourceQuietly();
    settle('aborted');
  };

  const promise = waitForEnd
    ? new Promise((resolve) => {
        resolveEnd = resolve;
      })
    : null;

  if (signal?.aborted) {
    settle('aborted');
    return { promise, cancel: handleAbort };
  }

  if (signal) {
    signal.addEventListener('abort', handleAbort, { once: true });
  }

  source.onended = () => {
    settle('ended');
  };

  const durationMs =
    Number.isFinite(durationSeconds) && durationSeconds > 0 ? durationSeconds * 1000 : 0;
  timer = setTimer(() => {
    timer = null;
    stopSourceQuietly();
    onTimeout?.();
    settle('timeout');
  }, Math.ceil(durationMs) + slackMs);

  try {
    source.start(0);
  } catch (err) {
    settle('error');
    throw err;
  }

  return { promise, cancel: handleAbort };
}

/**
 * Speak one browser SpeechSynthesis utterance with retention, stall watchdog,
 * AbortSignal cancellation, and deterministic settlement.
 */
export function runBrowserUtterance({
  speechSynthesis,
  createUtterance,
  text,
  rate = 1.0,
  pitch = 1.0,
  volume = 1.0,
  voices = [],
  voiceURI = '',
  lang = '',
  signal = null,
  waitForEnd = false,
  now = () => Date.now(),
  setIntervalFn = setInterval,
  clearIntervalFn = clearInterval,
  onRetainUtterance = null,
  onReleaseUtterance = null,
  onSettled = null,
  onStart = null,
  onEnd = null,
  onError = null,
  onStall = null,
}) {
  const cleanText = sanitizeSpeechText(text);
  if (!cleanText || !speechSynthesis) {
    onSettled?.('empty');
    return { promise: waitForEnd ? Promise.resolve('empty') : null, cancel: () => {} };
  }

  if (signal?.aborted) {
    onSettled?.('aborted');
    return { promise: waitForEnd ? Promise.resolve('aborted') : null, cancel: () => {} };
  }

  const utterance = createUtterance(cleanText);
  utterance.rate = rate;
  utterance.pitch = pitch;
  utterance.volume = volume;
  onRetainUtterance?.(utterance);

  if (voiceURI) {
    const voice = voices.find((v) => v.voiceURI === voiceURI);
    if (voice) utterance.voice = voice;
  } else if (lang) {
    const voice = voices.find((v) => v.lang && v.lang.startsWith(lang));
    if (voice) utterance.voice = voice;
  }

  let settled = false;
  let pollTimer = null;
  let resolveEnd = null;
  const watchdog = createSpeechWatchdog(cleanText, { rate: utterance.rate, now: now() });

  const settle = (reason) => {
    if (settled) return false;
    settled = true;
    if (pollTimer !== null) {
      clearIntervalFn(pollTimer);
      pollTimer = null;
    }
    if (signal) {
      signal.removeEventListener('abort', handleAbort);
    }
    onReleaseUtterance?.(utterance);
    onSettled?.(reason);
    resolveEnd?.(reason);
    return true;
  };

  const handleAbort = () => {
    if (!settle('aborted')) return;
    try {
      speechSynthesis.cancel();
    } catch {
      // Ignore cancel errors
    }
  };

  const promise = waitForEnd
    ? new Promise((resolve) => {
        resolveEnd = resolve;
      })
    : null;

  if (signal) {
    signal.addEventListener('abort', handleAbort, { once: true });
  }

  utterance.onstart = () => {
    watchdog.markStarted(now());
    if (settled) return;
    onStart?.();
  };

  utterance.onend = () => {
    if (!settle('ended')) return;
    onEnd?.();
  };

  utterance.onerror = (event) => {
    if (!settle('error')) return;
    onError?.(event);
  };

  try {
    speechSynthesis.speak(utterance);
    if (!settled) {
      pollTimer = setIntervalFn(() => {
        if (settled) return;
        const speaking = Boolean(speechSynthesis.speaking);
        const pending = Boolean(speechSynthesis.pending);
        if (!watchdog.isStalled(now(), speaking || pending)) return;
        if (!settle('stalled')) return;
        try {
          speechSynthesis.cancel();
        } catch {
          // Ignore cancel errors
        }
        onStall?.({ speaking, pending });
      }, SPEECH_POLL_MS);
    }
  } catch (err) {
    if (settle('error')) {
      onError?.({ error: err?.message || 'speech-error', exception: err });
    }
  }

  return { promise, cancel: handleAbort };
}
