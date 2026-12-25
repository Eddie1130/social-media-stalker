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
import { XDelivery } from '../x/x-delivery.mjs';
import { TikTokDelivery } from '../tiktok/tiktok-delivery.mjs';
import { describeUser } from './telegram-control.mjs';
import { eventDirectory } from './telegram-events.mjs';
import { TikTokEventDispatcher, resolveDispatcherMode } from './event-dispatcher.mjs';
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
  const names = allNames.filter(n => now >= (badEvents.get(n) || 0)).slice(0, 100);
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
const pending = new Map();
const send = value => { if (process.connected) process.send(value, () => {}); };
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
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
          stopping = true;
          log('TELEGRAM_WORKER_FATAL', { reason: 'WORKER_STATE_OR_IO_ERROR' });
          process.exitCode = 1;
          backend?.close();
  if (process.connected) process.disconnect();
        });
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
    } else if (m.type === 'stop') { stopping = true; }
  });
  process.on('disconnect', () => { stopping = true; for (const job of pending.values()) job.reject(Error('TELEGRAM_NETWORK_OR_RESPONSE_ERROR')); });
  process.on('SIGTERM', () => { stopping = true; for (const job of pending.values()) job.reject(Error('TELEGRAM_NETWORK_OR_RESPONSE_ERROR')); });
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
  const ok = { personal: true, x: true, notice: true, video: true, content: true, story: true };
  const badEvents = new Map();
  const reportHealth = createHealthReporter(send);
  const loop = async (name, work) => {
    while (!stopping) {
      ok[name] = await work();
      reportHealth(Object.values(ok).every(Boolean), Object.keys(personal.state.pending).length);
      await wait(1000);
    }
  };
  await Promise.all([
    loop('personal', async () => {
      ingestPersonalEvents(eventDirectory(process.env), personal, { badEvents, logFn: log });
      personal.daily(Date.now(), id => describeUser(settings, id, config.stateDir, config.watchdogDir));
      return personal.drain(client, { stopping: () => stopping });
    }),
    loop('manual', async () => {
      await manual.drain(client, {
        stopping: () => stopping,
        externalDone: (key, userId) => key.startsWith('x:') ? x?.manualDone(key.slice(2), userId) : tt?.state.manualDone?.[key.slice(3)],
      });
      return true;
    }),
    ...(x ? [loop('x', () => x.drain(client, { stopping: () => stopping }))] : []),
    ...['notice', 'video', 'content', 'story'].map(lane => loop(lane, () => tt.drain(client, { stopping: () => stopping, lane, dispatcher: ttDispatcher }))),
  ]);
  backend?.close();
  if (process.connected) process.disconnect();
}
