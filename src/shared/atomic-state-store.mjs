import { SqliteState } from './sqlite-state.mjs';
import fs from 'node:fs/promises';
import { existsSync } from 'node:fs';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import { recordStateWrite } from './performance-metrics.mjs';

export async function writeSnapshot(file, value, preSerialized, meta = null) {
  const started = performance.now();
  const externalStringifyMs = preSerialized !== undefined && Number.isFinite(meta?.stringifyMs)
    ? Math.max(0, meta.stringifyMs)
    : 0;
  let outcome = 'error';
  let bytes = 0;
  let stringifyMs = externalStringifyMs;
  let fsyncMs = 0;
  let tmp = null;
  let handle;
  let renamed = false;
  let primaryError = null;
  try {
    if (!(await fs.stat(path.dirname(file))).isDirectory()) throw Error('STATE_DIRECTORY_MISSING');
    let payload;
    if (preSerialized !== undefined) {
      payload = preSerialized;
    } else {
      const stringifyStarted = performance.now();
      try {
        payload = JSON.stringify(value);
      } finally {
        stringifyMs = performance.now() - stringifyStarted;
      }
    }
    if (typeof payload !== 'string') throw Error('STATE_SERIALIZATION_UNDEFINED');
    bytes = Buffer.byteLength(payload, 'utf8');
    tmp = `${file}.${randomUUID()}.tmp`;
    handle = await fs.open(tmp, 'wx', 0o600);
    await handle.writeFile(payload);
    const syncStarted = performance.now();
    try {
      await handle.sync();
    } finally {
      fsyncMs = performance.now() - syncStarted;
    }
    const closing = handle;
    handle = null;
    await closing.close();
    await fs.rename(tmp, file);
    renamed = true;
    outcome = 'ok';
  } catch (error) {
    primaryError = error;
    throw error;
  } finally {
    if (handle) {
      const closing = handle;
      handle = null;
      try { await closing.close(); } catch (closeError) { if (!primaryError) primaryError = closeError; }
    }
    if (tmp && !renamed) {
      try { await fs.rm(tmp, { force: true }); } catch {}
    }
    try {
      const ioMs = Math.max(0, performance.now() - started);
      recordStateWrite({
        file,
        mode: 'snapshot',
        bytes,
        stringifyMs,
        fsyncMs,
        totalMs: ioMs + externalStringifyMs,
        outcome,
      });
    } catch {}
  }
}

const RAW_NODE = Symbol('atomicCowNode');
const FREEZE_SNAPSHOTS = process.env.NODE_ENV === 'test' || process.env.NODE_ENV === 'development' || Boolean(process.env.NODE_TEST_CONTEXT);

function isPlainObject(val) {
  if (val === null || typeof val !== 'object' || Array.isArray(val)) return false;
  const proto = Object.getPrototypeOf(val);
  return proto === Object.prototype || proto === null;
}

function isCopyable(val) {
  return Array.isArray(val) || isPlainObject(val);
}

function deepFreeze(val) {
  if (!FREEZE_SNAPSHOTS || !isCopyable(val) || Object.isFrozen(val)) return val;
  Object.freeze(val);
  if (Array.isArray(val)) {
    for (let i = 0; i < val.length; i++) deepFreeze(val[i]);
  } else {
    for (const k of Object.keys(val)) deepFreeze(val[k]);
  }
  return val;
}

function deepCloneUnwrap(val) {
  if (val === null || typeof val !== 'object') return val;
  if (RAW_NODE in val) {
    return deepCloneUnwrap(val[RAW_NODE].materialize());
  }
  if (Array.isArray(val)) {
    return val.map(deepCloneUnwrap);
  }
  if (isPlainObject(val)) {
    const out = Object.getPrototypeOf(val) === null ? Object.create(null) : {};
    for (const k of Object.keys(val)) {
      out[k] = deepCloneUnwrap(val[k]);
    }
    return out;
  }
  return structuredClone(val);
}

/**
 * Copy-on-write draft for JSON-serializable state objects.
 * - Plain objects track child drafts by property key and rebuild bottom-up on finalize().
 * - Arrays materialize into an isolated deep clone on the first mutation so index-shifting
 *   methods (shift/unshift/splice/sort/reverse) can never write back to stale indices.
 * - External objects assigned into the draft are deep-cloned and recursively unwrapped so
 *   subsequent caller mutations or nested proxies can never corrupt store state.
 */
function createCowDraft(root) {
  if (!isCopyable(root)) {
    return { draft: root, isDirty: () => false, finalize: () => root, revoke: () => {} };
  }
  const owner = Symbol('cowDraftOwner');
  let anyDirty = false;
  let finalized = false;

  const isOwnedProxy = val => val !== null && typeof val === 'object' && RAW_NODE in val && val[RAW_NODE].owner === owner;
  const prepareValue = val => (isOwnedProxy(val) ? val : deepCloneUnwrap(val));
  const unwrapIfProxy = val => (val !== null && typeof val === 'object' && RAW_NODE in val ? val[RAW_NODE].materialize() : val);
  const assertActive = () => {
    if (finalized) throw new TypeError('COW_DRAFT_FINALIZED');
  };

  function makeNode(base, onDirty) {
    const isArr = Array.isArray(base);
    let copy = null;
    let arrayMaterialized = false;
    const children = new Map();

    const markDirty = () => {
      anyDirty = true;
      if (onDirty) onDirty();
    };

    const ensureCopy = () => {
      if (copy) return copy;
      if (isArr) {
        // Materialize array eagerly on any write so index shifts never desync child drafts,
        // while keeping existing child proxies live in-place so prior references stay connected.
        copy = base.map((item, idx) => {
          const child = children.get(String(idx));
          return child ? child.proxy : deepCloneUnwrap(item);
        });
        children.clear();
        arrayMaterialized = true;
      } else {
        copy = Object.assign(Object.getPrototypeOf(base) === null ? Object.create(null) : {}, base);
      }
      markDirty();
      return copy;
    };

    const materialize = () => {
      if (arrayMaterialized) {
        return copy.map(deepCloneUnwrap);
      }
      if (!copy && children.size === 0) return base;
      let dirtyChild = false;
      for (const child of children.values()) {
        if (child.isDirty()) { dirtyChild = true; break; }
      }
      if (!copy && !dirtyChild) return base;
      // Snapshotting a nested assignment must not detach live aliases in the draft.
      const source = copy ?? base;
      const out = isArr ? source.slice() : Object.assign(Object.create(Object.getPrototypeOf(source)), source);
      if (copy) {
        if (isArr) {
          for (let i = 0; i < out.length; i++) out[i] = unwrapIfProxy(out[i]);
        } else {
          for (const k of Object.keys(out)) out[k] = unwrapIfProxy(out[k]);
        }
      }
      for (const [k, child] of children.entries()) {
        if (child.isDirty()) out[k] = child.materialize();
      }
      return out;
    };

    const node = {
      owner,
      isDirty: () => {
        if (copy) return true;
        for (const child of children.values()) {
          if (child.isDirty()) return true;
        }
        return false;
      },
      materialize,
    };

    const proxyTarget = isArr ? [] : {};
    const proxy = new Proxy(proxyTarget, {
      get(_orig, key, receiver) {
        if (key === RAW_NODE) return node;
        if (arrayMaterialized) {
          const val = Reflect.get(copy, key, copy);
          if (Object.hasOwn(copy, key) && isCopyable(val) && !isOwnedProxy(val)) {
            // Array mutators must move the same draft that callers may still hold.
            copy[key] = makeNode(val, markDirty).proxy;
            return copy[key];
          }
          return typeof val === 'function' ? val.bind(receiver) : val;
        }
        const cur = copy ?? base;
        const val = Reflect.get(cur, key, cur);
        if (typeof val === 'function') {
          return val.bind(receiver);
        }
        if (isOwnedProxy(val)) {
          return val;
        }
        if (typeof key === 'string' && isCopyable(val)) {
          let child = children.get(key);
          if (!child) {
            child = makeNode(val, () => markDirty());
            children.set(key, child);
          }
          return child.proxy;
        }
        return val;
      },
      set(_orig, key, value) {
        assertActive();
        const target = ensureCopy();
        if (!arrayMaterialized && typeof key === 'string') children.delete(key);
        return Reflect.set(target, key, prepareValue(value), target);
      },
      deleteProperty(_orig, key) {
        assertActive();
        const cur = copy ?? base;
        if (!Reflect.has(cur, key)) return true;
        const target = ensureCopy();
        if (!arrayMaterialized && typeof key === 'string') children.delete(key);
        return Reflect.deleteProperty(target, key);
      },
      defineProperty(_orig, key, descriptor) {
        assertActive();
        const target = ensureCopy();
        if (!arrayMaterialized && typeof key === 'string') children.delete(key);
        const nextDesc = 'value' in descriptor ? { ...descriptor, value: prepareValue(descriptor.value) } : descriptor;
        return Reflect.defineProperty(target, key, nextDesc);
      },
      has(_orig, key) {
        if (key === RAW_NODE) return true;
        return Reflect.has(copy ?? base, key);
      },
      ownKeys() {
        return Reflect.ownKeys(copy ?? base);
      },
      getOwnPropertyDescriptor(_orig, key) {
        const desc = Reflect.getOwnPropertyDescriptor(copy ?? base, key);
        if (!desc) return undefined;
        return desc.configurable ? desc : { ...desc, configurable: true };
      },
    });
    node.proxy = proxy;
    return node;
  }

  const rootNode = makeNode(root, null);
  return {
    draft: rootNode.proxy,
    isDirty: () => anyDirty,
    finalize: () => {
      const out = rootNode.materialize();
      finalized = true;
      return out;
    },
    revoke: () => {
      finalized = true;
    },
  };
}

export class AtomicStateStore {
  constructor({ file, initial, writeSnapshot: writer = writeSnapshot }) {
    this.file = file;
    this.value = deepFreeze(structuredClone(initial));
    this.writer = writer;
    this.serialized = JSON.stringify(this.value);
    this.persisted = existsSync(file);
    this.version = 0;
    this.failed = null;
    this.tail = Promise.resolve();
  }

  current() {
    return structuredClone(this.value);
  }

  transact(mutator, { cloneResult = false } = {}) {
    const run = async () => {
      if (this.failed) throw this.failed;
      const { draft, isDirty, finalize, revoke } = createCowDraft(this.value);
      let replacement;
      let usedDraft;
      let next;
      try {
        replacement = await mutator(draft);
        usedDraft = replacement === undefined || replacement === draft;
        if (usedDraft && !isDirty() && this.persisted) {
          try {
            await fs.stat(this.file);
            return cloneResult ? this.current() : this.value;
          } catch (error) {
            this.failed = error;
            throw error;
          }
        }
        next = usedDraft ? finalize() : deepCloneUnwrap(replacement);
      } finally {
        revoke();
      }
      const stringifyStarted = performance.now();
      let nextSerialized;
      let stringifyMs = 0;
      try {
        nextSerialized = JSON.stringify(next);
        stringifyMs = performance.now() - stringifyStarted;
      } catch (error) {
        stringifyMs = performance.now() - stringifyStarted;
        try {
          recordStateWrite({
            file: this.file,
            mode: 'snapshot',
            bytes: 0,
            stringifyMs,
            fsyncMs: 0,
            totalMs: stringifyMs,
            outcome: 'error',
          });
        } catch {}
        throw error;
      }
      try {
        if (this.persisted && nextSerialized === this.serialized) {
          await fs.stat(this.file);
          return cloneResult ? this.current() : this.value;
        }
        await this.writer(this.file, next, nextSerialized, { stringifyMs });
        this.value = deepFreeze(next);
        this.serialized = nextSerialized;
        this.persisted = true;
        this.version++;
        return cloneResult ? this.current() : this.value;
      } catch (error) {
        this.failed = error;
        throw error;
      }
    };
    this.tail = this.tail.then(run, run);
    void this.tail.catch(() => {});
    return this.tail;
  }

  async flush() {
    await this.tail;
  }

  recover() {
    const run = async () => {
      const parsed = JSON.parse(await fs.readFile(this.file, 'utf8'));
      this.value = deepFreeze(parsed);
      this.serialized = JSON.stringify(parsed);
      this.persisted = true;
      this.failed = null;
      this.version++;
      return this.current();
    };
    this.tail = this.tail.then(run, run);
    void this.tail.catch(() => {});
    return this.tail;
  }
}

// Synchronous barriers are required before delivery requests and payload reclamation.

export function openStateBackend(dir, kind, backend = 'json') {
  const file = path.join(dir, kind + '.sqlite');
  if (backend === 'sqlite') return new SqliteState(file, kind);
  if (backend !== 'json') throw Error('STATE_BACKEND_INVALID');
  if (existsSync(file) || existsSync(file + '.required') || existsSync(file + '.importing')) {
    throw Error('STATE_EXPORT_REQUIRED');
  }
  return null;
}
