import assert from 'node:assert/strict';
import { test } from 'node:test';
import { readFilters } from '../../viewer/web/lib/router.js';
import { filterPostsParams, nextIndex } from '../../viewer/web/pages/archive-platform.js';
import { instagramTabs, storyGroups } from '../../viewer/web/pages/instagram.js';

test('Instagram separates independent Highlights from Stories and retains media order', () => {
  const posts = [
    { id: '01', kind: 'highlight', meta: { highlightId: 'museums', highlightTitle: '博物館' } },
    { id: '02', kind: 'story' },
    { id: '03', kind: 'highlight', meta: { highlightId: 'museums' } },
    { id: '04', kind: 'highlight' },
    { id: '05', kind: 'highlight' },
    { id: '06', kind: 'story' },
    { id: '07', kind: 'post' },
  ];
  const groups = storyGroups(posts);
  assert.deepEqual(groups.map(group => [group.id, group.posts.map(post => post.id)]), [
    ['stories', ['02', '06']],
    ['highlight:museums', ['01', '03']],
    ['highlight:04', ['04']],
    ['highlight:05', ['05']],
  ]);
  assert.equal(groups[1].label, '博物館');
});

test('Instagram carousel direction clamps only at either end', () => {
  assert.equal(nextIndex(0, -1, 4), 0);
  assert.equal(nextIndex(0, 1, 4), 1);
  assert.equal(nextIndex(3, 1, 4), 3);
  assert.equal(nextIndex(3, -1, 4), 2);
});

test('Instagram tab scopes filter kinds while preserving the user query', () => {
  const query = new URLSearchParams('tab=reels&view=portrait&kind=post,reel&q=sample&from=2026-12-04');
  const filters = readFilters(query);
  const reels = instagramTabs.find(tab => tab.value === 'reels');
  const avatars = instagramTabs.find(tab => tab.value === 'avatars');
  const params = filterPostsParams(query, filters, reels.kinds, 'alice', 'ig', 30);
  assert.deepEqual(Object.fromEntries(params), {
    kind: 'reel', q: 'sample', from: '2026-12-04', platform: 'ig', account: 'alice', offset: '30', limit: '30',
  });
  assert.equal(query.get('kind'), 'post,reel');
  assert.equal(filterPostsParams(query, filters, avatars.kinds, 'alice', 'ig', 0), null);
});
