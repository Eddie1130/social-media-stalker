import { spawn } from 'node:child_process';
import fs from 'node:fs/promises';
import path from 'node:path';
import { writeSnapshot } from '../shared/atomic-state-store.mjs';
import { fileURLToPath } from 'node:url';
import { fetchCatalog } from './catalog-watch.mjs';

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
  const count = plan.direction === 'following' ? 200 : (plan.pageSize ?? 50);
  if (![12, 50, 200].includes(count)) throw Error('CATALOG_RELATIONSHIP_INVALID_PLAN');
  const params = new URLSearchParams({ count: String(count) });
  if (plan.direction === 'followers') params.set('search_surface', 'follow_list_page');
  if (plan.cursor) params.set('max_id', plan.cursor);
  return {
    method: 'GET', path: `/api/v1/friendships/${target}/${plan.direction}/`,
    search: '?' + params, app: '936619743392459',
  };
}

export function relationshipProfileRequest(target) {
  return { method: 'POST', path: '/api/graphql', app: '936619743392459',
    doc: '27937681195819736', friendly: 'PolarisProfilePageContentQuery', variables: {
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
  if (String(user?.pk ?? user?.id ?? '') !== target || user?.username?.toLowerCase() !== username.toLowerCase()) {
    throw Error('CATALOG_RELATIONSHIP_PROFILE_INVALID');
  }
  const count = user[direction === 'followers' ? 'follower_count' : 'following_count'];
  if (!Number.isSafeInteger(count) || count < 0) throw Error('CATALOG_RELATIONSHIP_COUNT_UNKNOWN');
  return count;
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
      if (typeof user.username !== 'string' || !user.username) throw Error('CATALOG_RELATIONSHIP_INVALID_USER');
      return { id: accountId(user.pk_id ?? user.pk ?? user.id), username: user.username };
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
function saveScan(data, signal) {
  return new Promise((resolve, reject) => {
    const child = spawn('python3', [archiveScript], { stdio: ['pipe', 'ignore', 'ignore'], signal });
    child.stdin.on('error', reject);
    child.on('error', reject);
    child.on('close', code => code === 0 ? resolve() : reject(Error('IG_RELATIONSHIP_ARCHIVE_FAILED')));
    child.stdin.end(JSON.stringify(data));
  });
}

const DAY_MS = 86400000;
const RETRY_MS = 900000;
const initialScan = now => ({ startedAt: now, expected: null, startExpected: null, rows: {},
  cursor: '', seen: [], pages: 0, rawRows: 0 });

const RECHECK_MAX_COUNT = 1000;
const RECHECK_WINDOW_MS = 90 * 60000;
const ACCEPTED_GAP = 10;
const pageSizes = [50, 200, 12];

export function relationshipObservation(kind, scan, now) {
  const reason = scan.endReason;
  const count = Object.keys(scan.rows).length;
  const complete = reason === 'end_of_list' && count === scan.expected;
  const current = { pages: scan.pages, rawRows: scan.rawRows, unique: count,
    startExpected: scan.startExpected, expected: scan.expected };
  const diagnostics = { reason, pages: scan.pages, rawRows: scan.rawRows,
    duplicates: scan.rawRows - count, startExpected: scan.startExpected,
    ...(scan.pageSize === undefined ? {} : { pageSize: scan.pageSize }),
    ...(scan.endPage ? { endPage: scan.endPage } : {}) };
  const single = { rows: scan.rows, complete, diagnostics, recheck: null };
  if (complete || kind !== 'followers' || reason !== 'end_of_list' ||
      scan.expected > RECHECK_MAX_COUNT || !count || (!scan.recheck && count < scan.expected * 0.75) ||
      scan.startExpected !== scan.expected || now - scan.startedAt > RECHECK_WINDOW_MS) return single;

  const previous = scan.recheck;
  if (previous && previous.expected !== scan.expected) return single;
  const rows = { ...previous?.rows, ...scan.rows };
  const unique = Object.keys(rows).length;
  // A union spanning a membership change can exceed the authoritative count.
  // Keep the single scan in that case and do not use a union as a change baseline.
  if (unique > scan.expected) return single;
  const passes = [...(previous?.passes ?? []), current];
  const recheck = scan.expected - unique > ACCEPTED_GAP && passes.length < pageSizes.length
    ? { expected: scan.expected, rows, passes } : null;
  return {
    rows, complete: false, recheck,
    diagnostics: previous ? { reason: 'combined_observations', passes,
      pages: passes.reduce((n, pass) => n + pass.pages, 0),
      rawRows: passes.reduce((n, pass) => n + pass.rawRows, 0),
      duplicatesWithinPasses: passes.reduce((n, pass) => n + pass.rawRows - pass.unique, 0),
      ...(scan.endPage ? { endPage: scan.endPage } : {}) } : diagnostics,
  };
}

export class InstagramRelationships {
  constructor({ target, username, env, root, stateDir, control, log, fetcher = fetchCatalog, saver = saveScan }) {
    Object.assign(this, { target, username, env, root, control, log, fetcher, saver });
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
    try {
      await fs.mkdir(path.dirname(this.file), { recursive: true, mode: 0o700 });
      await writeSnapshot(this.file, { target: this.target, streams: this.streams });
    } catch {
      this.log('IG_RELATIONSHIP_ARCHIVE_FAILED', { reason: 'IG_RELATIONSHIP_CHECKPOINT_WRITE_FAILED' });
    }
  }

  async tick() {
    if (Date.now() < this.next || this.control.signal.aborted) return;
    if (!this.loaded) await this.restore();
    if (Date.now() < this.next || this.control.signal.aborted) return;
    const stream = this.streams.reduce((first, next) => first.due <= next.due ? first : next);
    const { kind } = stream;
    if (!stream.scan || Date.now() - stream.scan.startedAt > DAY_MS * 3) stream.scan = initialScan(Date.now());
    const scan = stream.scan;
    const schedule = delay => {
      stream.due = Date.now() + delay;
      this.next = Math.max(Date.now() + 5000, Math.min(...this.streams.map(item => item.due)));
    };
    if (!scan.endReason) {
      try {
        const page = await this.fetcher({ kind: 'relationships', direction: kind, cursor: scan.cursor, cachedExpected: scan.expected, batchPages: true,
          pageSize: scan.pageSize ?? pageSizes[scan.recheck?.passes.length ?? 0] }, {
          signal: this.control.signal, onChild: this.control.onChild,
          env: { ...this.env, IG_TARGET_USER_ID: this.target, IG_TARGET_USERNAME: this.username },
        });
        scan.expected = page.expected;
        scan.startExpected ??= page.expected;
        const pageBefore = scan.pages;
        for (const item of page.pages ?? [page]) {
          scan.pages++;
          scan.rawRows += item.items.length;
          for (const row of item.items) scan.rows[row.id] = row.username;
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
            await this.checkpoint();
          }
          return;
        }
      } catch (error) {
        const code = /^CATALOG_[A-Z0-9_]+$/.test(error.message) ? error.message : 'IG_RELATIONSHIP_FETCH_FAILED';
        this.log('IG_RELATIONSHIP_FETCH_FAILED', { kind, reason: code });
        schedule(RETRY_MS);
        await this.checkpoint();
        if (/SESSION_INVALID/.test(code)) throw error;
        return;
      }
    }
    const observation = relationshipObservation(kind, scan, Date.now());
    const { rows, complete, diagnostics, recheck } = observation;
    try {
      await this.saver({ root: this.root, platform: 'instagram', name: this.username, kind,
        target: this.target, expected: scan.expected, rows, complete, diagnostics }, this.control.signal);
      this.log('IG_RELATIONSHIP_SNAPSHOT', { kind, complete, count: Object.keys(rows).length,
        expected: scan.expected, ...diagnostics });
      stream.scan = recheck ? { ...initialScan(scan.startedAt), recheck } : null;
      schedule(recheck ? 5000 : DAY_MS);
    } catch {
      this.log('IG_RELATIONSHIP_ARCHIVE_FAILED', { kind });
      schedule(RETRY_MS);
    }
    await this.checkpoint();
  }
}
