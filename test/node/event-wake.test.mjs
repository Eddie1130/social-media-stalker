import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { EventEmitter } from 'node:events';
import { createHash } from 'node:crypto';
import {
  DirectoryWakeSource,
  computeRetryWaitMs,
  resolveEventWatchEnabled,
  resolveReconcileIntervalMs,
} from '../../src/telegram/event-wake.mjs';
import { TikTokEventDispatcher } from '../../src/telegram/event-dispatcher.mjs';
import {
  ingestPersonalEvents,
  nextDrainWaitMs,
  nextManualWaitMs,
  nextPersonalWaitMs,
} from '../../src/telegram/telegram-delivery-worker.mjs';
import { deliveryWorkerEnv } from '../../src/telegram/telegram-delivery-broker.mjs';
import { PersonalDelivery } from '../../src/telegram/telegram-delivery.mjs';
import { ManualDelivery } from '../../src/instagram/manual-delivery.mjs';
import { jobFile } from '../../src/instagram/manual-jobs.mjs';
import { XDelivery } from '../../src/x/x-delivery.mjs';
import { TikTokDelivery } from '../../src/tiktok/tiktok-delivery.mjs';

const hashName = tag => `${createHash('sha256').update(tag).digest('hex')}.json`;

function createFakeWatchFactory() {
  const created = [];
  const watchFn = (dir, _opts, listener) => {
    const emitter = new EventEmitter();
    emitter.closed = false;
    emitter.dir = dir;
    emitter.trigger = (eventType = 'rename', filename = null) => {
      if (!emitter.closed) listener(eventType, filename);
    };
    emitter.close = () => {
      emitter.closed = true;
    };
    created.push(emitter);
    return emitter;
  };
  return { watchFn, created };
}

test('event-wake config resolvers validate flags and deliveryWorkerEnv forwards safe vars only', () => {
  assert.equal(resolveEventWatchEnabled({}), true);
  assert.equal(resolveEventWatchEnabled({ TELEGRAM_EVENT_WATCH: '1' }), true);
  assert.equal(resolveEventWatchEnabled({ TELEGRAM_EVENT_WATCH: '0' }), false);
  assert.throws(() => resolveEventWatchEnabled({ TELEGRAM_EVENT_WATCH: 'yes' }), /TELEGRAM_INVALID_EVENT_WATCH/);

  assert.equal(resolveReconcileIntervalMs({}), 30_000);
  assert.equal(resolveReconcileIntervalMs({ TELEGRAM_RECONCILE_INTERVAL_MS: '' }), 30_000);
  assert.equal(resolveReconcileIntervalMs({ TELEGRAM_RECONCILE_INTERVAL_MS: '1000' }), 1_000);
  assert.equal(resolveReconcileIntervalMs({ TELEGRAM_RECONCILE_INTERVAL_MS: '300000' }), 300_000);
  assert.throws(() => resolveReconcileIntervalMs({ TELEGRAM_RECONCILE_INTERVAL_MS: '500' }), /TELEGRAM_INVALID_RECONCILE_INTERVAL/);
  assert.throws(() => resolveReconcileIntervalMs({ TELEGRAM_RECONCILE_INTERVAL_MS: '999999' }), /TELEGRAM_INVALID_RECONCILE_INTERVAL/);
  assert.throws(() => resolveReconcileIntervalMs({ TELEGRAM_RECONCILE_INTERVAL_MS: 'abc' }), /TELEGRAM_INVALID_RECONCILE_INTERVAL/);

  const forwarded = deliveryWorkerEnv({
    PATH: '/usr/bin',
    TELEGRAM_BOT_TOKEN: 'secret-token',
    TELEGRAM_DISPATCHER: 'unified',
    TELEGRAM_EVENT_WATCH: '1',
    TELEGRAM_RECONCILE_INTERVAL_MS: '15000',
  }, 'http://local:8081');
  assert.equal(forwarded.TELEGRAM_BOT_TOKEN, undefined);
  assert.equal(forwarded.TELEGRAM_DISPATCHER, 'unified');
  assert.equal(forwarded.TELEGRAM_EVENT_WATCH, '1');
  assert.equal(forwarded.TELEGRAM_RECONCILE_INTERVAL_MS, '15000');
});

test('DirectoryWakeSource wakes immediately on fs.watch, ignores .tmp, coalesces bursts, and prevents lost mid-iteration wakeups', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'wake-fs-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const { watchFn, created } = createFakeWatchFactory();

  const wake = new DirectoryWakeSource(dir, {
    channel: 'personal',
    reconcileIntervalMs: 5_000,
    fallbackPollMs: 100,
    debounceMs: 15,
    watchFn,
    logFn: () => {},
  });
  t.after(() => wake.close());

  assert.equal(wake.watching, true);
  assert.equal(wake.degraded, false);
  assert.equal(created.length, 1);

  // .tmp files are ignored and do not wake
  const epochBeforeTmp = wake.epoch;
  created[0].trigger('rename', 'event.json.tmp');
  await new Promise(resolve => setTimeout(resolve, 35));
  assert.equal(wake.epoch, epochBeforeTmp);
  assert.equal(wake.stats.fsWakes, 0);

  // Burst of real events coalesces into a single fs wake
  const waitPromise = wake.wait(wake.epoch);
  created[0].trigger('rename', hashName('ev1'));
  created[0].trigger('change', hashName('ev2'));
  const reason = await waitPromise;
  assert.equal(reason, 'fs');
  assert.equal(wake.stats.fsWakes, 1);

  // Event arriving mid-iteration (before wait is called) must not be missed
  const startEpoch = wake.epoch;
  created[0].trigger('rename', hashName('ev3'));
  await new Promise(resolve => setTimeout(resolve, 30));
  const midReason = await wake.wait(startEpoch);
  assert.equal(midReason, 'wake');
});

test('DirectoryWakeSource delivers missed events via periodic reconciliation without fs.watch notifications', async t => {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'wake-missed-'));
  t.after(() => fs.rmSync(base, { recursive: true, force: true }));
  const dir = path.join(base, 'control');
  const stateDir = path.join(base, 'state');
  const eventsDir = path.join(stateDir, 'telegram-events');
  fs.mkdirSync(dir, { recursive: true });
  fs.mkdirSync(eventsDir, { recursive: true });

  // Silent watcher: establishes watch successfully but emits zero events (simulated missed inotify)
  const { watchFn } = createFakeWatchFactory();
  const wake = new DirectoryWakeSource(eventsDir, {
    channel: 'personal',
    reconcileIntervalMs: 50,
    fallbackPollMs: 25,
    debounceMs: 10,
    watchFn,
    logFn: () => {},
  });
  t.after(() => wake.close());

  const settings = { ownerId: '100', allowedIds: ['100'], users: { 100: { targets: {} } } };
  const personal = new PersonalDelivery({ dir, stateDir, root: base, settings: () => settings, log: () => {} });
  const sent = [];
  const client = { call: async (method, body, opts) => { await opts?.beforeRequest?.(); sent.push({ method, body }); return { message_id: sent.length }; } };

  // First idle scan sees nothing
  let scans = 0;
  const badEvents = new Map();
  const runOnce = async () => {
    scans++;
    ingestPersonalEvents(eventsDir, personal, { badEvents, logFn: () => {} });
    await personal.drain(client);
  };

  let startEpoch = wake.epoch;
  await runOnce();
  assert.equal(sent.length, 0);

  // Write event without triggering watcher
  fs.writeFileSync(path.join(eventsDir, hashName('missed-alert')), JSON.stringify({
    version: 1,
    type: 'alert',
    id: 'missed-1',
    kind: 'error',
    text: 'synthetic alert',
    at: Date.now(),
  }));

  const reason = await wake.wait(startEpoch);
  assert.equal(reason, 'reconcile');
  assert.equal(wake.stats.reconcileWakes, 1);

  await runOnce();
  assert.equal(scans, 2);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].body.chat_id, '100');
});

test('DirectoryWakeSource degrades to polling on sync throw and async watch error and still delivers 100%', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'wake-error-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  // 1) Synchronous fs.watch failure (e.g., ENOSPC)
  const syncLogs = [];
  const syncWake = new DirectoryWakeSource(dir, {
    channel: 'x',
    reconcileIntervalMs: 5_000,
    fallbackPollMs: 25,
    watchFn: () => {
      const err = Error('inotify limit reached');
      err.code = 'ENOSPC';
      throw err;
    },
    logFn: (event, data) => syncLogs.push({ event, data }),
  });
  t.after(() => syncWake.close());

  assert.equal(syncWake.degraded, true);
  assert.equal(syncWake.watching, false);
  assert.equal(syncWake.stats.watchErrors, 1);
  assert.equal(syncLogs.length, 1);
  assert.deepEqual(syncLogs[0], {
    event: 'TELEGRAM_EVENT_WATCH_FALLBACK',
    data: { channel: 'x', reason: 'ENOSPC' },
  });
  const pollReason = await syncWake.wait(syncWake.epoch);
  assert.equal(pollReason, 'poll');
  assert.equal(syncWake.stats.pollWakes, 1);

  // 2) Asynchronous watcher error mid-sleep wakes immediately and switches to polling
  const { watchFn, created } = createFakeWatchFactory();
  const asyncLogs = [];
  const asyncWake = new DirectoryWakeSource(dir, {
    channel: 'manual',
    reconcileIntervalMs: 5_000,
    fallbackPollMs: 25,
    watchFn,
    logFn: (event, data) => asyncLogs.push({ event, data }),
  });
  t.after(() => asyncWake.close());

  const waiting = asyncWake.wait(asyncWake.epoch);
  setTimeout(() => {
    const err = Error('io error');
    err.code = 'EIO';
    created[0].emit('error', err);
  }, 15);

  const errReason = await waiting;
  assert.equal(errReason, 'watch_error');
  assert.equal(asyncWake.degraded, true);
  assert.equal(created[0].closed, true);
  assert.deepEqual(asyncLogs[0], {
    event: 'TELEGRAM_EVENT_WATCH_FALLBACK',
    data: { channel: 'manual', reason: 'EIO' },
  });

  // Subsequent waits use short fallbackPollMs instead of 5_000ms reconciliation
  const startedAt = Date.now();
  const nextReason = await asyncWake.wait(asyncWake.epoch);
  assert.equal(nextReason, 'poll');
  assert.ok(Date.now() - startedAt < 500, 'degraded poll should not block for reconcileIntervalMs');
});

test('wake-driven X, IG personal, Manual, and TikTok ingestion preserve access controls and eventual delivery', async t => {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'wake-e2e-'));
  t.after(() => fs.rmSync(base, { recursive: true, force: true }));
  const dir = path.join(base, 'control');
  const stateDir = path.join(base, 'state');
  const root = path.join(base, 'downloads');
  fs.mkdirSync(dir, { recursive: true });
  fs.mkdirSync(stateDir, { recursive: true });
  fs.mkdirSync(root, { recursive: true });

  const allowedJobId = '100-1000-0';
  const revokedJobId = '999-1001-0';
  const settings = {
    ownerId: '100',
    allowedIds: ['100'],
    manualRequests: {
      [allowedJobId]: {
        id: allowedJobId,
        userId: '100',
        url: 'https://www.instagram.com/p/SYNTHETIC1/',
        at: 1000,
      },
      [revokedJobId]: {
        id: revokedJobId,
        userId: '999', // revoked / not in allowedIds
        url: 'https://www.instagram.com/p/SYNTHETIC2/',
        at: 1001,
      },
    },
    users: {
      100: {
        targets: {},
        xTargets: {
          alice: { generation: 'g1', joinedAt: 1, notifications: { post: { enabled: true, since: 1 } } },
        },
        tiktokTargets: {
          alice: {
            generation: 'g1',
            joinedAt: 1,
            notifications: {
              live: { enabled: true, since: 1 },
              video: { enabled: true, since: 1 },
              post: { enabled: true, since: 1 },
              repost: { enabled: true, since: 1 },
              story: { enabled: true, since: 1 },
            },
          },
        },
      },
    },
  };

  const sent = [];
  const client = {
    rate: { retryAt: 0 },
    call: async (method, body, opts) => {
      await opts?.beforeRequest?.();
      sent.push({ method, body });
      return { message_id: sent.length };
    },
  };

  // --- X delivery via wake ---
  const xEventsDir = path.join(stateDir, 'x/events');
  const xWatch = createFakeWatchFactory();
  const xWake = new DirectoryWakeSource(xEventsDir, {
    channel: 'x',
    reconcileIntervalMs: 5_000,
    debounceMs: 10,
    watchFn: xWatch.watchFn,
    logFn: () => {},
  });
  t.after(() => xWake.close());
  const xDelivery = new XDelivery({ dir, stateDir, root, settings: () => settings, log: () => {} });
  const xEventName = hashName('x-notice-1');
  fs.writeFileSync(path.join(xEventsDir, xEventName), JSON.stringify({
    version: 1,
    id: 'x-notice-1',
    type: 'notice',
    noticeKey: 'x-monitor:alice:1',
    username: 'alice',
    at: 2000,
    recipients: [{ userId: '100', generation: 'g1' }, { userId: '999', generation: 'g1' }],
    text: 'synthetic x notice',
  }));
  const xWait = xWake.wait(xWake.epoch);
  xWatch.created[0].trigger('rename', xEventName);
  assert.equal(await xWait, 'fs');
  assert.equal(await xDelivery.drain(client), true);
  assert.equal(fs.existsSync(path.join(xEventsDir, xEventName)), false);
  assert.deepEqual(sent.map(s => s.body.chat_id), ['100']);

  // --- Manual delivery via wake (enforcing allowedIds) ---
  const manualDir = path.join(stateDir, 'manual', 'jobs');
  const manualWatch = createFakeWatchFactory();
  const manualWake = new DirectoryWakeSource(manualDir, {
    channel: 'manual',
    reconcileIntervalMs: 5_000,
    debounceMs: 10,
    watchFn: manualWatch.watchFn,
    logFn: () => {},
  });
  t.after(() => manualWake.close());
  const manual = new ManualDelivery({ dir, stateDir, root, settings: () => settings, log: () => {} });
  fs.writeFileSync(jobFile(stateDir, allowedJobId), JSON.stringify({
    version: 1,
    id: allowedJobId,
    userId: '100',
    url: 'https://www.instagram.com/p/SYNTHETIC1/',
    status: 'failed',
    reason: 'MANUAL_HTTP_404',
  }));
  fs.writeFileSync(jobFile(stateDir, revokedJobId), JSON.stringify({
    version: 1,
    id: revokedJobId,
    userId: '999',
    url: 'https://www.instagram.com/p/SYNTHETIC2/',
    status: 'failed',
    reason: 'MANUAL_HTTP_404',
  }));
  const mWait = manualWake.wait(manualWake.epoch);
  manualWatch.created[0].trigger('rename', `${allowedJobId}.json`);
  assert.equal(await mWait, 'fs');
  assert.equal(await manual.drain(client), true);
  assert.equal(sent.length, 2);
  assert.equal(sent[1].body.chat_id, '100');

  // --- TikTok unified dispatcher invalidation on fs.watch ---
  const ttEventsDir = path.join(stateDir, 'tiktok/events');
  const ttWatch = createFakeWatchFactory();
  const ttDispatcher = new TikTokEventDispatcher(ttEventsDir, { minScanIntervalMs: 60_000, logFn: () => {} });
  const ttWake = new DirectoryWakeSource(ttEventsDir, {
    channel: 'tiktok',
    reconcileIntervalMs: 5_000,
    debounceMs: 10,
    watchFn: ttWatch.watchFn,
    logFn: () => {},
    onWatchWake: () => ttDispatcher.invalidate(),
  });
  t.after(() => ttWake.close());
  const ttDelivery = new TikTokDelivery({ dir, stateDir, root, settings: () => settings, log: () => {} });

  // Initial empty scan sets lastScanAt within 60s throttle window
  assert.equal(await ttDelivery.drain(client, { lane: 'notice', dispatcher: ttDispatcher }), true);
  assert.equal(ttDispatcher.stats.scans, 1);

  const ttEventName = hashName('tt-notice-1');
  fs.writeFileSync(path.join(ttEventsDir, ttEventName), JSON.stringify({
    username: 'alice',
    kind: 'notice',
    noticeKey: 'live-monitor:alice:1',
    at: 3000,
    recipients: [{ userId: '100', generation: 'g1' }, { userId: '999', generation: 'g1' }],
    text: 'synthetic tiktok notice',
    files: [],
  }));
  const ttWait = ttWake.wait(ttWake.epoch);
  ttWatch.created[0].trigger('rename', ttEventName);
  assert.equal(await ttWait, 'fs');
  // Invalidation must bypass the 60s minScanIntervalMs and deliver immediately
  assert.equal(await ttDelivery.drain(client, { lane: 'notice', dispatcher: ttDispatcher }), true);
  assert.equal(ttDispatcher.stats.scans, 2);
  assert.equal(fs.existsSync(path.join(ttEventsDir, ttEventName)), false);
  assert.equal(sent.length, 3);
  assert.equal(sent[2].body.chat_id, '100');
});

test('wait-time helpers avoid busy loops on blocked/uncertain posts and honor retryAt/limit bounds', () => {
  const now = 100_000;
  assert.equal(computeRetryWaitMs(0, { now, minWaitMs: 1000, maxWaitMs: 30_000 }), 30_000);
  assert.equal(computeRetryWaitMs(now - 10, { now, minWaitMs: 1000, maxWaitMs: 30_000 }), 0);
  assert.equal(computeRetryWaitMs(now + 200, { now, minWaitMs: 1000, maxWaitMs: 30_000 }), 1000);
  assert.equal(computeRetryWaitMs(now + 12_000, { now, minWaitMs: 1000, maxWaitMs: 30_000 }), 12_000);
  assert.equal(computeRetryWaitMs(now + 90_000, { now, minWaitMs: 1000, maxWaitMs: 30_000 }), 30_000);

  // Post blocked by an uncertain earlier part must not busy-loop on the later tail part
  const blockedPending = {
    p0: { userId: '100', generation: 'g1', username: 'alice', target: '1', postId: 'post1', at: 1, uncertain: true, retryAt: 0 },
    p1: { userId: '100', generation: 'g1', username: 'alice', target: '1', postId: 'post1', at: 2, retryAt: 0 },
  };
  assert.equal(nextPersonalWaitMs({ ingest: { hasMore: false, nextBadRetryAt: 0 }, pending: blockedPending, now }), 30_000);

  // Ready independent task or hasMore triggers immediate continuation
  assert.equal(nextPersonalWaitMs({ ingest: { hasMore: true, nextBadRetryAt: 0 }, pending: {}, now }), 0);
  assert.equal(nextDrainWaitMs({ limited: true, nextRetryAt: now + 15_000 }, { now }), 0);
  assert.equal(nextDrainWaitMs({ limited: false, nextRetryAt: now + 8_000 }, { now }), 8_000);
  assert.equal(nextManualWaitMs({ jobs: { j1: { retryAt: now + 5_000 } }, ok: false, now }), 5_000);
  assert.equal(nextManualWaitMs({ jobs: {}, ok: true, now }), 30_000);
});

test('real fs.watch wakes DirectoryWakeSource on local temp file creation before reconciliation timer', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'wake-real-fs-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  const wake = new DirectoryWakeSource(dir, {
    channel: 'personal',
    reconcileIntervalMs: 5_000,
    fallbackPollMs: 100,
    debounceMs: 20,
    logFn: () => {},
  });
  t.after(() => wake.close());

  if (wake.degraded) {
    // Even if an environment rejects fs.watch, fallback polling must still wake cleanly.
    const reason = await wake.wait(wake.epoch);
    assert.equal(reason, 'poll');
    return;
  }

  const startEpoch = wake.epoch;
  const waiting = wake.wait(startEpoch);
  setTimeout(() => {
    fs.writeFileSync(path.join(dir, hashName('real-event')), '{}');
  }, 20);

  const startedAt = Date.now();
  const reason = await waiting;
  assert.equal(reason, 'fs');
  assert.ok(Date.now() - startedAt < 2_000, 'real fs.watch should wake well before 5s reconciliation');
});

test('disabled watch flag (enabled=false) skips fs.watch and uses pure polling', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'wake-disabled-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  let watchCalls = 0;
  const wake = new DirectoryWakeSource(dir, {
    channel: 'personal',
    enabled: false,
    reconcileIntervalMs: 5_000,
    fallbackPollMs: 20,
    watchFn: () => {
      watchCalls++;
      throw Error('SHOULD_NOT_CALL_WATCH');
    },
    logFn: () => {},
  });
  t.after(() => wake.close());

  assert.equal(watchCalls, 0);
  assert.equal(wake.watching, false);
  assert.equal(wake.degraded, false);
  const reason = await wake.wait(wake.epoch);
  assert.equal(reason, 'poll');
  assert.equal(wake.stats.pollWakes, 1);
});


test('polling, watch, dropped notifications and watcher failure deliver identical ordered alerts', async t => {
  async function replay(mode) {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'wake-replay-'));
    t.after(() => fs.rmSync(root, { recursive: true, force: true }));
    const dir = path.join(root, 'control');
    const stateDir = path.join(root, 'state');
    const events = path.join(stateDir, 'telegram-events');
    fs.mkdirSync(dir);
    fs.mkdirSync(events, { recursive: true });
    const { watchFn, created } = createFakeWatchFactory();
    const wake = new DirectoryWakeSource(events, {
      channel: 'personal', enabled: mode !== 'poll', watchFn, logFn: () => {},
      fallbackPollMs: 5, reconcileIntervalMs: 15, debounceMs: 0,
    });
    t.after(() => wake.close());
    const personal = new PersonalDelivery({
      dir, stateDir, root, log: () => {},
      settings: () => ({ ownerId: '100', allowedIds: ['100'], users: { 100: { targets: {} } } }),
    });
    const sent = [];
    const client = { call: async (method, body, opts) => {
      await opts?.beforeRequest?.();
      sent.push([method, body.chat_id, body.text]);
      return { message_id: sent.length };
    } };
    const badEvents = new Map();
    for (const id of ['one', 'two', 'three', 'three']) {
      const file = hashName(id);
      const waiting = wake.wait(wake.epoch);
      fs.writeFileSync(path.join(events, file), JSON.stringify({
        version: 1, type: 'alert', id, kind: 'error', text: id, at: 1700000000000,
      }));
      if (mode === 'failure' && id === 'two') created[0].emit('error', Error('watch failed'));
      if (mode !== 'silent') created[0]?.trigger('rename', file);
      const reason = await waiting;
      if (mode === 'watch') assert.equal(reason, 'fs');
      if (mode === 'silent') assert.equal(reason, 'reconcile');
      if (mode === 'poll' || (mode === 'failure' && id === 'three')) assert.equal(reason, 'poll');
      ingestPersonalEvents(events, personal, { badEvents, logFn: () => {} });
      await personal.drain(client);
    }
    return sent;
  }
  const baseline = await replay('poll');
  assert.deepEqual(baseline.map(row => row[2]), ['one', 'two', 'three']);
  for (const mode of ['watch', 'silent', 'failure']) assert.deepEqual(await replay(mode), baseline);
});
