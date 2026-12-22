import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { XPendingIndex, XHistoryKeyIndex, selectPendingLegacy } from '../../src/x/x-pending-index.mjs';
import { XWatcher } from '../../src/x/x-watch.mjs';

function makeRng(seed = 123456789) {
  let x = seed >>> 0;
  return () => {
    x ^= x << 13;
    x ^= x >>> 17;
    x ^= x << 5;
    return (x >>> 0) / 0x100000000;
  };
}

test('XPendingIndex matches selectPendingLegacy identically across 10,000 randomized operations', () => {
  const rng = makeRng(20261222);
  const allNames = ['alice', 'bob', 'carol', 'dave', 'erin'];
  const accounts = Object.fromEntries(allNames.map(n => [n, {}]));
  const index = new XPendingIndex();
  let now = 1_700_000_000_000;
  let idCounter = 1;

  // Seed initial items with unique (lastAttempt, at) to avoid arbitrary tie differences across accounts.
  for (let i = 0; i < 400; i++) {
    const name = allNames[i % allNames.length];
    const key = `post:${idCounter++}`;
    const p = {
      at: now - Math.floor(rng() * 100_000) * 1000 - i,
      lastAttempt: rng() < 0.3 ? now - Math.floor(rng() * 10_000) * 1000 - i : 0,
      retryAt: rng() < 0.15 ? now + Math.floor(rng() * 50_000) + 1 : 0,
      recipients: rng() < 0.2 ? [{ userId: '100', generation: 'g1' }] : [],
    };
    accounts[name][key] = p;
    index.add(name, key, p);
  }

  for (let step = 0; step < 10_000; step++) {
    now += Math.floor(rng() * 2000);
    const op = rng();
    if (op < 0.35) {
      // Add new pending job
      const name = allNames[Math.floor(rng() * allNames.length)];
      const key = `post:${idCounter++}`;
      const p = {
        at: now + idCounter,
        lastAttempt: 0,
        retryAt: rng() < 0.1 ? now + Math.floor(rng() * 20_000) + 1 : 0,
        recipients: rng() < 0.15 ? [{ userId: '100', generation: 'g1' }] : [],
      };
      accounts[name][key] = p;
      index.add(name, key, p);
    } else if (op < 0.70) {
      // Run selection and verify exact equivalence
      const activeNames = rng() < 0.85 ? allNames : allNames.slice(0, 3);
      const expected = selectPendingLegacy(activeNames, n => accounts[n], now, 50);
      const actual = index.select(now, 50, activeNames);
      assert.deepEqual(
        actual.map(x => `${x.name}:${x.key}`),
        expected.map(x => `${x.name}:${x.key}`),
        `mismatch at step ${step}`,
      );
      // Simulate completing or retrying top few items
      for (const item of actual.slice(0, 3)) {
        item.p.lastAttempt = now;
        if (rng() < 0.3) {
          item.p.retryAt = now + 30_000;
          index.update(item.name, item.key, item.p);
        } else {
          delete accounts[item.name][item.key];
          index.remove(item.name, item.key);
        }
      }
    } else {
      // Remove a random item if present
      const name = allNames[Math.floor(rng() * allNames.length)];
      const keys = Object.keys(accounts[name]);
      if (keys.length) {
        const key = keys[Math.floor(rng() * keys.length)];
        delete accounts[name][key];
        index.remove(name, key);
      }
    }
  }
});

test('XHistoryKeyIndex incrementally syncs archiveKeys and removes reported jobs', () => {
  const idx = new XHistoryKeyIndex();
  const job = { id: 'j1', username: 'alice', reported: false, archiveKeys: ['post:1', 'post:2'] };
  const history = { j1: job };
  idx.sync(history);
  assert.equal(idx.jobsFor('alice', 'post:1')?.has(job), true);
  assert.equal(idx.jobsFor('alice', 'post:3'), null);

  job.archiveKeys.push('post:3');
  idx.sync(history);
  assert.equal(idx.jobsFor('alice', 'post:3')?.has(job), true);

  // Replacing archiveKeys array must remove orphaned old keys
  job.archiveKeys = ['post:4'];
  idx.sync(history);
  assert.equal(idx.jobsFor('alice', 'post:1'), null);
  assert.equal(idx.jobsFor('alice', 'post:4')?.has(job), true);

  job.reported = true;
  idx.sync(history);
  assert.equal(idx.jobsFor('alice', 'post:4'), null);
});

test('XWatcher with X_SCHEDULER=indexed rebuilds on restart, handles retries, and updates history progress', async t => {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'x-indexed-'));
  t.after(() => fs.rmSync(base, { recursive: true, force: true }));
  const stateDir = path.join(base, 'state');
  const root = path.join(base, 'downloads');
  fs.mkdirSync(root);

  const sub = { generation: 'g1', joinedAt: 1, notifications: Object.fromEntries(['post', 'repost', 'reply', 'quote'].map(k => [k, { enabled: true, since: 1 }])) };
  const settings = { ownerId: '100', allowedIds: ['100'], users: { 100: { xTargets: { alice: sub } } }, xRequests: {} };
  let shouldFailId = '2';
  const savedIds = [];
  const archive = {
    save: async event => {
      if (event.statusId === shouldFailId) throw Error('X_NETWORK_ERROR');
      savedIds.push(event.statusId);
      return { username: 'alice', kind: event.kind, contentId: event.statusId, url: event.url, caption: event.text, files: [], errors: [] };
    },
  };
  const post = id => ({ type: 'status', id, author: { screen_name: 'alice' }, text: `post ${id}`, created_timestamp: 1700000000 + Number(id), url: `https://x.com/alice/status/${id}` });
  let payload = { code: 200, results: [post('1')] };
  const fetchImpl = async () => new Response(JSON.stringify(payload));
  const env = { X_CHECK_INTERVAL_SECONDS: '60', X_SCHEDULER: 'indexed' };

  const w1 = new XWatcher({ stateDir, root, settings: () => settings, fetchImpl, archive, env });
  await w1.pollAccount('alice', 1000);
  await w1.archivePending(1000);
  assert.deepEqual(savedIds, ['1']);

  payload = { code: 200, results: [post('2'), post('3')] };
  await w1.pollAccount('alice', 70_000);
  const histId = '11111111-1111-1111-1111-111111111111';
  w1.state.history[histId] = { id: histId, username: 'alice', status: 'complete', reported: false, requestIds: [], userIds: ['100'], archiveKeys: ['post:3'], archiveUpdatedAt: 0 };
  await w1.archivePending(70_000);
  assert.deepEqual(savedIds, ['1', '3']);
  assert.equal(w1.state.history[histId].archiveUpdatedAt, 70_000);
  assert.ok(w1.account('alice').pending['post:2']);

  // Simulate process restart and rebuild index from persisted worker.json
  const w2 = new XWatcher({ stateDir, root, settings: () => settings, fetchImpl, archive, env });
  shouldFailId = '';
  // Before retryAt, nothing should run
  await w2.archivePending(70_000 + 100_000);
  assert.deepEqual(savedIds, ['1', '3']);
  // After retryAt (+300s), post:2 should succeed and be removed
  await w2.archivePending(70_000 + 300_000);
  assert.deepEqual(savedIds, ['1', '3', '2']);
  assert.equal(Object.keys(w2.account('alice').pending).length, 0);

  // Invalid X_SCHEDULER fails closed
  assert.throws(() => new XWatcher({ stateDir, root, settings: () => settings, fetchImpl, archive, env: { X_SCHEDULER: 'bogus' } }), /X_INVALID_SCHEDULER/);
});
