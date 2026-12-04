import assert from 'node:assert/strict';
import test from 'node:test';
import { formatNumber } from '../../viewer/web/lib/format.js';
import { changeFilters, readViewed, showMember, viewedKey } from '../../viewer/web/pages/relationships.js';

test('viewed state uses a separate platform and target namespace', () => {
  const saved = new Map([
    [viewedKey('ig', '100'), '["1","2","3","3",4,"unsafe"]'],
    [viewedKey('x', '100'), '["5"]'],
    [viewedKey('ig', '101'), 'null'],
  ]);
  const storage = { getItem: (key) => saved.get(key) };
  const viewed = readViewed(storage, 'ig', '100');
  assert.deepEqual([...viewed], ['1', '2', '3']);
  assert.deepEqual([...readViewed(storage, 'x', '100')], ['5']);
  assert.equal(readViewed(storage, 'ig', '101').size, 0);
  assert.equal(readViewed(undefined, 'ig', '100').size, 0);
  assert.equal(showMember('1', 'viewed', viewed), true);
  assert.equal(showMember('1', 'unviewed', viewed), false);
  assert.equal(showMember('9', 'unviewed', viewed), true);
  assert.equal(showMember('9', 'all', viewed), true);
});

test('changes accepts only known filters and metrics retain zero', () => {
  assert.deepEqual(changeFilters(new URLSearchParams('direction=following&action=renamed')),
    { kind: 'following', action: 'renamed' });
  assert.deepEqual(changeFilters(new URLSearchParams('direction=unknown&action=constructor')),
    { kind: 'all', action: 'all' });
  assert.equal(formatNumber(0), '0');
  assert.equal(formatNumber(null), '—');
});
