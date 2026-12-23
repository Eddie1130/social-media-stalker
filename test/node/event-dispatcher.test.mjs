import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { TikTokEventDispatcher, resolveDispatcherMode } from '../../src/telegram/event-dispatcher.mjs';
import { TikTokDelivery } from '../../src/tiktok/tiktok-delivery.mjs';
import { PersonalDelivery } from '../../src/telegram/telegram-delivery.mjs';

const hashName = tag => `${createHash('sha256').update(tag).digest('hex')}.json`;

test('TikTokEventDispatcher scans once across 4 lanes, caches unchanged files, and backs off malformed events', t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'tt-dispatch-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));

  const writeEvent = (tag, kind) => {
    const name = hashName(tag);
    fs.writeFileSync(path.join(dir, name), JSON.stringify({
      username: 'alice',
      kind,
      at: 1_700_000_000_000,
      recipients: [{ userId: '100', generation: 'g1' }],
      text: `sample ${kind}`,
      files: [],
    }));
    return name;
  };

  const nNotice = writeEvent('n1', 'notice');
  const nVideo = writeEvent('v1', 'video');
  const nPost = writeEvent('p1', 'post');
  const nStory = writeEvent('s1', 'story');
  const nBad = hashName('bad1');
  fs.writeFileSync(path.join(dir, nBad), '{not-valid-json');

  const logs = [];
  const dispatcher = new TikTokEventDispatcher(dir, {
    minScanIntervalMs: 500,
    backoffMs: 60_000,
    logFn: (event, data) => logs.push({ event, data }),
  });

  const now = 10_000;
  assert.deepEqual(dispatcher.entriesForLane('notice', now).map(e => e.name), [nNotice]);
  assert.deepEqual(dispatcher.entriesForLane('video', now + 10).map(e => e.name), [nVideo]);
  assert.deepEqual(dispatcher.entriesForLane('content', now + 20).map(e => e.name), [nPost]);
  assert.deepEqual(dispatcher.entriesForLane('story', now + 30).map(e => e.name), [nStory]);

  assert.equal(dispatcher.stats.scans, 1);
  assert.equal(dispatcher.stats.reads, 5); // 4 valid + 1 bad read once
  assert.equal(dispatcher.hasBackedOffBadEvents, true);
  assert.equal(logs.length, 1);

  // Subsequent scan after interval reuses cache and skips backed-off malformed file
  dispatcher.entriesForLane('story', now + 1000);
  assert.equal(dispatcher.stats.scans, 2);
  assert.equal(dispatcher.stats.reads, 5);
  assert.equal(dispatcher.stats.cacheHits, 4);

  dispatcher.markRemoved(nStory);
  fs.unlinkSync(path.join(dir, nStory));
  assert.deepEqual(dispatcher.entriesForLane('story', now + 1010), []);
});

test('TikTokDelivery with unified dispatcher delivers notice/story independently of video lane', async t => {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'tt-delivery-unified-'));
  t.after(() => fs.rmSync(base, { recursive: true, force: true }));
  const dir = path.join(base, 'control');
  const stateDir = path.join(base, 'state');
  const root = path.join(base, 'downloads');
  const eventsDir = path.join(stateDir, 'tiktok/events');
  fs.mkdirSync(dir, { recursive: true });
  fs.mkdirSync(eventsDir, { recursive: true });
  fs.mkdirSync(root, { recursive: true });

  const settings = {
    ownerId: '100',
    allowedIds: ['100'],
    users: {
      100: {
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

  const nNotice1 = hashName('notice-ev-1');
  const nNotice2 = hashName('notice-ev-2');
  const nVideo = hashName('video-ev');
  fs.writeFileSync(path.join(eventsDir, nNotice1), JSON.stringify({
    username: 'alice',
    kind: 'notice',
    noticeKey: 'live-monitor:alice:1',
    at: 1000,
    recipients: [{ userId: '100', generation: 'g1' }],
    text: 'hello notice 1',
    files: [],
  }));
  fs.writeFileSync(path.join(eventsDir, nNotice2), JSON.stringify({
    username: 'alice',
    kind: 'notice',
    noticeKey: 'live-monitor:alice:2',
    at: 1001,
    recipients: [{ userId: '100', generation: 'g1' }],
    text: 'hello notice 2',
    files: [],
  }));
  fs.writeFileSync(path.join(eventsDir, nVideo), JSON.stringify({
    username: 'alice',
    kind: 'video',
    at: 1000,
    recipients: [{ userId: '100', generation: 'g1' }],
    text: 'video caption',
    files: ['tiktok/alice/live/missing.mp4'],
  }));

  const sent = [];
  const client = {
    call: async (method, body) => {
      sent.push({ method, body });
      return { message_id: sent.length };
    },
  };
  const delivery = new TikTokDelivery({ dir, stateDir, root, settings: () => settings, log: () => {} });
  const dispatcher = new TikTokEventDispatcher(eventsDir, { logFn: () => {} });

  // Both notice events in the same lane must be delivered in a single drain (no splice-skip bug)
  const noticeOk = await delivery.drain(client, { lane: 'notice', dispatcher });
  assert.equal(noticeOk, true);
  assert.equal(sent.length, 2);
  assert.equal(fs.existsSync(path.join(eventsDir, nNotice1)), false);
  assert.equal(fs.existsSync(path.join(eventsDir, nNotice2)), false);
  // Video event untouched until video lane drains it
  assert.equal(fs.existsSync(path.join(eventsDir, nVideo)), true);

  assert.equal(resolveDispatcherMode({}), 'lanes');
  assert.equal(resolveDispatcherMode({ TELEGRAM_DISPATCHER: 'unified' }), 'unified');
  assert.throws(() => resolveDispatcherMode({ TELEGRAM_DISPATCHER: 'bad' }), /TELEGRAM_INVALID_DISPATCHER/);
});

test('PersonalDelivery coalesces ineligible task cleanup while keeping write-ahead barrier on send', async t => {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'personal-coalesce-'));
  t.after(() => fs.rmSync(base, { recursive: true, force: true }));
  const dir = path.join(base, 'control');
  const stateDir = path.join(base, 'state');
  fs.mkdirSync(dir, { recursive: true });
  fs.mkdirSync(stateDir, { recursive: true });

  const settings = { ownerId: '100', allowedIds: ['100'], users: { 100: { targets: {} } } };
  const delivery = new PersonalDelivery({ dir, stateDir, root: base, settings: () => settings, log: () => {} });

  // Seed 5 ineligible tasks (revoked user)
  for (let i = 0; i < 5; i++) {
    delivery.state.pending[`k${i}`] = {
      userId: '999',
      type: 'alert',
      at: 1000 + i,
      method: 'sendMessage',
      body: { chat_id: '999', text: 'x' },
      failures: 0,
      retryAt: 0,
    };
  }

  let persistCalls = 0;
  const origPersist = delivery.persist.bind(delivery);
  delivery.persist = opts => {
    if (!opts || opts.barrier !== false) persistCalls++;
    return origPersist(opts);
  };

  await delivery.drain({ call: async () => ({}) });
  assert.equal(Object.keys(delivery.state.pending).length, 0);
  // All 5 ineligible removals coalesced into a single flush at drain exit
  assert.equal(persistCalls, 1);

  // Clearing a persisted inflight marker after a rejected error (e.g., 429) must durably barrier
  delivery.state.pending['k_retry'] = {
    userId: '100',
    type: 'alert',
    scope: { id: 'a1', text: 'err', at: 1000 },
    at: 1000,
    method: 'sendMessage',
    body: { chat_id: '100', text: 'err' },
    failures: 0,
    retryAt: 0,
  };
  persistCalls = 0;
  await delivery.drain({
    call: async (_method, _body, opts) => {
      await opts?.beforeRequest?.();
      throw Error('TELEGRAM_ERROR_429');
    },
  });
  // 1 barrier for inflight=true + 1 barrier for clearing inflight on rejected error
  assert.equal(persistCalls, 2);
  const onDisk = JSON.parse(fs.readFileSync(delivery.file, 'utf8'));
  assert.equal(onDisk.pending.k_retry.inflight, undefined);
  assert.equal(onDisk.pending.k_retry.uncertain, undefined);
});
