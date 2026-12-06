import assert from 'node:assert/strict';
import { readdirSync } from 'node:fs';
import { test } from 'node:test';
import { spawnSync } from 'node:child_process';
import { accountPath, parseRoute, postSorts, readFilters, toggleSortDirection, writeFilters } from '../../viewer/web/lib/router.js';
import { formatBytes, formatJst, formatNumber, formatRecordedAt, formatRelative, jstDate } from '../../viewer/web/lib/format.js';

test('every viewer browser module is valid JavaScript', () => {
  const base = new URL('../../viewer/web/', import.meta.url);
  for (const entry of readdirSync(base, { recursive: true })) {
    if (!entry.endsWith('.js')) continue;
    const check = spawnSync(process.execPath, ['--check', new URL(entry, base).pathname], { encoding: 'utf8' });
    assert.equal(check.status, 0, check.stderr);
  }
});

test('SPA routing resolves direct links, account encodings and query state', () => {
  assert.equal(parseRoute('/').name, 'home');
  assert.equal(parseRoute('/status?service=ig-watch').query.get('service'), 'ig-watch');
  assert.equal(parseRoute('/tt').name, 'accounts');
  assert.equal(parseRoute('/relationships').name, 'relationships');
  assert.deepEqual(parseRoute('/ig/alice/relationships/?tab=mutual'), {
    name: 'relationships', platform: 'ig', account: 'alice', query: new URLSearchParams('tab=mutual'),
  });
  const path = accountPath('x', '封存.01');
  assert.equal(parseRoute(path).account, '封存.01');
  assert.equal(parseRoute('/ig/%2fprivate').name, 'missing');
  assert.equal(parseRoute('/x/%xx').name, 'missing');
  assert.equal(parseRoute('/tt/alice/media').name, 'missing');
});

test('archive filters round-trip with the existing view and omit defaults', () => {
  const previous = new URLSearchParams('view=grid&q=older&hasAlt=1');
  const state = {
    kind: ['tweet', 'quote'], q: '海 岸', mediaType: 'image', from: '2026-01-01',
    to: '2026-02-10', sort: 'file_desc', hasAlt: false,
  };
  const query = writeFilters(previous, state);
  assert.deepEqual(readFilters(query), state);
  assert.equal(query.get('view'), 'grid');
  assert.equal(query.get('kind'), 'tweet,quote');
  assert.equal(query.has('hasAlt'), false);
  assert.equal(writeFilters(query, readFilters(new URLSearchParams())).toString(), 'view=grid');
});

test('post sort options validate query values and toggle direction cleanly', () => {
  assert.deepEqual(postSorts.map(([value]) => value), [
    'published_desc', 'published_asc', 'file_desc', 'file_asc',
    'size_desc', 'size_asc', 'media_desc', 'media_asc',
  ]);
  for (const [desc, asc] of [
    ['published_desc', 'published_asc'],
    ['file_desc', 'file_asc'],
    ['size_desc', 'size_asc'],
    ['media_desc', 'media_asc'],
  ]) {
    assert.equal(toggleSortDirection(desc), asc);
    assert.equal(toggleSortDirection(asc), desc);
    assert.equal(readFilters(new URLSearchParams(`sort=${asc}`)).sort, asc);
  }
  assert.equal(toggleSortDirection('unknown'), 'published_asc');
  assert.equal(readFilters(new URLSearchParams('sort=invalid')).sort, 'published_desc');
  assert.equal(writeFilters(new URLSearchParams(), { sort: 'invalid' }).has('sort'), false);
  assert.equal(writeFilters(new URLSearchParams(), { sort: 'size_desc' }).get('sort'), 'size_desc');
});

test('formatters preserve JST day boundaries and render missing values', () => {
  const at = Date.parse('2026-01-01T15:00:00Z');
  assert.equal(jstDate(at), '2026-01-02');
  assert.equal(formatJst(at / 1000), '2026/01/02 00:00 JST');
  assert.equal(formatJst(at), '2026/01/02 00:00 JST');
  assert.equal(formatNumber(1234), '1,234');
  assert.equal(formatJst(null), '—');
  assert.match(formatRelative(at - 12000, at), /12/);
  assert.equal(formatRelative(at, at), '剛剛');
  assert.equal(formatRelative(at - 3000, at), '剛剛');
  assert.equal(formatBytes(0), '0 B');
  assert.equal(formatBytes(1536), '1.5 KB');
  assert.equal(formatBytes(12.5 * 1024 ** 2), '12.5 MB');
  assert.equal(formatRecordedAt('20261203_180000'), '2026/12/03 18:00 JST');
  assert.equal(formatRecordedAt('20261203_180000_JST'), '2026/12/03 18:00 JST');
});
