import assert from 'node:assert/strict';
import { readdirSync } from 'node:fs';
import { test } from 'node:test';
import { spawnSync } from 'node:child_process';
import { accountPath, parseRoute, readFilters, writeFilters } from '../../viewer/web/lib/router.js';
import { formatJst, formatNumber, formatRelative, jstDate } from '../../viewer/web/lib/format.js';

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

test('formatters preserve JST day boundaries and render missing values', () => {
  const at = Date.parse('2026-01-01T15:00:00Z');
  assert.equal(jstDate(at), '2026-01-02');
  assert.equal(formatJst(at / 1000), '2026/01/02 00:00 JST');
  assert.equal(formatJst(at), '2026/01/02 00:00 JST');
  assert.equal(formatNumber(1234), '1,234');
  assert.equal(formatJst(null), '—');
  assert.match(formatRelative(at - 12000, at), /12/);
});
