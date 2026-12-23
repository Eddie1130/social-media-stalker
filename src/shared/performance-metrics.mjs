const names = new Set(['settings_commit','event_loop','api_slot','api_http','reply_queue','reply_total','browser_query','browser_navigation','browser_restart','media_download','media_bytes','media_fsync','queue_added','queue_completed','queue_failed']);
const dimensions = { platform:['ig','x','tt'], lane:['interactive','media','notice','story','video','content'], kind:['post','repost','story','profile','like'], outcome:['ok','error','retry','cancelled'] };
const bounds = [1,5,10,25,50,100,250,500,1000,2000,5000,10000,30000,60000,180000,Infinity];

const STATE_CATEGORY_LIST = [
  'settings',
  'health',
  'issues',
  'archive_layout',
  'ig_story_watch',
  'ig_story_archive',
  'ig_catalog',
  'ig_relationships',
  'ig_profile_enrichment',
  'ig_manual',
  'x_worker',
  'x_job',
  'x_pending_blob',
  'x_delivery',
  'tiktok_delivery',
  'telegram_delivery',
  'telegram_rate',
  'event_queue',
  'media_manifest',
  'watchdog',
  'other',
];
const STATE_CATEGORY_SET = new Set(STATE_CATEGORY_LIST);
export const STATE_CATEGORIES = Object.freeze([...STATE_CATEGORY_LIST]);

const STATE_MODES = new Set(['atomic', 'snapshot']);
const STATE_OUTCOMES = new Set(['ok', 'error']);
const HEX64_JSON = /^[a-f0-9]{64}\.json$/;
const NUMERIC_JSON = /^\d+\.json$/;

function round3(value) {
  return Math.round(value * 1000) / 1000;
}

function assertValidTimestamp(value) {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
    throw Error('INVALID_STATE_WRITE_METRIC');
  }
  return value;
}

/**
 * Maps a state file path to an anonymized allow-listed category so telemetry
 * never leaks target usernames, private domains, or local directory paths.
 */
export function classifyStateFile(file) {
  if (typeof file !== 'string' || file.length === 0) return 'other';
  const normalized = file.replace(/\\/g, '/').toLowerCase();
  const lastSlash = normalized.lastIndexOf('/');
  const base = lastSlash === -1 ? normalized : normalized.slice(lastSlash + 1);
  const dirPart = lastSlash === -1 ? '' : normalized.slice(0, lastSlash);
  const prevSlash = dirPart.lastIndexOf('/');
  const parent = prevSlash === -1 ? dirPart : dirPart.slice(prevSlash + 1);
  const grandPart = prevSlash === -1 ? '' : dirPart.slice(0, prevSlash);
  const grandSlash = grandPart.lastIndexOf('/');
  const grandParent = grandSlash === -1 ? grandPart : grandPart.slice(grandSlash + 1);

  if (base === 'health.json') return 'health';
  if (base === 'settings.json') return 'settings';
  if (parent.includes('watchdog') || base.startsWith('watchdog')) return 'watchdog';
  if (base === 'issues.json') return 'issues';
  if (base === 'archive-layout.json') return 'archive_layout';
  if (base === 'instagram-profile-enrichment.json') return 'ig_profile_enrichment';
  if (parent === 'relationships' && base.startsWith('instagram-') && base.endsWith('.json')) return 'ig_relationships';
  if (base.startsWith('watch-media-') && base.endsWith('.json')) return 'ig_story_watch';
  if (base.startsWith('archive-') && base.endsWith('.json')) return 'ig_story_archive';
  if (base.startsWith('catalog-') && base.endsWith('.json')) return 'ig_catalog';
  if (parent === 'tiktok' && base === 'x-delivery.json') return 'tiktok_delivery';
  if (base === 'x-delivery.json') return 'x_delivery';
  if (base === 'delivery.json' || base === 'manual-delivery.json') return 'telegram_delivery';
  if (base === 'api-rate.json' || base === 'rate.json' || base.startsWith('telegram-rate')) return 'telegram_rate';
  if ((parent === 'manual' && base === 'cache.json') || (grandParent === 'manual' && parent === 'jobs')) return 'ig_manual';
  if (base === 'worker.json' || (parent === 'x' && base === 'state.json')) return 'x_worker';
  if (grandParent === 'x' && parent === 'jobs') return 'x_job';
  if (parent === 'pending') return 'x_pending_blob';
  if (parent === 'events' || parent === 'outbox' || HEX64_JSON.test(base)) return 'event_queue';
  if (base === 'media_manifest.json' || base === 'manifest.json' || base === 'history.json' || (parent === 'posts' && NUMERIC_JSON.test(base))) return 'media_manifest';
  return 'other';
}

export class PerformanceMetrics {
  constructor({ maxSeries = 128, stateWriteThrottleMs = 1000, clock = Date.now } = {}) {
    this.maxSeries = maxSeries;
    this.data = new Map();
    this.dropped = 0;
    this.stateWrites = new Map();
    this.stateWriteThrottleMs = Math.max(0, Number(stateWriteThrottleMs) || 0);
    this.clock = clock;
    this.stateWriteDirty = false;
    this.stateWriteCache = null;
    this.stateWriteCacheAt = 0;
  }

  record(name, value, tags = {}) {
    if (!names.has(name) || !Number.isFinite(value) || Object.entries(tags).some(([k, v]) => !dimensions[k]?.includes(v))) throw Error('INVALID_PERFORMANCE_METRIC');
    const sorted = Object.fromEntries(Object.entries(tags).sort());
    const key = JSON.stringify([name, sorted]);
    if (!this.data.has(key)) {
      if (this.data.size >= this.maxSeries) { this.dropped++; return; }
      this.data.set(key, { name, dimensions: sorted, count: 0, sum: 0, max: 0, last: 0, recent: [], buckets: bounds.map(() => 0) });
    }
    const row = this.data.get(key);
    value = Math.max(0, value);
    row.count++;
    row.last = value;
    row.recent.push(value);
    if (row.recent.length > 32) row.recent.shift();
    row.sum += value;
    row.max = Math.max(row.max, value);
    row.buckets[bounds.findIndex(b => value <= b)]++;
  }

  recordStateWrite({
    file,
    category,
    mode = 'atomic',
    bytes = 0,
    stringifyMs = 0,
    fsyncMs = 0,
    totalMs = 0,
    outcome = 'ok',
    now = this.clock(),
  } = {}) {
    const resolvedCategory = category !== undefined ? category : classifyStateFile(file);
    if (!STATE_CATEGORY_SET.has(resolvedCategory) || !STATE_MODES.has(mode) || !STATE_OUTCOMES.has(outcome)) {
      throw Error('INVALID_STATE_WRITE_METRIC');
    }
    if (!Number.isFinite(bytes) || !Number.isFinite(stringifyMs) || !Number.isFinite(fsyncMs) || !Number.isFinite(totalMs)) {
      throw Error('INVALID_STATE_WRITE_METRIC');
    }
    const safeNow = assertValidTimestamp(now);
    const safeBytes = Math.max(0, bytes);
    const safeStringifyMs = Math.max(0, stringifyMs);
    const safeFsyncMs = Math.max(0, fsyncMs);
    const safeTotalMs = Math.max(Math.max(0, totalMs), safeStringifyMs + safeFsyncMs);
    const key = `${resolvedCategory}:${mode}`;
    let row = this.stateWrites.get(key);
    if (!row) {
      row = {
        category: resolvedCategory,
        mode,
        count: 0,
        errors: 0,
        bytesSum: 0,
        bytesMax: 0,
        lastBytes: 0,
        stringifyMsSum: 0,
        stringifyMsMax: 0,
        fsyncMsSum: 0,
        fsyncMsMax: 0,
        totalMsSum: 0,
        totalMsMax: 0,
        firstAt: safeNow,
        lastAt: safeNow,
      };
      this.stateWrites.set(key, row);
    }
    row.count++;
    if (outcome !== 'ok') row.errors++;
    row.bytesSum += safeBytes;
    if (safeBytes > row.bytesMax) row.bytesMax = safeBytes;
    row.lastBytes = safeBytes;
    row.stringifyMsSum += safeStringifyMs;
    if (safeStringifyMs > row.stringifyMsMax) row.stringifyMsMax = safeStringifyMs;
    row.fsyncMsSum += safeFsyncMs;
    if (safeFsyncMs > row.fsyncMsMax) row.fsyncMsMax = safeFsyncMs;
    row.totalMsSum += safeTotalMs;
    if (safeTotalMs > row.totalMsMax) row.totalMsMax = safeTotalMs;
    if (safeNow < row.firstAt) row.firstAt = safeNow;
    if (safeNow > row.lastAt) row.lastAt = safeNow;
    this.stateWriteDirty = true;
  }

  stateWriteSnapshot({ force = false, now = this.clock() } = {}) {
    const safeNow = assertValidTimestamp(now);
    if (
      !force &&
      this.stateWriteCache &&
      (!this.stateWriteDirty || (safeNow >= this.stateWriteCacheAt && safeNow - this.stateWriteCacheAt < this.stateWriteThrottleMs))
    ) {
      return this.stateWriteCache;
    }
    const categories = [];
    for (const row of this.stateWrites.values()) {
      categories.push(Object.freeze({
        category: row.category,
        mode: row.mode,
        count: row.count,
        errors: row.errors,
        bytesSum: row.bytesSum,
        bytesMax: row.bytesMax,
        lastBytes: row.lastBytes,
        stringifyMsSum: round3(row.stringifyMsSum),
        stringifyMsMax: round3(row.stringifyMsMax),
        fsyncMsSum: round3(row.fsyncMsSum),
        fsyncMsMax: round3(row.fsyncMsMax),
        totalMsSum: round3(row.totalMsSum),
        totalMsMax: round3(row.totalMsMax),
        firstAt: row.firstAt,
        lastAt: row.lastAt,
      }));
    }
    this.stateWriteCache = Object.freeze({ generatedAt: safeNow, categories: Object.freeze(categories) });
    this.stateWriteCacheAt = safeNow;
    this.stateWriteDirty = false;
    return this.stateWriteCache;
  }

  snapshot({ forceStateWrites = false, now = this.clock() } = {}) {
    const safeNow = assertValidTimestamp(now);
    return {
      dropped: this.dropped,
      series: [...this.data.values()].map(row => {
        const percentile = p => {
          let n = 0;
          for (let i = 0; i < bounds.length; i++) {
            n += row.buckets[i];
            if (n >= Math.ceil(row.count * p)) return Math.min(bounds[i], row.max);
          }
          return 0;
        };
        return {
          name: row.name,
          dimensions: row.dimensions,
          count: row.count,
          sum: row.sum,
          max: row.max,
          last: row.last,
          recentP95: [...row.recent].sort((a, b) => a - b)[Math.ceil(row.recent.length * 0.95) - 1],
          p50: percentile(0.5),
          p95: percentile(0.95),
        };
      }),
      stateWrites: this.stateWriteSnapshot({ force: forceStateWrites, now: safeNow }),
    };
  }
}

export const metrics = new PerformanceMetrics();
export const record = (...args) => metrics.record(...args);
export const recordStateWrite = (...args) => metrics.recordStateWrite(...args);
export const stateWriteSnapshot = (...args) => metrics.stateWriteSnapshot(...args);
export const snapshot = (...args) => metrics.snapshot(...args);
