/**
 * Persistent indexed priority queues for X pending archive scheduling (Epic #24, T04 / #31).
 *
 * Preserves legacy semantics of XWatcher.archivePending():
 * - Eligibility: now >= (p.retryAt || 0)
 * - Ordering within live / quiet queues: (lastAttempt || 0) asc, at asc, insertion order asc
 * - Interleaving: up to 2 live, 1 quiet, remaining live (capped at limit-1 if quiet exists), remaining quiet
 */

class BinaryMinHeap {
  constructor(compare) {
    this.compare = compare;
    this.items = [];
  }

  get size() {
    return this.items.length;
  }

  peek() {
    return this.items[0];
  }

  push(item) {
    const items = this.items;
    let i = items.length;
    items.push(item);
    while (i > 0) {
      const parent = (i - 1) >> 1;
      if (this.compare(items[i], items[parent]) >= 0) break;
      const tmp = items[parent];
      items[parent] = items[i];
      items[i] = tmp;
      i = parent;
    }
  }

  pop() {
    const items = this.items;
    if (!items.length) return undefined;
    const top = items[0];
    const last = items.pop();
    if (items.length) {
      items[0] = last;
      this._siftDown(0);
    }
    return top;
  }

  clear() {
    this.items.length = 0;
  }

  _siftDown(i) {
    const items = this.items;
    const len = items.length;
    while (true) {
      let smallest = i;
      const left = (i << 1) + 1;
      const right = left + 1;
      if (left < len && this.compare(items[left], items[smallest]) < 0) smallest = left;
      if (right < len && this.compare(items[right], items[smallest]) < 0) smallest = right;
      if (smallest === i) break;
      const tmp = items[i];
      items[i] = items[smallest];
      items[smallest] = tmp;
      i = smallest;
    }
  }
}

const compareReady = (a, b) => (a.lastAttempt - b.lastAttempt) || (a.at - b.at) || (a.seq - b.seq);
const compareRetry = (a, b) => (a.retryAt - b.retryAt) || (a.seq - b.seq);

export function interleavePending(live, quiet, limit = 50) {
  const liveCount = Math.min(live.length, quiet.length ? limit - 1 : limit);
  return [
    ...live.slice(0, Math.min(2, liveCount)),
    ...quiet.slice(0, 1),
    ...live.slice(2, liveCount),
    ...quiet.slice(1, limit - liveCount),
  ];
}

export function selectPendingLegacy(names, pendingForName, now, limit = 50) {
  const eligible = names
    .flatMap(name => Object.entries(pendingForName(name) || {}).map(([key, p]) => ({ name, key, p })))
    .filter(({ p }) => now >= (p.retryAt || 0))
    .sort((a, b) => (a.p.lastAttempt || 0) - (b.p.lastAttempt || 0) || a.p.at - b.p.at);
  const live = eligible.filter(({ p }) => p.recipients.length > 0);
  const quiet = eligible.filter(({ p }) => p.recipients.length === 0);
  return interleavePending(live, quiet, limit);
}

export class XPendingIndex {
  constructor() {
    this.entries = new Map();
    this.liveHeap = new BinaryMinHeap(compareReady);
    this.quietHeap = new BinaryMinHeap(compareReady);
    this.retryHeap = new BinaryMinHeap(compareRetry);
    this.seq = 0;
  }

  get size() {
    return this.entries.size;
  }

  _id(name, key) {
    return `${name}\0${key}`;
  }

  clear() {
    this.entries.clear();
    this.liveHeap.clear();
    this.quietHeap.clear();
    this.retryHeap.clear();
    this.seq = 0;
  }

  rebuild(names, pendingForName) {
    this.clear();
    for (const name of names) {
      const pending = pendingForName(name);
      if (!pending) continue;
      for (const [key, p] of Object.entries(pending)) {
        this.upsert(name, key, p);
      }
    }
  }

  add(name, key, p) {
    this.upsert(name, key, p);
  }

  update(name, key, p) {
    this.upsert(name, key, p);
  }

  markAttempt(name, key, lastAttempt, retryAt = 0) {
    const existing = this.entries.get(this._id(name, key));
    if (!existing) return;
    existing.p.lastAttempt = lastAttempt;
    existing.p.retryAt = retryAt;
    this.upsert(name, key, existing.p);
  }

  upsert(name, key, p) {
    const id = this._id(name, key);
    const existing = this.entries.get(id);
    const seq = existing ? existing.seq : ++this.seq;
    const version = existing ? existing.version + 1 : 1;
    const entry = {
      id,
      name,
      key,
      p,
      seq,
      version,
      live: (p.recipients?.length || 0) > 0,
      lastAttempt: p.lastAttempt || 0,
      at: p.at || 0,
      retryAt: p.retryAt || 0,
    };
    this.entries.set(id, entry);
    this._enqueue(entry);
    this._maybeCompact();
  }

  remove(name, key) {
    const id = this._id(name, key);
    if (this.entries.delete(id)) {
      this._maybeCompact();
    }
  }

  _pushReady(entry) {
    const node = {
      id: entry.id,
      version: entry.version,
      lastAttempt: entry.lastAttempt,
      at: entry.at,
      seq: entry.seq,
    };
    if (entry.live) this.liveHeap.push(node);
    else this.quietHeap.push(node);
  }

  _enqueue(entry) {
    if (entry.retryAt > 0) {
      this.retryHeap.push({
        id: entry.id,
        version: entry.version,
        retryAt: entry.retryAt,
        seq: entry.seq,
      });
    } else {
      this._pushReady(entry);
    }
  }

  _isCurrent(node) {
    const cur = this.entries.get(node.id);
    return cur !== undefined && cur.version === node.version;
  }

  _promoteDueRetries(now) {
    while (this.retryHeap.size > 0) {
      const top = this.retryHeap.peek();
      if (!this._isCurrent(top)) {
        this.retryHeap.pop();
        continue;
      }
      if (top.retryAt > now) break;
      this.retryHeap.pop();
      this._pushReady(this.entries.get(top.id));
    }
  }

  _maybeCompact() {
    const totalHeapNodes = this.liveHeap.size + this.quietHeap.size + this.retryHeap.size;
    if (totalHeapNodes > this.entries.size * 4 + 256) {
      this.liveHeap.clear();
      this.quietHeap.clear();
      this.retryHeap.clear();
      for (const entry of this.entries.values()) {
        this._enqueue(entry);
      }
    }
  }

  _peekTop(heap, maxCount, activeSet) {
    const picked = [];
    const popped = [];
    while (picked.length < maxCount && heap.size > 0) {
      const node = heap.pop();
      if (!this._isCurrent(node)) continue;
      popped.push(node);
      const entry = this.entries.get(node.id);
      if (activeSet && !activeSet.has(entry.name)) continue;
      picked.push({ name: entry.name, key: entry.key, p: entry.p });
    }
    for (let i = 0; i < popped.length; i++) {
      heap.push(popped[i]);
    }
    return picked;
  }

  select(now, limit = 50, activeNames = null) {
    this._promoteDueRetries(now);
    const activeSet = activeNames ? (activeNames instanceof Set ? activeNames : new Set(activeNames)) : null;
    const live = this._peekTop(this.liveHeap, limit, activeSet);
    const quiet = this._peekTop(this.quietHeap, limit, activeSet);
    return interleavePending(live, quiet, limit);
  }

  hasReady(now, activeNames = null) {
    this._promoteDueRetries(now);
    const activeSet = activeNames ? (activeNames instanceof Set ? activeNames : new Set(activeNames)) : null;
    return this._peekTop(this.liveHeap, 1, activeSet).length > 0 ||
      this._peekTop(this.quietHeap, 1, activeSet).length > 0;
  }

  earliestRetryAt(activeNames = null) {
    const activeSet = activeNames ? (activeNames instanceof Set ? activeNames : new Set(activeNames)) : null;
    const skipped = [];
    let found = null;
    while (this.retryHeap.size > 0) {
      const top = this.retryHeap.peek();
      if (!this._isCurrent(top)) {
        this.retryHeap.pop();
        continue;
      }
      const entry = this.entries.get(top.id);
      if (activeSet && !activeSet.has(entry.name)) {
        skipped.push(this.retryHeap.pop());
        continue;
      }
      found = top.retryAt;
      break;
    }
    for (let i = 0; i < skipped.length; i++) {
      this.retryHeap.push(skipped[i]);
    }
    return found;
  }
}

export class XHistoryKeyIndex {
  constructor() {
    this.byUser = new Map();
    this.jobState = new Map();
  }

  sync(historyMap) {
    const seenIds = new Set();
    for (const [id, job] of Object.entries(historyMap || {})) {
      seenIds.add(id);
      const active = !job.reported && Array.isArray(job.archiveKeys) && job.archiveKeys.length > 0;
      const prev = this.jobState.get(id);
      if (!active) {
        if (prev) this._removeJob(id, prev);
        continue;
      }
      const keys = job.archiveKeys;
      if (prev && prev.username === job.username && prev.job === job && prev.keys.length === keys.length && prev.keysRef === keys) {
        continue;
      }
      const canAppend = Boolean(
        prev &&
        prev.username === job.username &&
        prev.job === job &&
        prev.keysRef === keys &&
        prev.keys.length < keys.length,
      );
      if (!canAppend && prev) {
        this._removeJob(id, prev);
      }
      let userMap = this.byUser.get(job.username);
      if (!userMap) {
        userMap = new Map();
        this.byUser.set(job.username, userMap);
      }
      const startIndex = canAppend ? prev.keys.length : 0;
      const snapshot = canAppend ? prev.keys : [];
      for (let i = startIndex; i < keys.length; i++) {
        const k = keys[i];
        snapshot.push(k);
        let jobs = userMap.get(k);
        if (!jobs) {
          jobs = new Set();
          userMap.set(k, jobs);
        }
        jobs.add(job);
      }
      this.jobState.set(id, { username: job.username, job, keys: snapshot, keysRef: keys });
    }
    for (const [id, prev] of this.jobState.entries()) {
      if (!seenIds.has(id)) this._removeJob(id, prev);
    }
  }

  _removeJob(id, prev) {
    const userMap = this.byUser.get(prev.username);
    if (userMap) {
      for (let i = 0; i < prev.keys.length; i++) {
        const k = prev.keys[i];
        const jobs = userMap.get(k);
        if (jobs) {
          jobs.delete(prev.job);
          if (!jobs.size) userMap.delete(k);
        }
      }
      if (!userMap.size) this.byUser.delete(prev.username);
    }
    this.jobState.delete(id);
  }

  jobsFor(username, key) {
    return this.byUser.get(username)?.get(key) || null;
  }
}
