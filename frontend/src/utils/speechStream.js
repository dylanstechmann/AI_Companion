/**
 * Streamed sentence splitting, queued TTS playback with optional look-ahead
 * prefetching, and echo-resistant voice barge-in detection.
 *
 * Kept pure (no DOM / browser globals required) so it can be unit-tested in Node.
 */

// Microphone loudness is the RMS of 8-bit samples: 128 is full scale, 5 is about -28 dBFS.
export const BARGE_IN_VOLUME_THRESHOLD = 5;
export const BARGE_IN_HOLD_MS = 240;
export const BARGE_IN_GRACE_MS = 350;
export const IDLE_BARGE_IN_STATE = Object.freeze({ loudMs: 0, lastAboveAt: null, lastAt: null });

const ECHO_MARGIN = 1.5; // A person has to be this much louder than the companion's echo
const ECHO_PEAK_MS = 100; // Loudest sample is kept once per slice of this length
const ECHO_PEAKS_KEPT = 100; // About the last 10 seconds that the companion was audible
const ECHO_PEAKS_RECENT = 30; // The last 3 seconds decide how loud it is now
const ECHO_PEAKS_NEEDED = 10; // Listen for a second before judging how loud it is
const ECHO_TAIL_MS = 400; // Room echo and Bluetooth delay outlast the end of a sentence
const ECHO_HEARD_LEVEL = 1.2; // Typical level above this: the microphone hears the companion

export const SPEECH_POLL_MS = 500;
const SPEECH_DROPPED_MS = 2500; // Never started, and the engine is idle
const SPEECH_STUCK_MS = 10000; // Never started, although the engine claims to be busy
const SPEECH_LOST_END_MS = 1000; // Finished without saying so
const SPEECH_SPARE_MS = 8000;
const SPEECH_MS_PER_CHAR = 150;
const SPEECH_MS_PER_SLOW_CHAR = 450; // One digit or CJK character can be a whole word

const ECHO_MIN_WORDS = 4; // Shorter matches happen by chance in normal conversation

const ABBREVIATIONS = new Set([
  'mr',
  'mrs',
  'ms',
  'dr',
  'prof',
  'sr',
  'jr',
  'st',
  'vs',
  'etc',
  'eg',
  'ie',
  'e.g',
  'i.e',
  'u.s',
  'u.k',
  'inc',
  'ltd',
  'fig',
  'no',
]);

/**
 * Strip markdown syntax so browser and cloud TTS read natural prose aloud.
 */
export function sanitizeSpeechText(text) {
  if (!text || typeof text !== 'string') return '';
  return text
    .replace(/```[\s\S]*?```/g, ' code block ')
    .replace(/```[\s\S]*$/g, ' code block ')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/!\[.*?\]\(.*?\)/g, '')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/https?:\/\/\S*[^\s.,;:!?'")\]]/g, 'link') // Nobody wants an address spelled out
    .replace(/\*\*(.*?)\*\*/g, '$1')
    .replace(/[#*_~>]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

function isAbbreviationOrListPrefix(prefix) {
  const trimmed = prefix.trimEnd();
  if (!trimmed.endsWith('.')) return false;
  // Numbered list marker like "1." or "12."
  if (/(?:^|\n)\s*\d+\.$/.test(trimmed)) return true;
  // Single-letter initial like "A." or "J."
  if (/(?:^|\s)[A-Za-z]\.$/.test(trimmed)) return true;
  // Known abbreviation like "Dr.", "Mr.", "e.g.", "U.S."
  const tokenMatch = trimmed.match(/([A-Za-z.]+)\.$/);
  if (!tokenMatch) return false;
  const word = tokenMatch[1].toLowerCase();
  return ABBREVIATIONS.has(word);
}

/**
 * Find the earliest clean sentence/paragraph split index inside `text`,
 * or -1 if no ready boundary exists yet.
 */
function findBoundary(text, minChars, maxChars) {
  // 1. Check paragraph breaks, CJK sentence-enders (which do not require spaces),
  //    and Latin sentence-ending punctuation followed by whitespace.
  const boundaryRe =
    /(\n\s*\n)|([。！？]+['"”’）\]」』]*)|([.!?…]+['")\]”’]*)(?=\s)/g;
  let match;
  while ((match = boundaryRe.exec(text)) !== null) {
    const isParagraph = Boolean(match[1]);
    const latinPunct = match[3] || '';
    const endIdx = match.index + match[0].length;
    const candidate = text.slice(0, endIdx);

    if (!isParagraph && latinPunct.startsWith('.') && latinPunct.length === 1) {
      if (isAbbreviationOrListPrefix(candidate)) {
        continue;
      }
    }

    const spoken = sanitizeSpeechText(candidate);
    if (!spoken) continue;
    if (isParagraph || spoken.length >= minChars) {
      return endIdx;
    }
  }

  // 2. If text grew past maxChars without punctuation, split cleanly at a clause or word break.
  if (text.length >= maxChars) {
    const windowText = text.slice(0, maxChars);
    const clauseIdx = Math.max(
      windowText.lastIndexOf(', '),
      windowText.lastIndexOf('; '),
      windowText.lastIndexOf(': '),
      windowText.lastIndexOf(' — '),
      windowText.lastIndexOf(' - '),
    );
    if (clauseIdx >= minChars) {
      return clauseIdx + 2;
    }
    const spaceIdx = windowText.lastIndexOf(' ');
    if (spaceIdx >= minChars) {
      return spaceIdx + 1;
    }
    return maxChars;
  }

  return -1;
}

/**
 * Incrementally split streamed LLM deltas into speakable sentences while
 * skipping fenced code block bodies cleanly.
 */
export function createSentenceStreamSplitter({ minChars = 18, maxChars = 260 } = {}) {
  let buffer = '';
  let inCodeFence = false;
  let fenceTail = '';

  const drainProse = (out) => {
    while (buffer.length > 0) {
      const splitAt = findBoundary(buffer, minChars, maxChars);
      if (splitAt <= 0) break;
      const piece = sanitizeSpeechText(buffer.slice(0, splitAt));
      buffer = buffer.slice(splitAt).replace(/^[ \t]+/, '');
      if (piece) out.push(piece);
    }
  };

  const feed = (delta) => {
    if (!delta || typeof delta !== 'string') return [];
    const emitted = [];
    let chunk = delta;

    while (chunk.length > 0) {
      if (inCodeFence) {
        const combined = fenceTail + chunk;
        const closeIdx = combined.indexOf('```');
        if (closeIdx === -1) {
          // Keep only the trailing 2 chars in case ``` is split across deltas.
          fenceTail = combined.slice(-2);
          return emitted;
        }
        inCodeFence = false;
        fenceTail = '';
        chunk = combined.slice(closeIdx + 3);
        continue;
      }

      buffer += chunk;
      chunk = '';

      const fenceIdx = buffer.indexOf('```');
      if (fenceIdx !== -1) {
        const before = sanitizeSpeechText(buffer.slice(0, fenceIdx));
        const afterFence = buffer.slice(fenceIdx + 3);
        buffer = '';
        if (before) emitted.push(before);
        inCodeFence = true;
        fenceTail = '';
        chunk = afterFence;
        continue;
      }

      // Hold back trailing backticks (up to 2) so a split opening ``` fence is not spoken early.
      let held = '';
      if (buffer.endsWith('``')) {
        held = '``';
        buffer = buffer.slice(0, -2);
      } else if (buffer.endsWith('`')) {
        held = '`';
        buffer = buffer.slice(0, -1);
      }

      drainProse(emitted);
      buffer += held;
    }

    return emitted;
  };

  const flush = () => {
    const emitted = [];
    if (inCodeFence) {
      inCodeFence = false;
      fenceTail = '';
    }
    const remaining = sanitizeSpeechText(buffer);
    buffer = '';
    if (remaining) emitted.push(remaining);
    return emitted;
  };

  return { feed, flush };
}

/**
 * Sequential speech queue with single-item look-ahead prefetching and
 * generation-scoped instant cancellation (for barge-in and Stop Audio).
 */
export function createSpeechQueue({
  speakSegment,
  prepareSegment = null,
  onStateChange = null,
  onError = null,
}) {
  let generation = 0;
  let running = false;
  let queue = [];
  let activeController = null;
  let prefetchState = null;

  const setRunning = (next) => {
    if (running === next) return;
    running = next;
    onStateChange?.(running);
  };

  const startPrefetch = (entry, gen) => {
    if (!prepareSegment || !entry) return null;
    const controller = new AbortController();
    const promise = Promise.resolve()
      .then(() => prepareSegment(entry.text, controller.signal))
      .catch((err) => {
        if (err?.name === 'AbortError' || generation !== gen) return null;
        return { __prefetchError: err };
      });
    return { entry, controller, promise };
  };

  const drain = async (gen) => {
    try {
      while (generation === gen && queue.length > 0) {
        const entry = queue.shift();
        let prepared = null;

        if (prepareSegment) {
          const pf =
            prefetchState && prefetchState.entry === entry
              ? prefetchState
              : startPrefetch(entry, gen);
          if (prefetchState === pf) {
            prefetchState = null;
          }
          activeController = pf.controller;
          // Kick off single-item look-ahead prefetch for the next queued sentence.
          if (!prefetchState && queue.length > 0) {
            prefetchState = startPrefetch(queue[0], gen);
          }
          const result = await pf.promise;
          if (generation !== gen) return;
          if (result && result.__prefetchError) {
            onError?.(result.__prefetchError, entry.text);
            continue;
          }
          prepared = result;
        } else {
          activeController = new AbortController();
        }

        if (generation !== gen) return;
        try {
          await speakSegment(entry.text, prepared, activeController?.signal);
        } catch (err) {
          if (err?.name === 'AbortError' || generation !== gen) return;
          onError?.(err, entry.text);
        }
        activeController = null;
      }
    } finally {
      if (generation === gen) {
        activeController = null;
        if (prefetchState) {
          prefetchState.controller.abort();
          prefetchState = null;
        }
        setRunning(false);
      }
    }
  };

  const enqueue = (text) => {
    const cleaned = sanitizeSpeechText(text);
    if (!cleaned) return false;
    const entry = { text: cleaned };
    queue.push(entry);

    if (!running) {
      const gen = generation;
      setRunning(true);
      void drain(gen);
    } else if (!prefetchState && prepareSegment && queue.length === 1) {
      prefetchState = startPrefetch(queue[0], generation);
    }
    return true;
  };

  const cancel = () => {
    generation += 1;
    queue = [];
    if (activeController) {
      activeController.abort();
      activeController = null;
    }
    if (prefetchState) {
      prefetchState.controller.abort();
      prefetchState = null;
    }
    setRunning(false);
  };

  const isActive = () => running;

  return { enqueue, cancel, isActive };
}

/**
 * Evaluate one microphone RMS sample for voice barge-in while the AI is active.
 *
 * Needs `holdMs` above `threshold` in total. Speech dips between syllables, so gaps of up
 * to `graceMs` keep the count going, while a lone click or cough never adds up.
 */
export function evaluateBargeIn({
  rms,
  now,
  state = IDLE_BARGE_IN_STATE,
  threshold = BARGE_IN_VOLUME_THRESHOLD,
  holdMs = BARGE_IN_HOLD_MS,
  graceMs = BARGE_IN_GRACE_MS,
}) {
  if (typeof rms !== 'number' || !Number.isFinite(rms) || rms < threshold) {
    const inGap = state.lastAboveAt !== null && now - state.lastAboveAt <= graceMs;
    return {
      triggered: false,
      state: inGap ? { ...state, lastAt: now } : { ...IDLE_BARGE_IN_STATE, lastAt: now },
    };
  }

  // Capped, so one loud sample after a stalled frame does not count as a long sound.
  const elapsed = state.lastAt === null ? 0 : Math.min(100, Math.max(0, now - state.lastAt));
  const loudMs = state.loudMs + elapsed;
  if (loudMs >= holdMs) return { triggered: true, state: IDLE_BARGE_IN_STATE };
  return { triggered: false, state: { loudMs, lastAboveAt: now, lastAt: now } };
}

/** The value that the given share of `values` stays below: 0.5 is the middle one. */
function quantile(values, share) {
  return [...values].sort((a, b) => a - b)[Math.floor(values.length * share)];
}

/**
 * Learn how loud the companion's own voice is in the microphone.
 *
 * Browser speech often bypasses the microphone's echo cancellation, so any fixed threshold
 * either misses a normal voice or lets the companion interrupt itself. `update` returns the
 * loudness that a person has to exceed at this moment.
 */
export function createEchoTracker({ minLevel = BARGE_IN_VOLUME_THRESHOLD } = {}) {
  let peaks = [];
  let echoLevel = null;
  let heard = false;
  let peak = 0;
  let peakStartedAt = null;
  let lastAudibleAt = null;

  const thresholdAt = (now) => {
    if (lastAudibleAt === null || now - lastAudibleAt > ECHO_TAIL_MS) return minLevel;
    // Until it has been heard for a moment, a person cannot be told apart from it.
    if (echoLevel === null) return Infinity;
    return Math.max(minLevel, echoLevel * ECHO_MARGIN);
  };

  const update = ({ rms, now, audible }) => {
    if (!audible) {
      peak = 0;
      peakStartedAt = null;
      return thresholdAt(now);
    }

    lastAudibleAt = now;
    const threshold = thresholdAt(now);
    // Capped, so someone talking over the companion barely raises the bar for themselves.
    if (Number.isFinite(rms)) peak = Math.max(peak, Math.min(rms, threshold));
    if (peakStartedAt === null) {
      peakStartedAt = now;
    } else if (now - peakStartedAt >= ECHO_PEAK_MS) {
      peaks = [...peaks, peak].slice(-ECHO_PEAKS_KEPT);
      if (peaks.length >= ECHO_PEAKS_NEEDED) {
        // The middle value: words spoken over the companion are too few to shift it.
        heard = quantile(peaks, 0.5) >= ECHO_HEARD_LEVEL;
        // Nearly the loudest: one stray knock should not set the level for 3 seconds.
        const loudest = quantile(peaks.slice(-ECHO_PEAKS_RECENT), 0.9);
        // On headphones, a loud sound this early is a person talking over the first words.
        // Taking it for the companion would shut them out for the rest of the reply.
        const isEarly = peaks.length < ECHO_PEAKS_KEPT;
        echoLevel = isEarly && !heard ? Math.min(loudest, minLevel) : loudest;
      }
      peak = 0;
      peakStartedAt = now;
    }
    return threshold;
  };

  /** Whether the companion is loud enough to end up in a recording (false on headphones). */
  const isHeard = () => heard;

  return { update, isHeard };
}

function toWords(text) {
  return (text || '')
    .split(/\s+/)
    .map((raw) => ({ raw, word: raw.toLowerCase().replace(/[^\p{L}\p{N}]/gu, '') }))
    .filter(({ word }) => word);
}

/** Whether a word that differs from the reply is still the reply, misheard or cut off. */
function isMisheard([heard, ...heardNext], [spoken, ...spokenNext]) {
  if (heardNext.length === 0) {
    // Speech stops in the middle of a word. Two letters could just as well be a real "no".
    return heard.word.length >= 3 && spoken.word.startsWith(heard.word);
  }
  // Otherwise the reply has to carry on normally right after it.
  return heardNext.slice(0, 2).every(({ word }, k) => word === spokenNext[k]?.word);
}

/**
 * Remove the companion's own words from the start of an interrupting recording.
 *
 * The recording begins a moment before the person speaks, so over loudspeakers it can open
 * with the reply it cut off. Returns '' when nothing else was said, which also keeps the
 * companion from answering itself.
 */
export function removeCompanionEcho(transcript, reply) {
  const heard = toWords(transcript);
  const spoken = toWords(sanitizeSpeechText(reply));

  let echoEnd = 0;
  // The recording may start in the middle of a word, so up to two words may not match.
  for (let skip = 0; skip <= 2; skip += 1) {
    for (let from = 0; from < spoken.length; from += 1) {
      let matched = 0;
      let i = skip;
      let j = from;
      while (i < heard.length && j < spoken.length) {
        if (heard[i].word === spoken[j].word) matched += 1;
        else if (matched === 0 || !isMisheard(heard.slice(i), spoken.slice(j))) break;
        i += 1;
        j += 1;
      }
      if (matched >= ECHO_MIN_WORDS) echoEnd = Math.max(echoEnd, i);
    }
  }
  if (echoEnd === 0) return (transcript || '').trim();
  return heard.slice(echoEnd).map(({ raw }) => raw).join(' ');
}

/**
 * Notice when a browser voice has silently died.
 *
 * Speech engines sometimes drop a sentence, or finish it, without firing an event, which
 * would leave the companion "speaking" for good. Poll `isStalled` until it returns true.
 */
export function createSpeechWatchdog(text, { rate = 1, now = 0 } = {}) {
  const slowChars = (text.match(/[\p{N}\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]/gu) || []).length;
  const spokenMs =
    (slowChars * SPEECH_MS_PER_SLOW_CHAR + (text.length - slowChars) * SPEECH_MS_PER_CHAR) /
    Math.max(0.5, rate || 1);
  let startedAt = null;
  let idleSince = now;
  let sawBusy = false;

  return {
    markStarted(at) {
      startedAt = startedAt ?? at;
    },
    isStalled(at, engineBusy) {
      if (engineBusy) {
        sawBusy = true;
        idleSince = null;
      } else {
        idleSince = idleSince ?? at;
      }
      const idleMs = idleSince === null ? 0 : at - idleSince;
      if (startedAt === null) {
        return idleMs >= SPEECH_DROPPED_MS || at - now >= SPEECH_STUCK_MS;
      }
      // Some engines never report being busy; their silence says nothing about the end.
      return (sawBusy && idleMs >= SPEECH_LOST_END_MS) || at - startedAt >= spokenMs + SPEECH_SPARE_MS;
    },
  };
}
