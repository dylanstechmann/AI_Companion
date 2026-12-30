import test from 'node:test';
import assert from 'node:assert/strict';

import {
  BARGE_IN_GRACE_MS,
  BARGE_IN_HOLD_MS,
  BARGE_IN_VOLUME_THRESHOLD,
  IDLE_BARGE_IN_STATE,
  createEchoTracker,
  createSentenceStreamSplitter,
  createSpeechQueue,
  createSpeechWatchdog,
  evaluateBargeIn,
  removeCompanionEcho,
  sanitizeSpeechText,
} from '../src/utils/speechStream.js';
import {
  playAudioBufferWithGuard,
  resumeAudioContextWithTimeout,
  runBrowserUtterance,
} from '../src/utils/audioPlayback.js';
import {
  loadVoiceSettings,
  normalizeCloudVoice,
  saveVoiceSetting,
} from '../src/utils/voiceSettings.js';

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

test('sanitizeSpeechText strips markdown syntax while keeping readable prose', () => {
  assert.equal(sanitizeSpeechText(''), '');
  assert.equal(sanitizeSpeechText(null), '');
  assert.equal(
    sanitizeSpeechText('Check **this bold** `code` and [a link](https://example.com) ![img](x.png)!'),
    'Check this bold code and a link !'
  );
  assert.equal(
    sanitizeSpeechText('Before\n```python\nprint(1)\n```\nAfter.'),
    'Before code block After.'
  );
});

test('sanitizeSpeechText does not spell out web addresses', () => {
  const clip = 'https://v3.fal.media/files/a_b/clip.mp4?x=1';
  assert.equal(sanitizeSpeechText(`Your clip is ready: ${clip}. Enjoy it!`), 'Your clip is ready: link. Enjoy it!');
  assert.equal(sanitizeSpeechText(`[Watch it](${clip}) or **${clip}** (${clip})`), 'Watch it or link (link)');
});

test('createSentenceStreamSplitter emits complete sentences incrementally across token chunks', () => {
  const splitter = createSentenceStreamSplitter({ minChars: 12, maxChars: 200 });
  const chunks = [
    'Hey there, it is ',
    'so good to see you! ',
    'What have you been ',
    'working on lately? ',
    'Tell me everything',
  ];

  const emitted = [];
  for (const chunk of chunks) {
    emitted.push(...splitter.feed(chunk));
  }
  assert.deepEqual(emitted, [
    'Hey there, it is so good to see you!',
    'What have you been working on lately?',
  ]);

  const flushed = splitter.flush();
  assert.deepEqual(flushed, ['Tell me everything']);
  assert.deepEqual(splitter.flush(), []);
});

test('createSentenceStreamSplitter avoids splitting on abbreviations, decimals, and numbered lists', () => {
  const splitter = createSentenceStreamSplitter({ minChars: 10, maxChars: 240 });
  const out = [
    ...splitter.feed('1. Dr. Smith measured 3.14 meters with Mr. Lee! '),
    ...splitter.flush(),
  ];

  assert.equal(out.length, 1);
  assert.equal(out[0], '1. Dr. Smith measured 3.14 meters with Mr. Lee!');
});

test('createSentenceStreamSplitter merges very short lead sentences and splits long run-ons at clauses', () => {
  const shortSplitter = createSentenceStreamSplitter({ minChars: 18, maxChars: 200 });
  const merged = [
    ...shortSplitter.feed('Hi! '),
    ...shortSplitter.feed('How has your evening been going so far? '),
    ...shortSplitter.flush(),
  ];
  assert.deepEqual(merged, ['Hi! How has your evening been going so far?']);

  const longSplitter = createSentenceStreamSplitter({ minChars: 18, maxChars: 80 });
  const longText =
    'We wandered down by the quiet waterfront as the sky turned deep violet, ' +
    'talking about old films and planning a road trip up the coast next spring';
  const parts = [...longSplitter.feed(longText), ...longSplitter.flush()];
  assert.ok(parts.length >= 2, `Expected long clause split, got: ${JSON.stringify(parts)}`);
  assert.ok(parts[0].length <= 85, `First chunk too long: ${parts[0].length}`);
});

test('createSentenceStreamSplitter skips fenced code blocks split across chunks', () => {
  const splitter = createSentenceStreamSplitter({ minChars: 10, maxChars: 200 });
  const out = [
    ...splitter.feed('Here is the snippet you asked for.\n``'),
    ...splitter.feed('`python\ndef hello():\n    return "secret"\n`'),
    ...splitter.feed('``\nLet me know if you want changes.'),
    ...splitter.flush(),
  ];
  assert.deepEqual(out, [
    'Here is the snippet you asked for.',
    'Let me know if you want changes.',
  ]);
});

test('createSpeechQueue plays sequentially and prefetches only one item ahead', async () => {
  const events = [];
  const playGates = [deferred(), deferred(), deferred()];
  let playIdx = 0;

  const activeStates = [];
  const queue = createSpeechQueue({
    prepareSegment: async (text) => {
      events.push(`prepare:${text}`);
      return `audio:${text}`;
    },
    speakSegment: async (_text, prepared) => {
      events.push(`play-start:${prepared}`);
      const gate = playGates[playIdx++];
      await gate.promise;
      events.push(`play-end:${prepared}`);
    },
    onStateChange: (active) => activeStates.push(active),
  });

  queue.enqueue('One.');
  queue.enqueue('Two.');
  queue.enqueue('Three.');

  // Let microtasks run so item 1 starts playing and item 2 starts prefetching (NOT item 3).
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(queue.isActive(), true);
  assert.ok(events.includes('prepare:One.'));
  assert.ok(events.includes('play-start:audio:One.'));
  assert.ok(events.includes('prepare:Two.'), 'Next item should prefetch while current plays');
  assert.ok(!events.includes('prepare:Three.'), 'Should cap look-ahead prefetch to 1 item');

  playGates[0].resolve();
  await new Promise((r) => setTimeout(r, 15));
  assert.ok(events.includes('play-start:audio:Two.'));
  assert.ok(events.includes('prepare:Three.'));

  playGates[1].resolve();
  await new Promise((r) => setTimeout(r, 15));
  assert.ok(events.includes('play-start:audio:Three.'));

  playGates[2].resolve();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(queue.isActive(), false);
  assert.deepEqual(activeStates, [true, false]);
});

test('createSpeechQueue cancel stops playback, aborts signals, and drops queued items', async () => {
  const played = [];
  const abortedLabels = [];
  const firstPlay = deferred();
  const secondPrepare = deferred();

  const queue = createSpeechQueue({
    prepareSegment: async (text, signal) => {
      signal?.addEventListener('abort', () => abortedLabels.push(`prepare:${text}`));
      if (text === 'Second.') return secondPrepare.promise;
      return text;
    },
    speakSegment: async (_text, prepared, signal) => {
      signal?.addEventListener('abort', () => abortedLabels.push(`speak:${prepared}`));
      played.push(prepared);
      if (prepared === 'First.') {
        await firstPlay.promise;
      }
    },
  });

  queue.enqueue('First.');
  queue.enqueue('Second.');
  queue.enqueue('Third.');

  await new Promise((r) => setTimeout(r, 15));
  assert.deepEqual(played, ['First.']);

  queue.cancel();
  assert.equal(queue.isActive(), false);
  assert.ok(abortedLabels.includes('speak:First.'), 'Active playback signal should abort');
  assert.ok(abortedLabels.includes('prepare:Second.'), 'Prefetched item signal should abort');

  // Resolve stale promises after cancel — nothing else may play.
  firstPlay.resolve();
  secondPrepare.resolve('Second.');
  await new Promise((r) => setTimeout(r, 15));
  assert.deepEqual(played, ['First.']);
});

const FRAME_MS = 1000 / 60;

/** Loudness of a talking voice: syllables of varying strength, with a pause between phrases. */
function voiceLevel(ms, peak, seed = 0) {
  if (ms % 2900 > 2400) return 0;
  const strength = 0.55 + 0.45 * Math.abs(Math.sin(Math.floor(ms / 220) * 12.9898 + seed));
  return peak * strength * Math.sqrt(Math.abs(Math.sin((Math.PI * ms) / 220)));
}

/**
 * Run the microphone loop until someone is heard talking over the reply.
 *
 * The person talks without stopping from `personFrom`, or says one word of `wordMs` every
 * two seconds. `at` is when (in ms) they were heard, `heard` whether the tracker says that
 * the companion can be heard in the microphone.
 */
function listen({ echo = 0, person = 0, personFrom = 0, wordMs = Infinity, seconds = 12, audible = true }) {
  const tracker = createEchoTracker();
  let state = IDLE_BARGE_IN_STATE;
  for (let now = 0; now < seconds * 1000; now += FRAME_MS) {
    const own = voiceLevel(now, echo);
    const since = wordMs === Infinity ? now - personFrom : (now - personFrom) % 2000;
    const other = now >= personFrom && since < wordMs ? voiceLevel(since, person, 2) : 0;
    const rms = Math.hypot(own, other);
    const threshold = tracker.update({ rms, now, audible });
    const result = evaluateBargeIn({ rms, now, state, threshold });
    if (result.triggered) return { at: now, heard: tracker.isHeard() };
    state = result.state;
  }
  return { at: null, heard: tracker.isHeard() };
}

const firstInterruption = (setup) => listen(setup).at;

test('evaluateBargeIn adds up loud syllables, forgives short dips, and ignores clicks', () => {
  const loud = BARGE_IN_VOLUME_THRESHOLD + 5;
  const run = (samples, stepMs = 20) => {
    let state = IDLE_BARGE_IN_STATE;
    for (let i = 0; i < samples.length; i += 1) {
      const result = evaluateBargeIn({ rms: samples[i], now: 1000 + i * stepMs, state });
      if (result.triggered) return i * stepMs;
      state = result.state;
    }
    return null;
  };
  const syllable = Array(5).fill(loud); // 100 ms
  const dip = Array(8).fill(1); // 160 ms, well inside the grace period
  const pause = Array(Math.ceil(BARGE_IN_GRACE_MS / 20) + 2).fill(1);

  assert.ok(run([1, ...Array(20).fill(loud)]) <= BARGE_IN_HOLD_MS + 40, 'one steady sound');
  assert.notEqual(run([1, ...syllable, ...dip, ...syllable, ...dip, ...syllable]), null, 'speech');
  assert.equal(run([1, ...syllable, ...pause, ...syllable, ...pause, ...syllable]), null, 'clicks');
  assert.equal(run(Array(100).fill(BARGE_IN_VOLUME_THRESHOLD - 1)), null, 'too quiet');
  assert.equal(run(Array(100).fill(NaN)), null, 'broken reading');

  // After a frame that took two seconds, one loud reading is still only one reading.
  const stalled = evaluateBargeIn({ rms: loud, now: 3000, state: { loudMs: 0, lastAboveAt: null, lastAt: 1000 } });
  assert.equal(stalled.triggered, false);
});

test('the companion does not interrupt itself, however loud its echo is', () => {
  for (const echo of [3, 6, 12, 24, 40]) {
    assert.equal(firstInterruption({ echo, seconds: 60 }), null, `echo at ${echo}`);
  }
});

test('a normal voice gets through on headphones and over a quieter echo', () => {
  // 10 is about -22 dBFS, an ordinary speaking level that the old fixed threshold of 14 missed.
  for (const setup of [
    { echo: 0, person: 10 },
    { echo: 2, person: 10 },
    { echo: 4, person: 14 },
    { echo: 0, person: 10, audible: false },
  ]) {
    const at = firstInterruption({ ...setup, personFrom: 4000 });
    assert.ok(at !== null && at >= 4000 && at <= 5500, `${JSON.stringify(setup)} heard at ${at}`);
  }
});

test('talking over the very first words on headphones works by the second try', () => {
  // Nobody knows yet how loud the companion is, so the first "wait" can be missed. Taking it
  // for the companion's own voice used to shut out every later one as well.
  for (const personFrom of [300, 600, 900]) {
    const at = firstInterruption({ person: 14, personFrom, wordMs: 600 });
    assert.ok(at !== null && at <= personFrom + 2600, `"wait" from ${personFrom} heard at ${at}`);
  }
});

test('a person on headphones is not mistaken for the companion', () => {
  for (const personFrom of [1500, 3000, 6000]) {
    assert.equal(listen({ person: 14, personFrom }).heard, false, `headphones, ${personFrom}`);
    assert.equal(listen({ echo: 4, person: 20, personFrom }).heard, true, `speakers, ${personFrom}`);
  }
});

test('createEchoTracker listens first, covers the room echo, and knows about headphones', () => {
  const run = (peak) => {
    const tracker = createEchoTracker();
    let now = 0;
    assert.equal(tracker.update({ rms: 0, now, audible: false }), BARGE_IN_VOLUME_THRESHOLD);
    assert.equal(tracker.update({ rms: peak, now, audible: true }), Infinity, 'still learning');
    for (; now < 3000; now += FRAME_MS) tracker.update({ rms: voiceLevel(now, peak), now, audible: true });
    return { tracker, now };
  };

  const speakers = run(12);
  assert.equal(speakers.tracker.isHeard(), true);
  const justAfter = speakers.tracker.update({ rms: 0, now: speakers.now + 100, audible: false });
  assert.ok(justAfter > 12, 'the end of a sentence still echoes for a moment');
  const later = speakers.tracker.update({ rms: 0, now: speakers.now + 1000, audible: false });
  assert.equal(later, BARGE_IN_VOLUME_THRESHOLD);

  const headphones = run(0.5);
  assert.equal(headphones.tracker.isHeard(), false);
  assert.equal(
    headphones.tracker.update({ rms: 0, now: headphones.now, audible: true }),
    BARGE_IN_VOLUME_THRESHOLD,
  );
});

test('removeCompanionEcho keeps only what the person said', () => {
  const reply = 'Rain is **nice**, and that is why I think you should definitely bring a coat.';
  const cases = [
    ['and that is why I think you should wait, stop. I have a question', 'wait, stop. I have a question'],
    ['ink you should definitely bring a coat', ''], // starts in the middle of a word
    ['I think you should definately bring a coat', ''], // misheard
    ['why I think you should defin', ''], // cut off in the middle of a word
    ['why I think you should no', 'no'], // a real answer, not a fragment
    ['Stop.', 'Stop.'],
    ['is it nice there?', 'is it nice there?'],
    ['Let us talk about something else', 'Let us talk about something else'],
    ['', ''],
  ];
  for (const [heard, own] of cases) assert.equal(removeCompanionEcho(heard, reply), own, heard);
  assert.equal(removeCompanionEcho('hello there my friend', ''), 'hello there my friend');
});

test('createSpeechWatchdog gives up on dropped speech but not on slow speech', () => {
  const poll = (watchdog, busyAt, { startAt = null, until = 200000 } = {}) => {
    for (let now = 500; now <= until; now += 500) {
      if (startAt !== null && now >= startAt) watchdog.markStarted(startAt);
      if (watchdog.isStalled(now, busyAt(now))) return now;
    }
    return null;
  };
  const text = 'A sentence of ordinary length for a reply.';

  assert.equal(poll(createSpeechWatchdog(text), () => false), 2500, 'dropped at once');
  assert.equal(poll(createSpeechWatchdog(text), () => true), 10000, 'stuck before starting');
  assert.equal(
    poll(createSpeechWatchdog(text), (now) => now < 5000, { startAt: 4000 }),
    6000,
    'a slow start is fine, and an end that was never reported is noticed',
  );
  assert.equal(
    poll(createSpeechWatchdog(text), () => false, { startAt: 500, until: 9000 }),
    null,
    'an engine that never says it is busy is not cut off',
  );

  // About five characters a second is normal for CJK, and half speed doubles that.
  const cjk = '今日はとてもいい天気ですね'.repeat(10);
  const spokenMs = (cjk.length / 5) * 2 * 1000;
  const gaveUpAt = poll(createSpeechWatchdog(cjk, { rate: 0.5 }), () => true, { startAt: 500 });
  assert.ok(gaveUpAt > spokenMs, `${gaveUpAt} must leave room for ${spokenMs}`);
});

test('createSentenceStreamSplitter splits CJK sentences without spaces while preserving Latin decimals', () => {
  const splitter = createSentenceStreamSplitter({ minChars: 4, maxChars: 200 });
  const out = [
    ...splitter.feed('こんにちは。今日はいい天気ですね！Version 2.5 is ready. '),
    ...splitter.flush(),
  ];
  assert.deepEqual(out, [
    'こんにちは。',
    '今日はいい天気ですね！',
    'Version 2.5 is ready.',
  ]);
});

test('createSpeechQueue does not duplicate prepareSegment when a second item arrives mid-prepare', async () => {
  const prepareCounts = new Map();
  const played = [];
  const firstPrepare = deferred();
  const secondPrepare = deferred();

  const queue = createSpeechQueue({
    prepareSegment: async (text) => {
      prepareCounts.set(text, (prepareCounts.get(text) || 0) + 1);
      if (text === 'First.') return firstPrepare.promise;
      if (text === 'Second.') return secondPrepare.promise;
      return `audio:${text}`;
    },
    speakSegment: async (_text, prepared) => {
      played.push(prepared);
    },
  });

  queue.enqueue('First.');
  await new Promise((r) => setTimeout(r, 10));
  // Enqueue second item while First is still awaiting prepareSegment
  queue.enqueue('Second.');
  await new Promise((r) => setTimeout(r, 10));

  firstPrepare.resolve('audio:First.');
  secondPrepare.resolve('audio:Second.');
  await new Promise((r) => setTimeout(r, 20));

  assert.equal(prepareCounts.get('First.'), 1);
  assert.equal(
    prepareCounts.get('Second.'),
    1,
    'Second item must be prepared exactly once (no duplicate Cloud TTS billing)'
  );
  assert.deepEqual(played, ['audio:First.', 'audio:Second.']);
});

test('createSpeechQueue recovers from prepare/speak errors and works cleanly after cancel', async () => {
  const errors = [];
  const played = [];

  const queue = createSpeechQueue({
    prepareSegment: async (text) => {
      if (text === 'Broken.') throw new Error('network failed');
      return `ready:${text}`;
    },
    speakSegment: async (_text, prepared) => {
      played.push(prepared);
    },
    onError: (err, text) => errors.push(`${text}:${err.message}`),
  });

  queue.enqueue('Broken.');
  queue.enqueue('Recovered.');
  await new Promise((r) => setTimeout(r, 20));

  assert.deepEqual(errors, ['Broken.:network failed']);
  assert.deepEqual(played, ['ready:Recovered.']);
  assert.equal(queue.isActive(), false);

  // Cancel and enqueue again to confirm queue is reusable cleanly
  queue.cancel();
  queue.enqueue('Fresh.');
  await new Promise((r) => setTimeout(r, 20));
  assert.deepEqual(played, ['ready:Recovered.', 'ready:Fresh.']);
});

test('voiceSettings defaults streamCloud to false and migrates legacy browser voiceURI out of tts_voice', () => {
  const store = new Map([
    ['tts_mode', 'cloud'],
    ['tts_voice', 'Google US English'],
    ['tts_voiceURI', 'Google US English'],
  ]);
  const storage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
  };

  const loaded = loadVoiceSettings({ storage });
  assert.equal(loaded.streamCloud, false, 'cloud streaming must default to OFF');
  assert.equal(loaded.streamBrowser, true);
  assert.equal(loaded.bargeIn, true);
  assert.equal(loaded.voice, 'alloy', 'legacy browser voiceURI must be migrated to alloy');
  assert.equal(store.get('tts_voice'), 'alloy', 'migrated cloud voice must be persisted');

  assert.equal(
    normalizeCloudVoice('com.apple.voice.compact.en-US.Samantha', '', [{ voiceURI: 'com.apple.voice.compact.en-US.Samantha' }]),
    'alloy',
  );
  assert.equal(normalizeCloudVoice('NOVA', 'Google US English'), 'nova');

  let dispatched = null;
  saveVoiceSetting('tts_voice', 'shimmer', {
    storage,
    eventTarget: { dispatchEvent: (ev) => { dispatched = ev; } },
  });
  assert.equal(store.get('tts_voice'), 'shimmer');
  assert.equal(dispatched?.detail?.value, 'shimmer');
});

test('resumeAudioContextWithTimeout resolves false cleanly when browser blocks suspended AudioContext', async () => {
  const hungCtx = {
    state: 'suspended',
    resume: () => new Promise(() => {}), // Never resolves when user activation expired
  };
  let timerCb = null;
  const ok = await resumeAudioContextWithTimeout(hungCtx, {
    timeoutMs: 50,
    setTimer: (fn) => {
      timerCb = fn;
      queueMicrotask(() => timerCb());
      return 1;
    },
    clearTimer: () => {},
  });
  assert.equal(ok, false);

  const goodCtx = {
    state: 'suspended',
    async resume() {
      this.state = 'running';
    },
  };
  assert.equal(await resumeAudioContextWithTimeout(goodCtx), true);

  // iOS Safari 'interrupted' AudioContext resumes cleanly; 'closed' returns false
  const interruptedCtx = {
    state: 'interrupted',
    async resume() {
      this.state = 'running';
    },
  };
  assert.equal(await resumeAudioContextWithTimeout(interruptedCtx), true);
  assert.equal(await resumeAudioContextWithTimeout({ state: 'closed' }), false);
});

test('playAudioBufferWithGuard settles on end, pre-abort, AbortSignal, and duration watchdog', async () => {
  // 0. Pre-aborted signal never calls source.start()
  let preAbortedStarted = false;
  let preAbortedReason = null;
  const preAc = new AbortController();
  preAc.abort();
  const handle0 = playAudioBufferWithGuard({
    source: { start() { preAbortedStarted = true; }, stop() {}, onended: null },
    durationSeconds: 5,
    signal: preAc.signal,
    waitForEnd: true,
    onSettled: (r) => { preAbortedReason = r; },
  });
  assert.equal(await handle0.promise, 'aborted');
  assert.equal(preAbortedStarted, false);
  assert.equal(preAbortedReason, 'aborted');

  // 1. Normal onended completion clears timer and does not trigger timeout
  let timerCleared = false;
  let normalTimedOut = false;
  const normalSource = { start() {}, stop() {}, onended: null };
  const handleNormal = playAudioBufferWithGuard({
    source: normalSource,
    durationSeconds: 3,
    waitForEnd: true,
    setTimer: () => 42,
    clearTimer: (id) => { if (id === 42) timerCleared = true; },
    onTimeout: () => { normalTimedOut = true; },
  });
  normalSource.onended();
  assert.equal(await handleNormal.promise, 'ended');
  assert.equal(timerCleared, true);
  assert.equal(normalTimedOut, false);

  // 2. AbortSignal stops source and resolves promise
  let stopped = false;
  const abortSource = { start() {}, stop() { stopped = true; }, onended: null };
  const ac = new AbortController();
  const handle1 = playAudioBufferWithGuard({
    source: abortSource,
    durationSeconds: 10,
    signal: ac.signal,
    waitForEnd: true,
  });
  ac.abort();
  assert.equal(await handle1.promise, 'aborted');
  assert.equal(stopped, true);

  // 3. Duration watchdog settles hung playback even when waitForEnd is false, and stops the source
  let timedOut = false;
  let hungStopped = false;
  let scheduledMs = 0;
  let settledReason = null;
  const hungSource = { start() {}, stop() { hungStopped = true; }, onended: null };
  playAudioBufferWithGuard({
    source: hungSource,
    durationSeconds: 2,
    waitForEnd: false,
    slackMs: 3000,
    setTimer: (fn, ms) => {
      scheduledMs = ms;
      fn();
      return 1;
    },
    clearTimer: () => {},
    onTimeout: () => { timedOut = true; },
    onSettled: (reason) => { settledReason = reason; },
  });
  assert.equal(scheduledMs, 5000);
  assert.equal(timedOut, true);
  assert.equal(hungStopped, true);
  assert.equal(settledReason, 'timeout');
});

test('runBrowserUtterance retains utterance, cancels stuck engine on stall, clears timers on end, and invokes onSettled on abort', async () => {
  let retained = null;
  let cancelled = 0;
  let stallPayload = null;
  let nowMs = 0;
  let pollFn = null;
  let spokenUtterance = null;
  const fakeSynth = {
    speaking: false,
    pending: false,
    speak(u) { spokenUtterance = u; },
    cancel() {
      cancelled += 1;
      this.speaking = false;
      this.pending = false;
    },
  };

  // 1. Stall watchdog captures pre-cancel speaking/pending state and cancels engine
  fakeSynth.speaking = true;
  fakeSynth.pending = true;
  const handle = runBrowserUtterance({
    speechSynthesis: fakeSynth,
    createUtterance: (text) => ({ text }),
    text: 'Hello there.',
    waitForEnd: true,
    now: () => nowMs,
    setIntervalFn: (fn) => { pollFn = fn; return 1; },
    clearIntervalFn: () => { pollFn = null; },
    onRetainUtterance: (u) => { retained = u; },
    onReleaseUtterance: (u) => { if (retained === u) retained = null; },
    onStall: (info) => { stallPayload = info; },
  });

  assert.equal(retained, spokenUtterance, 'utterance must stay retained while speaking');
  spokenUtterance.onstart();
  nowMs = 20000;
  pollFn();
  assert.equal(await handle.promise, 'stalled');
  assert.deepEqual(stallPayload, { speaking: true, pending: true }, 'must capture pre-cancel flags');
  assert.equal(cancelled, 1, 'stuck speechSynthesis engine must be cancelled on stall');
  assert.equal(retained, null, 'utterance must be released after settlement');

  // 2. Normal onend completion clears interval without cancelling speechSynthesis
  let intervalCleared = false;
  let endedCalled = false;
  const handleEnd = runBrowserUtterance({
    speechSynthesis: fakeSynth,
    createUtterance: (text) => ({ text }),
    text: 'Finished cleanly.',
    waitForEnd: true,
    setIntervalFn: () => 99,
    clearIntervalFn: (id) => { if (id === 99) intervalCleared = true; },
    onEnd: () => { endedCalled = true; },
  });
  spokenUtterance.onend();
  assert.equal(await handleEnd.promise, 'ended');
  assert.equal(intervalCleared, true);
  assert.equal(endedCalled, true);
  assert.equal(cancelled, 1);

  // 3. AbortSignal immediately cancels, resolves, and fires onSettled('aborted')
  const ac = new AbortController();
  let abortSettledReason = null;
  const handle2 = runBrowserUtterance({
    speechSynthesis: fakeSynth,
    createUtterance: (text) => ({ text }),
    text: 'Second sentence.',
    signal: ac.signal,
    waitForEnd: true,
    setIntervalFn: () => 2,
    clearIntervalFn: () => {},
    onSettled: (reason) => { abortSettledReason = reason; },
  });
  ac.abort();
  assert.equal(await handle2.promise, 'aborted');
  assert.equal(abortSettledReason, 'aborted');
  assert.equal(cancelled, 2);

  // 4. Synchronous onerror inside speechSynthesis.speak() must not leak a poll interval
  let leakedInterval = false;
  const syncFailSynth = {
    speaking: false,
    pending: false,
    speak(u) { u.onerror({ error: 'synthesis-failed' }); },
    cancel() {},
  };
  const handleSync = runBrowserUtterance({
    speechSynthesis: syncFailSynth,
    createUtterance: (text) => ({ text }),
    text: 'Sync fail.',
    waitForEnd: true,
    setIntervalFn: () => { leakedInterval = true; return 123; },
    clearIntervalFn: () => {},
  });
  assert.equal(await handleSync.promise, 'error');
  assert.equal(leakedInterval, false, 'must not create poll interval if speak() settled synchronously');
});
