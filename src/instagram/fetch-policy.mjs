import fs from 'node:fs';
import path from 'node:path';
import { writeSnapshot } from '../shared/atomic-state-store.mjs';
import { checkpointRequired, sessionInvalid } from './targets.mjs';

const modeKeys = new Map([
  ['posts', 'IG_POSTS_FETCH_MODE'],
  ['tray', 'IG_HIGHLIGHT_FETCH_MODE'],
  ['highlight', 'IG_HIGHLIGHT_FETCH_MODE'],
  ['story', 'IG_STORY_FETCH_MODE'],
]);

function checkTarget(env) {
  if (!/^\d{1,30}$/.test(env.IG_HTTP_TEST_TARGET_ID || '') ||
      !/^\d{1,30}$/.test(env.IG_TARGET_USER_ID || '')) {
    throw Error('CATALOG_HTTP_INVALID_TEST_TARGET');
  }
  return env.IG_TARGET_USER_ID === env.IG_HTTP_TEST_TARGET_ID;
}

export function fetchMode(kind, env = process.env) {
  const key = modeKeys.get(kind);
  const mode = key ? env[key] || 'browser' : 'browser';
  if (!['browser', 'http', 'auto'].includes(mode)) throw Error('CATALOG_FETCH_MODE_INVALID');
  if (mode === 'browser' || !checkTarget(env)) return 'browser';
  if (env.IG_INTERNAL_FALLBACK === '1') {
    if (mode !== 'auto' || env.IG_HTTP_ALLOW_FALLBACK !== '1') throw Error('CATALOG_FALLBACK_DISABLED');
    return 'fallback';
  }
  return mode;
}

// Check the same file descriptor used for reading. Reject symlinks, pipes, and
// group/world-readable credentials. Never include paths or file content in errors.
function sessionVersion(stat) {
  return [stat.dev, stat.ino, stat.ctimeNs, stat.size].join('-');
}

export function readTestSession(env = process.env) {
  if (!checkTarget(env)) throw Error('CATALOG_HTTP_INVALID_TEST_TARGET');
  const file = env.IG_HTTP_SESSION_FILE;
  if (!file || !path.isAbsolute(file)) throw Error('CATALOG_HTTP_SESSION_UNAVAILABLE');
  let fd;
  try {
    fd = fs.openSync(file, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
    const stat = fs.fstatSync(fd, { bigint: true });
    if (!stat.isFile() || ![0o400n, 0o600n].includes(stat.mode & 0o777n) ||
        stat.size > 65536n || stat.size === 0n || stat.nlink !== 1n ||
        (env.IG_INTERNAL_SESSION_VERSION && env.IG_INTERNAL_SESSION_VERSION !== sessionVersion(stat))) {
      throw Error();
    }
    const session = JSON.parse(fs.readFileSync(fd, 'utf8'));
    if (sessionVersion(fs.fstatSync(fd, { bigint: true })) !== sessionVersion(stat)) throw Error();
    const fields = ['sessionid', 'csrftoken', 'lsd', 'fbDtsg'];
    for (const field of fields) {
      if (typeof session[field] !== 'string' || !/^[A-Za-z0-9._~%+=:/-]{1,4096}$/.test(session[field])) throw Error();
    }
    return Object.fromEntries(fields.map(key => [key, session[key]]));
  } catch (error) {
    throw Error(error.code === 'ENOENT' ? 'CATALOG_HTTP_SESSION_UNAVAILABLE' : 'CATALOG_HTTP_SESSION_INVALID');
  } finally {
    if (fd !== undefined) fs.closeSync(fd);
  }
}

export async function launchFallbackContext(chromium, options, env = process.env) {
  if (env.IG_INTERNAL_FALLBACK !== '1' || env.IG_HTTP_ALLOW_FALLBACK !== '1' ||
      !env.IG_INTERNAL_SESSION_VERSION) throw Error('CATALOG_FALLBACK_DISABLED');
  const session = readTestSession(env);
  // Empty userDataDir asks Playwright for a unique temporary directory. Never
  // open the monitoring profile or mix identities when switching transports.
  const context = await chromium.launchPersistentContext('', { ...options, serviceWorkers: 'block' });
  try {
    await context.addCookies(['sessionid', 'csrftoken'].map(name => ({
      name, value: session[name], url: 'https://www.instagram.com/', secure: true, httpOnly: name === 'sessionid',
    })));
    return context;
  } catch {
    await context.close().catch(() => {});
    throw Error('CATALOG_HTTP_SESSION_INVALID');
  }
}

const fallbackCooldownMs = 300_000;
let nextFallbackAt = 0;
const pauseReasons = new Set([
  'IG_HTTP_TRIAL_CHECKPOINT_REQUIRED', 'IG_HTTP_TRIAL_RELOGIN_REQUIRED', 'IG_HTTP_TRIAL_STATE_ERROR',
]);
const paused = new Map();

export const trialPaused = error => pauseReasons.has(error?.message);

// A trial credential is shared by Story and Catalog, never by the normal
// profile. Only a new credential file version can release its pause.
function checkPause(file, version) {
  if (!version) return;
  const pending = paused.get(version);
  if (pending) throw Error(pending);
  if (!file) return;
  let record;
  try {
    record = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (record?.version !== 1 || typeof record.session !== 'string' || !pauseReasons.has(record.reason)) {
      throw Error();
    }
  } catch (error) {
    if (error.code === 'ENOENT') return;
    throw Error('IG_HTTP_TRIAL_STATE_ERROR');
  }
  if (record.session === version) throw Error(record.reason);
}

function trialAuthReason(error) {
  if (checkpointRequired(error)) return 'IG_HTTP_TRIAL_CHECKPOINT_REQUIRED';
  if (sessionInvalid(error) || error?.message === 'CATALOG_HTTP_SESSION_INVALID' ||
      /^STORY_HTTP_SESSION_ERROR(?::http=\d{3})?:exit=\d+$/.test(error?.message)) {
    return 'IG_HTTP_TRIAL_RELOGIN_REQUIRED';
  }
}

// The parent owns the cooldown across short-lived children. Only DNS failure
// before the first request leaves the full browser request budget untouched.
export async function runFetchPolicy({ kind, env = process.env, run, signal,
  now = () => performance.now(), report = row => console.log(JSON.stringify(row)) }) {
  const childEnv = { ...env };
  delete childEnv.IG_INTERNAL_FALLBACK;
  delete childEnv.IG_INTERNAL_SESSION_VERSION;
  const mode = fetchMode(kind, childEnv);
  if (mode === 'browser') return run(childEnv);
  try {
    if (!path.isAbsolute(env.IG_HTTP_SESSION_FILE)) throw Error();
    childEnv.IG_INTERNAL_SESSION_VERSION = sessionVersion(fs.lstatSync(env.IG_HTTP_SESSION_FILE, { bigint: true }));
  } catch {
    throw Error('CATALOG_HTTP_SESSION_UNAVAILABLE');
  }
  const version = childEnv.IG_INTERNAL_SESSION_VERSION;
  const pauseFile = env.IG_STATE_DIR && path.join(env.IG_STATE_DIR, 'ig-http-trial-pause.json');
  checkPause(pauseFile, version);
  const started = now();
  let fallback = false;
  let outcome = 'error';
  try {
    signal?.throwIfAborted();
    let result;
    try {
      result = await run(childEnv);
    } catch (error) {
      const dns = kind === 'story' ? 'STORY_HTTP_DNS_ERROR:exit=6' : 'CATALOG_HTTP_DNS_ERROR';
      if (error?.message !== dns || mode !== 'auto' || env.IG_HTTP_ALLOW_FALLBACK !== '1' ||
          signal?.aborted || now() < nextFallbackAt) throw error;
      nextFallbackAt = now() + fallbackCooldownMs;
      fallback = true;
      result = await run({ ...childEnv, IG_INTERNAL_FALLBACK: '1' });
    }
    outcome = 'ok';
    return result;
  } catch (error) {
    const reason = trialAuthReason(error);
    if (!reason) throw error;
    paused.set(version, reason);
    if (pauseFile) {
      try {
        await writeSnapshot(pauseFile, { version: 1, session: version, reason });
      } catch {
        throw Error('IG_HTTP_TRIAL_STATE_ERROR');
      }
    }
    throw Error(reason);
  } finally {
    report({ event: 'IG_FETCH_TRANSPORT', platform: 'ig', kind, mode, outcome, fallback,
      elapsedMs: Math.max(0, Math.round(now() - started)) });
  }
}
