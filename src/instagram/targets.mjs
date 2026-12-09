import { ensureTargetUserId } from './target-user.mjs';

export { configuredTargets } from './target-config.mjs';

export function checkpointResponse({ status, text }) {
  if (![200, 400, 403].includes(status) || typeof text !== 'string') return false;
  try {
    return JSON.parse(text.replace(/^\s*for\s*\(\s*;\s*;\s*\)\s*;\s*/, ''))?.message === 'checkpoint_required';
  } catch {
    return false;
  }
}

export function checkpointRequired(error) {
  return /^(?:(?:CATALOG|TARGET|MANUAL)_)?SESSION_INVALID_CHECKPOINT_REQUIRED(?:$|:http=\d{3}:exit=(?:-?\d+|null)$|:exit=(?:-?\d+|null)$)/.test(error?.message || '');
}

export function sessionInvalid(error) {
  return /(?:^|:)SESSION_INVALID(?:$|:)|^(?:TARGET|CATALOG)_SESSION_INVALID$/.test(error?.message || '');
}

export async function resolveTarget(config, env, log, resolver = ensureTargetUserId) {
  // Never let the legacy ID override an entry from the new username list.
  const isolated = { ...env, IG_TARGET_USERNAME: config.username, IG_TARGET_USER_ID: config.target || '' };
  return resolver(isolated, log);
}

export function targetIssueKey(row, key) {
  return (row.username || row.target) ? `target:${row.username || row.target}:${key}` : key;
}

export function aggregateHealth(watchers) {
  const targets = watchers.map(watcher => watcher.status());
  return {
    at: Date.now(), targets, failures: Math.max(0, ...targets.map(t => t.failures)),
    telegramOk: targets.every(t => t.telegramOk), archiveOk: targets.every(t => t.archiveOk),
    catalogOk: targets.every(t => t.catalogOk), nextFetchAt: (targets.length ? Math.min(...targets.map(t => t.nextFetchAt)) : Date.now() + 5000),
  };
}
