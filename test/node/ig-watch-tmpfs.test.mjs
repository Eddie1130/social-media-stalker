import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const target = '/data/profile/segmentation_platform';
const expectedMount = `${target}:size=32m,mode=700`;

function segmentationMounts(compose) {
  const service = compose.replaceAll('\r', '').split('\n  ig-watch:\n')[1].split(/\n  \S/)[0];
  const tmpfs = service.split(/^    tmpfs:\n/m)[1].split(/\n    \S/)[0];
  // Check the source list before Compose collapses duplicate mount targets.
  return tmpfs.split('\n')
    .map(line => line.replace(/^\s*-\s*['"]?/, '').replace(/['"]?\s*(?:#.*)?$/, ''))
    .filter(line => line.split(':', 1)[0].trim() === target);
}

test('ig-watch declares one private 32 MiB segmentation_platform tmpfs', () => {
  const compose = readFileSync(new URL('../../docker/compose.watch.yml', import.meta.url), 'utf8');
  assert.deepEqual(segmentationMounts(compose), [expectedMount]);
});

test('a duplicate bare tmpfs target counts even without mount options', () => {
  const compose = `services:
  ig-watch:
    tmpfs:
      - ${expectedMount}
      - ${target}
`;
  assert.deepEqual(segmentationMounts(compose), [expectedMount, target]);
});
