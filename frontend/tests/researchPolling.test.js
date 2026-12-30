import assert from 'node:assert/strict';
import test from 'node:test';

import { createSequentialPoller, mergeResearchPage } from '../src/utils/researchPolling.js';

function createFakeTimers() {
  let nextId = 1;
  const pending = new Map();
  return {
    pending,
    setTimer(fn, ms) {
      const id = nextId++;
      pending.set(id, { fn, ms });
      return id;
    },
    clearTimer(id) {
      pending.delete(id);
    },
    fireNext() {
      const first = pending.entries().next().value;
      if (!first) return false;
      const [id, entry] = first;
      pending.delete(id);
      entry.fn();
      return true;
    },
  };
}

test('sequential poller waits for slow requests before scheduling the next poll', async () => {
  const timers = createFakeTimers();
  let inFlight = 0;
  let maxConcurrent = 0;
  const resolvers = [];

  const poller = createSequentialPoller({
    intervalMs: 3000,
    setTimer: timers.setTimer,
    clearTimer: timers.clearTimer,
    run: () => new Promise((resolve) => {
      inFlight += 1;
      maxConcurrent = Math.max(maxConcurrent, inFlight);
      resolvers.push(() => {
        inFlight -= 1;
        resolve();
      });
    }),
  });

  poller.start({ immediate: false });
  assert.equal(timers.pending.size, 1);

  timers.fireNext();
  assert.equal(inFlight, 1);
  assert.equal(timers.pending.size, 0, 'next timer must not exist while request is in flight');

  // Even a visibility wake-up cannot overlap an active poll.
  poller.notifyVisible();
  assert.equal(inFlight, 1);
  assert.equal(maxConcurrent, 1);

  resolvers.shift()();
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(inFlight, 0);
  assert.equal(timers.pending.size, 1, 'next timer is scheduled only after settlement');

  timers.fireNext();
  assert.equal(inFlight, 1);
  assert.equal(maxConcurrent, 1);

  poller.stop();
});

test('sequential poller pauses while hidden and resumes immediately on visibility', async () => {
  const timers = createFakeTimers();
  let hidden = true;
  let calls = 0;

  const poller = createSequentialPoller({
    intervalMs: 3000,
    isHidden: () => hidden,
    setTimer: timers.setTimer,
    clearTimer: timers.clearTimer,
    run: async () => { calls += 1; },
  });

  poller.start({ immediate: false });
  assert.equal(timers.pending.size, 0, 'no timer scheduled while hidden');

  poller.notifyVisible();
  assert.equal(calls, 0);

  hidden = false;
  poller.notifyVisible();
  assert.equal(calls, 1);
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(timers.pending.size, 1);

  poller.stop();
});

test('sequential poller aborts in-flight requests on stop and never reschedules', async () => {
  const timers = createFakeTimers();
  let observedSignal = null;
  let finish = null;

  const poller = createSequentialPoller({
    intervalMs: 3000,
    setTimer: timers.setTimer,
    clearTimer: timers.clearTimer,
    run: (signal) => new Promise((resolve) => {
      observedSignal = signal;
      finish = resolve;
    }),
  });

  poller.start({ immediate: true });
  assert.equal(observedSignal.aborted, false);

  poller.stop();
  assert.equal(observedSignal.aborted, true);

  finish();
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(timers.pending.size, 0);
});

test('mergeResearchPage deduplicates appended pages and preserves expanded history on refresh', () => {
  const page1 = [{ job_id: 'a', status: 'running' }, { job_id: 'b', status: 'completed' }];
  const page2 = [{ job_id: 'b', status: 'completed' }, { job_id: 'c', status: 'completed' }];

  const expanded = mergeResearchPage(page1, page2, { mode: 'append', pageSize: 2 });
  assert.deepEqual(expanded.map((j) => j.job_id), ['a', 'b', 'c']);

  const updatedPage1 = [{ job_id: 'a', status: 'completed' }, { job_id: 'b', status: 'completed' }];
  const refreshed = mergeResearchPage(expanded, updatedPage1, {
    mode: 'refresh',
    pageSize: 2,
    preserveOlder: true,
  });
  assert.deepEqual(refreshed, [
    { job_id: 'a', status: 'completed' },
    { job_id: 'b', status: 'completed' },
    { job_id: 'c', status: 'completed' },
  ]);

  const unexpanded = mergeResearchPage(page1, updatedPage1, {
    mode: 'refresh',
    pageSize: 2,
    preserveOlder: false,
  });
  assert.deepEqual(unexpanded, updatedPage1);
});

test('mergeResearchPage preserves shifted page-boundary jobs when a new job is prepended', () => {
  const expanded = [
    { job_id: 'a', status: 'completed' },
    { job_id: 'b', status: 'completed' },
    { job_id: 'c', status: 'completed' },
  ];
  // New job 'z' pushed 'b' off page 1 (pageSize 2). 'b' must NOT be dropped!
  const newPage1 = [
    { job_id: 'z', status: 'queued' },
    { job_id: 'a', status: 'completed' },
  ];
  const merged = mergeResearchPage(expanded, newPage1, {
    mode: 'refresh',
    pageSize: 2,
    preserveOlder: true,
  });
  assert.deepEqual(
    merged.map((j) => j.job_id),
    ['z', 'a', 'b', 'c'],
  );

  // Deleting page-1 items until fewer than pageSize remain collapses tail cleanly.
  const shortPage = [{ job_id: 'z', status: 'completed' }];
  assert.deepEqual(
    mergeResearchPage(merged, shortPage, { mode: 'refresh', pageSize: 2, preserveOlder: true }),
    shortPage,
  );
});

test('sequential poller backs off on failures, recovers on success, and deduplicates visibility timers', async () => {
  const timers = createFakeTimers();
  let attempt = 0;
  const poller = createSequentialPoller({
    intervalMs: 3000,
    maxIntervalMs: 12000,
    setTimer: timers.setTimer,
    clearTimer: timers.clearTimer,
    run: () => {
      attempt += 1;
      if (attempt === 1) return Promise.resolve(false); // ResearchPanel caught-error signal
      if (attempt === 2) throw new Error('sync boom');
      if (attempt === 3) return Promise.reject(new Error('async boom'));
      return Promise.resolve(true);
    },
  });

  poller.start({ immediate: true });
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(timers.pending.size, 1);
  assert.equal([...timers.pending.values()][0].ms, 6000, 'resolving false doubles interval');

  timers.fireNext();
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(timers.pending.size, 1);
  assert.equal([...timers.pending.values()][0].ms, 12000, 'second failure caps at maxIntervalMs');

  timers.fireNext();
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(timers.pending.size, 1);
  assert.equal([...timers.pending.values()][0].ms, 12000, 'third failure stays capped at maxIntervalMs');

  // Visibility wake-up while a timer is already pending cancels the pending timer and runs once.
  poller.notifyVisible();
  assert.equal(timers.pending.size, 0);
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(timers.pending.size, 1);
  assert.equal([...timers.pending.values()][0].ms, 3000, 'success resets backoff interval');

  poller.stop();
});
