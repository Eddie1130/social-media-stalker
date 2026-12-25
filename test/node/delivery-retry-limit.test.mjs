import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { TikTokEventDispatcher } from '../../src/telegram/event-dispatcher.mjs';
import { TikTokDelivery } from '../../src/tiktok/tiktok-delivery.mjs';
import { XDelivery } from '../../src/x/x-delivery.mjs';

function fixture(t, platform) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'delivery-limit-'));
  t.after(() => fs.rmSync(dir, { force: true, recursive: true }));
  const events = path.join(dir, platform, 'events');
  fs.mkdirSync(events, { recursive: true });
  const Delivery = platform === 'x' ? XDelivery : TikTokDelivery;
  const delivery = new Delivery({ dir, root: dir, stateDir: dir, settings: () => ({}) });
  delivery.eligible = () => true;
  delivery.persist = () => {};
  function write(index, files = []) {
    const id = String(index).padStart(64, '0');
    const name = id + '.json';
    const recipients = [{ userId: '1', generation: 'g' }];
    const event = { id, version: 1, at: index, username: 'alice', type: 'notice', kind: 'video', recipients, text: id, files };
    fs.writeFileSync(path.join(events, name), JSON.stringify(event));
    return createHash('sha256').update(name + ':1:g').digest('hex');
  }
  return { delivery, events, write };
}

test('TikTok skips a full batch of cooling receipts and schedules uncertain retries', async t => {
  const { delivery, write } = fixture(t, 'tiktok');
  const retryAt = Date.now() + 120000;
  for (let i = 0; i < 100; i++) delivery.state.receipts[write(i)] = { retryAt };
  const entry = delivery.state.receipts[write(100)] = { uncertain: true, failures: 0 };
  let calls = 0;
  await delivery.drain({ call: async () => { calls++; throw Error('TELEGRAM_ERROR_429'); } });
  assert.equal(calls, 1);
  assert.ok(entry.retryAt > Date.now() && entry.retryAt < retryAt);
  assert.deepEqual(delivery.lastDrainByLane.all, { limited: false, nextRetryAt: entry.retryAt });
});

test('TikTok unified dispatcher advances past a batch of unavailable files and then waits', async t => {
  const { delivery, events, write } = fixture(t, 'tiktok');
  for (let i = 0; i < 100; i++) write(i, ['tiktok/alice/live/missing.mp4']);
  const relative = 'tiktok/alice/live/ready.mp4';
  const file = path.join(delivery.root, relative);
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, 'fixture');
  const ready = write(100, [relative]);
  delivery.probe = async () => null;
  const calls = [];
  const client = { call: async method => { calls.push(method); return { message_id: 1 }; } };
  const opts = { dispatcher: new TikTokEventDispatcher(events), lane: 'video' };
  await delivery.drain(client, opts);
  assert.equal(delivery.lastDrainByLane.video.limited, true);
  await delivery.drain(client, opts);
  assert.deepEqual(calls, ['sendVideo']);
  assert.equal(delivery.state.receipts[ready].done, true);
  assert.equal(delivery.lastDrainByLane.video.limited, false);
  assert.ok(delivery.lastDrainByLane.video.nextRetryAt > Date.now());
});

test('X delivery errors back off so later events can run and the worker can sleep', async t => {
  const { delivery, write } = fixture(t, 'x');
  for (let i = 0; i <= 20; i++) write(i);
  const attempts = [];
  delivery.deliver = async (_, event, recipient, entry) => {
    attempts.push(event.at);
    if (event.at < 20) throw Error('EIO');
    entry.done = true;
    return true;
  };
  await delivery.drain({});
  assert.equal(delivery.lastDrain.limited, true);
  await delivery.drain({});
  assert.deepEqual(attempts, Array.from({ length: 21 }, (_, i) => i));
  assert.equal(delivery.lastDrain.limited, false);
  assert.ok(delivery.lastDrain.nextRetryAt > Date.now());
});
