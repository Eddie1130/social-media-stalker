import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import { randomUUID } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import { XWatcher } from '../../src/x/x-watch.mjs';
import { createDeliveries } from '../../src/telegram/telegram-delivery-worker.mjs';
import { exportState } from '../../src/shared/sqlite-state.mjs';
import { deliveryWorkerEnv } from '../../src/telegram/telegram-delivery-broker.mjs';

function fixture(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'migration-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const settings = () => ({ ownerId: '1', allowedIds: ['1'], users: { 1: { daily: true, xTargets: { alice: {} } } } });
  return { dir, root: dir, stateDir: dir, settings };
}

function exportJson(kind, source, dest) {
  const result = spawnSync(process.execPath, ['scripts/export-state.mjs', kind, source, dest], { encoding: 'utf8' });
  assert.equal(result.status, 0, result.stderr);
  assert.notEqual(spawnSync(process.execPath, ['scripts/export-state.mjs', kind, source, dest]).status, 0);
}

for (const scheduler of ['indexed', 'legacy']) {
  test('X JSON and SQLite select and emit identical events with ' + scheduler, async t => {
    const id = randomUUID();
    async function run(mode) {
      const options = fixture(t);
      const saved = [];
      const archive = { async save(event) {
        saved.push(event.statusId);
        if (event.statusId === '3') throw Error('X_MEDIA_DOWNLOAD_INCOMPLETE');
        return { files: [], errors: [] };
      } };
      const env = { X_SCHEDULER: scheduler };
      const original = new XWatcher({ ...options, env, archive });
      const a = original.account('alice');
      for (const statusId of ['2','1','3','4']) {
        const key = 'post:' + statusId;
        const recipients = statusId === '3' ? [] : [{ userId: '1' }];
        original.addPending('alice', key, original.pendingRecord('alice', key, { kind: 'post', statusId, publishedAt: 1 },
          { at: 10, recipients, retryAt: statusId === '4' ? 5000 : 0 }));
        a.seen[key] = 10;
      }
      original.state.history[id] = { id, username: 'alice', requestIds: [], userIds: [], archiveKeys: Object.keys(a.pending) };
      original.persist();
      const before = fs.readFileSync(original.file);
      env.STATE_BACKEND_X = mode;
      const worker = new XWatcher({ ...options, env, archive });
      await worker.archivePending(1000);
      worker.state.history[id].archiveKeys.push('post:5');
      worker.persist();
      worker.backend?.close();
      const restarted = new XWatcher({ ...options, env, archive });
      const state = JSON.parse(JSON.stringify(restarted.state));
      assert.equal(state.accounts.alice.pending['post:3'].attempts, 1);
      assert.equal(state.history[id].archiveKeys.at(-1), 'post:5');
      const eventsDir = path.join(worker.dir, 'events');
      const events = fs.readdirSync(eventsDir).sort().map(file => JSON.parse(fs.readFileSync(path.join(eventsDir, file))));
      assert.equal(events.length, 2);
      if (mode === 'sqlite') {
        assert.deepEqual(fs.readFileSync(worker.file), before);
        assert.ok(fs.existsSync(worker.pendingStore.file(a.pending['post:1'].eventRef)));
        assert.throws(() => new XWatcher({ ...options, env: {} }), /STATE_EXPORT_REQUIRED/);
        const dest = path.join(options.dir, 'export');
        exportJson('worker', worker.dir, dest);
        assert.deepEqual(JSON.parse(fs.readFileSync(path.join(dest, 'worker.json'))), state);
        restarted.backend.close();
      }
      return { saved, events, state };
    }
    assert.deepEqual(await run('sqlite'), await run('json'));
  });
}

test('delivery imports all namespaces atomically, preserves originals and exports latest receipts', t => {
  const options = fixture(t);
  const file = path.join(options.dir, 'delivery.json');
  const original = createDeliveries(options, true, 'json');
  original.personal.state.seen.first = 1;
  original.personal.persist();
  const before = fs.readFileSync(file);
  const manual = path.join(options.dir, 'manual-delivery.json');
  fs.writeFileSync(manual, '{');
  assert.throws(() => createDeliveries(options, true, 'sqlite'));
  fs.writeFileSync(manual, JSON.stringify({ version: 1, jobs: {} }));
  const d = createDeliveries(options, true, 'sqlite');
  assert.throws(() => createDeliveries(options, true, 'sqlite'), /locked/);
  assert.ok(d.personal.hasSeen('first'));
  d.personal.state.seen.next = 2;
  d.personal.persist();
  assert.deepEqual(d.personal.state.seen, {});
  const key = 'a'.repeat(64);
  for (const [i, delivery] of [d.x, d.tt].entries()) {
    delivery.state.receipts[key] = { nextText: 0, nextGroup: i, failures: 0 };
    delivery.persist();
    delivery.state.receipts[key].inflight = { at: 1 };
    delivery.persist();
  }
  d.manual.state.jobs.one = { next: 1, inflight: { at: 1 } };
  d.manual.persist();
  d.backend.close();
  const again = createDeliveries(options, true, 'sqlite');
  assert.ok(again.personal.hasSeen('next'));
  assert.ok(again.manual.state.jobs.one.uncertain);
  assert.ok(again.x.state.receipts[key].uncertain);
  assert.equal(again.tt.state.receipts[key].nextGroup, 1);
  assert.equal(again.x.state.receipts[key].nextGroup, 0);
  again.backend.close();
  assert.deepEqual(fs.readFileSync(file), before);
  const dest = path.join(options.dir, 'export');
  exportJson('delivery', options.dir, dest);
  const rollback = createDeliveries({ ...options, dir: dest }, true, 'json');
  assert.ok(rollback.personal.hasSeen('next'));
  assert.ok(rollback.tt.state.receipts[key].uncertain);
  assert.equal(deliveryWorkerEnv({ STATE_BACKEND_DELIVERY: 'sqlite' }).STATE_BACKEND_DELIVERY, 'sqlite');
});

test('missing or damaged database never falls back to JSON', t => {
  const options = fixture(t);
  const { backend } = createDeliveries(options, true, 'sqlite');
  backend.close();
  fs.writeFileSync(backend.file, 'corrupt');
  assert.throws(() => createDeliveries(options, true, 'sqlite'));
  fs.unlinkSync(backend.file);
  for (const mode of ['sqlite','json','unknown']) assert.throws(() => createDeliveries(options, true, mode));
  assert.equal(fs.existsSync(backend.file), false);
});

for (const phase of ['import', 'before', 'inflight', 'sent', 'committed']) {
  test('SIGKILL during delivery ' + phase + ' preserves the send barrier', async t => {
    const options = fixture(t);
    const counter = path.join(options.dir, 'requests');
    const script = `
      import fs from 'node:fs';
      import { createDeliveries } from './src/telegram/telegram-delivery-worker.mjs';
      import { localDay } from './src/telegram/telegram-delivery.mjs';
      import { SqliteState } from './src/shared/sqlite-state.mjs';
      const [dir, phase] = process.argv.slice(1);
      const stop = at => { if (phase === at) process.kill(process.pid, 'SIGKILL'); };
      if (phase === 'import') SqliteState.prototype.finish = () => stop('import');
      const settings = () => ({ users: { 1: { daily: true } }, allowedIds: ['1'] });
      const { personal } = createDeliveries({ dir, root: dir, stateDir: dir, settings }, true, 'sqlite');
      personal.enqueue('key', { type: 'summary', day: localDay(Date.now()), userId: '1',
        method: 'sendMessage', body: { chat_id: '1', text: 'test' } });
      personal.persist();
      stop('before');
      await personal.drain({ async call(method, body, { beforeRequest }) {
        beforeRequest();
        stop('inflight');
        fs.appendFileSync(dir + '/requests', '1');
        stop('sent');
      } });
      stop('committed');
    `;
    const child = spawnSync(process.execPath, ['--input-type=module','-e',script,options.dir,phase], { encoding: 'utf8' });
    assert.equal(child.signal, 'SIGKILL', child.stderr);
    const { personal, backend } = createDeliveries(options, true, 'sqlite');
    if (phase === 'inflight' || phase === 'sent') {
      assert.ok(personal.state.pending.key.uncertain);
      personal.enqueue('key', { ...personal.state.pending.key, uncertain: false });
    }
    await personal.drain({ async call(method, body, { beforeRequest }) {
      beforeRequest();
      fs.appendFileSync(counter, '1');
    } });
    assert.equal(fs.existsSync(counter) ? fs.readFileSync(counter, 'utf8') : '', ['import','inflight'].includes(phase) ? '' : '1');
    if (['before','committed'].includes(phase)) assert.ok(personal.hasSeen('key'));
    backend.close();
    assert.equal(exportState(backend.file, 'delivery').personal.version, 1);
  });
}
