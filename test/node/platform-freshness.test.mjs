import test from 'node:test';
import assert from 'node:assert/strict';
import { platformStatus } from '../../src/telegram/platform-status.mjs';
import { applyUpdate } from '../../src/telegram/telegram-menu.mjs';
import { subscription } from '../../src/telegram/telegram-settings.mjs';

test('fresh heartbeat does not hide old TikTok content or transient failures', () => {
  const now = 1000000, user = { tiktokTargets: { alice: { notifications: { post: { enabled: true } } } } };
  let post = { phase: '監看中', failures: 0, consecutiveFailures: 0, lastSuccess: now - 600000 };
  const read = f => f.endsWith('catalog/health.json') ? { at: now, targets: { alice: { post } } } : { at: now, targets: { alice: { phase: '監看中' } } };
  assert.match(platformStatus(user, 'tt', '/state', read, now).accounts.alice, /更新較慢/);
  post = { phase: '監看中', failures: 0, consecutiveFailures: 1, lastSuccess: now };
  assert.match(platformStatus(user, 'tt', '/state', read, now).accounts.alice, /暫時失敗/);
});

test('Instagram archived status requires full Posts, Reels, Highlights, Avatar, and synced history completion', () => {
  const now = 1000000;
  const user = { targets: { alice: { monitorOnly: true, historyAt: 500 } } };
  const makeCatalog = (overrides = {}) => ({
    historyAt: 500,
    posts: { baseline: true, historyCompleted: true, backfill: false, cursor: null, failures: 0, latestScan: { failures: 0 } },
    reels: { baseline: true, historyCompleted: true, backfill: false, cursor: null, todo: [], failures: 0, latestScan: { failures: 0 } },
    highlights: { baseline: true, historyCompleted: true, backfill: false, todo: [], failures: 0 },
    avatar: { baseline: true, failures: 0, historyDirty: false },
    assets: { a: { archiveDone: true } },
    captions: { p: { hash: 'empty', savedHash: 'empty' } },
    ...overrides,
  });
  let catalog = makeCatalog({ officialCounts: { posts: 52 } });
  const read = f => f.endsWith('health.json') ? { at: now, targets: [{ username: 'alice', target: '123', catalogCoverage: { mainGridPosts: 3 } }] } : catalog;

  // Truly complete archive
  const complete = platformStatus(user, 'ig', '/state', read, now);
  assert.equal(complete.archived.alice, true);
  assert.match(complete.text, /封存／官方參考 主網格 3\/52/);

  // Incomplete cases must all report false
  const incompleteCases = [
    { name: 'pending asset download', patch: { assets: { a: { archiveDone: false } } } },
    { name: 'history request not yet picked up', patch: { historyAt: 400 } },
    { name: 'monitorOnly account without full posts history', patch: { posts: { ...makeCatalog().posts, historyCompleted: false } } },
    { name: 'reels history not completed', patch: { reels: { ...makeCatalog().reels, historyCompleted: false } } },
    { name: 'reels todo still pending', patch: { reels: { ...makeCatalog().reels, todo: [{ id: '9' }] } } },
    { name: 'highlights history not completed', patch: { highlights: { ...makeCatalog().highlights, historyCompleted: false } } },
    { name: 'avatar history dirty', patch: { avatar: { baseline: true, failures: 0, historyDirty: true } } },
    { name: 'reels scan failure', patch: { reels: { ...makeCatalog().reels, failures: 1 } } },
  ];
  for (const item of incompleteCases) {
    catalog = makeCatalog(item.patch);
    assert.equal(platformStatus(user, 'ig', '/state', read, now).archived.alice, false, item.name);
  }
});

test('TikTok official counts are reference-only and likes require an observed public list', () => {
  const now = 1000000;
  const user = { tiktokTargets: { alice: { notifications: { like: { enabled: true } } } } };
  const ready = { baseline: true, backfill: false, ready: 2, pending: 0, unresolved: 0 };
  const like = { ...ready, publicLikes: true };
  const read = () => ({
    at: now,
    officialCounts: { alice: { posts: 22, likes: 27 } },
    targets: { alice: { post: ready, repost: ready, story: ready, profile: ready, like } },
  });
  assert.equal(platformStatus(user, 'tt', '/state', read, now).archived.alice, true);
  assert.match(platformStatus(user, 'tt', '/state', read, now).text, /作品 2\/22 · 讚好 2\/27/);
  like.publicLikes = false;
  assert.doesNotMatch(platformStatus(user, 'tt', '/state', read, now).text, /讚好 2\/27/);
});

test('legacy IG archivedHistory default cache does not hide the history button while Reels history is incomplete', () => {
  const sub = { ...subscription(1000), monitorOnly: true, archivedHistory: { default: true } };
  const user = { targets: { alice: sub } };
  const settings = { offset: 0, ownerId: '1', allowedIds: ['1'], users: { '1': user }, replies: {} };
  let igArchived = false;
  const describe = { platform: () => ({ archived: { alice: igArchived } }) };
  const click = (n, data) => {
    applyUpdate(settings, { update_id: n, callback_query: { id: String(n), data, from: { id: 1 }, message: { message_id: 77, chat: { type: 'private', id: 1 } } } }, 2000, describe);
    return settings.replies['reply:' + n].body;
  };
  const action = 'history:alice:' + sub.generation.slice(0, 8);
  assert.ok(click(1, 'account:alice').reply_markup.inline_keyboard.flat().some(b => b.callback_data === action));
  igArchived = true;
  assert.ok(!click(2, 'account:alice').reply_markup.inline_keyboard.flat().some(b => b.callback_data === action));
  assert.equal(sub.archivedHistory['ig:v2'], true);
  // If live status later reports incomplete again, button reappears instead of staying stuck.
  igArchived = false;
  assert.ok(click(3, 'account:alice').reply_markup.inline_keyboard.flat().some(b => b.callback_data === action));
});
