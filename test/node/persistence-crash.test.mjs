import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fixture, alert, key } from './fixtures/persistence-crash.mjs';

function execute(t, kind, phase, side, setup) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'checkpoint-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const f = fixture(root);
  setup(f);
  const url = new URL('./fixtures/persistence-crash.mjs', import.meta.url);
  const child = spawnSync(process.execPath, ['--input-type=module', '-e',
    `import { crash } from ${JSON.stringify(url.href)}; await crash(...process.argv.slice(1));`,
    root, kind, phase, side], { timeout: 10000 });
  assert.ifError(child.error);
  assert.equal(child.signal, 'SIGKILL', child.stderr.toString());
  return f;
}

for (const side of ['before', 'after']) {
  for (const phase of ['intent', 'cleared']) {
    test(`SIGKILL X recovery ${side} ${phase} rename preserves a single notice and post`, async t => {
      const f = execute(t, 'watcher', phase, side, ({ watcher }) => {
        const x = watcher();
        Object.assign(x.account('alice'), { baseline: true, lastSuccess: 1000, gapStart: 1000, failures: 1 });
        x.persist();
      });
      const resumed = f.watcher();
      const intent = resumed.account('alice').pendingRecovery;
      assert.equal(Boolean(intent), phase === 'intent' ? side === 'after' : side === 'before');
      await resumed.pollAccount('alice', 63000);
      resumed.flushDirty();
      const account = f.watcher().account('alice');
      assert.equal(account.pendingRecovery, undefined);
      assert.deepEqual(Object.keys(account.pending), ['post:1']);
      assert.ok(fs.existsSync(resumed.pendingStore.file(account.pending['post:1'].eventRef)));
      const dir = path.join(resumed.dir, 'events');
      const names = fs.readdirSync(dir);
      assert.equal(names.length, 1);
      const notice = JSON.parse(fs.readFileSync(path.join(dir, names[0])));
      assert.equal(notice.noticeKind, 'recovery');
      if (intent) assert.equal(notice.at, intent.at);
    });
  }

  for (const kind of ['x', 'personal']) {
    const phases = kind === 'x' ? ['prepare', 'ack', 'done'] : ['ingest', 'prepare', 'ack'];
    for (const phase of phases) {
      test(`SIGKILL ${kind} ${side} ${phase} rename preserves delivery or quarantines uncertainty`, async t => {
        const f = execute(t, kind, phase, side, ({ watcher }) => {
          if (kind === 'x') watcher().emit({
            type: 'post', at: 200, username: 'alice', kind: 'post', statusId: '1',
            recipients: [{ userId: '100', generation: 'one' }],
            result: { username: 'alice', kind: 'post', contentId: '1', url: 'https://x.com/alice/status/1',
              caption: 'test', files: [], errors: [] },
          }, 'alice:post:1');
        });
        assert.equal(f.sends(), Number(phase === 'ack' || phase === 'done'));
        const prepared = phase === 'prepare' && side === 'after';
        const uncertain = prepared || (phase === 'ack' && side === 'before');
        for (let restart = 0; restart < 2; restart++) {
          const worker = f[kind]();
          if (kind === 'personal') worker.ingest(alert);
          await worker.drain(f.client);
          assert.equal(f.sends(), prepared ? 0 : 1);
          const state = JSON.parse(fs.readFileSync(worker.file));
          if (kind === 'x') {
            const receipts = Object.values(state.receipts);
            assert.equal(receipts.length, 1);
            assert.equal(Boolean(receipts[0].uncertain), uncertain);
            assert.equal(receipts[0].done, true);
          } else if (uncertain) {
            assert.equal(state.pending[key]?.uncertain, true);
          } else {
            assert.ok(state.seen[key]);
          }
        }
      });
    }
  }
}
