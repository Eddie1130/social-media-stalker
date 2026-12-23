import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { PersonalDelivery } from '../../src/telegram/telegram-delivery.mjs';
import { ingestPersonalEvents } from '../../src/telegram/telegram-delivery-worker.mjs';
import { XWatcher } from '../../src/x/x-watch.mjs';

const settings = () => ({ ownerId: '100', allowedIds: ['100'], users: { 100: { targets: {}, xTargets: {} } } });
const event = { version: 1, type: 'alert', id: 'a', text: 'test', at: 1000 };
const key = 'alert:a:100';
const read = file => JSON.parse(fs.readFileSync(file));
function temporary(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'barrier-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return { dir, stateDir: dir, root: dir, settings, env: {}, archive: {} };
}

test('X retries failed checkpoints before publishing even without another mutation', t => {
  const x = new XWatcher(temporary(t));
  x.state.lastNoticeAt = 123;
  const rename = t.mock.method(fs, 'renameSync', () => { throw Error('ENOSPC'); });
  assert.throws(() => x.persist(), /ENOSPC/);
  assert.throws(() => x.emit({ type: 'notice' }, 'test'), /ENOSPC/);
  rename.mock.restore();
  x.emit({ type: 'notice' }, 'test');
  assert.equal(read(x.file).lastNoticeAt, 123);
  assert.equal(x.stateDirty, false);
});

test('delivery directory sync failure retains source event and retries identical state', t => {
  const d = new PersonalDelivery(temporary(t));
  const events = path.join(d.dir, 'events');
  fs.mkdirSync(events);
  const file = path.join(events, 'a'.repeat(64) + '.json');
  fs.writeFileSync(file, JSON.stringify(event));
  const sync = fs.fsyncSync;
  let attempts = 0;
  t.mock.method(fs, 'fsyncSync', fd => {
    if (fs.fstatSync(fd).isDirectory() && ++attempts === 1) throw Error('EIO');
    sync(fd);
  });
  ingestPersonalEvents(events, d, { logFn() {} });
  assert.ok(fs.existsSync(file));
  ingestPersonalEvents(events, d);
  assert.equal(attempts, 2);
  assert.ok(!fs.existsSync(file));
  assert.ok(read(d.file).pending[key]);
});

test('failed pre-send checkpoint does not quarantine a request that never started', async t => {
  const d = new PersonalDelivery(temporary(t));
  d.ingest(event);
  const rename = fs.renameSync;
  let fail = true, sends = 0;
  t.mock.method(fs, 'renameSync', (...args) => {
    if (fail) { fail = false; throw Error('ENOSPC'); }
    return rename(...args);
  });
  await d.drain({ async call(method, body, opts) { await opts.beforeRequest(); sends++; } });
  assert.equal(sends, 0);
  const task = read(d.file).pending[key];
  assert.ok(!task.inflight && !task.uncertain && task.retryAt > 0);
});

for (const phase of ['before', 'prepared', 'sent', 'ack']) {
  test(`SIGKILL personal delivery at ${phase} then replay source event`, async t => {
    const options = temporary(t);
    const d = new PersonalDelivery(options);
    d.ingest(event);
    const child = spawnSync(process.execPath, ['--input-type=module', '-e', `
      import fs from 'node:fs';
      import { PersonalDelivery } from '${new URL('../../src/telegram/telegram-delivery.mjs', import.meta.url)}';
      const dir = process.argv[1], phase = process.argv[2];
      const d = new PersonalDelivery({ dir, stateDir: dir, settings: ${settings.toString()} });
      const crash = at => { if (at === phase) process.kill(process.pid, 'SIGKILL'); };
      await d.drain({ async call(method, body, opts) {
        crash('before');
        await opts.beforeRequest();
        crash('prepared');
        fs.writeFileSync(dir + '/sent', '1');
        crash('sent');
      } });
      crash('ack');
    `, options.dir, phase], { timeout: 5000 });
    assert.equal(child.signal, 'SIGKILL', child.stderr.toString());
    const resumed = new PersonalDelivery(options);
    resumed.ingest(event);
    let sends = Number(fs.existsSync(path.join(options.dir, 'sent')));
    await resumed.drain({ async call(method, body, opts) { await opts.beforeRequest(); sends++; } });
    assert.equal(sends, phase === 'prepared' ? 0 : 1);
    const state = read(d.file);
    if (phase === 'prepared' || phase === 'sent') assert.equal(state.pending[key]?.uncertain, true);
    else assert.ok(state.seen[key]);
  });
}

for (const phase of ['before-event', 'after-event', 'before-unlink', 'after-unlink']) {
  test(`SIGKILL X at ${phase} preserves a replayable queue or committed event`, async t => {
    const options = temporary(t);
    options.settings = () => ({ allowedIds: ['100'], users: { 100: { xTargets: { alice: {} } } } });
    options.archive.save = async () => ({ files: [], errors: [] });
    const x = new XWatcher(options);
    const record = x.pendingRecord('alice', 'post:1', { kind: 'post', statusId: '1' },
      { at: 1, recipients: [{ userId: '100', generation: 'one' }] });
    x.addPending('alice', 'post:1', record);
    x.persist();
    const child = spawnSync(process.execPath, ['--input-type=module', '-e', `
      import { XWatcher } from '${new URL('../../src/x/x-watch.mjs', import.meta.url)}';
      const dir = process.argv[1], phase = process.argv[2];
      const x = new XWatcher({ stateDir: dir, root: dir, env: {}, settings: ${options.settings.toString()},
        archive: { save: ${options.archive.save.toString()} } });
      function intercept(target, method, point) {
        const original = target[method].bind(target);
        target[method] = (...args) => {
          if (phase === 'before-' + point) process.kill(process.pid, 'SIGKILL');
          original(...args);
          if (phase === 'after-' + point) process.kill(process.pid, 'SIGKILL');
        };
      }
      intercept(x, 'emit', 'event');
      intercept(x.pendingStore, 'remove', 'unlink');
      await x.archivePending(1000);
    `, options.dir, phase], { timeout: 5000 });
    assert.equal(child.signal, 'SIGKILL', child.stderr.toString());
    const file = x.pendingStore.file(record.eventRef);
    assert.equal(fs.existsSync(file), phase !== 'after-unlink');
    assert.equal(Boolean(read(x.file).accounts.alice.pending['post:1']), phase.endsWith('event'));
    const events = path.join(x.dir, 'events');
    const previous = fs.existsSync(events) ? fs.readdirSync(events) : [];
    assert.equal(previous.length, phase === 'before-event' ? 0 : 1);
    const resumed = new XWatcher(options);
    await resumed.archivePending(2000);
    assert.equal(fs.existsSync(file), false);
    assert.equal(fs.readdirSync(events).length, 1);
    if (previous.length) assert.deepEqual(fs.readdirSync(events), previous);
    assert.deepEqual(read(x.file).accounts.alice.pending, {});
  });
}

test('X syncs the events parent only on directory creation and retries failed sync', t => {
  const x = new XWatcher(temporary(t));
  const sync = fs.fsyncSync;
  let count = 0;
  t.mock.method(fs, 'fsyncSync', fd => {
    if (fs.fstatSync(fd).isDirectory() && ++count === 2) throw Error('EIO');
    sync(fd);
  });
  assert.throws(() => x.emit({ type: 'notice' }, 'first'), /EIO/);
  x.emit({ type: 'notice' }, 'first');
  assert.equal(count, 4);
  x.emit({ type: 'notice' }, 'second');
  assert.equal(count, 5);
});

test('X deferred schedule survives exceptional cycle exit with a single checkpoint', async t => {
  const x = new XWatcher(temporary(t));
  const rename = t.mock.method(fs, 'renameSync');
  x.syncRequests = () => {
    x.setRelationshipDue('alice', 123);
    x.setRelationshipDue('alice', 456);
    assert.equal(rename.mock.callCount(), 0);
    throw Error('STOP_CYCLE');
  };
  await assert.rejects(x.cycle(), /STOP_CYCLE/);
  assert.equal(rename.mock.callCount(), 1);
  assert.equal(read(x.file).relationshipDue.alice, 456);
});

test('failed notice preparation remains retryable after a broker error', async t => {
  const d = new PersonalDelivery(temporary(t));
  d.ingest({ ...event, issueKey: 'service:test' });
  const rename = fs.renameSync;
  let fail = true;
  t.mock.method(fs, 'renameSync', (...args) => {
    if (fail) { fail = false; throw Error('ENOSPC'); }
    return rename(...args);
  });
  await d.drain({ async call(method, body, opts) {
    try { await opts.beforeRequest(); }
    catch { throw Error('TELEGRAM_BROKER_REQUEST_INVALID'); }
  } });
  const state = read(d.file);
  const [notice] = Object.values(state.notices);
  assert.ok(!notice.inflight && !notice.uncertain);
  assert.ok(state.pending[key].retryAt > 0);
});

test('post-rename EIO is compensated before returning control to the broker', async t => {
  const options = temporary(t), d = new PersonalDelivery(options);
  d.ingest(event);
  const sync = fs.fsyncSync;
  let injected = false, prepared, sends = 0;
  t.mock.method(fs, 'fsyncSync', fd => {
    if (!injected && fs.fstatSync(fd).isDirectory()) {
      injected = true;
      assert.equal(read(d.file).pending[key].inflight, true);
      throw Object.assign(Error('SYNC_FAILED'), { code: 'EIO' });
    }
    sync(fd);
  });
  await assert.rejects(d.drain({ async call(method, body, opts) {
    try { await opts.beforeRequest(); }
    catch {
      prepared = read(d.file).pending[key];
      t.mock.method(fs, 'renameSync', () => { throw Error('LATER_FAILURE'); });
      throw Error('TELEGRAM_BROKER_REQUEST_INVALID');
    }
    sends++;
  } }), /LATER_FAILURE/);
  assert.equal(sends, 0);
  assert.ok(injected && !prepared.inflight);
  t.mock.restoreAll();
  const resumed = new PersonalDelivery(options);
  assert.ok(!resumed.state.pending[key].uncertain);
  await resumed.drain({ async call(method, body, opts) { await opts.beforeRequest(); sends++; } });
  assert.equal(sends, 1);
});

test('first delivery marker must be followed by directory sync before startup succeeds', t => {
  const options = temporary(t);
  const marker = path.join(options.dir, 'delivery.json.required');
  const sync = fs.fsyncSync;
  const mock = t.mock.method(fs, 'fsyncSync', fd => {
    if (fs.fstatSync(fd).isDirectory() && fs.existsSync(marker)) throw Error('MARKER_SYNC_FAILED');
    sync(fd);
  });
  assert.throws(() => new PersonalDelivery(options), /MARKER_SYNC_FAILED/);
  mock.mock.restore();
  const d = new PersonalDelivery(options);
  assert.equal(fs.readFileSync(marker, 'utf8'), 'required');
  assert.equal(read(d.file).version, 1);
});

test('X cycle retains primary exception when its final checkpoint also fails', async t => {
  const x = new XWatcher(temporary(t));
  const primary = Error('PRIMARY_FAILURE');
  x.syncRequests = () => { x.markDirty(); throw primary; };
  const rename = t.mock.method(fs, 'renameSync', () => { throw Error('CHECKPOINT_FAILED'); });
  await assert.rejects(x.cycle(), error => error === primary);
  assert.equal(rename.mock.callCount(), 1);
  assert.ok(x.stateDirty);
  await assert.rejects(x.cycle(), /CHECKPOINT_FAILED/);
  assert.equal(rename.mock.callCount(), 2);
  rename.mock.restore();
  x.flushDirty();
  assert.ok(!x.stateDirty);
});

test('SIGKILL after both directory sync and compensation fail keeps ambiguous disk state quarantined', async t => {
  const options = temporary(t), d = new PersonalDelivery(options);
  d.ingest(event);
  const child = spawnSync(process.execPath, ['--input-type=module', '-e', `
    import fs from 'node:fs';
    import { PersonalDelivery } from '${new URL('../../src/telegram/telegram-delivery.mjs', import.meta.url)}';
    const dir = process.argv[1];
    const delivery = new PersonalDelivery({ dir, stateDir: dir, settings: ${settings.toString()} });
    const sync = fs.fsyncSync;
    fs.fsyncSync = fd => {
      if (fs.fstatSync(fd).isDirectory()) {
        fs.renameSync = () => { throw Error('ROLLBACK_FAILED'); };
        throw Error('DIRECTORY_FAILED');
      }
      sync(fd);
    };
    await delivery.drain({ async call(method, body, opts) {
      try { await opts.beforeRequest(); }
      catch (error) {
        if (error.cause?.message === 'DIRECTORY_FAILED' && error.errors?.[1]?.message === 'ROLLBACK_FAILED') {
          process.kill(process.pid, 'SIGKILL');
        }
        throw error;
      }
      fs.writeFileSync(dir + '/sent', '1');
    } });
  `, options.dir], { timeout: 5000 });
  assert.equal(child.signal, 'SIGKILL', child.stderr.toString());
  assert.ok(!fs.existsSync(path.join(options.dir, 'sent')));
  assert.equal(read(d.file).pending[key].inflight, true);
  const resumed = new PersonalDelivery(options);
  resumed.ingest(event);
  let calls = 0;
  await resumed.drain({ async call() { calls++; } });
  assert.equal(calls, 0);
  assert.equal(read(d.file).pending[key].uncertain, true);
});
