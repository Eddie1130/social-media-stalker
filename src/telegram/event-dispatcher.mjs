import fs from 'node:fs';
import path from 'node:path';
import { load, log } from '../shared/error-monitor.mjs';
import { tikTokContentKinds, tikTokName } from '../tiktok/tiktok-settings.mjs';

const EVENT_FILENAME = /^[a-f0-9]{64}\.json$/;

export function resolveDispatcherMode(env = process.env) {
  const mode = env.TELEGRAM_DISPATCHER || 'lanes';
  if (!['lanes', 'unified'].includes(mode)) throw Error('TELEGRAM_INVALID_DISPATCHER');
  return mode;
}

export function classifyTikTokLane(kind) {
  if (kind === 'video') return 'video';
  if (kind === 'notice' || kind === 'start') return 'notice';
  if (kind === 'story') return 'story';
  if (tikTokContentKinds.includes(kind)) return 'content';
  return null;
}

export function validateTikTokEvent(event) {
  if (
    !event ||
    !tikTokName(event.username) ||
    !['start', 'video', 'notice', ...tikTokContentKinds].includes(event.kind) ||
    !Number.isFinite(event.at) ||
    !Array.isArray(event.recipients) ||
    event.recipients.some(r => !/^[1-9]\d{0,19}$/.test(r?.userId) || typeof r.generation !== 'string') ||
    typeof event.text !== 'string' ||
    event.text.length > 100000 ||
    !Array.isArray(event.files) ||
    event.files.some(f => typeof f !== 'string')
  ) {
    throw Error('TIKTOK_EVENT_INVALID');
  }
  return event;
}

/**
 * Unified single-scanner dispatcher for TikTok Telegram events (Epic #24, T12 / #39).
 * Scans the events directory once per interval, caches parsed+validated payloads by
 * (size, mtimeMs), and routes them into four independent lane queues so heavy video
 * uploads never starve story or notice delivery.
 */
export class TikTokEventDispatcher {
  constructor(dir, { minScanIntervalMs = 250, backoffMs = 60000, logFn = log } = {}) {
    this.dir = dir;
    this.minScanIntervalMs = minScanIntervalMs;
    this.backoffMs = backoffMs;
    this.logFn = logFn;
    this.cache = new Map();
    this.badEvents = new Map();
    this.queues = { notice: [], video: [], content: [], story: [] };
    this.lastScanAt = 0;
    this.hasBackedOffBadEvents = false;
    this.stats = { scans: 0, reads: 0, cacheHits: 0 };
  }

  scan(now = Date.now(), { force = false } = {}) {
    if (!force && this.lastScanAt > 0 && now - this.lastScanAt < this.minScanIntervalMs) {
      return this.queues;
    }
    fs.mkdirSync(this.dir, { recursive: true });
    const names = fs.readdirSync(this.dir).filter(n => EVENT_FILENAME.test(n)).sort();
    const present = new Set(names);
    for (const key of this.cache.keys()) {
      if (!present.has(key)) this.cache.delete(key);
    }
    for (const key of this.badEvents.keys()) {
      if (!present.has(key)) this.badEvents.delete(key);
    }

    const nextQueues = { notice: [], video: [], content: [], story: [] };
    let backedOff = false;

    for (const name of names) {
      if (now < (this.badEvents.get(name) || 0)) {
        backedOff = true;
        continue;
      }
      const file = path.join(this.dir, name);
      let st;
      try {
        st = fs.statSync(file);
      } catch (err) {
        if (err?.code === 'ENOENT') {
          this.cache.delete(name);
          this.badEvents.delete(name);
          continue;
        }
        backedOff = true;
        continue;
      }

      const cached = this.cache.get(name);
      if (cached && cached.size === st.size && cached.mtimeMs === st.mtimeMs) {
        this.stats.cacheHits++;
        nextQueues[cached.lane].push({ name, event: cached.event });
        continue;
      }

      try {
        this.stats.reads++;
        const event = load(file, null);
        if (!event) {
          this.cache.delete(name);
          this.badEvents.delete(name);
          continue;
        }
        validateTikTokEvent(event);
        const lane = classifyTikTokLane(event.kind);
        if (!lane) throw Error('TIKTOK_EVENT_INVALID');
        this.badEvents.delete(name);
        this.cache.set(name, { size: st.size, mtimeMs: st.mtimeMs, lane, event });
        nextQueues[lane].push({ name, event });
      } catch {
        this.cache.delete(name);
        this.badEvents.set(name, now + this.backoffMs);
        backedOff = true;
        this.logFn('TIKTOK_DELIVERY_FAILED', { event: name, reason: 'TIKTOK_EVENT_OR_FILE_UNAVAILABLE' });
      }
    }

    this.queues = nextQueues;
    this.lastScanAt = now;
    this.hasBackedOffBadEvents = backedOff;
    this.stats.scans++;
    return this.queues;
  }

  entriesForLane(lane, now = Date.now()) {
    this.scan(now);
    if (lane === 'all') {
      return [
        ...this.queues.notice,
        ...this.queues.story,
        ...this.queues.content,
        ...this.queues.video,
      ].sort((a, b) => a.name.localeCompare(b.name));
    }
    return [...(this.queues[lane] || [])];
  }

  _removeFromQueues(name) {
    for (const list of Object.values(this.queues)) {
      const idx = list.findIndex(item => item.name === name);
      if (idx !== -1) list.splice(idx, 1);
    }
  }

  invalidate() {
    this.lastScanAt = 0;
  }

  markRemoved(name) {
    this.cache.delete(name);
    this.badEvents.delete(name);
    this._removeFromQueues(name);
  }

  markBad(name, retryAt) {
    this.cache.delete(name);
    this.badEvents.set(name, retryAt);
    this.hasBackedOffBadEvents = true;
    this._removeFromQueues(name);
  }
}
