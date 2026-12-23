import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { XPendingIndex, selectPendingLegacy } from '../../src/x/x-pending-index.mjs';
import { computeNextWakeMs } from '../../src/x/x-scheduler.mjs';
import { TikTokEventDispatcher } from '../../src/telegram/event-dispatcher.mjs';
import { TikTokDelivery } from '../../src/tiktok/tiktok-delivery.mjs';

const now = 1_700_000_000_000;

function pendingFixture() {
  const index = new XPendingIndex();
  const pending = {};
  function add(key, live, retryAt = 0) {
    const item = { at: now, recipients: live ? [{ userId: '100' }] : [], retryAt };
    pending[key] = item;
    index.add('alice', key, { ...item });
  }
  function remove(key) {
    delete pending[key];
    index.remove('alice', key);
  }
  function check(time, expected) {
    const legacy = selectPendingLegacy(['alice'], () => pending, time, 4);
    assert.deepEqual(legacy.map(row => row.key), expected, 'legacy');
    assert.deepEqual(index.select(time, 4).map(row => row.key), expected, 'indexed');
  }
  return { index, pending, add, remove, check };
}

test('X keeps insertion order for tied jobs and reserves quiet capacity across busy live batches', () => {
  const { add, remove, check } = pendingFixture();
  for (const key of ['q3', 'q1', 'q2']) add(key, false);
  for (const key of ['l4', 'l2', 'l3', 'l1']) add(key, true);
  check(now, ['l4', 'l2', 'q3', 'l3']);
  for (const key of ['l4', 'l2', 'q3', 'l3']) remove(key);
  for (const key of ['l5', 'l6', 'l7']) add(key, true);
  check(now, ['l1', 'l5', 'q1', 'l6']);
});

test('X admits a new live job immediately despite a full quiet backlog', () => {
  const { add, remove, check } = pendingFixture();
  for (let i = 0; i < 9; i++) add('q' + i, false);
  check(now, ['q0', 'q1', 'q2', 'q3']);
  for (let i = 0; i < 4; i++) remove('q' + i);
  add('live', true);
  check(now, ['live', 'q4', 'q5', 'q6']);
});

test('X wakes for the revised retry deadline, ignoring cancelled and superseded jobs', () => {
  const { index, pending, add, remove, check } = pendingFixture();
  add('cancelled', true, now + 200);
  add('retry', true);
  check(now, ['retry']);
  for (const delay of [500, 900]) {
    Object.assign(pending.retry, { lastAttempt: now, retryAt: now + delay });
    index.markAttempt('alice', 'retry', now, now + delay);
  }
  assert.equal(index.earliestRetryAt(), now + 200);
  remove('cancelled');
  const wake = time => computeNextWakeMs({
    now: time, hasReadyPending: index.hasReady(time), dueTimestamps: [index.earliestRetryAt()],
  });
  assert.equal(wake(now), 900);
  check(now + 500, []);
  add('new', false);
  check(now + 501, ['new']);
  remove('new');
  check(now + 899, []);
  assert.equal(index.hasReady(now + 899), false);
  assert.equal(wake(now + 900), 0);
  check(now + 900, ['retry']);
  assert.equal(index.earliestRetryAt(), null);
});

test('TikTok lanes and unified dispatch preserve exact order while a video upload is pending', async t => {
  t.mock.method(Date, 'now', () => now);
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'offline-lanes-'));
  t.after(() => fs.rmSync(base, { recursive: true, force: true }));
  const notifications = Object.fromEntries(['video', 'post', 'story'].map(kind =>
    [kind, { enabled: true, since: 1 }]));
  const alice = { generation: 'g1', joinedAt: 1, notifications };
  const settings = { allowedIds: ['100'], users: { 100: { tiktokTargets: { alice } } } };

  for (const mode of ['lanes', 'unified']) {
    const stateDir = path.join(base, mode);
    const events = path.join(stateDir, 'tiktok/events');
    const root = path.join(stateDir, 'downloads');
    const video = 'tiktok/alice/live/sample.mp4';
    fs.mkdirSync(events, { recursive: true });
    fs.mkdirSync(path.dirname(path.join(root, video)), { recursive: true });
    fs.writeFileSync(path.join(root, video), 'synthetic');
    const kinds = ['video', 'story', 'notice', 'post', 'notice', 'post', 'story', 'video'];
    // Reverse creation order. Filenames determine order within each lane.
    for (const [id, kind] of [...kinds.entries()].reverse()) {
      const name = String(id).padStart(64, '0') + '.json';
      fs.writeFileSync(path.join(events, name), JSON.stringify({
        username: 'alice', kind, at: now, text: kind + id,
        recipients: [{ userId: '100', generation: 'g1' }],
        files: kind === 'video' ? [video] : [],
      }));
    }
    const delivery = new TikTokDelivery({
      dir: path.join(stateDir, 'control'), stateDir, root, settings: () => settings,
      probe: async () => null, log: () => {},
    });
    const dispatcher = mode === 'unified' ? new TikTokEventDispatcher(events) : null;
    const started = Promise.withResolvers();
    const release = Promise.withResolvers();
    const sent = [];
    const client = {
      async call(method, body, { beforeRequest }) {
        beforeRequest();
        if (method === 'sendVideo') {
          started.resolve();
          await release.promise;
        }
        return { message_id: sent.push(body.text ?? body.caption) };
      },
    };
    const drain = lane => delivery.drain(client, { lane, dispatcher });
    const videos = drain('video');
    try {
      await Promise.race([started.promise, videos.then(() => assert.fail('video never started'))]);
      for (const lane of ['story', 'notice', 'content']) assert.equal(await drain(lane), true, lane);
      assert.deepEqual(sent, ['story1', 'story6', 'notice2', 'notice4', 'post3', 'post5'], mode);
    } finally {
      release.resolve();
      assert.equal(await videos, true);
    }
    assert.deepEqual(sent, ['story1', 'story6', 'notice2', 'notice4', 'post3', 'post5', 'video0', 'video7'], mode);
    assert.deepEqual(fs.readdirSync(events), []);
    if (dispatcher) assert.equal(dispatcher.stats.scans, 1);
  }
});

test('TikTok rescans reflect added and removed events and retry only at the deadline', t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'offline-rescan-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const dispatcher = new TikTokEventDispatcher(dir, { minScanIntervalMs: 100 });
  function add(id, kind) {
    const name = id.repeat(64) + '.json';
    fs.writeFileSync(path.join(dir, name), JSON.stringify({
      username: 'alice', kind, at: now, text: id, recipients: [], files: [],
    }));
    return name;
  }
  const names = time => dispatcher.entriesForLane('all', time).map(row => row.name);
  const retry = add('1', 'post');
  const removed = add('3', 'notice');
  assert.deepEqual(names(now), [retry, removed]);
  dispatcher.markBad(retry, now + 200);
  fs.unlinkSync(path.join(dir, removed));
  const added = add('2', 'story');
  assert.deepEqual(names(now + 99), [removed]);
  assert.deepEqual(names(now + 100), [added]);
  assert.equal(dispatcher.hasBackedOffBadEvents, true);
  assert.deepEqual(names(now + 199), [added]);
  assert.deepEqual(names(now + 200), [retry, added]);
  assert.equal(dispatcher.hasBackedOffBadEvents, false);
});
