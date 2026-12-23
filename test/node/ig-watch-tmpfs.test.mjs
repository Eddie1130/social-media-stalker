import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

test('ig-watch declares one private 32 MiB segmentation_platform tmpfs', () => {
  const compose = readFileSync(new URL('../../docker/compose.watch.yml', import.meta.url), 'utf8').replaceAll('\r', '');
  const service = compose.split('\n  ig-watch:\n')[1].split(/\n  \S/)[0];
  const tmpfs = service.split('\n    tmpfs:\n')[1].split(/\n    \S/)[0];
  const target = '/data/profile/segmentation_platform';
  // Check the source list before Compose collapses duplicate mount targets.
  const mounts = tmpfs.split('\n').map(line => line.replace(/^\s*-\s*['"]?/, '').replace(/['"]?\s*(?:#.*)?$/, ''))
    .filter(line => line.startsWith(`${target}:`));
  assert.deepEqual(mounts, [`${target}:size=32m,mode=700`]);
});
