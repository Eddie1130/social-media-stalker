import { openStateBackend } from '../shared/atomic-state-store.mjs';
import { prepareUploads } from './telegram-upload.mjs';
import { eligibilityFingerprint } from './telegram-delivery-broker.mjs';
import { snapshot as metricsSnapshot } from '../shared/performance-metrics.mjs';
import fs from 'node:fs';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import { pathToFileURL } from 'node:url';
import { PersonalDelivery } from './telegram-delivery.mjs';
import { ManualDelivery } from '../instagram/manual-delivery.mjs';
import { jobDirectory } from '../instagram/manual-jobs.mjs';
import { XDelivery } from '../x/x-delivery.mjs';
import { TikTokDelivery } from '../tiktok/tiktok-delivery.mjs';
import { describeUser } from './telegram-control.mjs';
import { eventDirectory } from './telegram-events.mjs';
import { TikTokEventDispatcher, resolveDispatcherMode } from './event-dispatcher.mjs';
import { DirectoryWakeSource, computeRetryWaitMs, resolveEventWatchEnabled, resolveReconcileIntervalMs } from './event-wake.mjs';
import { load, log } from '../shared/error-monitor.mjs';

function safeEventErrorCode(error) {
  if (typeof error?.code === 'string' && /^[A-Z0-9_]+$/.test(error.code)) return error.code;
  if (typeof error?.message === 'string' && /^[A-Z0-9_]+$/.test(error.message)) return error.message;
  return 'TELEGRAM_EVENT_INVALID';
}

export function ingestPersonalEvents(eventsDir, personal, { badEvents = new Map(), logFn = log, now = Date.now(), backoffMs = 60000 } = {}) {
  fs.mkdirSync(eventsDir, { recursive: true });
  const allNames = fs.readdirSync(eventsDir).filter(n => /^[a-f0-9]{64}\.json$/.test(n));
  const present = new Set(allNames);
  for (const name of badEvents.keys()) if (!present.has(name)) badEvents.delete(name);
  const eligibleNames = allNames.filter(n => now >= (badEvents.get(n) || 0));
  const names = eligibleNames.slice(0, 100);
  const rows = [];
  for (const name of names) {
    const file = path.join(eventsDir, name);
    try {
      const event = load(file, null);
      if (!event) { badEvents.delete(name); continue; }
      rows.push({ name, file, event });
    } catch (error) {
      badEvents.set(name, now + backoffMs);
      logFn('TELEGRAM_EVENT_INGEST_FAILED', { reason: safeEventErrorCode(error) });
    }
  }
  rows.sort((a, b) => (a.event?.at || 0) - (b.event?.at || 0));
  for (const row of rows) {
    try {
      personal.ingest(row.event);
      fs.unlinkSync(row.file);
      badEvents.delete(row.name);
    } catch (error) {
      if (error?.code === 'ENOENT') { badEvents.delete(row.name); continue; }
      badEvents.set(row.name, Date.now() + backoffMs);
      logFn('TELEGRAM_EVENT_INGEST_FAILED', { reason: safeEventErrorCode(error) });
    }
  }
  let nextBadRetryAt = 0;
  for (const retryAt of badEvents.values()) {
    if (Number.isFinite(retryAt) && retryAt > 0 && (nextBadRetryAt === 0 || retryAt < nextBadRetryAt)) {
      nextBadRetryAt = retryAt;
    }
  }
  return {
    scanned: allNames.length,
    processed: rows.length,
    hasMore: eligibleNames.length > 100,
    nextBadRetryAt,
  };
}

export function nextPersonalWaitMs({ ingest, pending = {}, now = Date.now(), reconcileIntervalMs = 30_000, fallbackPollMs = 1_000 } = {}) {
  if (ingest?.hasMore) return 0;
  let nextRetryAt = ingest?.nextBadRetryAt || 0;
  const blockedPosts = new Set();
  const postKey = task => task?.postId
    ? JSON.stringify([task.userId, task.generation, task.username, task.target, task.postId])
    : null;
  const tasks = Object.values(pending).filter(Boolean).sort((a, b) => (a.at || 0) - (b.at || 0));
  for (const task of tasks) {
    const id = postKey(task);
    if (task.uncertain) {
      if (id) blockedPosts.add(id);
      continue;
    }
    const retryAt = task.retryAt || 0;
    if (retryAt > now) {
      if (id) blockedPosts.add(id);
      if (nextRetryAt === 0 || retryAt < nextRetryAt) nextRetryAt = retryAt;
    }
  }
  for (const task of tasks) {
    if (task.uncertain) continue;
    const id = postKey(task);
    if (id && blockedPosts.has(id)) continue;
    const retryAt = task.retryAt || 0;
    if (retryAt <= now) return 0;
  }
  return computeRetryWaitMs(nextRetryAt, { now, minWaitMs: fallbackPollMs, maxWaitMs: reconcileIntervalMs });
}

export function nextManualWaitMs({ jobs = {}, ok = true, now = Date.now(), reconcileIntervalMs = 30_000, fallbackPollMs = 1_000 } = {}) {
  let nextRetryAt = 0;
  for (const entry of Object.values(jobs)) {
    if (!entry) continue;
    for (const ts of [entry.retryAt, entry.noticeRetryAt]) {
      if (Number.isFinite(ts) && ts > now && (nextRetryAt === 0 || ts < nextRetryAt)) nextRetryAt = ts;
    }
  }
  if (nextRetryAt > 0) return computeRetryWaitMs(nextRetryAt, { now, minWaitMs: fallbackPollMs, maxWaitMs: reconcileIntervalMs });
  return ok ? reconcileIntervalMs : fallbackPollMs;
}

export function nextDrainWaitMs(drainState, { now = Date.now(), reconcileIntervalMs = 30_000, fallbackPollMs = 1_000 } = {}) {
  if (drainState?.limited) return 0;
  return computeRetryWaitMs(drainState?.nextRetryAt || 0, { now, minWaitMs: fallbackPollMs, maxWaitMs: reconcileIntervalMs });
}

export function createHealthReporter(sendFn, { intervalMs = 4000, snapshotFn = metricsSnapshot, now = () => Date.now() } = {}) {
  let sent = false, lastAt = 0, lastOk = null, lastPending = null;
  return (telegramOk, pending) => {
    const ts = now();
    if (sent && telegramOk === lastOk && pending === lastPending && ts >= lastAt && ts - lastAt < intervalMs) return false;
    sent = true; lastAt = ts; lastOk = telegramOk; lastPending = pending;
    sendFn({ type: 'health', health: { ready: true, telegramOk, pending, performance: snapshotFn() } });
    return true;
  };
}

let settings, config, started = false, stopping = false, revision = 0;
const stopController = new AbortController();
const activeWakes = [];
const pending = new Map();
const send = value => { if (process.connected) process.send(value, () => {}); };
const triggerStop = () => {
  stopping = true;
  stopController.abort();
};
const notifyAllWakes = reason => {
  for (const wake of activeWakes) wake.notify(reason);
};
const client = {
  rate: { retryAt: 0 },
  baseUrl: '',
  async call(method, body, options = {}) {
    const requestId = randomUUID(); let upload;
    try {
      upload = await prepareUploads(options.files || [], { dir: config.dir, requestId });
      if (stopping) throw Error('TELEGRAM_STOPPING');
      return await new Promise((resolve, reject) => {
        pending.set(requestId, { resolve, reject, beforeRequest: options.beforeRequest });
        send({ type: 'request', requestId, revision, fingerprint: eligibilityFingerprint(settings, String(body.chat_id)), method, body, files: upload.files, timeoutMs: options.timeoutMs });
      });
    } finally { pending.delete(requestId); await upload?.cleanup(); }
  },
};

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  process.on('message', async m => {
    if (m.type === 'settings') {
      settings = m.settings; revision = m.revision; config = m.config; client.baseUrl = config.baseUrl;
      if (!started) {
        started = true;
        void run().catch(() => {
          triggerStop();
          log('TELEGRAM_WORKER_FATAL', { reason: 'WORKER_STATE_OR_IO_ERROR' });
          process.exitCode = 1;
          if (process.connected) process.disconnect();
        });
      } else {
        notifyAllWakes('settings');
      }
    } else if (m.type === 'prepare') {
      settings = m.settings; revision = m.revision;
      const job = pending.get(m.requestId); if (!job) return;
      try { await job.beforeRequest?.(); send({ type: 'prepared', requestId: m.requestId, fingerprint: m.fingerprint }); }
      catch (error) { send({ type: 'prepared', requestId: m.requestId, fingerprint: m.fingerprint, error: /^(?:TELEGRAM_|X_DELIVERY_CANCELLED)/.test(error.message) ? error.message : 'TELEGRAM_BROKER_REQUEST_INVALID' }); }
    } else if (m.type === 'result') {
      const job = pending.get(m.requestId); if (!job) return;
      client.rate.retryAt = Math.max(client.rate.retryAt, m.retryAt || 0);
      if (m.error) job.reject(Object.assign(Error(m.error), { messageUnavailable: m.messageUnavailable, chatUnavailable: m.chatUnavailable })); else job.resolve(m.result);
    } else if (m.type === 'stop') { triggerStop(); }
  });
  process.on('disconnect', () => { triggerStop(); for (const job of pending.values()) job.reject(Error('TELEGRAM_NETWORK_OR_RESPONSE_ERROR')); });
  process.on('SIGTERM', () => { triggerStop(); for (const job of pending.values()) job.reject(Error('TELEGRAM_NETWORK_OR_RESPONSE_ERROR')); });
}

export function createDeliveries(options, xEnabled, mode) {
  const backend = openStateBackend(options.dir, 'delivery', mode);
  try {
    const args = { ...options, backend };
    const personal = new PersonalDelivery(args);
    const manual = new ManualDelivery(args);
    const x = xEnabled || backend ? new XDelivery(args) : null;
    const tt = new TikTokDelivery(args);
    backend?.finish();
    return { personal, manual, x: xEnabled ? x : null, tt, backend };
  } catch (error) {
    backend?.close();
    throw error;
  }
}

async function run() {
  const options = { dir: config.dir, stateDir: config.stateDir, root: config.root, settings: () => settings, log };
  const { personal, manual, x, tt, backend } = createDeliveries(options, config.xEnabled, process.env.STATE_BACKEND_DELIVERY);
  const ttDispatcher = resolveDispatcherMode(process.env) === 'unified'
    ? new TikTokEventDispatcher(path.join(config.stateDir, 'tiktok/events'), { logFn: log })
    : null;
  const watchEnabled = resolveEventWatchEnabled(process.env);
  const reconcileIntervalMs = resolveReconcileIntervalMs(process.env);
  const fallbackPollMs = 1000;
  const wakeBase = { enabled: watchEnabled, reconcileIntervalMs, fallbackPollMs, logFn: log };
  const personalWake = new DirectoryWakeSource(eventDirectory(process.env), { ...wakeBase, channel: 'personal' });
  const manualWake = new DirectoryWakeSource(jobDirectory(config.stateDir), { ...wakeBase, channel: 'manual' });
  const xWake = x ? new DirectoryWakeSource(path.join(config.stateDir, 'x/events'), { ...wakeBase, channel: 'x' }) : null;
  const ttWake = new DirectoryWakeSource(path.join(config.stateDir, 'tiktok/events'), {
    ...wakeBase,
    channel: 'tiktok',
    onWatchWake: () => ttDispatcher?.invalidate(),
  });
  activeWakes.push(personalWake, manualWake, ...(xWake ? [xWake] : []), ttWake);

  const ok = { personal: true, x: true, notice: true, video: true, content: true, story: true };
  const badEvents = new Map();
  const reportHealth = createHealthReporter(send);
  let lastTtManualDone = Object.keys(tt.state?.manualDone || {}).length;

  const loop = async (name, wake, work) => {
    while (!stopping) {
      const startEpoch = wake.epoch;
      const result = await work();
      ok[name] = result.ok;
      reportHealth(Object.values(ok).every(Boolean), Object.keys(personal.state.pending).length);
      if (stopping) break;
      await wake.wait(startEpoch, { maxWaitMs: result.maxWaitMs, signal: stopController.signal });
    }
  };
  try {
    await Promise.all([
      loop('personal', personalWake, async () => {
        const ingest = ingestPersonalEvents(eventDirectory(process.env), personal, { badEvents, logFn: log });
        personal.daily(Date.now(), id => describeUser(settings, id, config.stateDir, config.watchdogDir));
        const drained = await personal.drain(client, { stopping: () => stopping });
        return {
          ok: drained,
          maxWaitMs: nextPersonalWaitMs({ ingest, pending: personal.state.pending, reconcileIntervalMs, fallbackPollMs }),
        };
      }),
      loop('manual', manualWake, async () => {
        const drained = await manual.drain(client, {
          stopping: () => stopping,
          externalDone: (key, userId) => key.startsWith('x:') ? x?.manualDone(key.slice(2), userId) : tt?.state.manualDone?.[key.slice(3)],
        });
        return {
          ok: true,
          maxWaitMs: nextManualWaitMs({ jobs: manual.state.jobs, ok: drained, reconcileIntervalMs, fallbackPollMs }),
        };
      }),
      ...(x ? [loop('x', xWake, async () => {
        const drained = await x.drain(client, { stopping: () => stopping });
        if (x.lastDrain?.manualCompleted) manualWake.notify('external_done');
        return {
          ok: drained,
          maxWaitMs: nextDrainWaitMs(x.lastDrain, { reconcileIntervalMs, fallbackPollMs }),
        };
      })] : []),
      ...['notice', 'video', 'content', 'story'].map(lane => loop(lane, ttWake, async () => {
        const drained = await tt.drain(client, { stopping: () => stopping, lane, dispatcher: ttDispatcher });
        const nextCount = Object.keys(tt.state?.manualDone || {}).length;
        if (nextCount !== lastTtManualDone) {
          lastTtManualDone = nextCount;
          manualWake.notify('external_done');
        }
        return {
          ok: drained,
          maxWaitMs: nextDrainWaitMs(tt.lastDrainByLane?.[lane], { reconcileIntervalMs, fallbackPollMs }),
        };
      })),
    ]);
  } finally {
    for (const wake of activeWakes) wake.close();
    activeWakes.length = 0;
    backend?.close();
  }
  if (process.connected) process.disconnect();
}
