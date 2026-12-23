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
  const cases = [
    ['/app/control/settings.json', 'settings'],
    ['/app/state/health.json', 'health'],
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
    ['/app/control/x-delivery.json', 'telegram_delivery'],
    ['/app/control/manual-delivery.json', 'telegram_delivery'],
    ['/app/control/tiktok-delivery-video.json', 'telegram_delivery'],
    ['/app/control/rate.json', 'telegram_rate'],
    ['/app/state/x/events/' + 'a'.repeat(64) + '.json', 'event_queue'],
    ['/app/state/monitor/outbox/1700000-uuid.json', 'event_queue'],
    ['/downloads/x/alice/media_manifest.json', 'media_manifest'],
    ['/downloads/manual/post/manifest.json', 'media_manifest'],
    ['/app/watchdog-state/watchdog.json', 'watchdog'],
    ['/tmp/private-user-secret/unknown.json', 'other'],
    ['', 'other'],
  ];
  for (const [file, expected] of cases) {
    const actual = classifyStateFile(file);
    assert.equal(actual, expected, `expected ${file} -> ${expected}`);
    assert.ok(STATE_CATEGORIES.has(actual));
    assert.ok(!actual.includes('alice'));
    assert.ok(!actual.includes('secret'));
  }
});

test('recordStateWrite validates dimensions, aggregates stats, and throttles snapshots', () => {
  let now = 10000;
  const m = new PerformanceMetrics({ stateWriteThrottleMs: 1000, clock: () => now });

  assert.throws(() => m.recordStateWrite({ category: 'target:alice', mode: 'atomic', bytes: 10 }), /INVALID_STATE_WRITE_METRIC/);
  assert.throws(() => m.recordStateWrite({ category: 'settings', mode: 'bad', bytes: 10 }), /INVALID_STATE_WRITE_METRIC/);
  assert.throws(() => m.recordStateWrite({ category: 'settings', mode: 'atomic', outcome: 'bad', bytes: 10 }), /INVALID_STATE_WRITE_METRIC/);
  assert.throws(() => m.recordStateWrite({ category: 'settings', mode: 'atomic', bytes: Number.NaN }), /INVALID_STATE_WRITE_METRIC/);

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
    stringifyMs: -1,
    fsyncMs: 2.5,
    totalMs: 5.0,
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
  assert.equal(forced.categories[0].stringifyMsSum, 1.25);
  assert.equal(forced.categories[0].fsyncMsSum, 7);
  assert.equal(forced.categories[0].totalMsSum, 11.75);

  // Clean snapshot after window reuses cache when no writes happened.
  now += 2000;
  assert.equal(m.stateWriteSnapshot(), forced);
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
