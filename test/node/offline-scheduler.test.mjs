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

test('X activeNames filtering preserves multi-lane interleaving, readiness, and retry deadlines across accounts', () => {
  const index = new XPendingIndex();
  const pending = { alice: {}, bob: {}, carol: {} };
  function add(name, key, live, { at = now, retryAt = 0 } = {}) {
    const item = { at, recipients: live ? [{ userId: '100' }] : [], retryAt };
    pending[name][key] = item;
    index.add(name, key, { ...item });
  }
  function check(time, activeNames, expected) {
    const names = [...activeNames];
    const legacy = selectPendingLegacy(names, name => pending[name], time, 4);
    assert.deepEqual(legacy.map(row => `${row.name}:${row.key}`), expected, 'legacy');
    assert.deepEqual(index.select(time, 4, activeNames).map(row => `${row.name}:${row.key}`), expected, 'indexed');
  }

  // Inactive account (bob) has earliest ready jobs and earliest retry deadline.
  add('bob', 'bl1', true, { at: now - 30 });
  add('bob', 'bq1', false, { at: now - 25 });
  add('bob', 'br1', true, { at: now - 20, retryAt: now + 100 });
  add('alice', 'al1', true, { at: now - 10 });
  add('alice', 'aq1', false, { at: now - 9 });
  add('carol', 'cl1', true, { at: now - 8 });
  add('carol', 'cl2', true, { at: now - 7 });
  add('carol', 'cq1', false, { at: now - 6 });
  add('alice', 'ar1', true, { at: now - 5, retryAt: now + 500 });

  // Filtering to alice+carol skips bob while keeping 2 live + 1 quiet + 1 live interleaving.
  check(now, ['alice', 'carol'], ['alice:al1', 'carol:cl1', 'alice:aq1', 'carol:cl2']);
  assert.equal(index.hasReady(now, new Set(['alice', 'carol'])), true);
  assert.equal(index.earliestRetryAt(['alice', 'carol']), now + 500);

  // Skipped bob entries must remain intact in both ready and retry heaps.
  check(now, ['alice', 'bob', 'carol'], ['bob:bl1', 'alice:al1', 'bob:bq1', 'carol:cl1']);
  assert.equal(index.earliestRetryAt(['alice', 'bob', 'carol']), now + 100);

  // When only inactive bob has ready work and active alice only has a future retry,
  // readiness and wake delay must reflect activeNames alone.
  for (const [name, key] of [['alice', 'al1'], ['alice', 'aq1']]) {
    delete pending[name][key];
    index.remove(name, key);
  }
  assert.equal(index.hasReady(now, ['alice']), false);
  assert.equal(index.hasReady(now, ['alice', 'bob']), true);
  assert.equal(computeNextWakeMs({
    now,
    hasReadyPending: index.hasReady(now, ['alice']),
    dueTimestamps: [index.earliestRetryAt(['alice'])],
  }), 500);
});

test('X wakes for revised earlier and later retry deadlines, ignoring cancelled and superseded jobs', () => {
  const { index, pending, add, remove, check } = pendingFixture();
  add('cancelled', true, now + 200);
  add('later', true);
  add('earlier', true, now + 1200);
  check(now, ['later']);
  for (const delay of [500, 900]) {
    Object.assign(pending.later, { lastAttempt: now, retryAt: now + delay });
    index.markAttempt('alice', 'later', now, now + delay);
  }
  assert.equal(index.earliestRetryAt(), now + 200);
  remove('cancelled');
  const wake = time => computeNextWakeMs({
    now: time, hasReadyPending: index.hasReady(time), dueTimestamps: [index.earliestRetryAt()],
  });
  assert.equal(wake(now), 900);

  // Pulling a retry deadline earlier must update retryHeap immediately and ignore the stale 1200ms entry.
  Object.assign(pending.earlier, { lastAttempt: now, retryAt: now + 300 });
  index.markAttempt('alice', 'earlier', now, now + 300);
  assert.equal(index.earliestRetryAt(), now + 300);
  assert.equal(wake(now), 300);
  check(now + 299, []);
  assert.equal(index.hasReady(now + 299), false);
  assert.equal(wake(now + 300), 0);
  check(now + 300, ['earlier']);
  remove('earlier');
  assert.equal(index.earliestRetryAt(), now + 900);

  check(now + 500, []);
  add('new', false);
  check(now + 501, ['new']);
  remove('new');
  check(now + 899, []);
  assert.equal(index.hasReady(now + 899), false);
  assert.equal(wake(now + 900), 0);
  check(now + 900, ['later']);
  assert.equal(index.earliestRetryAt(), null);
  remove('later');

  // Clearing a future retryAt to 0 makes the job immediately ready and ignores the superseded retry node.
  add('promoted', true, now + 2000);
  assert.equal(index.earliestRetryAt(), now + 2000);
  assert.equal(index.hasReady(now + 900), false);
  Object.assign(pending.promoted, { lastAttempt: now + 900, retryAt: 0 });
  index.markAttempt('alice', 'promoted', now + 900, 0);
  assert.equal(index.earliestRetryAt(), null);
  assert.equal(wake(now + 900), 0);
  check(now + 900, ['promoted']);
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
    if (dispatcher) {
      assert.deepEqual(dispatcher.stats, { scans: 1, reads: 8, cacheHits: 0 });
    }
  }
});

test('TikTokDelivery.drain enforces minScanIntervalMs rescan, cache accounting, and retry deadlines', async t => {
  let clock = now;
  t.mock.method(Date, 'now', () => clock);
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'offline-drain-retry-'));
  t.after(() => fs.rmSync(base, { recursive: true, force: true }));
  const stateDir = path.join(base, 'state');
  const events = path.join(stateDir, 'tiktok/events');
  const root = path.join(base, 'downloads');
  fs.mkdirSync(events, { recursive: true });
  fs.mkdirSync(root, { recursive: true });

  const notifications = Object.fromEntries(['video', 'post', 'story'].map(kind =>
    [kind, { enabled: true, since: 1 }]));
  const alice = { generation: 'g1', joinedAt: 1, notifications };
  const settings = { allowedIds: ['100'], users: { 100: { tiktokTargets: { alice } } } };

  const eventName = digit => digit.repeat(64) + '.json';
  const writeEvent = (digit, kind, text) => {
    const name = eventName(digit);
    fs.writeFileSync(path.join(events, name), JSON.stringify({
      username: 'alice',
      kind,
      at: now,
      text,
      recipients: [{ userId: '100', generation: 'g1' }],
      files: [],
    }));
    return name;
  };

  const retryPost = writeEvent('1', 'post', 'retry-post');
  const readyNotice = writeEvent('2', 'notice', 'ready-notice');
  const removedPost = writeEvent('3', 'post', 'removed-before-rescan');
  const badStory = eventName('4');
  fs.writeFileSync(path.join(events, badStory), '{invalid-json');

  const delivery = new TikTokDelivery({
    dir: path.join(stateDir, 'control'),
    stateDir,
    root,
    settings: () => settings,
    probe: async () => null,
    log: () => {},
  });
  const dispatcher = new TikTokEventDispatcher(events, {
    minScanIntervalMs: 100,
    backoffMs: 500,
    logFn: () => {},
  });

  let failRetryPost = true;
  const sent = [];
  const calls = [];
  const client = {
    async call(method, body, { beforeRequest }) {
      calls.push(body.text);
      beforeRequest();
      if (body.text === 'retry-post' && failRetryPost) {
        throw Error('TELEGRAM_ERROR_429');
      }
      sent.push(body.text);
      return { message_id: sent.length };
    },
  };
  const drain = lane => delivery.drain(client, { lane, dispatcher });

  // Initial scan at t=0: reads all 4 files (3 valid + 1 malformed), delivers notice, backs off malformed event.
  assert.equal(await drain('notice'), false);
  assert.deepEqual(sent, ['ready-notice']);
  assert.equal(fs.existsSync(path.join(events, readyNotice)), false);
  assert.equal(dispatcher.hasBackedOffBadEvents, true);
  assert.deepEqual(dispatcher.stats, { scans: 1, reads: 4, cacheHits: 0 });

  // Within minScanIntervalMs (t=50, t=99): disk additions and removals are not observed until rescan.
  clock = now + 50;
  fs.unlinkSync(path.join(events, removedPost));
  const addedStory = writeEvent('5', 'story', 'added-story');
  assert.equal(await drain('story'), false);
  assert.deepEqual(sent, ['ready-notice']);
  assert.deepEqual(dispatcher.stats, { scans: 1, reads: 4, cacheHits: 0 });

  clock = now + 99;
  assert.equal(await drain('story'), false);
  assert.deepEqual(dispatcher.entriesForLane('content').map(row => row.name), [retryPost, removedPost]);
  assert.deepEqual(sent, ['ready-notice']);
  assert.deepEqual(dispatcher.stats, { scans: 1, reads: 4, cacheHits: 0 });

  // At t=100 (=== minScanIntervalMs), rescan reads addedStory (+1 read), drops unlinked removedPost,
  // reuses cache for retryPost (+1 cacheHit), and still skips backed-off badStory.
  clock = now + 100;
  assert.equal(await drain('story'), false);
  assert.deepEqual(dispatcher.entriesForLane('content').map(row => row.name), [retryPost]);
  assert.deepEqual(sent, ['ready-notice', 'added-story']);
  assert.equal(fs.existsSync(path.join(events, addedStory)), false);
  assert.equal(dispatcher.hasBackedOffBadEvents, true);
  assert.deepEqual(dispatcher.stats, { scans: 2, reads: 5, cacheHits: 1 });

  // Content lane at t=150 (within minScanIntervalMs from t=100): no rescan; retryPost fails with 429 -> retryAt = now + 30_150.
  clock = now + 150;
  assert.equal(await drain('content'), false);
  assert.deepEqual(calls, ['ready-notice', 'added-story', 'retry-post']);
  assert.equal(fs.existsSync(path.join(events, retryPost)), true);
  assert.deepEqual(dispatcher.stats, { scans: 2, reads: 5, cacheHits: 1 });

  // Repair badStory on disk; before its backoff deadline (t=399 < 500), rescan still skips it (no new read),
  // while retryPost hits cache again.
  writeEvent('4', 'story', 'repaired-story');
  clock = now + 399;
  assert.equal(await drain('story'), false);
  assert.deepEqual(sent, ['ready-notice', 'added-story']);
  assert.equal(dispatcher.hasBackedOffBadEvents, true);
  assert.deepEqual(dispatcher.stats, { scans: 3, reads: 5, cacheHits: 2 });

  // At t=500 (=== backoffMs, and 101ms since t=399 >= minScanIntervalMs), rescan reads repaired badStory,
  // clears hasBackedOffBadEvents, and drain delivers and unlinks it.
  clock = now + 500;
  assert.equal(await drain('story'), true);
  assert.deepEqual(sent, ['ready-notice', 'added-story', 'repaired-story']);
  assert.equal(fs.existsSync(path.join(events, badStory)), false);
  assert.equal(dispatcher.hasBackedOffBadEvents, false);
  assert.deepEqual(dispatcher.stats, { scans: 4, reads: 6, cacheHits: 3 });

  // Allow retryPost to succeed once its receipt retryAt (now + 30_150) arrives.
  failRetryPost = false;

  // 1ms before entry.retryAt (t=30_149): rescan hits cache for retryPost, but drain must NOT call Telegram yet.
  clock = now + 30_149;
  assert.equal(await drain('content'), false);
  assert.deepEqual(calls, ['ready-notice', 'added-story', 'retry-post', 'repaired-story']);
  assert.equal(fs.existsSync(path.join(events, retryPost)), true);
  assert.deepEqual(dispatcher.stats, { scans: 5, reads: 6, cacheHits: 4 });

  // At exact entry.retryAt (t=30_150): within minScanIntervalMs (no rescan), cached queue delivers retryPost.
  clock = now + 30_150;
  assert.equal(await drain('content'), true);
  assert.deepEqual(calls, ['ready-notice', 'added-story', 'retry-post', 'repaired-story', 'retry-post']);
  assert.deepEqual(sent, ['ready-notice', 'added-story', 'repaired-story', 'retry-post']);
  assert.deepEqual(fs.readdirSync(events), []);
  assert.deepEqual(dispatcher.stats, { scans: 5, reads: 6, cacheHits: 4 });
});
