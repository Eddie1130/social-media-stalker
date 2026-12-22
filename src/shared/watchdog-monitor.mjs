import fs from 'node:fs';
import path from 'node:path';
import { atomic, load, queue, safe, staleReason } from './error-monitor.mjs';
import { formatJST } from './time-jst.mjs';

export const WATCHDOG_SERVICE_NAME = 'social-media-stalker-watchdog';
export const DEFAULT_HEARTBEAT_MAX_AGE_MS = 120000;
export const DEFAULT_WATCHDOG_MAX_AGE_MS = 180000;
export const DEFAULT_POLL_INTERVAL_SECONDS = 30;
export const DEFAULT_GRACE_SECONDS = 120;
export const DEFAULT_FAIL_THRESHOLD = 2;
export const DEFAULT_ALERT_COOLDOWN_SECONDS = 900;

export const ONE_OFF_SERVICES = new Set(['ig-check', 'ig-login', 'tiktok-login']);

export const SERVICE_LABELS = {
  'ig-watch': 'Instagram Watch (ig-watch)',
  'stalker-telegram': 'Telegram 控制服務 (stalker-telegram)',
  'x-watch': 'X Watch (x-watch)',
  'tiktok-watch': 'TikTok LIVE Watch (tiktok-watch)',
  'tiktok-catalog': 'TikTok Catalog (tiktok-catalog)',
  'tiktok-browser-resolver': 'TikTok Browser Resolver (tiktok-browser-resolver)',
  'archive-export': '封存匯出服務 (archive-export)',
  'archive-viewer': '封存檢視器 (archive-viewer)',
  'telegram-bot-api': 'Telegram Local Bot API (telegram-bot-api)',
  'tiktok-vpn': 'TikTok VPN (tiktok-vpn)',
  'archive-tunnel': '封存 Tunnel (archive-tunnel)',
};

const object = value => Boolean(value && typeof value === 'object' && !Array.isArray(value));

export function resolveWatchdogDir(env = process.env) {
  return env.WATCHDOG_STATE_DIR || env.IG_WATCHDOG_DIR || '/app/watchdog-state';
}

export function parsePositiveInt(value, fallback, { min = 1, max = 86400 } = {}) {
  const num = Number(value);
  if (!Number.isFinite(num) || !Number.isInteger(num) || num < min || num > max) return fallback;
  return num;
}

export function parseMutedServices(env = process.env) {
  return new Set(
    String(env.WATCHDOG_MUTED_SERVICES || '')
      .split(',')
      .map(s => s.trim().toLowerCase())
      .filter(Boolean),
  );
}

/**
 * Watchdog's own container health check: returns true iff the watchdog process
 * itself is alive, looping, and able to read/write its own state.
 * Active alerts in *monitored* workers or transient Telegram delivery failures
 * must NEVER mark the watchdog container itself unhealthy.
 */
export function isWatchdogHealthy(health, now = Date.now(), maxAgeMs = DEFAULT_WATCHDOG_MAX_AGE_MS) {
  if (!object(health)) return false;
  if (!Number.isFinite(health.at)) return false;
  if (health.at > now + 60000) return false;
  if (now - health.at >= maxAgeMs) return false;
  if (['stopped', 'fatal', 'error'].includes(health.phase)) return false;
  if (health.selfOk !== true) return false;
  return true;
}

function readJsonFile(file) {
  try {
    const raw = fs.readFileSync(file, 'utf8');
    const data = JSON.parse(raw);
    if (!object(data)) return { ok: false, missing: false, error: 'NOT_OBJECT' };
    return { ok: true, missing: false, data };
  } catch (error) {
    if (error?.code === 'ENOENT') return { ok: false, missing: true, error: 'ENOENT' };
    return { ok: false, missing: false, error: safe(error?.code || 'READ_OR_PARSE_FAILED') };
  }
}

function heartbeatFresh(at, now, maxAgeMs = DEFAULT_HEARTBEAT_MAX_AGE_MS) {
  if (!Number.isFinite(at)) return { ok: false, reason: 'HEARTBEAT_MISSING' };
  if (at > now + 60000) return { ok: false, reason: 'CLOCK_MISMATCH' };
  if (now - at >= maxAgeMs) return { ok: false, reason: 'HEARTBEAT_STALE' };
  return { ok: true, reason: null };
}

export function evaluateIgWatch(stateDir, now = Date.now(), { maxAgeMs = DEFAULT_HEARTBEAT_MAX_AGE_MS } = {}) {
  const res = readJsonFile(path.join(stateDir, 'monitor/health.json'));
  if (res.missing) return { status: 'unhealthy', reason: 'IG_WATCH_HEARTBEAT_MISSING' };
  if (!res.ok) return { status: 'unhealthy', reason: 'IG_WATCH_HEALTH_UNREADABLE' };
  const health = res.data;
  const stale = staleReason(health, now);
  if (stale) {
    const map = {
      HEARTBEAT_MISSING_OR_INVALID: 'IG_WATCH_HEARTBEAT_INVALID',
      HEARTBEAT_CLOCK_MISMATCH: 'IG_WATCH_CLOCK_MISMATCH',
      SUPERVISOR_HEARTBEAT_STALE: 'IG_WATCH_HEARTBEAT_STALE',
      SUPERVISOR_STOPPED: 'IG_WATCH_STOPPED',
      SUPERVISOR_FATAL: 'IG_WATCH_FATAL',
      WORKER_PROGRESS_DEADLINE_EXCEEDED: 'IG_WATCH_WORKER_STUCK',
    };
    return { status: 'unhealthy', reason: map[stale] || safe(stale), at: health.at };
  }
  if (Number.isFinite(health.at) && now - health.at >= maxAgeMs) {
    return { status: 'unhealthy', reason: 'IG_WATCH_HEARTBEAT_STALE', at: health.at };
  }
  if ((health.activeIssues || 0) > 0) {
    // Per-target/session issues are already alerted by watch-supervisor via monitor/outbox.
    return { status: 'degraded', reason: 'IG_WATCH_ACTIVE_ISSUES', at: health.at };
  }
  return { status: 'healthy', reason: null, at: health.at };
}

export function evaluateTelegramControl(controlDir, env, now = Date.now(), { maxAgeMs = DEFAULT_HEARTBEAT_MAX_AGE_MS } = {}) {
  if (env.IG_TELEGRAM_CONTROL === '0') return { status: 'disabled', reason: null };
  const res = readJsonFile(path.join(controlDir, 'health.json'));
  if (res.missing) return { status: 'unhealthy', reason: 'TELEGRAM_CONTROL_HEARTBEAT_MISSING' };
  if (!res.ok) return { status: 'unhealthy', reason: 'TELEGRAM_CONTROL_HEALTH_UNREADABLE' };
  const health = res.data;
  if (health.enabled === false) return { status: 'disabled', reason: null, at: health.at };
  const hb = heartbeatFresh(health.at, now, maxAgeMs);
  if (!hb.ok) return { status: 'unhealthy', reason: `TELEGRAM_CONTROL_${hb.reason}`, at: health.at };
  if (['stopped', 'fatal'].includes(health.phase)) {
    return { status: 'unhealthy', reason: `TELEGRAM_CONTROL_${health.phase.toUpperCase()}`, at: health.at };
  }
  if (health.pollOk === false) return { status: 'unhealthy', reason: 'TELEGRAM_CONTROL_POLL_FAILED', at: health.at };
  const pollHb = heartbeatFresh(health.lastPollAt, now, maxAgeMs);
  if (!pollHb.ok) return { status: 'unhealthy', reason: 'TELEGRAM_CONTROL_POLL_STALE', at: health.at };
  if (health.deliveryReady === false) {
    return { status: 'unhealthy', reason: 'TELEGRAM_CONTROL_DELIVERY_NOT_READY', at: health.at };
  }
  if (health.telegramOk === false) {
    // Temporary delivery retry/429 while control loop is still healthy and polling.
    return { status: 'degraded', reason: 'TELEGRAM_DELIVERY_DEGRADED', at: health.at, health };
  }
  return { status: 'healthy', reason: null, at: health.at, health };
}

export function evaluateXWatch(stateDir, env, now = Date.now(), { maxAgeMs = DEFAULT_HEARTBEAT_MAX_AGE_MS } = {}) {
  if (env.X_ENABLED === '0' || env.IG_TELEGRAM_CONTROL === '0') return { status: 'disabled', reason: null };
  const res = readJsonFile(path.join(stateDir, 'x/health.json'));
  if (res.missing) return { status: 'unhealthy', reason: 'X_WATCH_HEARTBEAT_MISSING' };
  if (!res.ok) return { status: 'unhealthy', reason: 'X_WATCH_HEALTH_UNREADABLE' };
  const health = res.data;
  if (health.enabled === false || health.phase === 'disabled') {
    return { status: 'disabled', reason: null, at: health.at };
  }
  if (health.phase === 'stopped') return { status: 'unhealthy', reason: 'X_WATCH_STOPPED', at: health.at };
  if (health.phase === 'fatal') return { status: 'unhealthy', reason: 'X_WATCH_FATAL', at: health.at };
  const hb = heartbeatFresh(health.at, now, maxAgeMs);
  if (!hb.ok) return { status: 'unhealthy', reason: `X_WATCH_${hb.reason}`, at: health.at };

  const targets = Array.isArray(health.targets) ? health.targets : [];
  const hardFailing = targets.filter(t => object(t) && (t.failures || 0) >= 3 && !t.fallbackActive);
  if (targets.length > 0 && hardFailing.length === targets.length) {
    return { status: 'unhealthy', reason: 'X_WATCH_ALL_TARGETS_FAILING', at: health.at };
  }
  // Known-degraded states: do NOT fire container alerts.
  if (targets.some(t => object(t) && (t.failures || 0) > 0 && t.fallbackActive)) {
    return { status: 'degraded', reason: 'X_WATCH_FALLBACK_ACTIVE', at: health.at };
  }
  if (hardFailing.length > 0) {
    return { status: 'degraded', reason: 'X_WATCH_PARTIAL_TARGET_FAILURE', at: health.at };
  }
  if (targets.some(t => object(t) && (t.failures || 0) > 0)) {
    return { status: 'degraded', reason: 'X_WATCH_TRANSIENT_RETRY', at: health.at };
  }
  if (object(health.pool) && ((health.pool.active || 0) === 0 || (health.pool.available || 0) === 0 || health.pool.reason)) {
    // Known-degraded: twscrape account pool empty / locked; relationship scans & history deferred.
    return { status: 'degraded', reason: 'X_WATCH_POOL_DEGRADED', at: health.at };
  }
  return { status: 'healthy', reason: null, at: health.at };
}

export function evaluateTikTokWatch(stateDir, env, now = Date.now(), { maxAgeMs = DEFAULT_HEARTBEAT_MAX_AGE_MS } = {}) {
  if (env.WATCHDOG_MONITOR_TIKTOK === '0') return { status: 'disabled', reason: null };
  const res = readJsonFile(path.join(stateDir, 'tiktok/health.json'));
  if (res.missing) return { status: 'unhealthy', reason: 'TIKTOK_WATCH_HEARTBEAT_MISSING' };
  if (!res.ok) return { status: 'unhealthy', reason: 'TIKTOK_WATCH_HEALTH_UNREADABLE' };
  const health = res.data;
  if (health.phase === 'stopped') return { status: 'unhealthy', reason: 'TIKTOK_WATCH_STOPPED', at: health.at };
  if (health.phase === 'fatal') return { status: 'unhealthy', reason: 'TIKTOK_WATCH_FATAL', at: health.at };
  const hb = heartbeatFresh(health.at, now, maxAgeMs);
  if (!hb.ok) return { status: 'unhealthy', reason: `TIKTOK_WATCH_${hb.reason}`, at: health.at };
  const targets = object(health.targets) ? Object.values(health.targets) : [];
  if (targets.some(t => object(t) && /重試|異常/.test(String(t.phase || '')))) {
    return { status: 'degraded', reason: 'TIKTOK_WATCH_TARGET_RETRY', at: health.at };
  }
  return { status: 'healthy', reason: null, at: health.at };
}

export function evaluateTikTokCatalog(stateDir, env, now = Date.now(), { maxAgeMs = DEFAULT_HEARTBEAT_MAX_AGE_MS } = {}) {
  if (env.WATCHDOG_MONITOR_TIKTOK === '0') return { status: 'disabled', reason: null };
  const res = readJsonFile(path.join(stateDir, 'tiktok/catalog/health.json'));
  if (res.missing) return { status: 'unhealthy', reason: 'TIKTOK_CATALOG_HEARTBEAT_MISSING' };
  if (!res.ok) return { status: 'unhealthy', reason: 'TIKTOK_CATALOG_HEALTH_UNREADABLE' };
  const health = res.data;
  if (health.phase === 'stopped') return { status: 'unhealthy', reason: 'TIKTOK_CATALOG_STOPPED', at: health.at };
  if (health.phase === 'fatal') return { status: 'unhealthy', reason: 'TIKTOK_CATALOG_FATAL', at: health.at };
  const hb = heartbeatFresh(health.at, now, maxAgeMs);
  if (!hb.ok) return { status: 'unhealthy', reason: `TIKTOK_CATALOG_${hb.reason}`, at: health.at };
  if (health.storageBlocked === true) {
    return { status: 'unhealthy', reason: 'TIKTOK_CATALOG_STORAGE_BLOCKED', at: health.at };
  }
  if (health.manualRequired === true) {
    return { status: 'unhealthy', reason: 'TIKTOK_CATALOG_MANUAL_REQUIRED', at: health.at };
  }
  const targets = object(health.targets) ? Object.values(health.targets) : [];
  const degraded = (health.unresolved || 0) > 0 || targets.some(t => object(t) && Object.values(t).some(s => object(s) && ((s.failures || 0) > 0 || (s.consecutiveFailures || 0) > 0 || s.reason)));
  if (degraded) return { status: 'degraded', reason: 'TIKTOK_CATALOG_STREAM_DEGRADED', at: health.at };
  return { status: 'healthy', reason: null, at: health.at };
}

export async function evaluateTikTokResolver(stateDir, env, now = Date.now(), { maxAgeMs = DEFAULT_HEARTBEAT_MAX_AGE_MS, fetchImpl = fetch, signal } = {}) {
  if (env.WATCHDOG_MONITOR_TIKTOK === '0') return { status: 'disabled', reason: null };
  const url = (env.WATCHDOG_TIKTOK_RESOLVER_URL || '').trim();
  if (url) {
    try {
      const response = await fetchImpl(url, {
        method: 'GET',
        signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(5000)]) : AbortSignal.timeout(5000),
      });
      if (response.ok) return { status: 'healthy', reason: null, at: now };
      return { status: 'unhealthy', reason: `TIKTOK_RESOLVER_HTTP_${response.status}` };
    } catch {
      return { status: 'unhealthy', reason: 'TIKTOK_RESOLVER_UNREACHABLE' };
    }
  }
  const res = readJsonFile(path.join(stateDir, 'tiktok/resolver/health.json'));
  if (res.missing) return { status: 'unhealthy', reason: 'TIKTOK_RESOLVER_HEARTBEAT_MISSING' };
  if (!res.ok) return { status: 'unhealthy', reason: 'TIKTOK_RESOLVER_HEALTH_UNREADABLE' };
  const health = res.data;
  if (health.phase === 'stopped') return { status: 'unhealthy', reason: 'TIKTOK_RESOLVER_STOPPED', at: health.at };
  if (health.phase === 'fatal') return { status: 'unhealthy', reason: 'TIKTOK_RESOLVER_FATAL', at: health.at };
  if (health.ok === false) return { status: 'unhealthy', reason: 'TIKTOK_RESOLVER_UNHEALTHY', at: health.at };
  const hb = heartbeatFresh(health.at, now, maxAgeMs);
  if (!hb.ok) return { status: 'unhealthy', reason: `TIKTOK_RESOLVER_${hb.reason}`, at: health.at };
  return { status: 'healthy', reason: null, at: health.at };
}

export function evaluateArchiveExport(exportDir, env, now = Date.now(), { maxAgeMs = DEFAULT_HEARTBEAT_MAX_AGE_MS, seen = false } = {}) {
  const explicitlyEnabled = env.ARCHIVE_EXPORT_ENABLED === '1';
  if (env.ARCHIVE_EXPORT_ENABLED === '0') return { status: 'disabled', reason: null };
  const res = readJsonFile(path.join(exportDir, 'health.json'));
  if (!explicitlyEnabled && !seen && res.missing) {
    return { status: 'disabled', reason: null };
  }
  if (res.missing) return { status: 'unhealthy', reason: 'ARCHIVE_EXPORT_HEARTBEAT_MISSING' };
  if (!res.ok) return { status: 'unhealthy', reason: 'ARCHIVE_EXPORT_HEALTH_UNREADABLE' };
  const health = res.data;
  if (health.phase === 'stopped') return { status: 'unhealthy', reason: 'ARCHIVE_EXPORT_STOPPED', at: health.at };
  if (health.phase === 'fatal') return { status: 'unhealthy', reason: 'ARCHIVE_EXPORT_FATAL', at: health.at };
  const hb = heartbeatFresh(health.at, now, maxAgeMs);
  if (!hb.ok) return { status: 'unhealthy', reason: `ARCHIVE_EXPORT_${hb.reason}`, at: health.at };
  return { status: 'healthy', reason: null, at: health.at };
}

export async function evaluateArchiveViewer(env, now = Date.now(), { seen = false, fetchImpl = fetch, signal } = {}) {
  if (env.WATCHDOG_ARCHIVE_VIEWER_ENABLED === '0') return { status: 'disabled', reason: null };
  const explicitUrl = (env.WATCHDOG_ARCHIVE_VIEWER_URL || '').trim();
  const explicitlyEnabled = env.WATCHDOG_ARCHIVE_VIEWER_ENABLED === '1' || Boolean(explicitUrl);
  const port = parsePositiveInt(env.ARCHIVE_VIEWER_PORT, 80, { min: 1, max: 65535 });
  const url = explicitUrl || `http://archive-viewer:${port}/health`;
  try {
    const response = await fetchImpl(url, {
      method: 'GET',
      signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(5000)]) : AbortSignal.timeout(5000),
    });
    let payload = null;
    try { payload = await response.json(); } catch {}
    if (response.ok) {
      if (object(payload) && payload.ready === false) {
        return { status: 'unhealthy', reason: 'ARCHIVE_VIEWER_NOT_READY', at: now, discovered: true };
      }
      if (object(payload) && payload.lastRefreshFailed === true) {
        return { status: 'degraded', reason: 'ARCHIVE_VIEWER_REFRESH_FAILED', at: now, discovered: true };
      }
      return { status: 'healthy', reason: null, at: now, discovered: true };
    }
    if (response.status === 503 && object(payload) && payload.ready === false) {
      return {
        status: 'unhealthy',
        reason: payload.lastRefreshFailed === true ? 'ARCHIVE_VIEWER_INDEX_FAILED' : 'ARCHIVE_VIEWER_NOT_READY',
        at: now,
        discovered: true,
      };
    }
    if (!explicitlyEnabled && !seen) return { status: 'disabled', reason: null };
    return { status: 'unhealthy', reason: `ARCHIVE_VIEWER_HTTP_${response.status}`, at: now, discovered: true };
  } catch {
    if (!explicitlyEnabled && !seen) return { status: 'disabled', reason: null };
    return { status: 'unhealthy', reason: 'ARCHIVE_VIEWER_UNREACHABLE' };
  }
}

export async function evaluateLocalBotApi(env, now = Date.now(), { fetchImpl = fetch, signal } = {}) {
  const raw = (env.TELEGRAM_BOT_API_URL || '').trim();
  if (!raw || /^https:\/\/api\.telegram\.org\/?$/i.test(raw)) {
    return { status: 'disabled', reason: null };
  }
  const base = raw.replace(/\/+$/, '');
  try {
    const response = await fetchImpl(`${base}/`, {
      method: 'GET',
      signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(5000)]) : AbortSignal.timeout(5000),
    });
    // Local telegram-bot-api returns 404 on "/" when the HTTP listener is healthy; any non-5xx HTTP response proves liveness.
    if (response.status >= 500) {
      return { status: 'unhealthy', reason: `TELEGRAM_BOT_API_HTTP_${response.status}` };
    }
    return { status: 'healthy', reason: null, at: now };
  } catch {
    return { status: 'unhealthy', reason: 'TELEGRAM_BOT_API_UNREACHABLE' };
  }
}

/**
 * Optional host-side Docker status snapshot (written without mounting docker.sock into the container).
 * Expected schema: { at: <ms>, containers: [{ service, state, health?, exitCode? }] }
 */
export function evaluateContainerSnapshot(snapshotFile, now = Date.now(), { maxAgeMs = 300000 } = {}) {
  if (!snapshotFile) return {};
  const res = readJsonFile(snapshotFile);
  if (res.missing || !res.ok) return {};
  const data = res.data;
  if (!Number.isFinite(data.at) || Math.abs(now - data.at) >= maxAgeMs || !Array.isArray(data.containers)) {
    return {};
  }
  const results = {};
  for (const row of data.containers) {
    if (!object(row)) continue;
    const service = String(row.service || '').trim().toLowerCase();
    if (!service || !/^[a-z0-9_-]{1,64}$/.test(service)) continue;
    if (service === WATCHDOG_SERVICE_NAME || ONE_OFF_SERVICES.has(service)) continue;
    const state = String(row.state || '').trim().toLowerCase();
    const health = String(row.health || '').trim().toLowerCase();
    if (['exited', 'dead', 'removing', 'created'].includes(state)) {
      results[service] = { status: 'unhealthy', reason: `CONTAINER_${state.toUpperCase()}`, at: data.at, source: 'snapshot' };
    } else if (state === 'restarting') {
      results[service] = { status: 'unhealthy', reason: 'CONTAINER_RESTARTING', at: data.at, source: 'snapshot' };
    } else if (state === 'running' && health === 'unhealthy') {
      results[service] = { status: 'unhealthy', reason: 'CONTAINER_UNHEALTHY', at: data.at, source: 'snapshot' };
    } else if (state === 'running') {
      results[service] = { status: 'healthy', reason: null, at: data.at, source: 'snapshot' };
    }
  }
  return results;
}

export async function evaluateAllServices({
  stateDir,
  controlDir,
  exportDir,
  watchdogDir,
  env = process.env,
  now = Date.now(),
  seenServices = {},
  fetchImpl = fetch,
  signal,
}) {
  const results = {
    'ig-watch': evaluateIgWatch(stateDir, now),
    'stalker-telegram': evaluateTelegramControl(controlDir, env, now),
    'x-watch': evaluateXWatch(stateDir, env, now),
    'tiktok-watch': evaluateTikTokWatch(stateDir, env, now),
    'tiktok-catalog': evaluateTikTokCatalog(stateDir, env, now),
    'tiktok-browser-resolver': await evaluateTikTokResolver(stateDir, env, now, { fetchImpl, signal }),
    'archive-export': evaluateArchiveExport(exportDir, env, now, { seen: Boolean(seenServices['archive-export']) }),
    'archive-viewer': await evaluateArchiveViewer(env, now, { seen: Boolean(seenServices['archive-viewer']), fetchImpl, signal }),
    'telegram-bot-api': await evaluateLocalBotApi(env, now, { fetchImpl, signal }),
  };

  const snapshotFile = env.WATCHDOG_CONTAINER_STATUS_FILE || path.join(watchdogDir, 'containers.json');
  const snapshot = evaluateContainerSnapshot(snapshotFile, now);
  for (const [service, snap] of Object.entries(snapshot)) {
    if (service === 'archive-export' && env.ARCHIVE_EXPORT_ENABLED === '0') continue;
    if (service === 'archive-viewer' && env.WATCHDOG_ARCHIVE_VIEWER_ENABLED === '0') continue;
    const existing = results[service];
    if (!existing || existing.status === 'disabled') {
      results[service] = snap;
      continue;
    }
    // Container-level exited/dead/restarting overrides file-based state,
    // while Docker "unhealthy" must NOT override a known-degraded classification.
    if (snap.status === 'unhealthy') {
      const hardContainerDown = /^CONTAINER_(EXITED|DEAD|RESTARTING|REMOVING|CREATED)$/.test(snap.reason || '');
      if (hardContainerDown || existing.status === 'healthy') {
        results[service] = snap;
      }
    }
  }

  return results;
}

/**
 * Tracks per-service health streaks, startup grace period, alert de-duplication,
 * flapping cooldown, and recovery notices. Persists to watchdog-state/issues.json
 * using the { active, reason, ... } format compatible with telegram-control.mjs.
 */
export class ServiceAlertTracker {
  constructor({
    file,
    outbox,
    graceMs = DEFAULT_GRACE_SECONDS * 1000,
    failThreshold = DEFAULT_FAIL_THRESHOLD,
    cooldownMs = DEFAULT_ALERT_COOLDOWN_SECONDS * 1000,
    startedAt = Date.now(),
    mutedServices = new Set(),
  }) {
    this.file = file;
    this.outbox = outbox;
    this.graceMs = graceMs;
    this.failThreshold = Math.max(1, failThreshold);
    this.cooldownMs = Math.max(0, cooldownMs);
    this.startedAt = startedAt;
    this.mutedServices = mutedServices;
    this.state = load(file, {});
    if (!object(this.state)) throw Error('INVALID_ISSUES_STATE');
    for (const entry of Object.values(this.state)) {
      if (!object(entry) || typeof entry.active !== 'boolean') throw Error('INVALID_ISSUE_ENTRY');
    }
  }

  _persist() {
    atomic(this.file, this.state);
  }

  serviceKey(serviceId) {
    return `service:${serviceId}`;
  }

  canNotify(serviceId) {
    const issue = this.state[this.serviceKey(serviceId)];
    return Boolean(issue?.active && issue.alerted && !this.mutedServices.has(serviceId));
  }

  label(serviceId) {
    return SERVICE_LABELS[serviceId] || serviceId;
  }

  /**
   * Updates state for a single monitored service.
   * Returns { emitted: 'error' | 'recovery' | null, suppressed: boolean }.
   */
  observe(serviceId, result, now = Date.now()) {
    const key = this.serviceKey(serviceId);
    const old = this.state[key];
    const muted = this.mutedServices.has(serviceId);

    if (muted || result.status === 'healthy' || result.status === 'disabled' || result.status === 'degraded') {
      if (!old?.active && !old?.pending) return { emitted: null, suppressed: false };
      let emitted = null;
      if (old.active && old.alerted !== false) {
        const suffix = muted
          ? '（已設為維護靜音）'
          : result.status === 'degraded'
            ? `（已恢復運作，目前為已知降級狀態：${safe(result.reason)}）`
            : result.status === 'disabled'
              ? '（服務已停用）'
              : '';
        queue(
          this.outbox,
          'recovery',
          `服務監控已恢復：${this.label(serviceId)}${suffix}\n${safe(key)}\n先前：${safe(old.reason)}\n時間：${formatJST(now)}`,
          { issueKey: key, reason: safe(old.reason), service: serviceId },
        );
        emitted = 'recovery';
      }
      this.state[key] = {
        ...old,
        active: false,
        pending: false,
        alerted: false,
        count: 0,
        resolvedAt: now,
      };
      this._persist();
      return { emitted, suppressed: false };
    }

    // status === 'unhealthy'
    const reason = safe(result.reason || 'SERVICE_UNHEALTHY');
    if (now - this.startedAt < this.graceMs && !old?.active) {
      // Within startup/deploy grace period; do not accumulate alert trigger yet.
      return { emitted: null, suppressed: true };
    }

    const continuing = Boolean(old?.active || old?.pending);
    const count = continuing ? (old.count || 0) + 1 : 1;
    const active = Boolean(old?.active) || count >= this.failThreshold;
    let emitted = null;
    let suppressed = false;
    let alerted = Boolean(old?.alerted);
    let lastAlertAt = Number.isFinite(old?.lastAlertAt) ? old.lastAlertAt : 0;

    if (active) {
      const inCooldown = lastAlertAt > 0 && now - lastAlertAt < this.cooldownMs;
      const sameReasonAlreadyAlerted = alerted && old?.reason === reason;
      if (sameReasonAlreadyAlerted) {
        suppressed = true;
      } else if (inCooldown) {
        // Flapping or reason oscillating inside cooldown window: record active state, suppress spam.
        suppressed = true;
      } else {
        queue(
          this.outbox,
          'error',
          `服務監控異常：${this.label(serviceId)}\n${safe(key)}\n${reason}\n時間：${formatJST(now)}`,
          { issueKey: key, reason, service: serviceId },
        );
        emitted = 'error';
        alerted = true;
        lastAlertAt = now;
      }
    }

    this.state[key] = {
      active,
      pending: !active,
      alerted,
      service: serviceId,
      label: this.label(serviceId),
      reason,
      firstAt: continuing && Number.isFinite(old?.firstAt) ? old.firstAt : now,
      lastAt: now,
      lastAlertAt,
      count,
    };
    this._persist();
    return { emitted, suppressed };
  }

  /**
   * Direct internal issue tracking (e.g. outbox-read, outbox-record).
   */
  failInternal(key, reason, now = Date.now()) {
    const old = this.state[key];
    const cleanReason = safe(reason);
    const continuing = Boolean(old?.active);
    const lastAlertAt = Number.isFinite(old?.lastAlertAt) ? old.lastAlertAt : 0;
    const inCooldown = lastAlertAt > 0 && now - lastAlertAt < this.cooldownMs;
    let alerted = Boolean(old?.alerted);
    let nextAlertAt = lastAlertAt;
    const shouldAlert = !inCooldown && (!alerted || old?.reason !== cleanReason);
    if (shouldAlert) {
      queue(
        this.outbox,
        'error',
        `看門狗內部異常：${WATCHDOG_SERVICE_NAME}\n${safe(key)}\n${cleanReason}\n時間：${formatJST(now)}`,
        { issueKey: key, reason: cleanReason },
      );
      alerted = true;
      nextAlertAt = now;
    }
    this.state[key] = {
      active: true,
      pending: false,
      alerted,
      label: WATCHDOG_SERVICE_NAME,
      reason: cleanReason,
      firstAt: continuing && Number.isFinite(old?.firstAt) ? old.firstAt : now,
      lastAt: now,
      lastAlertAt: nextAlertAt,
      count: continuing ? (old.count || 0) + 1 : 1,
    };
    this._persist();
  }

  resolveInternal(key, now = Date.now()) {
    const old = this.state[key];
    if (!old?.active && !old?.pending) return;
    if (old.active && old.alerted !== false) {
      queue(
        this.outbox,
        'recovery',
        `看門狗內部異常已解除：${WATCHDOG_SERVICE_NAME}\n${safe(key)}\n先前：${safe(old.reason)}\n時間：${formatJST(now)}`,
        { issueKey: key, reason: safe(old.reason) },
      );
    }
    this.state[key] = { ...old, active: false, pending: false, alerted: false, count: 0, resolvedAt: now };
    this._persist();
  }

  /**
   * Silently clears legacy keys from ig-watchdog (e.g. "supervisor", "telegram-control")
   * once superseded by service:* keys so old stuck records do not linger in issues.json.
   */
  clearLegacyKeys(keys = ['supervisor', 'telegram-control'], now = Date.now()) {
    let changed = false;
    for (const key of keys) {
      const old = this.state[key];
      if (old?.active || old?.pending) {
        this.state[key] = { ...old, active: false, pending: false, alerted: false, count: 0, resolvedAt: now };
        changed = true;
      }
    }
    if (changed) this._persist();
  }

  activeCount() {
    return Object.values(this.state).filter(entry => entry?.active).length;
  }
}
