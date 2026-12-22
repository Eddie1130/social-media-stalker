import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { telegramApiBase } from '../telegram/telegram-endpoint.mjs';
import { sendControlFallback, clearControlFallback } from '../telegram/telegram-fallback.mjs';
import { controlEnabled, readSettings, settingsFile } from '../telegram/telegram-settings.mjs';
import { publishEvent, eventDirectory } from '../telegram/telegram-events.mjs';
import { formatJST } from './time-jst.mjs';
import { atomic, load, queue, staleReason, safe, log } from './error-monitor.mjs';
import { createHealthWriter } from './health-writer.mjs';
import {
  WATCHDOG_SERVICE_NAME,
  DEFAULT_POLL_INTERVAL_SECONDS,
  DEFAULT_GRACE_SECONDS,
  DEFAULT_FAIL_THRESHOLD,
  DEFAULT_ALERT_COOLDOWN_SECONDS,
  DEFAULT_WATCHDOG_MAX_AGE_MS,
  resolveWatchdogDir,
  parsePositiveInt,
  parseMutedServices,
  isWatchdogHealthy,
  evaluateAllServices,
  ServiceAlertTracker,
} from './watchdog-monitor.mjs';

export function runHealthcheck({ env = process.env, now = Date.now(), maxAgeMs = DEFAULT_WATCHDOG_MAX_AGE_MS } = {}) {
  const own = resolveWatchdogDir(env);
  try {
    const health = JSON.parse(fs.readFileSync(path.join(own, 'health.json'), 'utf8'));
    return isWatchdogHealthy(health, now, maxAgeMs);
  } catch {
    return false;
  }
}

export function runSelfTest({ env = process.env } = {}) {
  const own = resolveWatchdogDir(env);
  const id = queue(
    path.join(own, 'outbox'),
    'test',
    `${WATCHDOG_SERVICE_NAME} 告警測試\n警報已經過持久化佇列；收到這則訊息代表獨立看門狗發送路徑正常。\n時間：${formatJST()}`,
  );
  log('WATCHDOG_TEST_QUEUED', { id: safe(id) });
  return id;
}

function summarizeServices(results) {
  const summary = {};
  for (const [id, result] of Object.entries(results)) {
    summary[id] = {
      status: result.status,
      reason: result.reason || null,
      ...(Number.isFinite(result.at) ? { at: result.at } : {}),
    };
  }
  return summary;
}

export async function runWatchdog({
  env = process.env,
  args = process.argv,
  fetchImpl = fetch,
  clock = Date.now,
} = {}) {
  const stateDir = env.IG_STATE_DIR || '/app/state';
  const shared = env.IG_MONITOR_DIR || path.join(stateDir, 'monitor');
  const controlDir = env.IG_CONTROL_DIR || '/app/control';
  const exportDir = env.EXPORT_DIR || '/exports';
  const own = resolveWatchdogDir(env);
  const managed = controlEnabled(env);
  const target = env.IG_TARGET_USERNAMES?.split(',').map(s => s.trim()).filter(Boolean).join(', @') || env.IG_TARGET_USERNAME || env.IG_TARGET_USER_ID || 'all';
  // Leave room for probes and Telegram retries before the 180s peer deadline.
  const pollMs = Math.min(60, parsePositiveInt(env.WATCHDOG_POLL_INTERVAL_SECONDS, DEFAULT_POLL_INTERVAL_SECONDS)) * 1000;
  const graceMs = parsePositiveInt(env.WATCHDOG_GRACE_SECONDS, DEFAULT_GRACE_SECONDS, { min: 0, max: 3600 }) * 1000;
  const failThreshold = parsePositiveInt(env.WATCHDOG_FAIL_THRESHOLD, DEFAULT_FAIL_THRESHOLD, { min: 1, max: 20 });
  const cooldownMs = parsePositiveInt(env.WATCHDOG_ALERT_COOLDOWN_SECONDS, DEFAULT_ALERT_COOLDOWN_SECONDS, { min: 0, max: 86400 }) * 1000;
  const mutedServices = parseMutedServices(env);
  const once = args.includes('--once');

  const token = env.TELEGRAM_BOT_TOKEN || '';
  const chatId = env.TELEGRAM_CHAT_ID || '';
  if (!/^\d+:[A-Za-z0-9_-]+$/.test(token) || !chatId) throw Error('INVALID_TELEGRAM_CONFIG');

  const ownOutbox = path.join(own, 'outbox');
  fs.mkdirSync(ownOutbox, { recursive: true });
  const store = path.join(own, 'delivery.json');
  const state = load(store, { retryAt: 0, deliveryFailed: false, lastSummaryAt: 0, seenServices: {} });
  if (!state || typeof state !== 'object' || !Number.isFinite(state.retryAt) || typeof state.deliveryFailed !== 'boolean') {
    throw Error('INVALID_WATCHDOG_STATE');
  }
  if (!state.seenServices || typeof state.seenServices !== 'object' || Array.isArray(state.seenServices)) {
    state.seenServices = {};
  }
  const persist = () => atomic(store, state);

  const started = clock();
  const tracker = new ServiceAlertTracker({
    file: path.join(own, 'issues.json'),
    outbox: ownOutbox,
    graceMs: once ? 0 : graceMs,
    failThreshold: once ? 1 : failThreshold,
    cooldownMs,
    startedAt: started,
    mutedServices,
  });
  tracker.clearLegacyKeys(['supervisor', 'telegram-control'], started);

  let stopping = false;
  let wake = () => {};
  const abort = new AbortController();
  const onStop = () => { stopping = true; abort.abort(); wake(); };
  for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, onStop);

  const status = {
    phase: 'running',
    selfOk: true,
    telegramOk: !state.deliveryFailed,
    activeIssues: tracker.activeCount(),
    pendingCount: 0,
    services: {},
  };
  const writeHealth = createHealthWriter(path.join(own, 'health.json'), {
    intervalMs: 15000,
    clock,
    select: value => ({
      phase: value.phase,
      selfOk: value.selfOk,
      telegramOk: value.telegramOk,
      activeIssues: value.activeIssues,
      pendingCount: value.pendingCount,
      services: value.services,
    }),
  });
  const publishHealth = (options = {}) => {
    status.activeIssues = tracker.activeCount();
    writeHealth(status, options);
  };

  publishHealth({ force: true });
  log('WATCHDOG_STARTED', { service: WATCHDOG_SERVICE_NAME, managed });

  try {
    while (!stopping) {
      const now = clock();
      let loopSelfOk = true;

      // 1. Evaluate all social-media-stalker containers/services.
      const results = await evaluateAllServices({
        stateDir,
        controlDir,
        exportDir,
        watchdogDir: own,
        env,
        now,
        seenServices: state.seenServices,
        fetchImpl,
        signal: abort.signal,
      });

      let seenChanged = false;
      for (const [serviceId, result] of Object.entries(results)) {
        if ((result.discovered || result.status === 'healthy' || result.status === 'degraded') && !state.seenServices[serviceId]) {
          state.seenServices[serviceId] = true;
          seenChanged = true;
        }
        const outcome = tracker.observe(serviceId, result, now);
        if (outcome.emitted === 'error') {
          log('WATCHDOG_SERVICE_UNHEALTHY', { service: safe(serviceId), reason: safe(result.reason) });
        } else if (outcome.emitted === 'recovery') {
          log('WATCHDOG_SERVICE_RECOVERED', { service: safe(serviceId), status: safe(result.status) });
        }
      }
      if (seenChanged) persist();
      status.services = summarizeServices(results);

      // Legacy unmanaged daily status summary.
      if (!managed) {
        let sharedHealth = null;
        try { sharedHealth = load(path.join(shared, 'health.json'), null); } catch {}
        if ((!staleReason(sharedHealth, now) || now - started > graceMs) && now - (state.lastSummaryAt || 0) >= 86400000) {
          const serviceLines = Object.entries(results)
            .filter(([, r]) => r.status !== 'disabled')
            .map(([id, r]) => `- ${id}：${r.status}${r.reason ? ` (${r.reason})` : ''}`);
          queue(
            ownOutbox,
            'status',
            `${WATCHDOG_SERVICE_NAME} 運行狀態（@${target}）\n主程式：${staleReason(sharedHealth, now) || 'HEARTBEAT_OK'}\n最近成功檢查：${sharedHealth?.lastCheckAt ? formatJST(sharedHealth.lastCheckAt) : '尚未記錄'}\n未解除異常：${tracker.activeCount()}\n服務狀態：\n${serviceLines.join('\n')}\n此訊息每日一次。`,
          );
          state.lastSummaryAt = now;
          persist();
        }
      }

      // 2. Managed Telegram control fallback path (when stalker-telegram itself is down).
      if (managed) {
        const tgResult = results['stalker-telegram'];
        status.telegramOk = tgResult?.health?.telegramOk === true;
        const controlHealthyEnough = tgResult?.status === 'healthy' || tgResult?.status === 'degraded' || tgResult?.status === 'disabled';
        if (controlHealthyEnough) {
          if (state.controlFallbackSent || state.controlFallbackMessages) {
            await clearControlFallback({ state, token, signal: abort.signal, persist, fetchImpl });
          }
        } else if (tracker.canNotify('stalker-telegram')) {
          // The command service also delivers notifications. An independent direct
          // fallback must remain available when that service itself has stopped.
          state.controlFallbackSent ||= {};
          let recipients;
          let ownerId = env.TELEGRAM_OWNER_USER_ID || chatId;
          try {
            const settings = readSettings(settingsFile(env));
            recipients = settings.allowedIds;
            ownerId = settings.ownerId;
          } catch {
            recipients = [env.TELEGRAM_OWNER_USER_ID || chatId].filter(id => /^[1-9]\d*$/.test(id));
          }
          await sendControlFallback({ recipients, ownerId, state, token, signal: abort.signal, persist, log, fetchImpl });
        }
      }

      // 3. Route/deliver oldest queued alerts first (own outbox + ig-watch monitor outbox).
      const pending = [];
      let readError = false;
      for (const [dir, isOwn] of [[ownOutbox, true], [path.join(shared, 'outbox'), false]]) {
        try {
          for (const name of fs.readdirSync(dir)) if (name.endsWith('.json')) pending.push(path.join(dir, name));
        } catch (error) {
          if (error.code !== 'ENOENT') {
            readError = true;
            if (isOwn) loopSelfOk = false;
            tracker.failInternal('outbox-read', 'ALERT_OUTBOX_UNREADABLE', now);
          }
        }
      }
      if (!readError) tracker.resolveInternal('outbox-read', now);
      pending.sort((a, b) => path.basename(a).localeCompare(path.basename(b)));

      let attempts = 0;
      let corruptSeen = false;
      let scanned = 0;
      for (const file of pending) {
        if (attempts >= 5 || stopping || clock() < state.retryAt) break;
        scanned++;
        let alert;
        try {
          alert = load(file, null);
          if (!alert || typeof alert.id !== 'string' || !alert.id || alert.id.length > 128 || typeof alert.text !== 'string' || alert.text.length > 3500) {
            throw Error('INVALID_ALERT');
          }
        } catch {
          corruptSeen = true;
          tracker.failInternal('outbox-record', 'ALERT_RECORD_CORRUPT', clock());
          // Keep the corrupt record on disk for inspection, without blocking other files.
          continue;
        }
        attempts++;
        if (managed) {
          // Historical daily summaries are superseded by individual preferences.
          if (alert.kind !== 'status') {
            const oldKey = /\n(target:([a-z0-9_.]+):[^\n]+)\n/.exec(alert.text);
            const issueKey = alert.issueKey || oldKey?.[1];
            const username = alert.username || oldKey?.[2];
            let healthTargets = [];
            if (!alert.usernames?.length && alert.target) {
              try { healthTargets = load(path.join(stateDir, 'health.json'), {})?.targets || []; }
              catch { healthTargets = []; }
            }
            publishEvent(eventDirectory(env), {
              ...alert,
              version: 1,
              type: 'alert',
              at: Number.isFinite(alert.at) ? alert.at : clock(),
              issueKey,
              username,
              usernames: alert.usernames?.length
                ? alert.usernames
                : alert.target
                  ? healthTargets.filter(t => t?.target === alert.target).map(t => t.username)
                  : undefined,
            }, 'alert:' + alert.id);
          }
          fs.unlinkSync(file);
          log('WATCHDOG_ALERT_ROUTED', { kind: safe(alert.kind), id: safe(alert.id) });
          continue;
        }
        try {
          const r = await fetchImpl(`${telegramApiBase(env)}/bot${token}/sendMessage`, {
            method: 'POST',
            signal: AbortSignal.any([abort.signal, AbortSignal.timeout(20000)]),
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ chat_id: chatId, text: alert.text, link_preview_options: { is_disabled: true } }),
          });
          const data = await r.json();
          if (!r.ok || data.ok !== true) {
            const seconds = Number(data.parameters?.retry_after);
            state.retryAt = clock() + (Number.isFinite(seconds) && seconds > 0 ? Math.max(30, seconds) : 60) * 1000;
            throw Error(`TELEGRAM_ERROR_${data.error_code || r.status}`);
          }
        } catch (error) {
          if (stopping) break;
          status.telegramOk = false;
          state.deliveryFailed = true;
          state.firstFailureAt ||= clock();
          state.retryAt = Math.max(state.retryAt, clock() + 30000);
          persist();
          publishHealth({ force: true });
          log('WATCHDOG_DELIVERY_RETRY', {
            reason: /^TELEGRAM_ERROR_\d+$/.test(error.message) ? error.message : 'NETWORK_OR_RESPONSE_ERROR',
            pendingCount: pending.length,
          });
          break;
        }
        // Only remove the alert after Telegram confirms acceptance.
        fs.unlinkSync(file);
        log('WATCHDOG_ALERT_SENT', { kind: safe(alert.kind), id: safe(alert.id) });
        status.telegramOk = true;
        if (state.deliveryFailed) {
          queue(
            ownOutbox,
            'recovery',
            `${WATCHDOG_SERVICE_NAME} 警報傳送已恢復\n先前自 ${formatJST(state.firstFailureAt)} 無法傳送警報；積存通知正在補發。`,
          );
        }
        state.deliveryFailed = false;
        state.retryAt = 0;
        delete state.firstFailureAt;
        persist();
        publishHealth();
        if (!once) await new Promise(resolve => setTimeout(resolve, 1500));
      }
      if (!corruptSeen && scanned === pending.length) tracker.resolveInternal('outbox-record', clock());
      status.selfOk = loopSelfOk;
      status.pendingCount = Math.max(0, pending.length - attempts);
      publishHealth({ force: true });

      if (once) break;
      await new Promise(resolve => {
        const timer = setTimeout(resolve, pollMs);
        wake = () => { clearTimeout(timer); resolve(); };
        if (stopping) wake();
      });
    }
    if (!once) {
      status.phase = 'stopped';
      publishHealth({ force: true });
    }
    log('WATCHDOG_STOPPED');
    return { ...status };
  } catch (error) {
    status.phase = 'fatal';
    status.selfOk = false;
    try { publishHealth({ force: true }); } catch {}
    throw error;
  } finally {
    for (const signal of ['SIGTERM', 'SIGINT']) process.off(signal, onStop);
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  if (process.argv.includes('--healthcheck')) {
    process.exitCode = runHealthcheck() ? 0 : 1;
  } else if (process.argv.includes('--self-test')) {
    runSelfTest();
  } else {
    runWatchdog().then(
      result => { if (process.argv.includes('--once') && !result.selfOk) process.exitCode = 1; },
      error => {
        log('WATCHDOG_FATAL', { reason: safe(error.code || error.message || 'UNKNOWN') });
        process.exitCode = 1;
      },
    );
  }
}
