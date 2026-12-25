import { SqliteState } from './sqlite-state.mjs';
import fs from 'node:fs/promises';
import { existsSync } from 'node:fs';
import path from 'node:path';
import { randomUUID } from 'node:crypto';

export async function writeSnapshot(file, value, preSerialized) {
  if (!(await fs.stat(path.dirname(file))).isDirectory()) throw Error('STATE_DIRECTORY_MISSING');
  const tmp = `${file}.${randomUUID()}.tmp`;
  let handle;
  let renamed = false;
  try {
    handle = await fs.open(tmp, 'wx', 0o600);
    await handle.writeFile(preSerialized !== undefined ? preSerialized : JSON.stringify(value));
    await handle.sync();
    await handle.close(); handle = null;
    await fs.rename(tmp, file);
    renamed = true;
  } finally {
    if (handle) await handle.close();
    if (!renamed) await fs.rm(tmp, { force: true });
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
    return { draft: root, isDirty: () => false, finalize: () => root };
  }
  let anyDirty = false;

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
        // Materialize array eagerly on any write so index shifts never desync child drafts.
        copy = base.map((item, idx) => {
          const child = children.get(String(idx));
          return child ? child.materialize() : deepCloneUnwrap(item);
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
      if (arrayMaterialized) return copy;
      if (!copy && children.size === 0) return base;
      let dirtyChild = false;
      for (const child of children.values()) {
        if (child.isDirty()) { dirtyChild = true; break; }
      }
      if (!copy && !dirtyChild) return base;
      const out = copy || (isArr ? base.slice() : Object.assign(Object.getPrototypeOf(base) === null ? Object.create(null) : {}, base));
      for (const [k, child] of children.entries()) {
        if (child.isDirty()) out[k] = child.materialize();
      }
      return out;
    };

    const node = {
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
          return typeof val === 'function' ? val.bind(copy) : val;
        }
        const cur = copy ?? base;
        const val = Reflect.get(cur, key, cur);
        if (typeof val === 'function') {
          return val.bind(receiver);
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
        const target = ensureCopy();
        if (!arrayMaterialized && typeof key === 'string') children.delete(key);
        return Reflect.set(target, key, deepCloneUnwrap(value), target);
      },
      deleteProperty(_orig, key) {
        const cur = copy ?? base;
        if (!Reflect.has(cur, key)) return true;
        const target = ensureCopy();
        if (!arrayMaterialized && typeof key === 'string') children.delete(key);
        return Reflect.deleteProperty(target, key);
      },
      defineProperty(_orig, key, descriptor) {
        const target = ensureCopy();
        if (!arrayMaterialized && typeof key === 'string') children.delete(key);
        const nextDesc = 'value' in descriptor ? { ...descriptor, value: deepCloneUnwrap(descriptor.value) } : descriptor;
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
    finalize: () => rootNode.materialize(),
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
      const { draft, isDirty, finalize } = createCowDraft(this.value);
      const replacement = await mutator(draft);
      const usedDraft = replacement === undefined || replacement === draft;
      if (usedDraft && !isDirty() && this.persisted) {
        try {
          await fs.stat(this.file);
          return cloneResult ? this.current() : this.value;
        } catch (error) {
          this.failed = error;
          throw error;
        }
      }
      const next = usedDraft ? finalize() : deepCloneUnwrap(replacement);
      const nextSerialized = JSON.stringify(next);
      try {
        if (this.persisted && nextSerialized === this.serialized) {
          await fs.stat(this.file);
          return cloneResult ? this.current() : this.value;
        }
        await this.writer(this.file, next, nextSerialized);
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
