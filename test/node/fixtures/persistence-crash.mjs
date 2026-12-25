import fs from 'node:fs';
import path from 'node:path';
import { PersonalDelivery } from '../../../src/telegram/telegram-delivery.mjs';
import { XDelivery } from '../../../src/x/x-delivery.mjs';
import { XWatcher } from '../../../src/x/x-watch.mjs';

const subscription = { generation: 'one', joinedAt: 1, notifications: { post: { enabled: true, since: 1 } } };
const settings = () => ({
  ownerId: '100', allowedIds: ['100'], users: { 100: { targets: {}, xTargets: { alice: subscription } } },
});
const post = { type: 'status', id: '1', author: { screen_name: 'alice' }, text: 'test',
  created_timestamp: 1700000000, url: 'https://x.com/alice/status/1' };

export function fixture(root) {
  const options = {
    root, dir: root, stateDir: root, settings, env: { X_CHECK_INTERVAL_SECONDS: '60' }, archive: {},
    fetchImpl: async () => Response.json({ code: 200, results: [post] }),
  };
  const sent = path.join(root, 'sent');
  const client = {
    async call(method, body, opts) {
      await opts?.beforeRequest?.();
      if (body.text.includes('test')) fs.appendFileSync(sent, '1');
      return { message_id: 1 };
    },
  };
  return {
    watcher: () => new XWatcher(options),
    personal: () => new PersonalDelivery(options),
    x: () => new XDelivery(options),
    client,
    sends: () => fs.existsSync(sent) ? fs.statSync(sent).size : 0,
  };
}

export const alert = { version: 1, type: 'alert', id: 'a', text: 'test', at: 1000 };
export const key = 'alert:a:100';

// Run only in the disposable child. Select the checkpoint by the actual staged
// state, independent of housekeeping writes and constructor checkpoints.
export async function crash(root, kind, phase, side) {
  const f = fixture(root);
  const worker = f[kind]();
  const rename = fs.renameSync;
  fs.renameSync = (temp, dest) => {
    if (dest !== worker.file) return rename(temp, dest);
    const state = JSON.parse(fs.readFileSync(temp));
    const receipt = Object.values(state.receipts ?? {})[0];
    const account = state.accounts?.alice;
    const matches = {
      intent: account?.pendingRecovery,
      cleared: account?.lastSuccess === 62000 && !account.pendingRecovery,
      ingest: state.pending?.[key] && !state.pending[key].inflight,
      prepare: receipt?.inflight || state.pending?.[key]?.inflight,
      ack: (receipt?.nextText === 1 && !receipt.done) || state.seen?.[key],
      done: receipt?.done,
    };
    if (!matches[phase]) return rename(temp, dest);
    if (side === 'after') rename(temp, dest);
    process.kill(process.pid, 'SIGKILL');
  };
  if (kind === 'watcher') {
    await worker.pollAccount('alice', 62000);
    worker.flushDirty();
    return;
  }
  if (kind === 'personal') worker.ingest(alert);
  await worker.drain(f.client);
}
