import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import {
  WATCHDOG_SERVICE_NAME,
  isWatchdogHealthy,
  evaluateIgWatch,
  evaluateTelegramControl,
  evaluateXWatch,
  evaluateTikTokWatch,
  evaluateTikTokCatalog,
  evaluateTikTokResolver,
  evaluateArchiveExport,
  evaluateArchiveViewer,
  evaluateLocalBotApi,
  evaluateContainerSnapshot,
  evaluateAllServices,
  ServiceAlertTracker,
} from '../../src/shared/watchdog-monitor.mjs';
import { runWatchdog, runHealthcheck } from '../../src/shared/watchdog.mjs';
import { isSystemAlert, alertText } from '../../src/telegram/telegram-settings.mjs';
import { describeUser } from '../../src/telegram/telegram-control.mjs';

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');

function writeJson(file, value) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, JSON.stringify(value));
}

function makeFixture(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'stalker-watchdog-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const stateDir = path.join(dir, 'state');
  const controlDir = path.join(dir, 'control');
  const exportDir = path.join(dir, 'exports');
  const watchdogDir = path.join(dir, 'watchdog');
  for (const d of [stateDir, controlDir, exportDir, watchdogDir]) fs.mkdirSync(d, { recursive: true });
  return { dir, stateDir, controlDir, exportDir, watchdogDir };
}

function seedHealthyStack(f, now) {
  writeJson(path.join(f.stateDir, 'monitor/health.json'), {
    at: now, workerDeadline: now + 150000, phase: 'waiting', activeIssues: 0, lastCheckAt: now,
  });
  writeJson(path.join(f.controlDir, 'health.json'), {
    at: now, telegramOk: true, pollOk: true, lastPollAt: now, deliveryReady: true,
  });
  writeJson(path.join(f.controlDir, 'settings.json'), {
    version: 1, ownerId: '100', allowedIds: ['100', '200'], offset: 0,
    users: { '100': { daily: false, targets: {} }, '200': { daily: false, targets: {} } },
    replies: {}, legacyIds: {},
  });
  writeJson(path.join(f.stateDir, 'x/health.json'), {
    at: now, enabled: true, phase: 'running', pool: { active: 2, locked: 0, available: 2 },
    targets: [{ username: 'alice', failures: 0, lastSuccess: now }],
  });
  writeJson(path.join(f.stateDir, 'tiktok/health.json'), {
    at: now, targets: { bob: { phase: '未開播' } }, active: 1,
  });
  writeJson(path.join(f.stateDir, 'tiktok/catalog/health.json'), {
    at: now, phase: 'running', manualRequired: false, storageBlocked: false, unresolved: 0,
    targets: { bob: { post: { failures: 0, consecutiveFailures: 0 } } },
  });
  writeJson(path.join(f.stateDir, 'tiktok/resolver/health.json'), {
    at: now, phase: 'running', ok: true, service: 'tiktok-browser-resolver',
  });
}

test('rename completeness: ig-watchdog is renamed to social-media-stalker-watchdog everywhere active', () => {
  const activeFiles = [
    'docker-compose.yml',
    'docker/compose.health.yml',
    'docker/compose.watch.yml',
    'docker/compose.x.yml',
    'docker/compose.tiktok.yml',
    'docker/compose.export.yml',
    'docker/compose.viewer.yml',
    'docker/Dockerfile.watchdog',
    'igctl',
    'AGENTS.md',
    'README.md',
    '.env.example',
    'docs/architecture/overview.md',
    'docs/operations/telegram.md',
    'todo.md',
    'viewer/status_collector.py',
    'src/instagram/watch-supervisor.mjs',
    'src/shared/watchdog.mjs',
    'src/telegram/telegram-fallback.mjs',
    'src/telegram/telegram-control.mjs',
    'src/telegram/telegram-delivery-broker.mjs',
    'src/telegram/telegram-settings.mjs',
  ];

  for (const rel of activeFiles) {
    const text = fs.readFileSync(path.join(REPO_ROOT, rel), 'utf8');
    assert.doesNotMatch(text, /\big-watchdog\b/i, `Found stale ig-watchdog reference in ${rel}`);
  }

  // Must exist in Compose, AGENTS.md, README.md, and Viewer status collector.
  for (const rel of [
    'docker/compose.health.yml',
    'docker/compose.tiktok.yml',
    'docker/compose.export.yml',
    'AGENTS.md',
    'README.md',
    'viewer/status_collector.py',
  ]) {
    const text = fs.readFileSync(path.join(REPO_ROOT, rel), 'utf8');
    assert.match(text, /social-media-stalker-watchdog/, `Missing social-media-stalker-watchdog in ${rel}`);
  }

  // Verify standalone & single-writer Compose invariants.
  const healthCompose = fs.readFileSync(path.join(REPO_ROOT, 'docker/compose.health.yml'), 'utf8');
  const wdBlock = healthCompose.split('social-media-stalker-watchdog:')[1] || '';
  assert.doesNotMatch(wdBlock, /\bdepends_on:/, 'watchdog must remain independent with no depends_on');
  assert.match(wdBlock, /\/control:\/app\/control:ro/, 'watchdog must mount data/control read-only');
  assert.match(wdBlock, /--healthcheck/, 'watchdog healthcheck must use --healthcheck');
  assert.doesNotMatch(wdBlock, /activeIssues/, 'watchdog healthcheck must not fail on monitored activeIssues');

  const exportCompose = fs.readFileSync(path.join(REPO_ROOT, 'docker/compose.export.yml'), 'utf8');
  const wdExportBlock = exportCompose.split('social-media-stalker-watchdog:')[1] || '';
  assert.match(wdExportBlock, /:\/exports:ro/, 'watchdog must mount data/exports read-only');

  // Verify migration note is preserved in docs/operations/nas.md.
  const nasDoc = fs.readFileSync(path.join(REPO_ROOT, 'docs/operations/nas.md'), 'utf8');
  assert.match(nasDoc, /看門狗服務更名遷移/);
  assert.match(nasDoc, /--remove-orphans/);
});

test('watchdog self-healthcheck stays healthy when monitored services have active issues or telegramOk is false', t => {
  const now = 1_800_000_000_000;
  // Regression for failing streak 13265: activeIssues > 0 or telegramOk === false must NOT make watchdog unhealthy.
  assert.equal(isWatchdogHealthy({ at: now, phase: 'running', selfOk: true, telegramOk: false, activeIssues: 7 }, now), true);
  assert.equal(isWatchdogHealthy({ at: now - 179_000, phase: 'running', selfOk: true, telegramOk: true, activeIssues: 0 }, now), true);

  // Actually broken watchdog states MUST fail healthcheck.
  assert.equal(isWatchdogHealthy(null, now), false);
  assert.equal(isWatchdogHealthy({}, now), false);
  assert.equal(isWatchdogHealthy({ at: now - 180_000, phase: 'running', selfOk: true }, now), false);
  assert.equal(isWatchdogHealthy({ at: now + 61_000, phase: 'running', selfOk: true }, now), false);
  assert.equal(isWatchdogHealthy({ at: now, phase: 'stopped', selfOk: true }, now), false);
  assert.equal(isWatchdogHealthy({ at: now, phase: 'fatal', selfOk: true }, now), false);
  assert.equal(isWatchdogHealthy({ at: now, phase: 'running', selfOk: false }, now), false);
  assert.equal(isWatchdogHealthy({ at: now, phase: 'running' }, now), false);

  // Verify CLI --healthcheck exit codes end-to-end.
  const f = makeFixture(t);
  const watchdogScript = path.join(REPO_ROOT, 'src/shared/watchdog.mjs');
  const env = { ...process.env, WATCHDOG_STATE_DIR: f.watchdogDir };

  // Missing health.json -> exit 1
  assert.throws(() => execFileSync(process.execPath, [watchdogScript, '--healthcheck'], { env }));

  // Healthy watchdog with active monitored issues & telegramOk=false -> exit 0
  writeJson(path.join(f.watchdogDir, 'health.json'), {
    at: Date.now(), phase: 'running', selfOk: true, telegramOk: false, activeIssues: 4,
  });
  execFileSync(process.execPath, [watchdogScript, '--healthcheck'], { env });

  // Stale watchdog -> exit 1
  writeJson(path.join(f.watchdogDir, 'health.json'), {
    at: Date.now() - 200_000, phase: 'running', selfOk: true, telegramOk: true, activeIssues: 0,
  });
  assert.throws(() => execFileSync(process.execPath, [watchdogScript, '--healthcheck'], { env }));

  // Broken selfOk=false -> exit 1
  writeJson(path.join(f.watchdogDir, 'health.json'), {
    at: Date.now(), phase: 'running', selfOk: false, telegramOk: true, activeIssues: 0,
  });
  assert.throws(() => execFileSync(process.execPath, [watchdogScript, '--healthcheck'], { env }));
});

test('monitors all stalker services and classifies known-degraded states without alerting', async t => {
  const f = makeFixture(t);
  const now = 1_800_000_000_000;
  seedHealthyStack(f, now);

  // Baseline: all core services healthy, optional services disabled when not configured/seen.
  const baseline = await evaluateAllServices({
    stateDir: f.stateDir,
    controlDir: f.controlDir,
    exportDir: f.exportDir,
    watchdogDir: f.watchdogDir,
    env: { IG_TELEGRAM_CONTROL: '1', X_ENABLED: '1', ARCHIVE_EXPORT_ENABLED: '0' },
    now,
    fetchImpl: async () => { throw Error('ECONNREFUSED'); },
  });
  assert.equal(baseline['ig-watch'].status, 'healthy');
  assert.equal(baseline['stalker-telegram'].status, 'healthy');
  assert.equal(baseline['x-watch'].status, 'healthy');
  assert.equal(baseline['tiktok-watch'].status, 'healthy');
  assert.equal(baseline['tiktok-catalog'].status, 'healthy');
  assert.equal(baseline['tiktok-browser-resolver'].status, 'healthy');
  assert.equal(baseline['archive-export'].status, 'disabled');
  assert.equal(baseline['archive-viewer'].status, 'disabled');
  assert.equal(baseline['telegram-bot-api'].status, 'disabled');

  // Known-degraded: x-watch with twscrape pool active=0 (relationship scans deferred).
  writeJson(path.join(f.stateDir, 'x/health.json'), {
    at: now, enabled: true, phase: 'running',
    pool: { active: 0, locked: 0, available: 0, checkedAt: now },
    targets: [{ username: 'alice', failures: 0, lastSuccess: now }],
    historyJobs: [{ username: 'alice', status: 'retry', reason: 'X_NO_ACCOUNT_AVAILABLE' }],
  });
  const xPoolDegraded = evaluateXWatch(f.stateDir, { IG_TELEGRAM_CONTROL: '1', X_ENABLED: '1' }, now);
  assert.equal(xPoolDegraded.status, 'degraded');
  assert.equal(xPoolDegraded.reason, 'X_WATCH_POOL_DEGRADED');

  // Known-degraded: x-watch with vxTwitter fallbackActive=true.
  writeJson(path.join(f.stateDir, 'x/health.json'), {
    at: now, enabled: true, phase: 'running',
    pool: { active: 0, locked: 0, available: 0 },
    targets: [{ username: 'alice', failures: 5, fallbackActive: true }],
  });
  assert.equal(evaluateXWatch(f.stateDir, { IG_TELEGRAM_CONTROL: '1', X_ENABLED: '1' }, now).status, 'degraded');

  // Known-degraded: x-watch partial target failure (1 failing, 1 healthy).
  writeJson(path.join(f.stateDir, 'x/health.json'), {
    at: now, enabled: true, phase: 'running',
    targets: [
      { username: 'alice', failures: 4, fallbackActive: false },
      { username: 'bob', failures: 0, lastSuccess: now },
    ],
  });
  assert.equal(evaluateXWatch(f.stateDir, { IG_TELEGRAM_CONTROL: '1', X_ENABLED: '1' }, now).status, 'degraded');

  // Unhealthy: x-watch ALL targets hard-failing without fallback, OR stopped/stale.
  writeJson(path.join(f.stateDir, 'x/health.json'), {
    at: now, enabled: true, phase: 'running',
    targets: [{ username: 'alice', failures: 3, fallbackActive: false }],
  });
  assert.equal(evaluateXWatch(f.stateDir, { IG_TELEGRAM_CONTROL: '1', X_ENABLED: '1' }, now).status, 'unhealthy');

  writeJson(path.join(f.stateDir, 'x/health.json'), {
    at: now, enabled: true, phase: 'stopped', pool: { active: 0, locked: 0 }, targets: [],
  });
  assert.equal(evaluateXWatch(f.stateDir, { IG_TELEGRAM_CONTROL: '1', X_ENABLED: '1' }, now).reason, 'X_WATCH_STOPPED');

  // Known-degraded: ig-watch activeIssues > 0 while heartbeat & workerDeadline fresh.
  writeJson(path.join(f.stateDir, 'monitor/health.json'), {
    at: now, workerDeadline: now + 100000, phase: 'waiting', activeIssues: 2,
  });
  assert.equal(evaluateIgWatch(f.stateDir, now).status, 'degraded');

  // Unhealthy: ig-watch stuck (workerDeadline exceeded).
  writeJson(path.join(f.stateDir, 'monitor/health.json'), {
    at: now, workerDeadline: now - 1000, phase: 'fetching', activeIssues: 0,
  });
  assert.equal(evaluateIgWatch(f.stateDir, now).reason, 'IG_WATCH_WORKER_STUCK');

  // Known-degraded: stalker-telegram temporary telegramOk=false while polling ok.
  writeJson(path.join(f.controlDir, 'health.json'), {
    at: now, telegramOk: false, pollOk: true, lastPollAt: now, deliveryReady: true,
  });
  assert.equal(evaluateTelegramControl(f.controlDir, { IG_TELEGRAM_CONTROL: '1' }, now).status, 'degraded');

  // Unhealthy: stalker-telegram poll failed or delivery worker not ready.
  writeJson(path.join(f.controlDir, 'health.json'), {
    at: now, telegramOk: true, pollOk: false, lastPollAt: now, deliveryReady: true,
  });
  assert.equal(evaluateTelegramControl(f.controlDir, { IG_TELEGRAM_CONTROL: '1' }, now).reason, 'TELEGRAM_CONTROL_POLL_FAILED');

  // Known-degraded vs unhealthy: tiktok-catalog & tiktok-watch.
  writeJson(path.join(f.stateDir, 'tiktok/catalog/health.json'), {
    at: now, phase: 'running', manualRequired: false, storageBlocked: false, unresolved: 3,
    targets: { bob: { post: { consecutiveFailures: 1 } } },
  });
  assert.equal(evaluateTikTokCatalog(f.stateDir, {}, now).status, 'degraded');

  writeJson(path.join(f.stateDir, 'tiktok/catalog/health.json'), {
    at: now, phase: 'running', manualRequired: true, storageBlocked: false, targets: {},
  });
  assert.equal(evaluateTikTokCatalog(f.stateDir, {}, now).reason, 'TIKTOK_CATALOG_MANUAL_REQUIRED');

  writeJson(path.join(f.stateDir, 'tiktok/health.json'), {
    at: now - 150_000, targets: {},
  });
  assert.equal(evaluateTikTokWatch(f.stateDir, {}, now).reason, 'TIKTOK_WATCH_HEARTBEAT_STALE');

  // tiktok-browser-resolver: file stopped and HTTP URL probe.
  writeJson(path.join(f.stateDir, 'tiktok/resolver/health.json'), {
    at: now, phase: 'stopped', ok: false,
  });
  assert.equal((await evaluateTikTokResolver(f.stateDir, {}, now)).reason, 'TIKTOK_RESOLVER_STOPPED');
  assert.equal((await evaluateTikTokResolver(f.stateDir, { WATCHDOG_TIKTOK_RESOLVER_URL: 'http://127.0.0.1:8787/health' }, now, {
    fetchImpl: async () => ({ ok: true, status: 200 }),
  })).status, 'healthy');

  // archive-export enabled vs disabled.
  assert.equal(evaluateArchiveExport(f.exportDir, { ARCHIVE_EXPORT_ENABLED: '1' }, now).reason, 'ARCHIVE_EXPORT_HEARTBEAT_MISSING');
  writeJson(path.join(f.exportDir, 'health.json'), { at: now });
  assert.equal(evaluateArchiveExport(f.exportDir, { ARCHIVE_EXPORT_ENABLED: '1' }, now).status, 'healthy');

  // archive-viewer auto-discover, degraded refresh, unhealthy 503 / unreachable.
  const viewerOk = await evaluateArchiveViewer({}, now, {
    fetchImpl: async () => ({ ok: true, status: 200, json: async () => ({ ready: true, lastRefreshFailed: false }) }),
  });
  assert.equal(viewerOk.status, 'healthy');
  assert.equal(viewerOk.discovered, true);

  const viewerDegraded = await evaluateArchiveViewer({}, now, {
    seen: true,
    fetchImpl: async () => ({ ok: true, status: 200, json: async () => ({ ready: true, lastRefreshFailed: true }) }),
  });
  assert.equal(viewerDegraded.status, 'degraded');

  const viewerDown = await evaluateArchiveViewer({}, now, {
    seen: true,
    fetchImpl: async () => { throw Error('ECONNREFUSED'); },
  });
  assert.equal(viewerDown.reason, 'ARCHIVE_VIEWER_UNREACHABLE');

  // telegram-bot-api local liveness (404 proves HTTP server alive; 503 or network error is unhealthy).
  assert.equal((await evaluateLocalBotApi({ TELEGRAM_BOT_API_URL: 'http://telegram-bot-api:8081' }, now, {
    fetchImpl: async () => ({ ok: false, status: 404 }),
  })).status, 'healthy');
  assert.equal((await evaluateLocalBotApi({ TELEGRAM_BOT_API_URL: 'http://telegram-bot-api:8081' }, now, {
    fetchImpl: async () => { throw Error('ECONNREFUSED'); },
  })).reason, 'TELEGRAM_BOT_API_UNREACHABLE');
});

test('host container snapshot detects exited/restarting containers while honoring known-degraded states and ignoring one-off services', async t => {
  const f = makeFixture(t);
  const now = 1_800_000_000_000;
  seedHealthyStack(f, now);

  // Put x-watch in known-degraded twscrape pool=0 state.
  writeJson(path.join(f.stateDir, 'x/health.json'), {
    at: now, enabled: true, phase: 'running',
    pool: { active: 0, locked: 0, available: 0 },
    targets: [{ username: 'alice', failures: 0, lastSuccess: now }],
  });

  const snapFile = path.join(f.watchdogDir, 'containers.json');
  writeJson(snapFile, {
    at: now,
    containers: [
      { service: 'x-watch', state: 'running', health: 'unhealthy' },
      { service: 'tiktok-vpn', state: 'exited', exitCode: 137 },
      { service: 'archive-tunnel', state: 'restarting' },
      { service: 'tiktok-login', state: 'exited', exitCode: 0 },
      { service: WATCHDOG_SERVICE_NAME, state: 'running', health: 'unhealthy' },
    ],
  });

  const snap = evaluateContainerSnapshot(snapFile, now);
  assert.equal(snap['tiktok-vpn'].reason, 'CONTAINER_EXITED');
  assert.equal(snap['archive-tunnel'].reason, 'CONTAINER_RESTARTING');
  assert.equal(snap['tiktok-login'], undefined);
  assert.equal(snap[WATCHDOG_SERVICE_NAME], undefined);

  const merged = await evaluateAllServices({
    stateDir: f.stateDir,
    controlDir: f.controlDir,
    exportDir: f.exportDir,
    watchdogDir: f.watchdogDir,
    env: { IG_TELEGRAM_CONTROL: '1', X_ENABLED: '1', WATCHDOG_CONTAINER_STATUS_FILE: snapFile },
    now,
    fetchImpl: async () => { throw Error('ECONNREFUSED'); },
  });
  // Docker "unhealthy" must NOT override known-degraded x-watch.
  assert.equal(merged['x-watch'].status, 'degraded');
  assert.equal(merged['tiktok-vpn'].reason, 'CONTAINER_EXITED');
  assert.equal(merged['archive-tunnel'].reason, 'CONTAINER_RESTARTING');

  // Hard container exit DOES override even a known-degraded service.
  writeJson(snapFile, {
    at: now,
    containers: [{ service: 'x-watch', state: 'exited', exitCode: 1 }],
  });
  const exitedMerged = await evaluateAllServices({
    stateDir: f.stateDir,
    controlDir: f.controlDir,
    exportDir: f.exportDir,
    watchdogDir: f.watchdogDir,
    env: { IG_TELEGRAM_CONTROL: '1', X_ENABLED: '1', WATCHDOG_CONTAINER_STATUS_FILE: snapFile },
    now,
    fetchImpl: async () => { throw Error('ECONNREFUSED'); },
  });
  assert.equal(exitedMerged['x-watch'].status, 'unhealthy');
  assert.equal(exitedMerged['x-watch'].reason, 'CONTAINER_EXITED');
});

test('ServiceAlertTracker enforces grace period, failure threshold, de-duplication, flapping cooldown, mute, and recovery', t => {
  const f = makeFixture(t);
  const issuesFile = path.join(f.watchdogDir, 'issues.json');
  const outbox = path.join(f.watchdogDir, 'outbox');
  fs.mkdirSync(outbox, { recursive: true });
  const readOutbox = () => fs.readdirSync(outbox).sort().map(name => JSON.parse(fs.readFileSync(path.join(outbox, name), 'utf8')));

  const start = 1_800_000_000_000;
  const tracker = new ServiceAlertTracker({
    file: issuesFile,
    outbox,
    graceMs: 120_000,
    failThreshold: 2,
    cooldownMs: 900_000,
    startedAt: start,
    mutedServices: new Set(['archive-export']),
  });

  // 1. Within grace period: suppressed.
  assert.equal(tracker.observe('x-watch', { status: 'unhealthy', reason: 'X_WATCH_HEARTBEAT_STALE' }, start + 30_000).emitted, null);
  assert.equal(readOutbox().length, 0);

  // 2. Known-degraded never alerts even past grace period.
  for (let i = 0; i < 5; i++) {
    assert.equal(tracker.observe('x-watch', { status: 'degraded', reason: 'X_WATCH_POOL_DEGRADED' }, start + 200_000 + i * 30_000).emitted, null);
  }
  assert.equal(readOutbox().length, 0);
  assert.equal(tracker.activeCount(), 0);

  // 3. Muted service never alerts.
  for (let i = 0; i < 3; i++) {
    assert.equal(tracker.observe('archive-export', { status: 'unhealthy', reason: 'ARCHIVE_EXPORT_HEARTBEAT_STALE' }, start + 200_000 + i * 30_000).emitted, null);
  }
  assert.equal(readOutbox().length, 0);

  // 4. Single transient blip resets silently without alert.
  assert.equal(tracker.observe('tiktok-watch', { status: 'unhealthy', reason: 'TIKTOK_WATCH_HEARTBEAT_STALE' }, start + 200_000).emitted, null);
  assert.equal(tracker.observe('tiktok-watch', { status: 'healthy', reason: null }, start + 230_000).emitted, null);
  assert.equal(readOutbox().length, 0);

  // 5. Two consecutive failures trigger exactly ONE alert; further repeats & reason oscillation inside cooldown are de-duplicated.
  assert.equal(tracker.observe('x-watch', { status: 'unhealthy', reason: 'X_WATCH_HEARTBEAT_STALE' }, start + 300_000).emitted, null);
  assert.equal(tracker.observe('x-watch', { status: 'unhealthy', reason: 'X_WATCH_HEARTBEAT_STALE' }, start + 330_000).emitted, 'error');
  assert.equal(tracker.observe('x-watch', { status: 'unhealthy', reason: 'X_WATCH_HEARTBEAT_STALE' }, start + 360_000).suppressed, true);
  assert.equal(tracker.observe('x-watch', { status: 'unhealthy', reason: 'X_WATCH_STOPPED' }, start + 390_000).suppressed, true);
  assert.equal(readOutbox().length, 1);
  assert.equal(readOutbox()[0].kind, 'error');
  assert.equal(readOutbox()[0].issueKey, 'service:x-watch');

  // 6. Recovery to known-degraded (e.g. running again with pool=0) emits recovery notice.
  assert.equal(tracker.observe('x-watch', { status: 'degraded', reason: 'X_WATCH_POOL_DEGRADED' }, start + 420_000).emitted, 'recovery');
  assert.equal(readOutbox().length, 2);
  assert.equal(readOutbox()[1].kind, 'recovery');
  assert.equal(tracker.activeCount(), 0);

  // 7. Rapid flapping back to unhealthy within cooldownMs suppresses alert spam until cooldown expires.
  tracker.observe('x-watch', { status: 'unhealthy', reason: 'X_WATCH_HEARTBEAT_STALE' }, start + 450_000);
  const flapped = tracker.observe('x-watch', { status: 'unhealthy', reason: 'X_WATCH_HEARTBEAT_STALE' }, start + 480_000);
  assert.equal(flapped.emitted, null);
  assert.equal(flapped.suppressed, true);
  assert.equal(readOutbox().length, 2);

  // Once cooldown expires (> start + 330_000 + 900_000), sustained failure alerts again.
  const afterCooldown = tracker.observe('x-watch', { status: 'unhealthy', reason: 'X_WATCH_HEARTBEAT_STALE' }, start + 1_300_000);
  assert.equal(afterCooldown.emitted, 'error');
  assert.equal(readOutbox().length, 3);

  // 8. State survives restart and legacy keys clear silently.
  writeJson(issuesFile, {
    ...JSON.parse(fs.readFileSync(issuesFile, 'utf8')),
    supervisor: { active: true, reason: 'SUPERVISOR_HEARTBEAT_STALE' },
  });
  const restarted = new ServiceAlertTracker({
    file: issuesFile, outbox, graceMs: 0, failThreshold: 2, cooldownMs: 900_000, startedAt: start,
  });
  restarted.clearLegacyKeys(['supervisor', 'telegram-control'], start + 1_310_000);
  assert.equal(restarted.state.supervisor.active, false);
  assert.equal(restarted.activeCount(), 1);
  assert.equal(readOutbox().length, 3);
});

test('runWatchdog --once routes multi-service alerts, keeps control read-only, handles control fallback, and stays self-healthy', async t => {
  const f = makeFixture(t);
  let now = 1_800_000_000_000;
  seedHealthyStack(f, now);

  // Break tiktok-catalog (stopped) and put x-watch in known-degraded pool=0 state.
  writeJson(path.join(f.stateDir, 'tiktok/catalog/health.json'), { at: now, phase: 'stopped' });
  writeJson(path.join(f.stateDir, 'x/health.json'), {
    at: now, enabled: true, phase: 'running',
    pool: { active: 0, locked: 0, available: 0 },
    targets: [{ username: 'alice', failures: 0, lastSuccess: now }],
  });

  const controlBefore = fs.readdirSync(f.controlDir).sort();
  const env = {
    IG_STATE_DIR: f.stateDir,
    IG_CONTROL_DIR: f.controlDir,
    EXPORT_DIR: f.exportDir,
    WATCHDOG_STATE_DIR: f.watchdogDir,
    IG_TELEGRAM_CONTROL: '1',
    X_ENABLED: '1',
    TELEGRAM_BOT_TOKEN: '123456:TEST_TOKEN_VALUE',
    TELEGRAM_CHAT_ID: '100',
    TELEGRAM_OWNER_USER_ID: '100',
  };

  const result = await runWatchdog({
    env,
    args: ['node', 'watchdog.mjs', '--once'],
    clock: () => now,
    fetchImpl: async () => { throw Error('ECONNREFUSED'); },
  });

  // Watchdog itself MUST remain healthy even with activeIssues > 0!
  assert.equal(result.selfOk, true);
  assert.equal(result.activeIssues, 1);
  assert.equal(runHealthcheck({ env, now }), true);

  // Verify single-writer boundary: data/control was NOT mutated by watchdog.
  assert.deepEqual(fs.readdirSync(f.controlDir).sort(), controlBefore);

  // Verify health.json contains no secrets/tokens.
  const healthRaw = fs.readFileSync(path.join(f.watchdogDir, 'health.json'), 'utf8');
  assert.doesNotMatch(healthRaw, /TEST_TOKEN_VALUE/);
  const health = JSON.parse(healthRaw);
  assert.equal(health.services['tiktok-catalog'].status, 'unhealthy');
  assert.equal(health.services['x-watch'].status, 'degraded');

  // Verify alert was routed to telegram-events/ for tiktok-catalog (and NOT for x-watch degraded!).
  const eventsDir = path.join(f.stateDir, 'telegram-events');
  const events = fs.readdirSync(eventsDir).map(name => JSON.parse(fs.readFileSync(path.join(eventsDir, name), 'utf8')));
  assert.equal(events.length, 1);
  assert.equal(events[0].type, 'alert');
  assert.equal(events[0].kind, 'error');
  assert.equal(events[0].issueKey, 'service:tiktok-catalog');
  assert.equal(isSystemAlert(events[0]), true);

  // Verify system alert hides container details from non-owner in alertText and describeUser.
  const settings = JSON.parse(fs.readFileSync(path.join(f.controlDir, 'settings.json'), 'utf8'));
  assert.match(alertText(settings, '100', events[0]), /tiktok-catalog/);
  assert.doesNotMatch(alertText(settings, '200', events[0]), /tiktok-catalog|TIKTOK_CATALOG_STOPPED/);
  assert.match(describeUser(settings, '100', f.stateDir, f.watchdogDir), /service:tiktok-catalog/);
  assert.doesNotMatch(describeUser(settings, '200', f.stateDir, f.watchdogDir), /service:tiktok-catalog|TIKTOK_CATALOG_STOPPED/);

  // Now simulate stalker-telegram going down -> direct fallback sent, watchdog STILL self-healthy!
  now += 60_000;
  writeJson(path.join(f.stateDir, 'tiktok/catalog/health.json'), { at: now, phase: 'running', targets: {} });
  writeJson(path.join(f.controlDir, 'health.json'), {
    at: now - 200_000, telegramOk: false, pollOk: false, lastPollAt: now - 200_000,
  });
  const fallbackSent = [];
  const downResult = await runWatchdog({
    env,
    args: ['node', 'watchdog.mjs', '--once'],
    clock: () => now,
    fetchImpl: async (url, req) => {
      if (String(url).includes('/sendMessage')) {
        fallbackSent.push(JSON.parse(req.body));
        return { ok: true, json: async () => ({ ok: true, result: { message_id: fallbackSent.length } }) };
      }
      throw Error('ECONNREFUSED');
    },
  });
  assert.equal(downResult.selfOk, true);
  assert.equal(downResult.telegramOk, false);
  assert.equal(runHealthcheck({ env, now }), true);
  assert.equal(fallbackSent.length, 2);
  assert.match(fallbackSent[0].text, /social-media-stalker-watchdog/);
  assert.doesNotMatch(fallbackSent[1].text, /watchdog|stalker-telegram|容器/);

  // Recover stalker-telegram -> fallback messages deleted!
  now += 60_000;
  writeJson(path.join(f.stateDir, 'monitor/health.json'), { at: now, workerDeadline: now + 150000, phase: 'waiting', activeIssues: 0 });
  writeJson(path.join(f.stateDir, 'x/health.json'), { at: now, enabled: true, phase: 'running', targets: [] });
  writeJson(path.join(f.stateDir, 'tiktok/health.json'), { at: now, targets: {} });
  writeJson(path.join(f.stateDir, 'tiktok/catalog/health.json'), { at: now, phase: 'running', targets: {} });
  writeJson(path.join(f.stateDir, 'tiktok/resolver/health.json'), { at: now, phase: 'running', ok: true });
  writeJson(path.join(f.controlDir, 'health.json'), { at: now, telegramOk: true, pollOk: true, lastPollAt: now, deliveryReady: true });

  const deleted = [];
  const recovered = await runWatchdog({
    env,
    args: ['node', 'watchdog.mjs', '--once'],
    clock: () => now,
    fetchImpl: async (url, req) => {
      if (String(url).includes('/deleteMessage')) {
        deleted.push(JSON.parse(req.body));
        return { ok: true, json: async () => ({ ok: true }) };
      }
      throw Error('ECONNREFUSED');
    },
  });
  assert.equal(recovered.selfOk, true);
  assert.equal(recovered.activeIssues, 0);
  assert.equal(deleted.length, 2);
});

test('first viewer 503 is discovered and explicit disable overrides stale files and snapshots', async t => {
  const f = makeFixture(t);
  const now = Date.now();
  seedHealthyStack(f, now);
  const fetchImpl = async () => Response.json({ ready: false, lastRefreshFailed: true }, { status: 503 });
  const viewer = await evaluateArchiveViewer({}, now, { fetchImpl });
  assert.equal(viewer.discovered, true);
  assert.equal(viewer.status, 'unhealthy');
  assert.equal(viewer.reason, 'ARCHIVE_VIEWER_INDEX_FAILED');
  writeJson(path.join(f.exportDir, 'health.json'), { at: now - 300000 });
  const env = { ARCHIVE_EXPORT_ENABLED: '0', WATCHDOG_ARCHIVE_VIEWER_ENABLED: '0' };
  assert.equal(evaluateArchiveExport(f.exportDir, env, now, { seen: true }).status, 'disabled');
  writeJson(path.join(f.watchdogDir, 'containers.json'), {
    at: now, containers: ['archive-export', 'archive-viewer'].map(service => ({ service, state: 'exited' })),
  });
  const results = await evaluateAllServices({ ...f, env, now, fetchImpl });
  assert.equal(results['archive-export'].status, 'disabled');
  assert.equal(results['archive-viewer'].status, 'disabled');
});

test('regular polling caps long sleeps and gates direct fallback on threshold and cooldown', async t => {
  const f = makeFixture(t);
  let now = Date.now();
  const env = {
    IG_STATE_DIR: f.stateDir, IG_CONTROL_DIR: f.controlDir, WATCHDOG_STATE_DIR: f.watchdogDir,
    EXPORT_DIR: f.exportDir, IG_TELEGRAM_CONTROL: '1', TELEGRAM_CHAT_ID: '100',
    TELEGRAM_BOT_TOKEN: '123456:TEST_TOKEN_VALUE', WATCHDOG_ARCHIVE_VIEWER_ENABLED: '0',
    WATCHDOG_FAIL_THRESHOLD: '2', WATCHDOG_GRACE_SECONDS: '0', WATCHDOG_POLL_INTERVAL_SECONDS: '300',
  };
  const sends = [], sleeps = [];
  function seed(pollOk) {
    seedHealthyStack(f, now);
    writeJson(path.join(f.controlDir, 'health.json'), { at: now, lastPollAt: now, pollOk, telegramOk: true });
  }
  seed(false);
  const listeners = new Set(process.listeners('SIGTERM'));
  // Advance only the watchdog sleep, leaving network deadlines and the test runner alone.
  const original = globalThis.setTimeout;
  t.mock.method(globalThis, 'setTimeout', (resume, delay, ...args) => {
    if (delay !== 60000 && delay !== 300000) return original(resume, delay, ...args);
    sleeps.push(delay);
    now += delay;
    seed(sleeps.length === 2);
    if (sleeps.length === 5) process.listeners('SIGTERM').find(fn => !listeners.has(fn))();
    queueMicrotask(resume);
  });
  await runWatchdog({
    env, args: [], clock: () => now,
    fetchImpl: async url => {
      if (url.endsWith('/sendMessage')) sends.push(sleeps.length + 1);
      return Response.json({ ok: true, result: { message_id: 1 } });
    },
  });
  assert.deepEqual(sleeps, Array(5).fill(60000));
  assert.deepEqual(sends, [2, 2]); // Two recipients, no first-poll or flapping notifications.
});
