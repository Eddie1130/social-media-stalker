import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const tables = ['pending', 'seen', 'firstSeen', 'history_jobs', 'history_archive_keys', 'receipts', 'jobs'];
const deliveryMaps = { personal: ['pending', 'seen', 'firstSeen'], manual: ['jobs'], x: ['receipts'], tiktok: ['receipts'] };
const invalid = () => { throw Error('STATE_SQLITE_INVALID'); };

function database(file, readOnly = false) {
  const [major, minor] = process.versions.node.split('.').map(Number);
  if (major < 22 || (major === 22 && minor < 13)) throw Error('STATE_SQLITE_NODE_VERSION');
  const { DatabaseSync } = require('node:sqlite');
  if (!readOnly && !fs.existsSync(file)) fs.writeFileSync(file, '', { flag: 'wx', mode: 0o600 });
  if (!fs.lstatSync(file).isFile()) invalid();
  const db = new DatabaseSync(file, { readOnly });
  try {
    // Large ordered restores must also work in read-only containers without /tmp.
    db.exec('PRAGMA temp_store=MEMORY');
    return db;
  } catch (error) { db.close(); throw error; }
}

function check(db, kind) {
  if (db.prepare('PRAGMA quick_check').get().quick_check !== 'ok' ||
      db.prepare('PRAGMA user_version').get().user_version !== 1 ||
      db.prepare('SELECT kind FROM migration').get()?.kind !== kind) invalid();
  for (const table of tables) db.prepare(`SELECT seq,scope,name,key,value FROM ${table} LIMIT 0`);
}

function schema(db) {
  db.exec('CREATE TABLE migration(kind TEXT PRIMARY KEY, original_refs TEXT NOT NULL); CREATE TABLE roots(scope TEXT PRIMARY KEY,value TEXT NOT NULL)');
  for (const table of tables) {
    const scheduling = table === 'pending' ? `
      lane AS (CASE WHEN json_array_length(value,'$.recipients') > 0 THEN 'live' ELSE 'quiet' END),
      at AS (json_extract(value,'$.at')), last_attempt AS (coalesce(json_extract(value,'$.lastAttempt'),0)),
      event_ref AS (json_extract(value,'$.eventRef')), attempts AS (coalesce(json_extract(value,'$.attempts'),0)),
      recipients_json AS (json_extract(value,'$.recipients')),` : '';
    const delivery = ['pending','receipts','jobs'].includes(table) ? `
      retry_at AS (coalesce(json_extract(value,'$.retryAt'),0)),
      inflight AS (json_extract(value,'$.inflight')), uncertain AS (json_extract(value,'$.uncertain')),` : '';
    db.exec(`CREATE TABLE ${table}(seq INTEGER PRIMARY KEY, scope TEXT, name TEXT, key TEXT,
      value TEXT NOT NULL, ${scheduling} ${delivery} UNIQUE(scope,name,key))`);
  }
  db.exec('CREATE INDEX retry ON pending(lane,retry_at); CREATE INDEX ready ON pending(lane,last_attempt,at)');
}

function restore(db, scope, includeSeen) {
  const row = db.prepare('SELECT value FROM roots WHERE scope=?').get(scope);
  if (!row) invalid();
  const state = JSON.parse(row.value);
  if (scope === 'worker' ? state.version !== 2 : state.version !== 1) invalid();
  const worker = scope === 'worker';
  const maps = worker ? ['history_jobs','history_archive_keys','pending','seen'] : deliveryMaps[scope];
  for (const table of maps) {
    if (table === 'seen' && !includeSeen) continue;
    for (const { name, key, value } of db.prepare(`SELECT name,key,value FROM ${table} WHERE scope=? ORDER BY seq`).iterate(scope)) {
      let target = state[table];
      if (worker) {
        if (table === 'history_jobs') target = state.history;
        else if (table === 'history_archive_keys') target = state.history[name]?.archiveKeys;
        else target = Object.hasOwn(state.accounts, name) && state.accounts[name][table];
      }
      if (!target || Object.hasOwn(target, key)) invalid();
      Object.defineProperty(target, key, { value: JSON.parse(value), enumerable: true, configurable: true, writable: true });
    }
  }
  return state;
}

export function exportState(file, kind) {
  const db = database(file, true);
  try {
    db.exec('BEGIN');
    check(db, kind);
    const scopes = kind === 'worker' ? ['worker'] : Object.keys(deliveryMaps);
    return Object.fromEntries(scopes.map(scope => [scope, restore(db, scope, true)]));
  } finally { db.close(); }
}

// Track mutations even when the scheduler retains a reference across commits.
function track(value, touch) {
  if (!value || typeof value !== 'object') return value;
  const cache = new WeakMap();
  function wrap(object) {
    if (!object || typeof object !== 'object') return object;
    if (!cache.has(object)) cache.set(object, new Proxy(object, {
      get(target, key) { return wrap(target[key]); },
      set(target, key, next) { target[key] = next; touch(); return true; },
      deleteProperty(target, key) { delete target[key]; touch(); return true; },
    }));
    return cache.get(object);
  }
  return wrap(value);
}

function trackedMap(source, dirty) {
  const wrap = (key, value) => track(value, () => dirty.add(key));
  for (const key of Object.keys(source)) source[key] = wrap(key, source[key]);
  return new Proxy(source, {
    set(target, key, value) {
      Object.defineProperty(target, key, { value: wrap(key, value), enumerable: true, configurable: true, writable: true });
      dirty.add(key);
      return true;
    },
    deleteProperty(target, key) { delete target[key]; dirty.add(key); return true; },
  });
}

export class SqliteState {
  constructor(file, kind) {
    this.file = file;
    this.kind = kind;
    this.maps = new Map();
    this.statements = new Map();
    this.roots = new Map();
    this.histories = new Map();
    this.accountNames = new Set();
    fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
    try {
      // A separate process lock leaves the WAL available to read-only clients.
      this.lock = database(file + '.lock');
      this.lock.exec('BEGIN IMMEDIATE');
      this.fresh = !fs.existsSync(file);
      if (this.fresh && fs.existsSync(file + '.required')) invalid();
      if (this.fresh && !fs.existsSync(file + '.importing')) {
        fs.writeFileSync(file + '.importing', '1', { flag: 'wx', mode: 0o600, flush: true });
      }
      this.db = database(file);
      if (!this.fresh && fs.existsSync(file + '.importing') && !fs.existsSync(file + '.required') &&
          this.db.prepare('SELECT count(*) n FROM sqlite_schema').get().n === 0) this.fresh = true;
      if (!this.fresh) check(this.db, kind);
      if (this.db.prepare('PRAGMA journal_mode=WAL').get().journal_mode !== 'wal') invalid();
      this.db.exec('PRAGMA synchronous=FULL');
      if (this.db.prepare('PRAGMA synchronous').get().synchronous !== 2) invalid();
      if (this.fresh) {
        this.db.exec('BEGIN IMMEDIATE');
        schema(this.db);
      }
    } catch (error) { this.close(); throw error; }
  }

  close() {
    this.db?.close();
    this.lock?.close();
  }

  read(scope, fallback) {
    if (this.fresh) return fallback();
    const state = restore(this.db, scope, scope !== 'personal');
    // Reattach restored rows without marking the whole database dirty.
    if (scope === 'worker') {
      for (const [name, account] of Object.entries(state.accounts)) {
        for (const table of ['pending', 'seen']) this.attachMap(scope, name, account, table).dirty.clear();
      }
      for (const [id, job] of Object.entries(state.history)) {
        this.histories.set(id, { keys: job.archiveKeys, length: job.archiveKeys?.length || 0 });
      }
    } else {
      for (const table of deliveryMaps[scope]) this.attachMap(scope, '', state, table).dirty.clear();
    }
    return state;
  }

  originalRefs(state) {
    if (this.fresh) {
      this.refs = new Set();
      for (const account of Object.values(state.accounts)) {
        for (const row of Object.values(account.pending)) if (row?.eventRef) this.refs.add(row.eventRef);
      }
      return this.refs;
    }
    const refs = JSON.parse(this.db.prepare('SELECT original_refs FROM migration').get().original_refs);
    if (!Array.isArray(refs) || refs.some(ref => !/^[a-f0-9]{64}$/.test(ref))) invalid();
    return new Set(refs);
  }

  hasSeen(key) {
    return !!this.statement('SELECT 1 FROM seen WHERE scope=\'personal\' AND name=\'\' AND key=?').get(key);
  }

  statement(sql) {
    if (!this.statements.has(sql)) this.statements.set(sql, this.db.prepare(sql));
    return this.statements.get(sql);
  }

  put(table, scope, name, key, value) {
    if (value === undefined) {
      this.statement(`DELETE FROM ${table} WHERE scope=? AND name=? AND key=?`).run(scope, name, key);
    } else {
      this.statement(`INSERT INTO ${table}(scope,name,key,value) VALUES(?,?,?,?)
        ON CONFLICT(scope,name,key) DO UPDATE SET value=excluded.value WHERE value<>excluded.value`)
        .run(scope, name, key, JSON.stringify(value));
    }
  }

  attachMap(scope, name, owner, table) {
    const id = JSON.stringify([scope, name, table]);
    let record = this.maps.get(id);
    if (!record || record.map !== owner[table]) {
      const replace = Boolean(record);
      const dirty = new Set(Object.keys(owner[table]));
      const map = trackedMap(owner[table], dirty);
      owner[table] = map;
      record = { map, dirty, replace };
      this.maps.set(id, record);
    }
    return record;
  }

  flushMap(scope, name, owner, table) {
    const record = this.attachMap(scope, name, owner, table);
    if (record.replace) {
      this.statement(`DELETE FROM ${table} WHERE scope=? AND name=?`).run(scope, name);
      record.replace = false;
    }
    for (const key of record.dirty) {
      this.put(table, scope, name, key, Object.hasOwn(record.map, key) ? record.map[key] : undefined);
    }
    record.dirty.clear();
  }

  splitWorker(state) {
    const root = { ...state, accounts: {}, history: {} };
    for (const name of this.accountNames) {
      if (Object.hasOwn(state.accounts, name)) continue;
      for (const table of ['pending', 'seen']) {
        this.statement(`DELETE FROM ${table} WHERE scope='worker' AND name=?`).run(name);
        this.maps.delete(JSON.stringify(['worker', name, table]));
      }
      this.accountNames.delete(name);
    }
    for (const [name, account] of Object.entries(state.accounts)) {
      this.accountNames.add(name);
      for (const table of ['pending','seen']) this.flushMap('worker', name, account, table);
      Object.defineProperty(root.accounts, name, { enumerable: true, value: { ...account, pending: {}, seen: {} } });
    }
    for (const id of new Set([...this.histories.keys(), ...Object.keys(state.history)])) {
      const job = state.history[id];
      const previous = this.histories.get(id);
      const keys = job?.archiveKeys;
      if (keys !== undefined && !Array.isArray(keys)) invalid();
      if (!previous || previous.keys !== keys || previous.length > (keys?.length || 0)) {
        if (!this.fresh || previous) this.statement('DELETE FROM history_archive_keys WHERE name=?').run(id);
        this.histories.set(id, { keys, length: 0 });
      }
      const record = this.histories.get(id);
      while (record.length < (keys?.length || 0)) {
        const i = record.length++;
        this.put('history_archive_keys', 'worker', id, String(i), keys[i]);
      }
      this.put('history_jobs', 'worker', '', id, keys ? { ...job, archiveKeys: [] } : job);
      if (!job) this.histories.delete(id);
    }
    return root;
  }

  save(scope, state) {
    if (this.failed) throw this.failed;
    try {
      if (!this.fresh) this.db.exec('BEGIN IMMEDIATE');
      const root = scope === 'worker' ? this.splitWorker(state) : { ...state };
      if (scope !== 'worker') {
        for (const table of deliveryMaps[scope]) {
          this.flushMap(scope, '', state, table);
          root[table] = {};
        }
      }
      const value = JSON.stringify(root);
      if (this.roots.get(scope) !== value) {
        this.statement('INSERT INTO roots VALUES(?,?) ON CONFLICT(scope) DO UPDATE SET value=excluded.value WHERE value<>excluded.value').run(scope, value);
        this.roots.set(scope, value);
      }
      if (!this.fresh) this.db.exec('COMMIT');
      // Personal delivery only needs uncommitted keys in memory.
      if (scope === 'personal') {
        this.maps.delete(JSON.stringify([scope, '', 'seen']));
        state.seen = {};
      }
    } catch (error) {
      this.failed = error;
      if (this.db.isTransaction) this.db.exec('ROLLBACK');
      throw error;
    }
  }

  finish() {
    if (this.fresh) {
      const scopes = this.kind === 'worker' ? ['worker'] : Object.keys(deliveryMaps);
      if (!scopes.every(scope => this.roots.has(scope))) invalid();
      this.db.prepare('INSERT INTO migration VALUES(?,?)').run(this.kind, JSON.stringify([...(this.refs || [])]));
      this.db.exec('PRAGMA user_version=1; COMMIT');
      this.fresh = false;
    }
    if (!fs.existsSync(this.file + '.required')) {
      fs.writeFileSync(this.file + '.required', '1', { flag: 'wx', mode: 0o600, flush: true });
      const fd = fs.openSync(path.dirname(this.file), 'r');
      try { fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
    }
    fs.rmSync(this.file + '.importing', { force: true });
  }
}
