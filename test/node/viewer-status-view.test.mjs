import assert from 'node:assert/strict';
import test from 'node:test';
import { coveragePairs, selectAccounts, statusLabel } from '../../viewer/web/pages/status.js';

test('status labels include text for every service tier', () => {
  assert.deepEqual(
    ['healthy', 'degraded', 'stale', 'error', 'disabled', 'invalid'].map(statusLabel),
    ['正常', '部分降級', '狀態過舊', '異常', '已停用', '未知'],
  );
});

test('account filters compose platform, pending, attention and username', () => {
  const ig = { username: 'alice', status: 'stale', pending: 0, backfilling: false };
  const x = { username: 'bob', status: 'healthy', pending: 2, backfilling: false };
  const tt = { username: 'carol', status: 'error', pending: 0, backfilling: true };
  const platforms = {
    ig: { title: 'Instagram', accounts: [ig] }, x: { title: 'X', accounts: [x] },
    tt: { title: 'TikTok', accounts: [tt] },
  };
  assert.deepEqual(selectAccounts(platforms, { query: ' @AL ', status: 'attention' }).map(a => a.username), ['alice']);
  assert.deepEqual(selectAccounts(platforms, { status: 'running' }).map(a => a.username), ['bob', 'carol']);
  assert.deepEqual(selectAccounts(platforms, { platform: 'tt', status: 'pending' }), []);
  assert.deepEqual(selectAccounts(platforms, { status: 'pending' }).map(a => a.platformTitle), ['X']);
});

test('coverage uses matching units and preserves known zero counts', () => {
  assert.deepEqual(coveragePairs({
    platform: 'ig', streams: {}, coverage: { mainGridPosts: 0, reelsOnlyPosts: 9 }, officialCounts: { posts: 4 },
  }), [['主網格', 0, 4]]);
  assert.deepEqual(coveragePairs({
    platform: 'tt', streams: { like: { publicLikes: false } }, coverage: { post: 1, like: 22 }, officialCounts: { posts: 2, likes: 25 },
  }), [['作品', 1, 2]]);
  assert.deepEqual(coveragePairs({
    platform: 'x', streams: {}, coverage: { uniquePosts: 7 }, officialCounts: {},
  }), []);
});
