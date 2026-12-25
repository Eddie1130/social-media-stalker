// Offline only. Compare changed persistence barriers, excluding initial import.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { openStateBackend } from '../src/shared/atomic-state-store.mjs';
import { PersonalDelivery } from '../src/telegram/telegram-delivery.mjs';
import { XWatcher } from '../src/x/x-watch.mjs';

const samples = 30;
const epoch = 1700000000000;

function written() {
  if (process.platform !== 'linux') return undefined;
  return Number(fs.readFileSync('/proc/self/io', 'utf8').match(/^write_bytes: (\d+)/m)[1]);
}

function measure(commit, bytes, afterCommit = () => {}) {
  const elapsed = [];
  for (let i = 1; i <= samples; i++) {
    const start = performance.now();
    commit(i);
    elapsed.push(performance.now() - start);
    afterCommit();
  }
  elapsed.sort((a, b) => a - b);
  return { p50: elapsed[14].toFixed(3), p95: elapsed[28].toFixed(3), bytes: bytes() };
}

function run(dir, size, x) {
  const file = path.join(dir, 'state.json');
  const backend = openStateBackend(dir, x ? 'worker' : 'delivery', 'sqlite');
  const db = backend.db;
  try {
    const rows = {};
    for (let i = 0; i < size; i++) {
      if (x) {
        const eventRef = i.toString(16).padStart(64, '0');
        rows[i] = { at: epoch + i, recipients: [], eventRef, attempts: 0 };
      } else {
        const key = '1:1:alice:story:' + i;
        rows[key] = epoch + i;
      }
    }
    const worker = x
      ? Object.assign(Object.create(XWatcher.prototype), { dir, file, state: {
        version: 2, accounts: { alice: { baseline: true, generations: {}, pending: rows, seen: {} } },
        requests: {}, history: {}, pool: {},
      } })
      : Object.assign(Object.create(PersonalDelivery.prototype), { file, state: {
        version: 1, pending: {}, seen: rows, initialized: {}, summaries: {}, firstSeen: {}, legacyImported: true,
      } });
    worker.persist();
    const initial = structuredClone(worker.state);
    let total = 0;
    const beforeJson = written();
    const json = measure(i => {
      if (x) Object.assign(rows[i], { retryAt: epoch + i, lastAttempt: epoch, attempts: 1 });
      else rows['1:1:alice:story:' + (size + i)] = epoch + i;
      worker.persist();
    }, () => total, () => { total += fs.statSync(file).size; });
    if (beforeJson !== undefined) json.writeBytes = written() - beforeJson;
    worker.backend = backend;
    worker.state = initial;
    if (!x) {
      worker.scope = 'personal';
      backend.save('manual', { version: 1, jobs: {} });
      for (const scope of ['x', 'tiktok']) backend.save(scope, { version: 1, receipts: {} });
    }
    worker.persist();
    backend.finish();
    db.exec('PRAGMA wal_autocheckpoint=0; PRAGMA wal_checkpoint(TRUNCATE)');
    const beforeSqlite = written();
    const sqlite = measure(i => {
      if (x) Object.assign(worker.state.accounts.alice.pending[i], { retryAt: epoch + i, lastAttempt: epoch, attempts: 1 });
      else worker.state.seen['1:1:alice:story:' + (size + i)] = epoch + i;
      worker.persist();
    }, () => fs.statSync(backend.file + '-wal').size);
    db.exec('PRAGMA wal_checkpoint(FULL)');
    if (beforeSqlite !== undefined) sqlite.writeBytes = written() - beforeSqlite;
    const saved = JSON.parse(fs.readFileSync(file, 'utf8'));
    assert.deepEqual(x ? saved.accounts.alice.pending : saved.seen, rows);
    assert.equal(db.prepare(x ? 'SELECT count(*) n FROM pending WHERE attempts=1' : 'SELECT count(*) n FROM seen').get().n,
      x ? samples : size + samples);
    console.log({ workload: x ? 'pending' : 'seen', size, json, sqlite });
  } finally {
    backend.close();
  }
}

console.log(process.version, process.versions.sqlite, process.platform, process.arch);
for (const size of [1000, 10000, 100000]) {
  for (const x of [true, false]) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'state-bench-'));
    try { run(dir, size, x); }
    finally { fs.rmSync(dir, { recursive: true, force: true }); }
  }
}
