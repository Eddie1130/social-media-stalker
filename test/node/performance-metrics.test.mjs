import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {
  PerformanceMetrics,
  STATE_CATEGORIES,
  classifyStateFile,
  snapshot as globalSnapshot,
} from '../../src/shared/performance-metrics.mjs';
import { AtomicStateStore, writeSnapshot } from '../../src/shared/atomic-state-store.mjs';
import { atomic } from '../../src/shared/error-monitor.mjs';

test('metrics clamp clock drift, bound series, and reject private dimensions', () => {
  const m = new PerformanceMetrics({ maxSeries: 2 });
  m.record('settings_commit', -4, { outcome: 'ok' });
  m.record('settings_commit', 100, { outcome: 'ok' });
  assert.equal(m.snapshot().series[0].count, 2);
  assert.equal(m.snapshot().series[0].max, 100);
  assert.throws(() => m.record('settings_commit', 1, { url: 'https://private/token' }));
  assert.throws(() => m.record('unknown_metric', 1));
  m.record('api_http', 10, { outcome: 'ok' });
  m.record('browser_query', 20, { outcome: 'ok' });
  assert.equal(m.snapshot().series.length, 2);
  assert.equal(m.snapshot().dropped, 1);
});

test('histogram quantiles use bounded buckets', () => {
  const m = new PerformanceMetrics();
  for (let i = 0; i < 100; i++) m.record('api_http', i + 1);
  assert.equal(m.snapshot().series[0].p95, 100);
  assert.equal(m.snapshot().series[0].count, 100);
});

test('classifyStateFile maps all known state files to allow-listed anonymous categories', () => {
  assert.ok(Object.isFrozen(STATE_CATEGORIES));
  assert.throws(() => STATE_CATEGORIES.push('target:alice'), TypeError);

  const cases = [
    ['/app/control/settings.json', 'settings'],
    ['/app/state/health.json', 'health'],
    ['/app/watchdog-state/health.json', 'health'],
    ['/app/watchdog-state/delivery.json', 'watchdog'],
    ['/app/watchdog-state/issues.json', 'watchdog'],
    ['/app/watchdog-state/containers.json', 'watchdog'],
    ['/app/watchdog-state/watchdog.json', 'watchdog'],
    ['/app/state/monitor/issues.json', 'issues'],
    ['/app/state/archive-layout.json', 'archive_layout'],
    ['/app/state/watch-media-alice.json', 'ig_story_watch'],
    ['/app/state/archive-alice.json', 'ig_story_archive'],
    ['/app/state/catalog-alice.json', 'ig_catalog'],
    ['/app/state/relationships/instagram-12345.json', 'ig_relationships'],
    ['/app/state/relationships/instagram-profile-enrichment.json', 'ig_profile_enrichment'],
    ['/app/state/manual/cache.json', 'ig_manual'],
    ['/app/state/manual/jobs/job-1.json', 'ig_manual'],
    ['/app/state/x/worker.json', 'x_worker'],
    ['/app/state/x/jobs/req-1.json', 'x_job'],
    ['/app/state/x/pending/item-1.json', 'x_pending_blob'],
    ['/app/control/delivery.json', 'telegram_delivery'],
    ['/app/control/manual-delivery.json', 'telegram_delivery'],
    ['/app/control/x-delivery.json', 'x_delivery'],
    ['/app/control/tiktok/x-delivery.json', 'tiktok_delivery'],
    ['/app/control/api-rate.json', 'telegram_rate'],
    ['/app/control/rate.json', 'telegram_rate'],
    ['/app/state/x/events/' + 'a'.repeat(64) + '.json', 'event_queue'],
    ['/app/state/monitor/outbox/1700000-uuid.json', 'event_queue'],
    ['/downloads/x/alice/media_manifest.json', 'media_manifest'],
    ['/downloads/x/alice/posts/123456789.json', 'media_manifest'],
    ['/downloads/x/alice/avatar/history.json', 'media_manifest'],
    ['/downloads/manual/post/manifest.json', 'media_manifest'],
    ['/tmp/private-user-secret/unknown.json', 'other'],
    ['', 'other'],
  ];
  for (const [file, expected] of cases) {
    const actual = classifyStateFile(file);
    assert.equal(actual, expected, `expected ${file} -> ${expected}`);
    assert.ok(STATE_CATEGORIES.includes(actual));
    assert.ok(!actual.includes('alice'));
    assert.ok(!actual.includes('secret'));
  }
});

test('recordStateWrite validates dimensions/timestamps, enforces totalMs invariant, and freezes snapshots', () => {
  let now = 10000;
  const m = new PerformanceMetrics({ stateWriteThrottleMs: 1000, clock: () => now });

  assert.throws(() => m.recordStateWrite({ category: 'target:alice', mode: 'atomic', bytes: 10 }), /INVALID_STATE_WRITE_METRIC/);
  assert.throws(() => m.recordStateWrite({ category: 'settings', mode: 'bad', bytes: 10 }), /INVALID_STATE_WRITE_METRIC/);
  assert.throws(() => m.recordStateWrite({ category: 'settings', mode: 'atomic', outcome: 'bad', bytes: 10 }), /INVALID_STATE_WRITE_METRIC/);
  assert.throws(() => m.recordStateWrite({ category: 'settings', mode: 'atomic', bytes: Number.NaN }), /INVALID_STATE_WRITE_METRIC/);
  assert.throws(() => m.recordStateWrite({ category: 'settings', mode: 'atomic', now: 'https://private/token' }), /INVALID_STATE_WRITE_METRIC/);
  assert.throws(() => m.recordStateWrite({ category: 'settings', mode: 'atomic', now: -1 }), /INVALID_STATE_WRITE_METRIC/);
  assert.throws(() => m.recordStateWrite({ category: 'settings', mode: 'atomic', now: Number.NaN }), /INVALID_STATE_WRITE_METRIC/);
  assert.throws(() => m.stateWriteSnapshot({ now: 'secret-ts' }), /INVALID_STATE_WRITE_METRIC/);

  m.recordStateWrite({
    file: '/app/state/x/worker.json',
    mode: 'atomic',
    bytes: 2048,
    stringifyMs: 1.25,
    fsyncMs: 4.5,
    totalMs: 6.75,
    outcome: 'ok',
  });
  const first = m.stateWriteSnapshot();
  assert.ok(Object.isFrozen(first));
  assert.ok(Object.isFrozen(first.categories));
  assert.ok(Object.isFrozen(first.categories[0]));
  assert.throws(() => { first.categories.push({ category: 'injected' }); }, TypeError);
  assert.throws(() => { first.categories[0].count = 999; }, TypeError);
  assert.equal(first.categories.length, 1);
  assert.equal(first.categories[0].category, 'x_worker');
  assert.equal(first.categories[0].count, 1);
  assert.equal(first.categories[0].bytesSum, 2048);

  // Within throttle window, cached snapshot is returned even after a new write.
  now += 500;
  m.recordStateWrite({
    file: '/app/state/x/worker.json',
    mode: 'atomic',
    bytes: 4096,
    stringifyMs: 10,
    fsyncMs: 2.5,
    totalMs: 1.0, // smaller than stringifyMs + fsyncMs; must be clamped up
    outcome: 'error',
  });
  const throttled = m.stateWriteSnapshot();
  assert.equal(throttled, first);
  assert.equal(throttled.categories[0].count, 1);

  // Forced snapshot or post-window snapshot reflects aggregated totals without leaking paths.
  const forced = m.stateWriteSnapshot({ force: true });
  assert.equal(forced.categories[0].count, 2);
  assert.equal(forced.categories[0].errors, 1);
  assert.equal(forced.categories[0].bytesSum, 6144);
  assert.equal(forced.categories[0].bytesMax, 4096);
  assert.equal(forced.categories[0].lastBytes, 4096);
  assert.equal(forced.categories[0].stringifyMsSum, 11.25);
  assert.equal(forced.categories[0].fsyncMsSum, 7);
  assert.equal(forced.categories[0].totalMsSum, 19.25);
  assert.ok(forced.categories[0].totalMsSum >= forced.categories[0].stringifyMsSum + forced.categories[0].fsyncMsSum);

  // Clean snapshot after window reuses cache when no writes happened.
  now += 2000;
  assert.equal(m.stateWriteSnapshot(), forced);
});

test('atomic() and writeSnapshot() handle pre-serialization timing and count all failure paths accurately', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'perf-state-faults-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  const findRow = (rows, category, mode) => rows.find(r => r.category === category && r.mode === mode);
  const snapNow = () => globalSnapshot({ forceStateWrites: true }).stateWrites.categories;

  // 1. Pre-serialized writeSnapshot must include external stringifyMs in totalMs (never stringifyMs > totalMs)
  const settingsFile = path.join(dir, 'settings.json');
  const beforeSettings = findRow(snapNow(), 'settings', 'snapshot');
  const beforeSettingsStr = beforeSettings?.stringifyMsSum || 0;
  const beforeSettingsTot = beforeSettings?.totalMsSum || 0;
  await writeSnapshot(settingsFile, null, '{"ok":true}', { stringifyMs: 25 });
  const afterSettings = findRow(snapNow(), 'settings', 'snapshot');
  const deltaStr = afterSettings.stringifyMsSum - beforeSettingsStr;
  const deltaTot = afterSettings.totalMsSum - beforeSettingsTot;
  assert.ok(deltaStr >= 24.99);
  assert.ok(deltaTot >= deltaStr);

  // 2. Failed writeSnapshot (destination is a directory) preserves error and counts as error, not ok
  const targetDir = path.join(dir, 'api-rate.json');
  fs.mkdirSync(targetDir);
  const beforeRateSnap = findRow(snapNow(), 'telegram_rate', 'snapshot');
  const beforeRateSnapCount = beforeRateSnap?.count || 0;
  const beforeRateSnapErr = beforeRateSnap?.errors || 0;
  await assert.rejects(writeSnapshot(targetDir, { retryAt: 1 }), /EISDIR|EPERM|EACCES/);
  const afterRateSnap = findRow(snapNow(), 'telegram_rate', 'snapshot');
  assert.equal(afterRateSnap.count, beforeRateSnapCount + 1);
  assert.equal(afterRateSnap.errors, beforeRateSnapErr + 1);

  // 3. Failed atomic() (unserializable BigInt and EISDIR destination) preserves error and counts as error
  const beforeRateAtomic = findRow(snapNow(), 'telegram_rate', 'atomic');
  const beforeRateAtomicCount = beforeRateAtomic?.count || 0;
  const beforeRateAtomicErr = beforeRateAtomic?.errors || 0;
  assert.throws(() => atomic(path.join(dir, 'api-rate.json'), { bad: 1n }), TypeError);
  assert.throws(() => atomic(targetDir, { ok: 1 }), /EISDIR|EPERM|EACCES/);
  const afterRateAtomic = findRow(snapNow(), 'telegram_rate', 'atomic');
  assert.equal(afterRateAtomic.count, beforeRateAtomicCount + 2);
  assert.equal(afterRateAtomic.errors, beforeRateAtomicErr + 2);

  // 4. AtomicStateStore.transact() serialization failure preserves error and counts as snapshot error
  const beforeErrStore = findRow(snapNow(), 'archive_layout', 'snapshot');
  const beforeErrStoreErr = beforeErrStore?.errors || 0;
  const layoutStore = new AtomicStateStore({ file: path.join(dir, 'archive-layout.json'), initial: { v: 1 } });
  await assert.rejects(layoutStore.transact(d => { d.bad = 1n; }), TypeError);
  const afterErrStore = findRow(snapNow(), 'archive_layout', 'snapshot');
  assert.equal(afterErrStore.errors, beforeErrStoreErr + 1);
});

test('atomic() and writeSnapshot() emit anonymized stateWrite telemetry without leaking payloads', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'perf-state-metrics-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  const xDir = path.join(dir, 'x');
  const relDir = path.join(dir, 'relationships');
  fs.mkdirSync(xDir, { recursive: true });
  fs.mkdirSync(relDir, { recursive: true });

  const workerFile = path.join(xDir, 'worker.json');
  const relFile = path.join(relDir, 'instagram-synthetic_acct_xyz.json');
  const settingsFile = path.join(dir, 'settings.json');
  const secretToken = 'SECRET_PAYLOAD_SHOULD_NEVER_APPEAR_IN_METRICS';

  const before = globalSnapshot({ forceStateWrites: true }).stateWrites.categories;
  const findRow = (rows, category, mode) => rows.find(r => r.category === category && r.mode === mode);
  const beforeX = findRow(before, 'x_worker', 'atomic')?.count || 0;
  const beforeRel = findRow(before, 'ig_relationships', 'snapshot')?.count || 0;
  const beforeSettings = findRow(before, 'settings', 'snapshot')?.count || 0;
  const beforeMissingErr = findRow(before, 'other', 'snapshot')?.errors || 0;

  const xPayload = { marker: secretToken, pending: { a: 1, b: 2 } };
  atomic(workerFile, xPayload);

  const relPayload = { target: 'synthetic_acct_xyz', secret: secretToken, streams: { followers: { count: 1 } } };
  await writeSnapshot(relFile, relPayload);

  const store = new AtomicStateStore({ file: settingsFile, initial: { version: 1, token: secretToken } });
  await store.transact(draft => { draft.version = 2; });

  await assert.rejects(
    writeSnapshot(path.join(dir, 'missing-dir', 'unknown.json'), { secret: secretToken }),
    /ENOENT/,
  );

  const snap = globalSnapshot({ forceStateWrites: true });
  const serializedSnap = JSON.stringify(snap);
  assert.ok(!serializedSnap.includes(secretToken));
  assert.ok(!serializedSnap.includes(dir));
  assert.ok(!serializedSnap.includes('synthetic_acct_xyz'));

  const xRow = findRow(snap.stateWrites.categories, 'x_worker', 'atomic');
  assert.equal(xRow.count, beforeX + 1);
  assert.equal(xRow.lastBytes, Buffer.byteLength(JSON.stringify(xPayload), 'utf8'));
  assert.ok(xRow.stringifyMsSum >= 0);
  assert.ok(xRow.fsyncMsSum >= 0);
  assert.ok(xRow.totalMsSum >= 0);

  const relRow = findRow(snap.stateWrites.categories, 'ig_relationships', 'snapshot');
  assert.equal(relRow.count, beforeRel + 1);
  assert.equal(relRow.lastBytes, Buffer.byteLength(JSON.stringify(relPayload), 'utf8'));

  const settingsRow = findRow(snap.stateWrites.categories, 'settings', 'snapshot');
  assert.equal(settingsRow.count, beforeSettings + 1);
  assert.ok(settingsRow.lastBytes > 0);

  const missingRow = findRow(snap.stateWrites.categories, 'other', 'snapshot');
  assert.equal(missingRow.errors, beforeMissingErr + 1);
});
