import fs from 'node:fs';
import { log } from '../shared/error-monitor.mjs';

const DEFAULT_RECONCILE_INTERVAL_MS = 30_000;
const MIN_RECONCILE_INTERVAL_MS = 1_000;
const MAX_RECONCILE_INTERVAL_MS = 300_000;
const DEFAULT_FALLBACK_POLL_MS = 1_000;
const DEFAULT_DEBOUNCE_MS = 50;

function safeWatchErrorCode(error) {
  if (typeof error?.code === 'string' && /^[A-Z0-9_]+$/.test(error.code)) return error.code;
  if (typeof error?.message === 'string' && /^[A-Z0-9_]+$/.test(error.message)) return error.message;
  return 'FS_WATCH_ERROR';
}

export function resolveEventWatchEnabled(env = process.env) {
  const raw = env.TELEGRAM_EVENT_WATCH ?? '1';
  if (!['0', '1'].includes(String(raw))) throw Error('TELEGRAM_INVALID_EVENT_WATCH');
  return String(raw) === '1';
}

export function resolveReconcileIntervalMs(env = process.env) {
  const raw = env.TELEGRAM_RECONCILE_INTERVAL_MS;
  if (raw === undefined || raw === '') return DEFAULT_RECONCILE_INTERVAL_MS;
  const parsed = Number(raw);
  if (!Number.isSafeInteger(parsed) || parsed < MIN_RECONCILE_INTERVAL_MS || parsed > MAX_RECONCILE_INTERVAL_MS) {
    throw Error('TELEGRAM_INVALID_RECONCILE_INTERVAL');
  }
  return parsed;
}

/**
 * Compute bounded wait time until the next scheduled retry timestamp.
 * Returns maxWaitMs when no finite future retry timestamp is provided.
 */
export function computeRetryWaitMs(nextRetryAt, { now = Date.now(), minWaitMs = DEFAULT_FALLBACK_POLL_MS, maxWaitMs = DEFAULT_RECONCILE_INTERVAL_MS } = {}) {
  if (!Number.isFinite(nextRetryAt) || nextRetryAt <= 0) return maxWaitMs;
  const delta = nextRetryAt - now;
  if (delta <= 0) return 0;
  return Math.max(minWaitMs, Math.min(maxWaitMs, Math.ceil(delta)));
}

/**
 * Directory wake source backed by fs.watch + periodic reconciliation (Epic #24, T13 / #40).
 *
 * - fs.watch acts strictly as a low-latency wake signal, never the sole delivery source.
 * - A periodic reconciliation timer guarantees eventual delivery even if fs.watch misses events.
 * - Any synchronous or asynchronous fs.watch error automatically closes the watcher and
 *   degrades to pure polling at fallbackPollMs.
 * - Monotonic epoch tracking prevents lost wakeups when files arrive mid-iteration.
 */
export class DirectoryWakeSource {
  constructor(dir, {
    channel = 'events',
    enabled = true,
    reconcileIntervalMs = DEFAULT_RECONCILE_INTERVAL_MS,
    fallbackPollMs = DEFAULT_FALLBACK_POLL_MS,
    debounceMs = DEFAULT_DEBOUNCE_MS,
    watchFn = fs.watch,
    mkdirFn = fs.mkdirSync,
    logFn = log,
    onWatchWake = null,
  } = {}) {
    this.dir = dir;
    this.channel = channel;
    this.enabled = Boolean(enabled);
    this.reconcileIntervalMs = reconcileIntervalMs;
    this.fallbackPollMs = fallbackPollMs;
    this.debounceMs = debounceMs;
    this.watchFn = watchFn;
    this.mkdirFn = mkdirFn;
    this.logFn = logFn;
    this.onWatchWake = onWatchWake;

    this.epoch = 0;
    this.degraded = false;
    this.closed = false;
    this.watching = false;
    this.watcher = null;
    this.debounceTimer = null;
    this.waiters = new Set();
    this.stats = {
      fsWakes: 0,
      notifyWakes: 0,
      reconcileWakes: 0,
      pollWakes: 0,
      watchErrors: 0,
    };

    if (this.enabled) this._startWatch();
  }

  _startWatch() {
    try {
      this.mkdirFn(this.dir, { recursive: true });
      const watcher = this.watchFn(this.dir, { persistent: false }, (_eventType, filename) => {
        this._onFsEvent(filename);
      });
      this.watcher = watcher;
      if (typeof watcher?.on === 'function') {
        watcher.on('error', error => this._degrade(error));
      }
      this.watching = true;
    } catch (error) {
      this._degrade(error);
    }
  }

  _onFsEvent(filename) {
    if (this.closed || this.degraded) return;
    if (filename !== null && filename !== undefined) {
      const name = String(filename);
      if (name.endsWith('.tmp')) return;
    }
    if (this.debounceMs <= 0) {
      this._fireFsWake();
      return;
    }
    // Fixed-window coalescing avoids starving wakeups under continuous writes.
    if (this.debounceTimer) return;
    this.debounceTimer = setTimeout(() => this._fireFsWake(), this.debounceMs);
  }

  _fireFsWake() {
    this.debounceTimer = null;
    if (this.closed || this.degraded) return;
    this.stats.fsWakes++;
    this.onWatchWake?.();
    this._wakeAll('fs');
  }

  _degrade(error) {
    if (this.degraded || this.closed) return;
    this.degraded = true;
    this.watching = false;
    this.stats.watchErrors++;
    if (this.debounceTimer) {
      clearTimeout(this.debounceTimer);
      this.debounceTimer = null;
    }
    const watcher = this.watcher;
    this.watcher = null;
    try { watcher?.close?.(); } catch { /* ignore */ }
    this.logFn('TELEGRAM_EVENT_WATCH_FALLBACK', {
      channel: this.channel,
      reason: safeWatchErrorCode(error),
    });
    this._wakeAll('watch_error');
  }

  _wakeAll(reason) {
    this.epoch++;
    if (!this.waiters.size) return;
    const pending = [...this.waiters];
    this.waiters.clear();
    for (const wake of pending) wake(reason);
  }

  notify(reason = 'notify') {
    if (this.closed) return;
    this.stats.notifyWakes++;
    this.onWatchWake?.();
    this._wakeAll(reason);
  }

  wait(sinceEpoch, { maxWaitMs = Infinity, signal } = {}) {
    if (this.closed || signal?.aborted) return Promise.resolve('stopped');
    if (this.epoch !== sinceEpoch) {
      return new Promise(resolve => setImmediate(() => resolve('wake')));
    }
    const polling = !this.enabled || this.degraded;
    const baseMs = polling ? this.fallbackPollMs : this.reconcileIntervalMs;
    const delayMs = Math.max(0, Math.min(baseMs, maxWaitMs));
    if (delayMs === 0) {
      return new Promise(resolve => setImmediate(() => resolve('immediate')));
    }
    return new Promise(resolve => {
      let settled = false;
      const finish = reason => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        this.waiters.delete(onWake);
        signal?.removeEventListener('abort', onAbort);
        resolve(reason);
      };
      const onWake = reason => finish(reason);
      const onAbort = () => finish('stopped');
      const timer = setTimeout(() => {
        if (polling) this.stats.pollWakes++;
        else this.stats.reconcileWakes++;
        finish(polling ? 'poll' : 'reconcile');
      }, delayMs);
      this.waiters.add(onWake);
      signal?.addEventListener('abort', onAbort, { once: true });
    });
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    this.watching = false;
    if (this.debounceTimer) {
      clearTimeout(this.debounceTimer);
      this.debounceTimer = null;
    }
    const watcher = this.watcher;
    this.watcher = null;
    try { watcher?.close?.(); } catch { /* ignore */ }
    this._wakeAll('closed');
  }
}
