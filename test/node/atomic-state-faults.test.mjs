import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { AtomicStateStore } from '../../src/shared/atomic-state-store.mjs';

// Intercept the real writer only in this isolated test process.
function injectFault(t, stage, code) {
  const fail = () => { throw Object.assign(new Error(stage), { code }); };
  if (stage === 'open' || stage === 'rename') {
    t.mock.method(fs, stage, fail);
    return;
  }
  const open = fs.open;
  t.mock.method(fs, 'open', async (...args) => {
    const handle = await open(...args);
    t.mock.method(handle, stage, async () => {
      if (stage === 'writeFile') await handle.write('{"incomplete":');
      fail();
    });
    return handle;
  });
}

for (const code of ['ENOSPC', 'EIO', 'EROFS']) {
  for (const stage of ['open', 'writeFile', 'sync', 'rename']) {
    test(`atomic state fails closed on ${code} during ${stage}`, async t => {
      const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'atomic-fault-'));
      t.after(() => fs.rm(dir, { recursive: true, force: true }));
      const file = path.join(dir, 'worker.json');
      const initial = { pending: ['a', 'b'], sent: [] };
      const original = JSON.stringify(initial, null, 2);
      await fs.writeFile(file, original);
      const store = new AtomicStateStore({ file, initial });
      injectFault(t, stage, code);
      const commit = state => { state.sent.push(state.pending.shift()); };
      await Promise.all([
        assert.rejects(store.transact(commit), { code, message: stage }),
        assert.rejects(store.transact(() => assert.fail('queued mutation ran')), { code, message: stage }),
      ]);
      t.mock.restoreAll();
      assert.equal(await fs.readFile(file, 'utf8'), original);
      assert.deepEqual(await fs.readdir(dir), ['worker.json']);
      assert.deepEqual(store.current(), initial);
      assert.equal(store.version, 0);
      await assert.rejects(store.transact(commit), { code });
      assert.deepEqual(await store.recover(), initial);
      await store.transact(commit);
      assert.deepEqual(JSON.parse(await fs.readFile(file, 'utf8')), { pending: ['b'], sent: ['a'] });
    });
  }
}
