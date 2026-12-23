// #45. Run independently of concurrent unit tests to limit host contention.
import assert from 'node:assert/strict';
import { monitorEventLoopDelay, performance } from 'node:perf_hooks';
import { setImmediate, setTimeout } from 'node:timers/promises';
import { XPendingIndex } from '../src/x/x-pending-index.mjs';

const size = 100_000;
const batchSize = 50;
const rounds = 8_000;
const names = ['alice', 'bob', 'carol', 'dave'];
const pending = Object.fromEntries(names.map(name => [name, {}]));
const start = 1_700_000_000_000;

function job(i) {
  return {
    at: start + i,
    recipients: i % 5 === 0 ? [{ userId: '100' }] : [],
    retryAt: i % 7 === 0 ? start + i % 1000 : 0,
  };
}

for (let i = 0; i < size; i++) pending[names[i % names.length]][`p${i}`] = job(i);
const index = new XPendingIndex();
const delay = monitorEventLoopDelay({ resolution: 1 });
delay.enable();
// Arm the timer before the synchronous rebuild and let it fire after the last batch.
await setTimeout(5);
const t0 = performance.now();
index.rebuild(names, name => pending[name]);
const rebuildMs = performance.now() - t0;
let next = size;
for (let round = 0; round < rounds; round++) {
  await setImmediate();
  const now = start + round;
  const selected = index.select(now, batchSize, names);
  assert.equal(selected.length, batchSize);
  assert.equal(new Set(selected.map(row => row.key)).size, batchSize);
  for (const [i, { name, key, p }] of selected.entries()) {
    assert.ok(p.retryAt <= now);
    if ((i + round) % 10 === 0) {
      index.markAttempt(name, key, now, now + 100);
    } else {
      index.remove(name, key);
      index.add(name, `p${next}`, job(next++));
    }
  }
  assert.equal(index.size, size);
}
await setTimeout(5);
delay.disable();
const p99Ms = delay.percentile(99) / 1e6;
console.log(JSON.stringify({
  size, rounds, selections: rounds * batchSize, rebuildMs,
  samples: delay.count, p99Ms, maxMs: delay.max / 1e6,
}));
assert.ok(delay.count >= 100, 'insufficient event loop samples for p99');
assert.ok(p99Ms < 50, `event loop delay p99 ${p99Ms} ms exceeds the <50 ms target`);
