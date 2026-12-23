import fs from 'node:fs';
import path from 'node:path';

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

export function xSettingsFingerprint(settings) {
  if (!settings || typeof settings !== 'object') return null;
  const allowedIds = Array.isArray(settings.allowedIds) ? settings.allowedIds : [];
  const xTargetsByUser = {};
  for (const id of allowedIds) {
    const targets = settings.users?.[id]?.xTargets;
    if (targets && Object.keys(targets).length) xTargetsByUser[id] = targets;
  }
  return JSON.stringify({
    allowedIds,
    xTargets: xTargetsByUser,
    xRequests: settings.xRequests || {},
  });
}

/**
 * Watch settings.json via kernel inotify (fs.watch) and wake the scheduler only
 * when X-relevant fields (xRequests / xTargets / allowedIds) actually change.
 * Silently degrades to the 60s safety-net timer if fs.watch is unavailable or errors.
 */
export function watchSettingsWake({ file, readFingerprint, onWake, debounceMs = 80 }) {
  const dir = path.dirname(file);
  const base = path.basename(file);
  const safeRead = () => {
    try {
      return readFingerprint();
    } catch {
      return null;
    }
  };
  let lastFingerprint = safeRead();
  let timer = null;
  let watcher = null;
  let closed = false;

  const checkAndWake = () => {
    timer = null;
    if (closed) return;
    const next = safeRead();
    if (next !== null && next !== lastFingerprint) {
      lastFingerprint = next;
      onWake();
    }
  };

  try {
    watcher = fs.watch(dir, { persistent: false }, (_eventType, filename) => {
      if (closed) return;
      if (filename && String(filename) !== base) return;
      if (timer) clearTimeout(timer);
      timer = setTimeout(checkAndWake, debounceMs);
      if (typeof timer.unref === 'function') timer.unref();
    });
    watcher.on('error', () => {
      try { watcher?.close(); } catch { /* ignore */ }
      watcher = null;
    });
  } catch {
    watcher = null;
  }

  return {
    sync() {
      const next = safeRead();
      if (next !== null) lastFingerprint = next;
    },
    close() {
      closed = true;
      if (timer) { clearTimeout(timer); timer = null; }
      try { watcher?.close(); } catch { /* ignore */ }
      watcher = null;
    },
  };
}

/**
 * Bounded sliding-window wake counter for hourly wakeup observability (Epic #24, T06 / #33).
 */
export class WakeCounter {
  constructor({ windowMs = 3_600_000, maxEntries = 4096 } = {}) {
    this.windowMs = windowMs;
    this.maxEntries = maxEntries;
    this.timestamps = [];
    this.total = 0;
    this.lastReason = 'startup';
  }

  record(reason = 'timer', now = Date.now()) {
    this.total++;
    this.lastReason = reason;
    this.timestamps.push(now);
    this._prune(now);
    if (this.timestamps.length > this.maxEntries) {
      this.timestamps.splice(0, this.timestamps.length - this.maxEntries);
    }
  }

  _prune(now) {
    const cutoff = now - this.windowMs;
    let drop = 0;
    while (drop < this.timestamps.length && this.timestamps[drop] < cutoff) drop++;
    if (drop > 0) this.timestamps.splice(0, drop);
  }

  snapshot(now = Date.now()) {
    this._prune(now);
    return {
      wakesLastHour: this.timestamps.length,
      totalWakes: this.total,
      lastWakeReason: this.lastReason,
    };
  }
}
