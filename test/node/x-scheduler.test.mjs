import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { WakeCounter, computeNextWakeMs, resolveEventDriven, waitInterruptible, watchSettingsWake, xSettingsFingerprint } from '../../src/x/x-scheduler.mjs';
import { XWatcher } from '../../src/x/x-watch.mjs';

test('computeNextWakeMs wakes immediately for ready pending and caps idle sleep without busy waiting', () => {
  assert.equal(computeNextWakeMs({ now: 10_000, hasReadyPending: true, dueTimestamps: [50_000] }), 0);
  assert.equal(computeNextWakeMs({ now: 10_000, hasReadyPending: false, dueTimestamps: [] }), 60_000);
  assert.equal(computeNextWakeMs({ now: 10_000, hasReadyPending: false, dueTimestamps: [12_500, 90_000] }), 2_500);
  assert.equal(computeNextWakeMs({ now: 10_000, hasReadyPending: false, dueTimestamps: [10_010] }), 100);
  assert.equal(computeNextWakeMs({ now: 10_000, hasReadyPending: false, dueTimestamps: [500_000] }), 60_000);

  // Fake clock: 1 hour idle with no due events wakes at most 60 times (60s safety cap)
  let clock = 0;
  let wakes = 0;
  while (clock < 3_600_000) {
    const delay = computeNextWakeMs({ now: clock, hasReadyPending: false, dueTimestamps: [] });
    clock += delay;
    wakes++;
  }
  assert.equal(wakes, 60);

  assert.equal(resolveEventDriven({}), false);
  assert.equal(resolveEventDriven({ X_EVENT_DRIVEN: '1' }), true);
  assert.throws(() => resolveEventDriven({ X_EVENT_DRIVEN: 'yes' }), /X_INVALID_EVENT_DRIVEN/);
});

test('waitInterruptible resolves immediately when aborted', async () => {
  const controller = new AbortController();
  const started = Date.now();
  setTimeout(() => controller.abort(), 15);
  await waitInterruptible(10_000, controller.signal);
  assert.ok(Date.now() - started < 1000);
});

test('XWatcher topHistoryJobs, findEarliestHistory, nextWakeDelayMs, and flushDirty work consistently', t => {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'x-sched-'));
  t.after(() => fs.rmSync(base, { recursive: true, force: true }));
  const stateDir = path.join(base, 'state');
  const root = path.join(base, 'downloads');
  fs.mkdirSync(root);

  const sub = { generation: 'g1', joinedAt: 1, notifications: Object.fromEntries(['post', 'repost', 'reply', 'quote'].map(k => [k, { enabled: true, since: 1 }])) };
  const settings = { ownerId: '100', allowedIds: ['100'], users: { 100: { xTargets: { alice: sub } } }, xRequests: {} };
  const watcher = new XWatcher({
    stateDir,
    root,
    settings: () => settings,
    fetchImpl: async () => new Response('{"code":200,"results":[]}'),
    archive: { save: async () => ({ files: [], errors: [] }) },
    env: { X_CHECK_INTERVAL_SECONDS: '60', X_SCHEDULER: 'indexed', X_EVENT_DRIVEN: '1' },
  });

  // Populate 80 synthetic history jobs (mix of active and reported)
  for (let i = 0; i < 80; i++) {
    const id = `00000000-0000-0000-0000-${String(i).padStart(12, '0')}`;
    watcher.state.history[id] = {
      id,
      username: 'alice',
      status: i % 10 === 0 ? 'queued' : 'complete',
      reported: i % 10 !== 0,
      at: 1000 + i * 10,
      requestIds: [],
      userIds: ['100'],
    };
  }

  const earliest = watcher.findEarliestHistory(j => j.status === 'queued');
  assert.equal(earliest.at, 1000);

  const top50 = watcher.topHistoryJobs(50);
  assert.equal(top50.length, 50);
  assert.deepEqual(watcher.topHistoryJobs(0), []);
  // First 8 items must be the 8 active (queued) jobs ordered by at desc
  assert.equal(top50.slice(0, 8).every(j => j.status === 'queued'), true);
  assert.equal(top50[0].at, 1700);
  assert.equal(top50[7].at, 1000);

  // Inactive account expired retryAt must not force 100ms wakeups
  watcher.addPending('bob', 'post:99', { at: 1000, retryAt: 2000, recipients: [] });
  watcher.account('alice').nextAt = 500_000;
  watcher.state.poolNextAt = 500_000;
  assert.equal(watcher.nextWakeDelayMs(5000), 60_000);

  // Ready pending -> nextWakeDelayMs returns 0
  watcher.addPending('alice', 'post:1', { at: 5000, retryAt: 0, recipients: [] });
  assert.equal(watcher.nextWakeDelayMs(5000), 0);

  // markDirty defers persistence until flushDirty
  let writes = 0;
  const origPersist = watcher.persist.bind(watcher);
  watcher.persist = opts => {
    if (!opts || opts.barrier !== false) writes++;
    return origPersist(opts);
  };
  watcher.markDirty();
  assert.equal(writes, 0);
  watcher.flushDirty();
  assert.equal(writes, 1);
  watcher.flushDirty();
  assert.equal(writes, 1);
});

test('watchSettingsWake wakes only on X-relevant settings changes and ignores unrelated files or offset updates', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'x-settings-watch-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'settings.json');
  const writeAtomic = obj => {
    const tmp = `${file}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(obj));
    fs.renameSync(tmp, file);
  };
  writeAtomic({ offset: 1, allowedIds: ['100'], users: { 100: { xTargets: {} } }, xRequests: {} });

  let wakes = 0;
  const handle = watchSettingsWake({
    file,
    debounceMs: 30,
    readFingerprint: () => xSettingsFingerprint(JSON.parse(fs.readFileSync(file, 'utf8'))),
    onWake: () => { wakes++; },
  });
  t.after(() => handle.close());

  // 1. Unrelated file in same directory -> no wake
  fs.writeFileSync(path.join(dir, 'health.json'), '{}');
  await new Promise(r => setTimeout(r, 100));
  assert.equal(wakes, 0);

  // 2. settings.json offset-only change -> no wake
  writeAtomic({ offset: 2, allowedIds: ['100'], users: { 100: { xTargets: {} } }, xRequests: {} });
  await new Promise(r => setTimeout(r, 100));
  assert.equal(wakes, 0);

  // 3. Adding an X manual request -> wakes immediately
  writeAtomic({
    offset: 3,
    allowedIds: ['100'],
    users: { 100: { xTargets: {} } },
    xRequests: { r1: { id: 'r1', type: 'manual', userId: '100', url: 'https://x.com/alice/status/1', at: 1000 } },
  });
  const deadline = Date.now() + 1500;
  while (wakes === 0 && Date.now() < deadline) {
    await new Promise(r => setTimeout(r, 25));
  }
  assert.equal(wakes, 1);
});

test('WakeCounter tracks rolling 1-hour wakeups and prunes expired timestamps', () => {
  const counter = new WakeCounter({ windowMs: 3_600_000 });
  counter.record('startup', 1_000);
  counter.record('timer', 100_000);
  counter.record('settings', 3_600_500);
  assert.deepEqual(counter.snapshot(3_600_500), { wakesLastHour: 3, totalWakes: 3, lastWakeReason: 'settings' });
  // At 3_601_001, the first wakeup at 1_000 is older than 1 hour and pruned
  assert.deepEqual(counter.snapshot(3_601_001), { wakesLastHour: 2, totalWakes: 3, lastWakeReason: 'settings' });
});
