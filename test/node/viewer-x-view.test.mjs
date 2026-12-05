import assert from 'node:assert/strict';
import { test } from 'node:test';
import { coverageFor } from '../../viewer/web/pages/home.js';
import { gridSize, textTokens, xArchivedPostCount, xMediaParams, xTabs } from '../../viewer/web/pages/x.js';

test('X media collage uses all four layouts and omits a pure-text placeholder', () => {
  assert.deepEqual([0, 1, 2, 3, 4, 5].map(gridSize), [0, 1, 2, 3, 4, 4]);
});

test('X highlights mention and hashtag tokens while preserving literal text', () => {
  const value = '<img src=fake>\n@alice #封存 contact@example.com';
  const result = textTokens(value);
  assert.equal(result.map(token => token.text).join(''), value);
  assert.deepEqual(result.filter(token => token.highlighted).map(token => token.text), ['@alice', '#封存']);
});

test('X Media wall requests visual posts, respects narrower filters, and excludes text', () => {
  assert.equal(xMediaParams(new URLSearchParams('hasAlt=1'), 'media').toString(), 'hasAlt=1&mediaType=visual');
  assert.equal(xMediaParams(new URLSearchParams('mediaType=carousel'), 'media').get('mediaType'), 'carousel');
  assert.equal(xMediaParams(new URLSearchParams('mediaType=text'), 'media'), null);
  assert.equal(xMediaParams(new URLSearchParams('mediaType=text'), 'posts').get('mediaType'), 'text');
});

test('X archived post counts match official statuses_count scope across list and account views', () => {
  const countsByKind = { post: 4000, quote: 283, reply: 5374, repost: 399, avatar: 3, header: 2 };
  const total = xArchivedPostCount(countsByKind);
  assert.equal(total, 10056);
  assert.deepEqual(
    coverageFor({ platform: 'x', countsByKind, officialCounts: { posts: 10186 } }),
    { total: 10186, archivedPosts: total },
  );
  assert.equal(xArchivedPostCount({}), 0);
  const avatarTab = xTabs.find(tab => tab.value === 'avatars');
  const headerTab = xTabs.find(tab => tab.value === 'headers');
  const mediaTab = xTabs.find(tab => tab.value === 'media');
  assert.deepEqual(avatarTab?.kinds, ['avatar']);
  assert.deepEqual(headerTab?.kinds, ['header']);
  assert.equal(mediaTab?.kinds?.includes('avatar'), false);
  assert.equal(mediaTab?.kinds?.includes('header'), false);
});
