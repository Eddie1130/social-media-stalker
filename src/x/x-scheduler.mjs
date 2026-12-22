/**
 * Event-driven wake scheduler for XWatcher (Epic #24, T06 / #33).
 *
 * Decouples local pending queue processing from fixed work-interval sleeps while
 * preserving platform poll intervals, rate limits, and archive-pressure backpressure.
 */

export function resolveEventDriven(env = process.env) {
  const raw = env.X_EVENT_DRIVEN ?? '0';
  if (!['0', '1'].includes(String(raw))) throw Error('X_INVALID_EVENT_DRIVEN');
  return String(raw) === '1';
}

export function computeNextWakeMs({
  now,
  hasReadyPending = false,
  dueTimestamps = [],
  minSleepMs = 100,
  maxSleepMs = 60000,
}) {
  if (hasReadyPending) return 0;
  let earliest = Infinity;
  for (let i = 0; i < dueTimestamps.length; i++) {
    const ts = dueTimestamps[i];
    if (Number.isFinite(ts) && ts > 0 && ts < earliest) {
      earliest = ts;
    }
  }
  if (!Number.isFinite(earliest)) return maxSleepMs;
  const delta = earliest - now;
  if (delta <= 0) return minSleepMs;
  return Math.max(minSleepMs, Math.min(maxSleepMs, Math.ceil(delta)));
}

export function waitInterruptible(ms, signal) {
  if (signal?.aborted) return Promise.resolve();
  if (ms <= 0) {
    return new Promise(resolve => setImmediate(resolve));
  }
  return new Promise(resolve => {
    const onAbort = () => {
      clearTimeout(timer);
      resolve();
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}
