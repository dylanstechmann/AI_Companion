/**
 * Non-overlapping sequential polling and page-merging helpers for Deep Research.
 * Kept DOM-free so timer ordering, visibility wake-up, and abort cleanup can be
 * tested deterministically in Node.
 */

/**
 * Schedule repeated `run(signal)` calls strictly one at a time: the next timer
 * starts only after the previous request settles, so a slow response can never
 * overlap the next poll.
 */
export function createSequentialPoller({
  run,
  intervalMs = 3000,
  maxIntervalMs = 30000,
  isHidden = () => false,
  setTimer = setTimeout,
  clearTimer = clearTimeout,
}) {
  let stopped = false;
  let inFlight = false;
  let timer = null;
  let controller = null;
  let failureStreak = 0;

  const cancelTimer = () => {
    if (timer !== null) {
      clearTimer(timer);
      timer = null;
    }
  };

  const nextDelayMs = () => {
    if (failureStreak <= 0) return intervalMs;
    return Math.min(maxIntervalMs, intervalMs * (2 ** Math.min(failureStreak, 4)));
  };

  const schedule = () => {
    if (stopped || inFlight || timer !== null || isHidden()) return;
    timer = setTimer(() => {
      timer = null;
      tick();
    }, nextDelayMs());
  };

  const tick = () => {
    if (stopped || inFlight) return;
    if (isHidden()) return;
    cancelTimer();
    inFlight = true;
    controller = new AbortController();
    const { signal } = controller;
    let pending;
    try {
      pending = Promise.resolve(run(signal));
    } catch (err) {
      pending = Promise.reject(err);
    }
    pending
      .then(
        (result) => {
          // Allow callers that catch errors internally to signal failure via `false`.
          failureStreak = result === false ? failureStreak + 1 : 0;
        },
        () => {
          // Callers surface errors inside `run`; back off while keeping the schedule alive.
          failureStreak += 1;
        },
      )
      .finally(() => {
        inFlight = false;
        controller = null;
        if (!stopped && !isHidden()) {
          schedule();
        }
      });
  };

  return {
    start({ immediate = false } = {}) {
      if (stopped) return;
      if (immediate) {
        tick();
      } else {
        schedule();
      }
    },
    notifyVisible() {
      if (stopped || isHidden() || inFlight) return;
      failureStreak = 0;
      tick();
    },
    stop() {
      stopped = true;
      cancelTimer();
      if (controller) {
        controller.abort();
        controller = null;
      }
    },
  };
}

/**
 * Merge a freshly fetched research page into the currently displayed list
 * without losing older pages the user already expanded or duplicating job IDs.
 */
export function mergeResearchPage(
  existingJobs,
  incomingJobs,
  { mode = 'refresh', pageSize = 25, preserveOlder = false } = {},
) {
  const prev = Array.isArray(existingJobs) ? existingJobs : [];
  const next = Array.isArray(incomingJobs) ? incomingJobs : [];

  if (mode === 'append') {
    const seen = new Set(prev.map((job) => job.job_id));
    return [...prev, ...next.filter((job) => !seen.has(job.job_id))];
  }

  if (!preserveOlder || prev.length <= pageSize) {
    return next;
  }

  if (next.length < pageSize) {
    return next;
  }

  const seen = new Set(next.map((job) => job.job_id));
  const prevIndexById = new Map(prev.map((job, idx) => [job.job_id, idx]));

  // Anchor the preserved older tail right after the last overlapping job in `next`,
  // so prepending a new job on page 1 never drops the item shifted past `pageSize`.
  let anchorIdx = -1;
  for (let i = next.length - 1; i >= 0; i -= 1) {
    const idx = prevIndexById.get(next[i].job_id);
    if (idx !== undefined) {
      anchorIdx = idx;
      break;
    }
  }

  const tailSource = anchorIdx >= 0 ? prev.slice(anchorIdx + 1) : prev;
  const tail = tailSource.filter((job) => !seen.has(job.job_id));
  return [...next, ...tail];
}
