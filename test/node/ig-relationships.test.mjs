import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { relationshipPage, relationshipRequest, relationshipProfileRequest, exactRelationshipCount, InstagramRelationships, fetchRelationshipBatch, relationshipObservation } from '../../src/instagram/ig-relationships.mjs';

test('Instagram uses the server cursor and preserves string account IDs', () => {
  const page = relationshipPage({ status: 'ok', users: [{ pk_id: '90071992547409999', username: 'name' }], next_max_id: 'a+/=' });
  const spec = relationshipRequest({ direction: 'followers', cursor: page.cursor }, '123');
  assert.equal(spec.path, '/api/v1/friendships/123/followers/');
  assert.equal(new URLSearchParams(spec.search).get('max_id'), 'a+/=');
  assert.equal(page.items[0].id, '90071992547409999');
  assert.throws(() => relationshipPage({ status: 'ok', users: [{ pk: 90071992547409999, username: 'name' }] }));
});

test('Instagram reports a limited list even when the server omits a cursor', () => {
  assert.equal(relationshipPage({ status: 'ok', users: [], should_limit_list_of_followers: true }).limited, true);
});

test('Instagram records a missing cursor separately when the platform says there are more users', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'ig-rel-pagination-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const saves = [];
  const response = { status: 'ok', users: [{ pk_id: '1', username: 'one' }], has_more: true, big_list: false };
  const watcher = new InstagramRelationships({
    target: '123', username: 'account', env: {}, root: dir, stateDir: dir,
    control: { signal: new AbortController().signal }, log() {}, saver: async row => saves.push(row),
    fetcher: async () => ({ ...relationshipPage(response), expected: 1 }),
  });
  await watcher.tick();
  assert.equal(saves[0].complete, false);
  assert.equal(saves[0].diagnostics.reason, 'continuation_cursor_missing');
  assert.deepEqual(saves[0].diagnostics.endPage, {
    hasMore: true, bigList: false, followersLimited: false, followingLimited: false, hasCursor: false, members: 1,
  });
});

test('Instagram validates the profile API identity and uses the exact count for the requested direction', () => {
  const query = relationshipProfileRequest('123');
  assert.equal(query.path, '/api/graphql');
  assert.equal(query.variables.id, '123');
  const user = { pk: '123', username: 'Account', follower_count: 1234, following_count: 135 };
  assert.equal(exactRelationshipCount(user, '123', 'account', 'followers'), 1234);
  assert.equal(exactRelationshipCount(user, '123', 'account', 'following'), 135);
  assert.throws(() => exactRelationshipCount(user, '456', 'account', 'following'), /PROFILE_INVALID/);
  assert.throws(() => exactRelationshipCount(user, '123', 'other', 'following'), /PROFILE_INVALID/);
  assert.throws(() => exactRelationshipCount({ ...user, following_count: '1.2K' }, '123', 'account', 'following'), /COUNT_UNKNOWN/);
});

test('Instagram restores a saved cursor and writes duplicate and terminal evidence', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'ig-rel-state-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const member = id => ({ id, username: 'member' + id });
  const saves = [];
  const defaults = { target: '123', username: 'account', env: {}, root: dir,
    stateDir: dir, control: { signal: new AbortController().signal }, log() {}, saver: async row => saves.push(row) };
  const initial = new InstagramRelationships({ ...defaults,
    fetcher: async () => ({ items: [member('1')], cursor: 'next', expected: 3, limited: false }),
  });
  await initial.tick();
  const savedState = JSON.parse(await fs.readFile(initial.file, 'utf8'));
  savedState.streams[0].scan.pageSize = 200;
  await fs.writeFile(initial.file, JSON.stringify(savedState));
  const resumed = new InstagramRelationships({ ...defaults, fetcher: async plan => {
    assert.equal(plan.cursor, 'next');
    assert.equal(plan.cachedExpected, 3);
    assert.equal(plan.pageSize, 200);
    return { items: [member('1'), member('2')], cursor: '', expected: 3, limited: false };
  } });
  await resumed.restore();
  resumed.streams[0].due = 0;
  resumed.next = 0;
  await resumed.tick();
  assert.equal(saves.length, 1);
  assert.equal(saves[0].complete, false);
  assert.deepEqual(saves[0].diagnostics, { reason: 'end_of_list', pages: 2, rawRows: 3, duplicates: 1, startExpected: 3, pageSize: 200 });
});

test('Instagram keeps accepted pages and a retry cursor when a later page fails', async () => {
  const plan = { direction: 'followers', cursor: '', cachedExpected: null };
  const first = relationshipRequest(plan, '123');
  const calls = [];
  const result = await fetchRelationshipBatch({
    target: '123', plan, first, allowNext: query => calls.push(query.search),
    requestList: async query => {
      if (query === first) return { items: [{ id: '1', username: 'one' }], cursor: 'next', limited: false };
      throw Error('CATALOG_HTTP_429');
    },
    requestCount: async () => 4,
  });
  assert.equal(calls.length, 1);
  assert.equal(result.pages.length, 1);
  assert.equal(result.cursor, 'next');
  assert.equal(result.expected, 4);
  assert.equal(result.retryReason, 'CATALOG_HTTP_429');
});

test('Instagram continues through a duplicate or empty page with a fresh continuation cursor', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'ig-rel-empty-page-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const saves = [];
  const one = { pk_id: '1', username: 'one' };
  const two = { pk_id: '2', username: 'two' };
  const responses = new Map([
    ['', { users: [one], next_max_id: 'second' }],
    ['second', { users: [one], next_max_id: 'empty' }],
    ['empty', { users: [], has_more: true, next_max_id: 'last' }],
    ['last', { users: [two], has_more: false }],
  ]);
  const watcher = new InstagramRelationships({
    target: '123', username: 'account', env: {}, root: dir, stateDir: dir,
    control: { signal: new AbortController().signal }, log() {}, saver: async row => saves.push(row),
    fetcher: plan => fetchRelationshipBatch({
      target: '123', plan, first: relationshipRequest(plan, '123'), allowNext() {},
      requestCount: async () => 2,
      requestList: async spec => {
        const cursor = new URLSearchParams(spec.search).get('max_id') ?? '';
        return relationshipPage({ status: 'ok', ...responses.get(cursor) });
      },
    }),
  });
  await watcher.tick();
  assert.equal(saves.length, 0);
  assert.equal(watcher.streams[0].scan.cursor, 'last');
  watcher.streams[0].due = 0;
  watcher.next = 0;
  await watcher.tick();
  assert.equal(saves[0].complete, true);
  assert.deepEqual(saves[0].rows, { 1: 'one', 2: 'two' });
  assert.equal(saves[0].diagnostics.duplicates, 1);
  assert.equal(saves[0].diagnostics.endPage.hasMore, false);
});

test('Instagram can supplement a small short list but never treats combined passes as complete', () => {
  const members = (start, end) => Object.fromEntries(Array.from({ length: end-start+1 },
    (_, i) => [String(start+i), 'member'+(start+i)]));
  const initial = { startedAt: 10, pages: 4, rawRows: 100, endReason: 'end_of_list',
    startExpected: 100, expected: 100, rows: members(1, 80) };
  const first = relationshipObservation('followers', initial, 30);
  assert.equal(first.recheck.passes.length, 1);

  const second = relationshipObservation('followers',
    { ...initial, rows: members(21, 100), recheck: first.recheck }, 40);
  assert.equal(Object.keys(second.rows).length, 100);
  assert.equal(second.complete, false);
  assert.equal(second.recheck, null);
  assert.equal(second.diagnostics.reason, 'combined_observations');

  const changed = relationshipObservation('followers',
    { ...initial, rows: members(21, 100), expected: 101, startExpected: 101, recheck: first.recheck }, 40);
  assert.equal(Object.keys(changed.rows).length, 80);
  assert.equal(changed.recheck, null);
});
