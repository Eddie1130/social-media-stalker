import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
import { writeSnapshot } from '../shared/atomic-state-store.mjs';
import { fileURLToPath } from 'node:url';
import { PROFILE_NAME, resolveProfileDoc } from './catalog-api.mjs';
import { fetchCatalog } from './catalog-watch.mjs';
import { validMediaUrl } from './story-media.mjs';

export const relationshipKinds = ['followers', 'following'];
const accountId = value => {
  if ((typeof value !== 'string' && !Number.isSafeInteger(value)) || !/^[1-9]\d{0,29}$/.test(String(value))) {
    throw Error('CATALOG_RELATIONSHIP_INVALID_ID');
  }
  return String(value);
};

export function relationshipRequest(plan, target) {
  if (!relationshipKinds.includes(plan.direction) || !/^\d+$/.test(target) ||
      typeof plan.cursor !== 'string' || plan.cursor.length > 8192) throw Error('CATALOG_RELATIONSHIP_INVALID_PLAN');
  const count = plan.pageSize ?? (plan.direction === 'following' ? 200 : 50);
  if (![12, 50, 200].includes(count)) throw Error('CATALOG_RELATIONSHIP_INVALID_PLAN');
  const params = new URLSearchParams({ count: String(count) });
  if (plan.direction === 'followers') params.set('search_surface', 'follow_list_page');
  if (plan.direction === 'following' && plan.stableFollowingOrder === true) params.set('order', 'date_followed_latest');
  if (plan.cursor) params.set('max_id', plan.cursor);
  return {
    method: 'GET', path: `/api/v1/friendships/${target}/${plan.direction}/`,
    search: '?' + params, app: '936619743392459',
  };
}

export function relationshipProfileRequest(target, profileDoc) {
  return { method: 'POST', path: '/api/graphql', app: '936619743392459',
    doc: resolveProfileDoc(profileDoc), friendly: PROFILE_NAME, variables: {
      id: accountId(target),
      render_surface: 'PROFILE',
      __relay_internal__pv__PolarisCannesGuardianExperienceEnabledrelayprovider: true,
      __relay_internal__pv__PolarisCASB976ProfileEnabledrelayprovider: false,
      __relay_internal__pv__PolarisRepostsConsumptionEnabledrelayprovider: false,
      __relay_internal__pv__PolarisWebSchoolsEnabledrelayprovider: false,
      enable_integrity_filters: true,
    } };
}

export function exactRelationshipCount(user, target, username, direction) {
  if (!relationshipKinds.includes(direction)) throw Error('CATALOG_RELATIONSHIP_INVALID_PLAN');
  verifyProfileIdentity(user, target, username);
  const count = user[direction === 'followers' ? 'follower_count' : 'following_count'];
  if (!Number.isSafeInteger(count) || count < 0) throw Error('CATALOG_RELATIONSHIP_COUNT_UNKNOWN');
  return count;
}

export function verifyProfileIdentity(user, target, username) {
  const returnedId = user?.pk ?? user?.id;
  if ((typeof returnedId !== 'string' && !Number.isSafeInteger(returnedId)) || String(returnedId) !== target ||
      typeof user?.username !== 'string' ||
      user.username.toLowerCase() !== username.toLowerCase()) throw Error('CATALOG_RELATIONSHIP_PROFILE_INVALID');
}

export function relationshipMember(user) {
  const profile = { username: user.username };
  if (typeof user.full_name === 'string' && user.full_name.trim()) profile.name = user.full_name;
  if (validMediaUrl(user.profile_pic_url)) {
    profile.avatar = user.profile_pic_url;
    const picture = new URL(profile.avatar).pathname;
    profile.has_avatar = typeof user.has_anonymous_profile_picture === 'boolean'
      ? !user.has_anonymous_profile_picture
      : !/(?:default_profile|anonymous|\/44884218_345707102882519_)/i.test(picture);
  } else if (user.has_anonymous_profile_picture === true) profile.has_avatar = false;
  if (typeof user.is_verified === 'boolean') profile.verified = user.is_verified;
  if (typeof user.is_private === 'boolean') profile.is_private = user.is_private;
  return profile;
}

export function relationshipPage(body) {
  if (body.status !== 'ok' || !Array.isArray(body.users)) throw Error('CATALOG_RELATIONSHIP_INVALID_PAGE');
  const cursor = body.next_max_id ?? '';
  if (typeof cursor !== 'string' && !Number.isSafeInteger(cursor)) throw Error('CATALOG_RELATIONSHIP_INVALID_CURSOR');
  const pagination = {
    hasMore: typeof body.has_more === 'boolean' ? body.has_more : null,
    bigList: typeof body.big_list === 'boolean' ? body.big_list : null,
    followersLimited: body.should_limit_list_of_followers === true,
    followingLimited: body.should_limit_list_of_following === true,
  };
  return {
    items: body.users.map(user => {
      if (!validRelationshipUsername(user?.username)) throw Error('CATALOG_RELATIONSHIP_INVALID_USER');
      return { id: accountId(user.pk_id ?? user.pk ?? user.id), ...relationshipMember(user) };
    }),
    cursor: String(cursor || ''),
    limited: pagination.followersLimited || pagination.followingLimited,
    pagination,
  };
}

const emptyWithoutContinuation = page => !page.items.length && page.pagination?.hasMore !== true;

export async function fetchRelationshipBatch({ plan, target, first, requestList, allowNext, requestCount,
  continueBatch = () => true, waitBetween = async () => {} }) {
  const pages = [];
  const seen = new Set([plan.cursor]);
  let spec = first;
  let retryReason;
  for (let i = 0; i < 3; i++) {
    let page;
    try {
      page = await requestList(spec);
    } catch (error) {
      const reason = error?.message || '';
      if (!pages.length || /SESSION_INVALID|CHECKPOINT_REQUIRED/.test(reason)) throw error;
      retryReason = /^CATALOG_[A-Z0-9_]+$/.test(reason) ? reason : 'CATALOG_RELATIONSHIP_FETCH_ERROR';
      break;
    }
    pages.push(page);
    if (page.limited || !page.cursor || emptyWithoutContinuation(page) || seen.has(page.cursor) ||
        i === 2 || !allowNext || !continueBatch()) break;
    seen.add(page.cursor);
    spec = relationshipRequest({ ...plan, cursor: page.cursor }, target);
    allowNext(spec);
    await waitBetween();
  }
  const last = pages.at(-1);
  const cached = plan.cachedExpected;
  const expected = !plan.cursor || last.limited || !last.cursor || emptyWithoutContinuation(last) ||
    (seen.has(last.cursor) && !retryReason) || !Number.isSafeInteger(cached) || cached < 0
    ? await requestCount() : cached;
  return { ...last, items: pages.flatMap(page => page.items), expected, pages,
    ...(retryReason ? { retryReason } : {}) };
}

const archiveScript = fileURLToPath(new URL('../../shared/relationship_archive.py', import.meta.url));
const ARCHIVE_TIMEOUT_MS = 60000;
const ARCHIVE_KILL_GRACE_MS = 5000;
const ARCHIVE_MAX_STDERR = 2048;

function safeArchiveErrorCode(stderr) {
  if (!stderr) return null;
  const sqliteCode = /\b(SQLITE_[A-Z0-9_]{1,32})\b/.exec(stderr)?.[1];
  if (sqliteCode && /^[A-Z][A-Z0-9_]{1,39}$/.test(sqliteCode)) return sqliteCode;
  const pyErr = /(?:^|\n)(?:[a-zA-Z0-9_]+\.)*([A-Z][A-Za-z0-9]{1,32}Error)(?::|\s|$)/.exec(stderr)?.[1];
  if (pyErr) {
    const code = ('PYTHON_' + pyErr.replace(/([a-z0-9])([A-Z])/g, '$1_$2').toUpperCase()).slice(0, 40);
    if (/^[A-Z][A-Z0-9_]{1,39}$/.test(code)) return code;
  }
  return null;
}

export const validRelationshipUsername = name => typeof name === 'string' && /^[A-Za-z0-9_.]{1,30}$/.test(name);
export function relationshipArchive(data, signal, { timeoutMs = ARCHIVE_TIMEOUT_MS, killGraceMs = ARCHIVE_KILL_GRACE_MS, script = archiveScript } = {}) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(Error('IG_RELATIONSHIP_ARCHIVE_ABORTED'));
    const child = spawn('python3', [script], { stdio: ['pipe', 'pipe', 'pipe'] });
    let stdout = '', stderr = '';
    let settled = false, timedOut = false, aborted = false, outputOverflow = false;
    let killTimer = null;
    const finish = fn => value => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      clearTimeout(killTimer);
      signal?.removeEventListener('abort', onAbort);
      fn(value);
    };
    const done = finish(resolve);
    const fail = finish(reject);
    const terminate = () => {
      if (child.exitCode !== null || child.signalCode !== null) return;
      try { child.kill('SIGTERM'); } catch {}
      if (!killTimer) {
        killTimer = setTimeout(() => {
          try { child.kill('SIGKILL'); } catch {}
        }, killGraceMs);
        killTimer.unref?.();
      }
    };
    const onAbort = () => { aborted = true; terminate(); };
    signal?.addEventListener('abort', onAbort, { once: true });
    const timer = setTimeout(() => { timedOut = true; terminate(); }, timeoutMs);
    timer.unref?.();
    child.stdout.setEncoding('utf8').on('data', chunk => {
      stdout += chunk;
      if (stdout.length > 65536) { outputOverflow = true; terminate(); }
    });
    child.stderr.setEncoding('utf8').on('data', chunk => {
      if (stderr.length < ARCHIVE_MAX_STDERR) stderr += chunk.slice(0, ARCHIVE_MAX_STDERR - stderr.length);
    });
    child.stdin.on('error', () => {});
    child.on('error', () => fail(Error('IG_RELATIONSHIP_ARCHIVE_START_FAILED')));
    child.on('close', code => {
      if (timedOut) return fail(Error('IG_RELATIONSHIP_ARCHIVE_TIMEOUT'));
      if (aborted) return fail(Error('IG_RELATIONSHIP_ARCHIVE_ABORTED'));
      if (outputOverflow) return fail(Error('IG_RELATIONSHIP_ARCHIVE_OUTPUT_TOO_LARGE'));
      if (code !== 0) {
        const error = Error('IG_RELATIONSHIP_ARCHIVE_FAILED');
        const errCode = safeArchiveErrorCode(stderr);
        if (errCode) error.code = errCode;
        return fail(error);
      }
      try { done(stdout.trim() ? JSON.parse(stdout) : undefined); }
      catch { fail(Error('IG_RELATIONSHIP_ARCHIVE_RESPONSE_INVALID')); }
    });
    child.stdin.end(JSON.stringify(data));
  });
}

const DAY_MS = 86400000;
const RETRY_MS = 900000;
const initialScan = now => ({ id: randomUUID().replaceAll('-', ''), startedAt: now, expected: null,
  startExpected: null, rows: {}, profiles: {}, cursor: '', seen: [], pages: 0, rawRows: 0 });

const RECHECK_WINDOW_MS = 90 * 60000;
const ACCEPTED_GAP = 10;
const pageSizes = [50, 200, 12];
const pageSizesByKind = { followers: pageSizes, following: [200, 50, 12] };
export const boundedInt = (value, fallback, min, max) => {
  const number = Number(value);
  return Number.isSafeInteger(number) && number >= min && number <= max ? number : fallback;
};

export function relationshipObservation(kind, scan, now, recheckMaxCount = 3000) {
  const reason = scan.endReason;
  const count = Object.keys(scan.rows).length;
  const exhausted = reason === 'end_of_list' && scan.startExpected === scan.expected &&
    count <= scan.expected && (count > 0 || scan.expected === 0);
  const scanStatus = exhausted ? 'exhausted' : reason === 'platform_limit' ? 'capped' : 'partial';
  const complete = exhausted && count === scan.expected;
  const current = { pages: scan.pages, rawRows: scan.rawRows, unique: count,
    startExpected: scan.startExpected, expected: scan.expected,
    ...(scan.pageSize === undefined ? {} : { pageSize: scan.pageSize }),
    ...(scan.stableFollowingOrder && kind === 'following' ? { order: 'date_followed_latest' } : {}) };
  const diagnostics = { reason, pages: scan.pages, rawRows: scan.rawRows,
    duplicates: scan.rawRows - count, startExpected: scan.startExpected,
    ...(scan.pageSize === undefined ? {} : { pageSize: scan.pageSize }),
    ...(current.order ? { order: current.order } : {}),
    ...(scan.endPage ? { endPage: scan.endPage } : {}) };
  const single = { rows: scan.rows, profiles: scan.profiles ?? {}, complete, scanStatus, diagnostics, recheck: null };
  if (complete || !exhausted || scan.expected > recheckMaxCount || count === 0 ||
      (!scan.recheck && (count < scan.expected * 0.75 || scan.rawRows <= count)) ||
      now - scan.startedAt > RECHECK_WINDOW_MS) return single;

  const previous = scan.recheck;
  if (previous && previous.expected !== scan.expected) return single;
  const rows = { ...previous?.rows, ...scan.rows };
  const unique = Object.keys(rows).length;
  // A union spanning a membership change can exceed the authoritative count.
  // Keep the single scan in that case and do not use a union as a change baseline.
  if (unique > scan.expected) return { ...single, scanStatus: 'partial' };
  const profiles = { ...previous?.profiles };
  for (const [id, profile] of Object.entries(scan.profiles ?? {})) profiles[id] = { ...profiles[id], ...profile };
  const passes = [...(previous?.passes ?? []), current];
  const recheck = unique < scan.expected && (!previous || scan.expected - unique > ACCEPTED_GAP) &&
    passes.length < pageSizesByKind[kind].length
    ? { expected: scan.expected, rows, profiles, passes } : null;
  return {
    rows, profiles, complete: unique === scan.expected, scanStatus, recheck,
    diagnostics: previous ? { reason: 'combined_observations', passes,
      pages: passes.reduce((n, pass) => n + pass.pages, 0),
      rawRows: passes.reduce((n, pass) => n + pass.rawRows, 0),
      duplicatesWithinPasses: passes.reduce((n, pass) => n + pass.rawRows - pass.unique, 0),
      ...(scan.endPage ? { endPage: scan.endPage } : {}) } : diagnostics,
  };
}

export class InstagramRelationships {
  constructor({ target, username, env, root, stateDir, control, log, fetcher = fetchCatalog,
    saver = relationshipArchive, observeOfficialCounts = () => {} }) {
    Object.assign(this, { target, username, env, root, control, log, fetcher, saver, observeOfficialCounts });
    this.recheckMaxCount = boundedInt(env.IG_RELATIONSHIP_RECHECK_MAX_COUNT, 3000, 0, 10000);
    this.recheckDelay = boundedInt(env.IG_RELATIONSHIP_RECHECK_DELAY_MS, 30000, 5000, 300000);
    this.file = path.join(stateDir, 'relationships', 'instagram-' + accountId(target) + '.json');
    this.next = 0;
    this.streams = relationshipKinds.map(kind => ({ kind, due: 0, scan: null }));
    this.loaded = false;
  }

  async restore() {
    this.loaded = true;
    try {
      const state = JSON.parse(await fs.readFile(this.file, 'utf8'));
      if (state.target !== this.target || !Array.isArray(state.streams) ||
          state.streams.length !== 2 || state.streams.some((s, i) =>
            s.kind !== relationshipKinds[i] || !Number.isSafeInteger(s.due) ||
            (s.scan !== null && (!Number.isSafeInteger(s.scan?.startedAt) ||
              !Array.isArray(s.scan.seen) || typeof s.scan.cursor !== 'string' ||
              (s.scan.pageSize !== undefined && !pageSizes.includes(s.scan.pageSize)) ||
              !s.scan.rows || Array.isArray(s.scan.rows))))) {
        throw Error('IG_RELATIONSHIP_INVALID_CHECKPOINT');
      }
      this.streams = state.streams;
      this.next = Math.min(...this.streams.map(s => s.due));
    } catch (error) {
      if (error.code !== 'ENOENT') {
        this.log('IG_RELATIONSHIP_ARCHIVE_FAILED', { reason: 'IG_RELATIONSHIP_INVALID_CHECKPOINT' });
        this.next = Date.now() + RETRY_MS;
        this.loaded = false;
      }
    }
  }

  async checkpoint() {
    await fs.mkdir(path.dirname(this.file), { recursive: true, mode: 0o700 });
    await writeSnapshot(this.file, { target: this.target, streams: this.streams });
  }

  async tick() {
    if (Date.now() < this.next || this.control.signal.aborted) return;
    if (!this.loaded) await this.restore();
    if (Date.now() < this.next || this.control.signal.aborted) return;
    const stream = this.streams.reduce((first, next) => first.due <= next.due ? first : next);
    const { kind } = stream;
    if (!stream.scan || (!stream.scan.endReason && Date.now() - stream.scan.startedAt > DAY_MS * 3)) {
      stream.scan = initialScan(Date.now());
    }
    const scan = stream.scan;
    scan.id ??= randomUUID().replaceAll('-', '');
    scan.profiles ??= {};
    const schedule = delay => {
      stream.due = Date.now() + delay;
      this.next = Math.max(Date.now() + 5000, Math.min(...this.streams.map(item => item.due)));
    };
    const checkpointBestEffort = async () => {
      try { await this.checkpoint(); }
      catch { this.log('IG_RELATIONSHIP_ARCHIVE_FAILED', { reason: 'IG_RELATIONSHIP_CHECKPOINT_WRITE_FAILED' }); }
    };
    if (!scan.endReason) {
      try {
        scan.pageSize ??= pageSizesByKind[kind][scan.recheck?.passes.length ?? 0];
        scan.stableFollowingOrder ??= !scan.cursor && this.env.IG_RELATIONSHIP_FOLLOWING_ORDER_ENABLED === '1';
        const page = await this.fetcher({ kind: 'relationships', direction: kind, cursor: scan.cursor, cachedExpected: scan.expected, batchPages: true,
          pageSize: scan.pageSize, stableFollowingOrder: scan.stableFollowingOrder }, {
          signal: this.control.signal, onChild: this.control.onChild,
          env: { ...this.env, IG_TARGET_USER_ID: this.target, IG_TARGET_USERNAME: this.username },
        });
        if (page.officialCounts) {
          try { await this.observeOfficialCounts(page.officialCounts); }
          catch { this.log('IG_RELATIONSHIP_ARCHIVE_FAILED', { reason: 'IG_RELATIONSHIP_PROFILE_COUNT_WRITE_FAILED' }); }
        }
        scan.expected = page.expected;
        scan.startExpected ??= page.expected;
        const pageBefore = scan.pages;
        for (const item of page.pages ?? [page]) {
          scan.pages++;
          scan.rawRows += item.items.length;
          for (const { id, ...profile } of item.items) {
            scan.rows[id] = profile.username;
            scan.profiles[id] = { ...scan.profiles[id], ...profile, detail_source: 'list' };
          }
          if (item.limited || !item.cursor || emptyWithoutContinuation(item) ||
              item.cursor === scan.cursor || scan.seen.includes(item.cursor)) {
            scan.endReason = item.limited ? 'platform_limit' : item.cursor ? 'cursor_stalled'
              : item.pagination?.hasMore === true ? 'continuation_cursor_missing' : 'end_of_list';
            if (item.pagination) {
              scan.endPage = { ...item.pagination, hasCursor: Boolean(item.cursor), members: item.items.length };
            }
            break;
          }
          scan.seen.push(item.cursor);
          scan.cursor = item.cursor;
        }
        if (!scan.endReason) {
          if (page.retryReason) this.log('IG_RELATIONSHIP_FETCH_FAILED', { kind, reason: page.retryReason });
          schedule(page.retryReason ? RETRY_MS : 5000);
          if (page.retryReason || pageBefore === 0 || Math.floor(pageBefore / 10) < Math.floor(scan.pages / 10)) {
            await checkpointBestEffort();
          }
          return;
        }
      } catch (error) {
        const code = /^CATALOG_[A-Z0-9_]+$/.test(error.message) ? error.message : 'IG_RELATIONSHIP_FETCH_FAILED';
        this.log('IG_RELATIONSHIP_FETCH_FAILED', { kind, reason: code });
        schedule(RETRY_MS);
        await checkpointBestEffort();
        if (/SESSION_INVALID/.test(code)) throw error;
        return;
      }
    }
    scan.observation ??= relationshipObservation(kind, scan, Date.now(), this.recheckMaxCount);
    const { rows, profiles, complete, scanStatus, diagnostics, recheck } = scan.observation;
    try {
      await this.checkpoint();
      const saved = await this.saver({ root: this.root, platform: 'instagram', name: this.username, kind,
        target: this.target, expected: scan.expected, rows, profiles, complete, diagnostics,
        scan_status: scanStatus, observation_id: scan.id,
        ...(diagnostics.reason === 'combined_observations' ? { near_complete_only: true } : {}) }, this.control.signal);
      this.log('IG_RELATIONSHIP_SNAPSHOT', { kind, complete: saved?.complete ?? complete, scanStatus, count: Object.keys(rows).length,
        expected: scan.expected, ...diagnostics });
      stream.scan = recheck ? { ...initialScan(scan.startedAt), recheck } : null;
      schedule(recheck ? this.recheckDelay : DAY_MS);
    } catch {
      this.log('IG_RELATIONSHIP_ARCHIVE_FAILED', { kind });
      schedule(RETRY_MS);
    }
    await checkpointBestEffort();
  }
}
