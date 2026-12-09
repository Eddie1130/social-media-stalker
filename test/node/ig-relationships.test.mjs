import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { relationshipArchive, relationshipPage, relationshipRequest, relationshipProfileRequest, exactRelationshipCount, InstagramRelationships, fetchRelationshipBatch, relationshipObservation } from '../../src/instagram/ig-relationships.mjs';
import { installCatalogGuard, PROFILE_ENRICH_MAX_BATCH } from '../../src/instagram/catalog-api.mjs';
import { classifyEnrichmentFailure, estimateInterruptedAttempts, fetchProfileEnrichmentBatch, InstagramProfileEnrichment, PROFILE_ENRICH_MAX_BATCH as ENRICH_MAX_BATCH, profileEnrichmentDetails, validateEnrichmentPlan } from '../../src/instagram/ig-profile-enrichment.mjs';

test('Instagram uses the server cursor and preserves string account IDs', () => {
  const page = relationshipPage({ status: 'ok', users: [{ pk_id: '90071992547409999', username: 'name' }], next_max_id: 'a+/=' });
  const spec = relationshipRequest({ direction: 'followers', cursor: page.cursor }, '123');
  assert.equal(spec.path, '/api/v1/friendships/123/followers/');
  assert.equal(new URLSearchParams(spec.search).get('max_id'), 'a+/=');
  assert.equal(page.items[0].id, '90071992547409999');
  assert.throws(() => relationshipPage({ status: 'ok', users: [{ pk: 90071992547409999, username: 'name' }] }));
});

test('Instagram reports a limited list even when the server omits a cursor', () => {
  assert.equal(relationshipPage({ status: 'ok', users: [], should_limit_list_of_followers: true }).limited, true);
});

test('Instagram archives profiles directly from the relationship list when fields are present', () => {
  const profile = 'https://example.cdninstagram.com/44884218_345707102882519_avatar.jpg';
  const page = relationshipPage({ status: 'ok', users: [{ pk_id: '12', username: 'alice', full_name: 'Alice',
    profile_pic_url: profile, is_verified: false, is_private: false },
  { pk_id: '13', username: 'bob', profile_pic_url: 'https://example.com/avatar.jpg', is_private: true }] });
  assert.deepEqual(page.items, [{ id: '12', username: 'alice', name: 'Alice', avatar: profile,
    has_avatar: false, verified: false, is_private: false }, { id: '13', username: 'bob', is_private: true }]);
});

test('Instagram records a missing cursor separately when the platform says there are more users', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'ig-rel-pagination-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const saves = [];
  const response = { status: 'ok', users: [{ pk_id: '1', username: 'one' }], has_more: true, big_list: false };
  const watcher = new InstagramRelationships({
    target: '123', username: 'account', env: {}, root: dir, stateDir: dir,
    control: { signal: new AbortController().signal }, log() {}, saver: async row => saves.push(row),
    fetcher: async () => ({ ...relationshipPage(response), expected: 1 }),
  });
  await watcher.tick();
  assert.equal(saves[0].complete, false);
  assert.equal(saves[0].diagnostics.reason, 'continuation_cursor_missing');
  assert.deepEqual(saves[0].diagnostics.endPage, {
    hasMore: true, bigList: false, followersLimited: false, followingLimited: false, hasCursor: false, members: 1,
  });
});

test('Instagram validates the profile API identity and uses the exact count for the requested direction', () => {
  const query = relationshipProfileRequest('123');
  assert.equal(query.path, '/api/graphql');
  assert.equal(query.variables.id, '123');
  const user = { pk: '123', username: 'Account', follower_count: 1234, following_count: 135 };
  assert.equal(exactRelationshipCount(user, '123', 'account', 'followers'), 1234);
  assert.equal(exactRelationshipCount(user, '123', 'account', 'following'), 135);
  assert.throws(() => exactRelationshipCount(user, '456', 'account', 'following'), /PROFILE_INVALID/);
  assert.throws(() => exactRelationshipCount(user, '123', 'other', 'following'), /PROFILE_INVALID/);
  assert.throws(() => exactRelationshipCount({ ...user, following_count: '1.2K' }, '123', 'account', 'following'), /COUNT_UNKNOWN/);
});

test('Instagram restores a saved cursor and writes duplicate and terminal evidence', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'ig-rel-state-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const member = id => ({ id, username: 'member' + id });
  const saves = [];
  const defaults = { target: '123', username: 'account', env: {}, root: dir,
    stateDir: dir, control: { signal: new AbortController().signal }, log() {}, saver: async row => saves.push(row) };
  const initial = new InstagramRelationships({ ...defaults,
    fetcher: async () => ({ items: [member('1')], cursor: 'next', expected: 3, limited: false }),
  });
  await initial.tick();
  const savedState = JSON.parse(await fs.readFile(initial.file, 'utf8'));
  savedState.streams[0].scan.pageSize = 200;
  await fs.writeFile(initial.file, JSON.stringify(savedState));
  const resumed = new InstagramRelationships({ ...defaults, fetcher: async plan => {
    assert.equal(plan.cursor, 'next');
    assert.equal(plan.cachedExpected, 3);
    assert.equal(plan.pageSize, 200);
    return { items: [member('1'), member('2')], cursor: '', expected: 3, limited: false };
  } });
  await resumed.restore();
  resumed.streams[0].due = 0;
  resumed.next = 0;
  await resumed.tick();
  assert.equal(saves.length, 1);
  assert.equal(saves[0].complete, false);
  assert.deepEqual(saves[0].diagnostics, { reason: 'end_of_list', pages: 2, rawRows: 3, duplicates: 1, startExpected: 3, pageSize: 200 });
});

test('Instagram keeps accepted pages and a retry cursor when a later page fails', async () => {
  const plan = { direction: 'followers', cursor: '', cachedExpected: null };
  const first = relationshipRequest(plan, '123');
  const calls = [];
  const result = await fetchRelationshipBatch({
    target: '123', plan, first, allowNext: query => calls.push(query.search),
    requestList: async query => {
      if (query === first) return { items: [{ id: '1', username: 'one' }], cursor: 'next', limited: false };
      throw Error('CATALOG_HTTP_429');
    },
    requestCount: async () => 4,
  });
  assert.equal(calls.length, 1);
  assert.equal(result.pages.length, 1);
  assert.equal(result.cursor, 'next');
  assert.equal(result.expected, 4);
  assert.equal(result.retryReason, 'CATALOG_HTTP_429');
});

test('Instagram continues through a duplicate or empty page with a fresh continuation cursor', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'ig-rel-empty-page-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const saves = [];
  const one = { pk_id: '1', username: 'one' };
  const two = { pk_id: '2', username: 'two' };
  const responses = new Map([
    ['', { users: [one], next_max_id: 'second' }],
    ['second', { users: [one], next_max_id: 'empty' }],
    ['empty', { users: [], has_more: true, next_max_id: 'last' }],
    ['last', { users: [two], has_more: false }],
  ]);
  const watcher = new InstagramRelationships({
    target: '123', username: 'account', env: {}, root: dir, stateDir: dir,
    control: { signal: new AbortController().signal }, log() {}, saver: async row => saves.push(row),
    fetcher: plan => fetchRelationshipBatch({
      target: '123', plan, first: relationshipRequest(plan, '123'), allowNext() {},
      requestCount: async () => 2,
      requestList: async spec => {
        const cursor = new URLSearchParams(spec.search).get('max_id') ?? '';
        return relationshipPage({ status: 'ok', ...responses.get(cursor) });
      },
    }),
  });
  await watcher.tick();
  assert.equal(saves.length, 0);
  assert.equal(watcher.streams[0].scan.cursor, 'last');
  watcher.streams[0].due = 0;
  watcher.next = 0;
  await watcher.tick();
  assert.equal(saves[0].complete, true);
  assert.deepEqual(saves[0].rows, { 1: 'one', 2: 'two' });
  assert.equal(saves[0].diagnostics.duplicates, 1);
  assert.equal(saves[0].diagnostics.endPage.hasMore, false);
});

test('Instagram supplements exhausted lists in either direction and refuses oversized unions', () => {
  const members = (start, end) => Object.fromEntries(Array.from({ length: end-start+1 },
    (_, i) => [String(start+i), 'member'+(start+i)]));
  const initial = { startedAt: 10, pages: 4, rawRows: 100, endReason: 'end_of_list',
    startExpected: 100, expected: 100, rows: members(1, 80) };
  const first = relationshipObservation('following', initial, 30);
  assert.equal(first.recheck.passes.length, 1);
  assert.equal(first.scanStatus, 'exhausted');

  const second = relationshipObservation('followers',
    { ...initial, rows: members(21, 100), recheck: first.recheck }, 40);
  assert.equal(Object.keys(second.rows).length, 100);
  assert.equal(second.complete, true);
  assert.equal(second.scanStatus, 'exhausted');
  assert.equal(second.recheck, null);
  assert.equal(second.diagnostics.reason, 'combined_observations');

  const changed = relationshipObservation('followers',
    { ...initial, rows: members(21, 100), expected: 101, startExpected: 101, recheck: first.recheck }, 40);
  assert.equal(Object.keys(changed.rows).length, 80);
  assert.equal(changed.recheck, null);

  const oversized = relationshipObservation('followers', { ...initial, rows: members(41, 120), recheck: first.recheck }, 40);
  assert.equal(Object.keys(oversized.rows).length, 80);
  assert.equal(oversized.scanStatus, 'partial');
  assert.equal(oversized.recheck, null);
  const empty = relationshipObservation('followers', { ...initial, rows: {}, expected: 1, startExpected: 1 }, 40);
  assert.equal(empty.scanStatus, 'partial');
  assert.equal(relationshipObservation('followers', initial, 30, 99).recheck, null);
  assert.equal(new URLSearchParams(relationshipRequest({ direction: 'following', cursor: '', stableFollowingOrder: true }, '123').search)
    .get('order'), 'date_followed_latest');
});

test('Instagram keeps the finished observation ID and member fields through a failed snapshot commit and restart', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'ig-rel-id-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const saves = [];
  const defaults = { target: '123', username: 'account', env: {}, root: dir, stateDir: dir, log() {},
    control: { signal: new AbortController().signal },
    saver: async row => { saves.push(row); if (saves.length === 1) throw Error('COMMIT_FAILED'); } };
  const first = new InstagramRelationships({ ...defaults, fetcher: async () => ({ cursor: '', expected: 1,
    items: [{ id: '12', username: 'alice', verified: false, is_private: false }] }) });
  await first.tick();
  const resumed = new InstagramRelationships({ ...defaults, fetcher: async () => assert.fail('finished scan must not refetch') });
  await resumed.restore();
  resumed.streams[0].due = 0;
  resumed.streams[1].due = 1;
  resumed.next = 0;
  await resumed.tick();
  assert.equal(saves.length, 2);
  assert.match(saves[0].observation_id, /^[a-f0-9]{32}$/);
  assert.deepEqual(saves[0], saves[1]);
  assert.deepEqual(saves[1].profiles['12'], { username: 'alice', verified: false, is_private: false, detail_source: 'list' });
});

const candidate = id => ({ id, username: `member${id}`, is_private: false });
const publicProfile = id => ({ pk: id, username: `member${id}`, biography: '', is_private: false,
  follower_count: 0, following_count: 0, media_count: 0, is_verified: false });

test('Instagram permits only requested public-profile reads and rejects replay and writes', async () => {
  let handle;
  const now = 1200000000000;
  const plan = { candidates: [candidate('1'), candidate('2')], deadline: now + 50000, delayMs: 8000, structureErrors: 0 };
  const [first, second] = validateEnrichmentPlan(plan, now);
  assert.throws(() => validateEnrichmentPlan({ ...plan, candidates: [{ ...candidate('1'), is_private: true }] }, now));
  const context = { route: async (_glob, fn) => { handle = fn; } };
  const stats = await installCatalogGuard(context, first, { profileQueries: [second] });
  const request = async (query, resource = 'fetch') => {
    let allowed = false;
    const { path, method, doc, friendly, variables } = query;
    const body = new URLSearchParams({ doc_id: doc, fb_api_req_friendly_name: friendly, variables: JSON.stringify(variables) });
    await handle({ request: () => ({ url: () => 'https://www.instagram.com' + path, method: () => method,
      postData: () => String(body), resourceType: () => resource, isNavigationRequest: () => resource === 'document' }),
    abort: async () => {}, continue: async () => { allowed = true; } });
    return allowed;
  };
  assert.equal(await request(first), true);
  assert.equal(await request(first), false);
  assert.equal(await request(relationshipProfileRequest('3')), false);
  assert.equal(await request(second), true);
  assert.equal(await request({ ...first, method: 'POST', path: '/api/v1/friendships/create/1/' }), false);
  assert.equal(await request({ ...first, method: 'POST', path: '/ajax/qm/' }), false);
  assert.equal(stats.blockedWrite, 4);
  assert.equal(await request({ method: 'GET', path: '/challenge/' }, 'document'), false);
  assert.equal(stats.sessionRedirect, 'CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED');
  assert.equal(stats.allowedQuery, 2);
});

test('Instagram enrichment keeps explicit zero counts, confirms visibility, and stops at a session error', async () => {
  const now = 1200000000000;
  const details = profileEnrichmentDetails(publicProfile('1'), candidate('1'), now);
  assert.deepEqual(details, { username: 'member1', bio: '', has_bio: false, followers: 0, following: 0, posts: 0,
    verified: false, is_private: false, detail_source: 'enrich', detail_updated_at: now / 1000 });
  assert.deepEqual(profileEnrichmentDetails({ ...publicProfile('1'), is_private: true }, candidate('1')), { is_private: true });
  for (const reason of ['CATALOG_HTTP_429', 'CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED', 'CATALOG_SESSION_INVALID']) {
    const plan = { candidates: ['1', '2', '3'].map(candidate), deadline: now + 100000, delayMs: 8000, structureErrors: 0 };
    const queries = validateEnrichmentPlan(plan, now);
    let time = now;
    const attempted = [];
    const result = await fetchProfileEnrichmentBatch({ plan, queries, now: () => time, random: () => 0.5,
      wait: async delay => { time += delay; }, requestProfile: async query => {
        const id = query.variables.id;
        attempted.push(id);
        if (id === '2') throw Error(reason);
        return publicProfile(id);
      } });
    assert.deepEqual(attempted, ['1', '2']);
    assert.deepEqual(result.attempted, attempted);
    assert.equal(result.tripReason, reason);
    assert.equal(result.avgDelayMs, 8000);
  }
});

test('Instagram enrichment carries structural failures across batches and stops on the third', async () => {
  const now = 1200000000000;
  const plan = { candidates: ['1', '2'].map(candidate), deadline: now + 50000, delayMs: 8000, structureErrors: 2 };
  const queries = validateEnrichmentPlan(plan, now);
  const result = await fetchProfileEnrichmentBatch({ plan, queries, now: () => now, requestProfile: async () => ({ unexpected: true }) });
  assert.deepEqual(result.attempted, ['1']);
  assert.equal(result.structureErrors, 3);
  assert.equal(result.tripReason, 'CATALOG_PROFILE_ENRICH_STRUCTURE_ERRORS');
});

test('Instagram enrichment leaves foreground work alone and persists a privacy-safe cooldown across restart', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'ig-profile-budget-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const now = 1780000000000;
  const log = [];
  let reads = 0;
  let allowBackground = false;
  const options = { root: dir, stateDir: dir, env: {}, control: { signal: new AbortController().signal },
    now: () => now, pressure: () => ({ allowHistoricalDiscovery: allowBackground }),
    log: (event, data) => log.push([event, data]), archive: async payload => {
      assert.equal(payload.operation, 'enrichment_candidates');
      reads++;
      return [{ ...candidate('9'), is_private: true }, candidate('2'), candidate('2'), candidate('1')];
    }, fetcher: async plan => {
      assert.deepEqual(plan.candidates, [candidate('2'), candidate('1')]);
      return { profiles: {}, attempted: ['2'], tripReason: 'CATALOG_HTTP_429', structureErrors: 0, avgDelayMs: 0 };
    } };
  const runner = new InstagramProfileEnrichment(options);
  await runner.tick({ names: ['account'], until: now + 100000 });
  assert.equal(reads, 0);
  allowBackground = true;
  await runner.tick({ names: ['account'], until: now + 10000 });
  await runner.tick({ names: ['account'], until: now + 100000, yieldToManual: () => true });
  assert.equal(reads, 0);
  await runner.tick({ names: ['account'], until: now + 100000 });
  assert.equal(reads, 1);
  const state = JSON.parse(await fs.readFile(runner.file, 'utf8'));
  assert.equal(state.attemptedToday, 1);
  assert.equal(state.cooldownUntil, now + 360 * 60000);
  await new InstagramProfileEnrichment(options).tick({ names: ['account'], until: now + 100000 });
  assert.equal(reads, 1);
  assert.deepEqual(log, [['IG_PROFILE_ENRICHMENT', { enrichedToday: 0, attemptedInSession: 1,
    avgDelayMs: 0, tripReason: 'CATALOG_HTTP_429' }]]);
});

test('Instagram enrichment classifies fetch, validation, state, and SQLite errors with redacted diagnostics', async t => {
  const now = 1780000000000;
  const makeRunner = async (overrides = {}) => {
    const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'ig-profile-diag-'));
    t.after(() => fs.rm(dir, { recursive: true, force: true }));
    const log = [];
    const runner = new InstagramProfileEnrichment({
      root: dir, stateDir: dir, env: {}, control: { signal: new AbortController().signal },
      now: () => now, pressure: () => ({ allowHistoricalDiscovery: true }),
      log: (event, data) => log.push([event, data]),
      archive: async payload => payload.operation === 'enrichment_candidates' ? [candidate('1')] : { updated: 1 },
      fetcher: async () => ({ profiles: { 1: profileEnrichmentDetails(publicProfile('1'), candidate('1'), now) },
        attempted: ['1'], tripReason: null, structureErrors: 0, avgDelayMs: 0 }),
      ...overrides,
    });
    return { dir, log, runner };
  };

  // 1. Fetch failure with safe catalog code
  {
    const { log, runner } = await makeRunner({ fetcher: async () => { throw Error('CATALOG_BOOTSTRAP_BROWSER_OR_NETWORK_ERROR'); } });
    await runner.tick({ names: ['account'], until: now + 100000 });
    assert.deepEqual(log, [['IG_PROFILE_ENRICHMENT_FAILED', {
      stage: 'fetch', reason: 'CATALOG_BOOTSTRAP_BROWSER_OR_NETWORK_ERROR', candidateCount: 1,
    }]]);
  }

  // 2. Fetch failure with sensitive free-form text must be redacted
  {
    const { log, runner } = await makeRunner({
      fetcher: async () => { throw Object.assign(Error('failed for @alice at /secret/path https://cdn.example/sig=1'), { code: 'ECONNRESET' }); },
    });
    await runner.tick({ names: ['account'], until: now + 100000 });
    assert.deepEqual(log, [['IG_PROFILE_ENRICHMENT_FAILED', {
      stage: 'fetch', reason: 'IG_PROFILE_ENRICH_FETCH_ERROR', code: 'ECONNRESET', candidateCount: 1,
    }]]);
    assert.equal(JSON.stringify(log).includes('alice'), false);
    assert.equal(JSON.stringify(log).includes('/secret/path'), false);
  }

  // 3. Response validation failure
  {
    const { log, runner } = await makeRunner({ fetcher: async () => ({ unexpected: true }) });
    await runner.tick({ names: ['account'], until: now + 100000 });
    assert.deepEqual(log, [['IG_PROFILE_ENRICHMENT_FAILED', {
      stage: 'validate', reason: 'IG_PROFILE_ENRICH_RESPONSE_INVALID', candidateCount: 1,
    }]]);
  }

  // 4. State restore failure (corrupt JSON)
  {
    const { dir, log, runner } = await makeRunner();
    await fs.mkdir(path.join(dir, 'relationships'), { recursive: true });
    await fs.writeFile(runner.file, '{broken-json');
    await runner.tick({ names: ['account'], until: now + 100000 });
    assert.deepEqual(log, [['IG_PROFILE_ENRICHMENT_FAILED', {
      stage: 'state_restore', reason: 'IG_PROFILE_ENRICH_STATE_READ_ERROR', errorType: 'SyntaxError',
    }]]);
  }

  // 5. State save failure
  {
    const { log, runner } = await makeRunner();
    runner.checkpoint = async () => { throw Object.assign(Error('disk full at /data/watch'), { code: 'ENOSPC' }); };
    await runner.tick({ names: ['account'], until: now + 100000 });
    assert.deepEqual(log, [['IG_PROFILE_ENRICHMENT_FAILED', {
      stage: 'state_save', reason: 'IG_PROFILE_ENRICH_STATE_WRITE_ERROR', code: 'ENOSPC', candidateCount: 1,
    }]]);
  }

  // 6. SQLite candidates read failure
  {
    const { log, runner } = await makeRunner({
      archive: async () => { throw Error('IG_RELATIONSHIP_ARCHIVE_FAILED'); },
    });
    await runner.tick({ names: ['account'], until: now + 100000 });
    assert.deepEqual(log, [['IG_PROFILE_ENRICHMENT_FAILED', {
      stage: 'archive_read', reason: 'IG_RELATIONSHIP_ARCHIVE_FAILED',
    }]]);
  }

  // 7. SQLite profile write incomplete
  {
    const { log, runner } = await makeRunner({
      archive: async payload => payload.operation === 'enrichment_candidates' ? [candidate('1')] : { updated: 0 },
    });
    await runner.tick({ names: ['account'], until: now + 100000 });
    assert.deepEqual(log, [
      ['IG_PROFILE_ENRICHMENT', { enrichedToday: 0, attemptedInSession: 1, avgDelayMs: 0, tripReason: null }],
      ['IG_PROFILE_ENRICHMENT_FAILED', {
        stage: 'archive_write', reason: 'IG_PROFILE_ENRICH_ARCHIVE_INCOMPLETE',
        candidateCount: 1, attemptedInSession: 1, profileCount: 1, updatedCount: 0,
      }],
    ]);
  }

  // 8. Direct helper sanitizes unknown stage and arbitrary codes
  assert.deepEqual(classifyEnrichmentFailure('bogus', { message: 'token=xyz', code: 'bad code', name: 'CustomError' }, { candidateCount: -1 }), {
    stage: 'unknown', reason: 'IG_PROFILE_ENRICH_UNEXPECTED_ERROR',
  });
});

test('Instagram enrichment supports high daily limits and refunds unused budget on yield', async t => {
  assert.equal(estimateInterruptedAttempts(0, 2000, 10), 0);
  assert.equal(estimateInterruptedAttempts(4000, 2000, 10), 3);
  assert.equal(estimateInterruptedAttempts(60000, 2000, 10), 10);

  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'ig-profile-yield-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  let clock = 1780000000000;
  let manualDue = false;
  const list = Array.from({ length: 10 }, (_, i) => candidate(String(i + 1)));

  // 1. Pre-launch yield refunds entire reserved batch
  const preYield = new InstagramProfileEnrichment({
    root: dir, stateDir: dir,
    env: { IG_PROFILE_ENRICH_DAILY_LIMIT: '40000', IG_PROFILE_ENRICH_DELAY_MS: '2000', IG_PROFILE_ENRICH_BATCH_SIZE: '50' },
    control: { signal: new AbortController().signal },
    now: () => clock, pressure: () => ({ allowHistoricalDiscovery: true }),
    log: () => {},
    archive: async () => list,
    fetcher: async () => { throw Error('SHOULD_NOT_LAUNCH'); },
  });
  assert.equal(preYield.dailyLimit, 40000);
  assert.equal(preYield.delay, 2000);
  assert.equal(preYield.batchSize, 50);
  const origCheckpoint = preYield.checkpoint.bind(preYield);
  preYield.checkpoint = async state => {
    await origCheckpoint(state);
    manualDue = true;
  };
  await preYield.tick({ names: ['account'], until: clock + 100000, yieldToManual: () => manualDue });
  let saved = JSON.parse(await fs.readFile(preYield.file, 'utf8'));
  assert.equal(saved.attemptedToday, 0);

  // 2. Mid-fetch abort refunds unelapsed slots using conservative lower-bound delay
  manualDue = false;
  const midYield = new InstagramProfileEnrichment({
    root: dir, stateDir: dir,
    env: { IG_PROFILE_ENRICH_DAILY_LIMIT: '40000', IG_PROFILE_ENRICH_DELAY_MS: '2000' },
    control: { signal: new AbortController().signal },
    now: () => clock, pressure: () => ({ allowHistoricalDiscovery: true }),
    log: () => {},
    archive: async () => list,
    fetcher: async (_plan, { signal }) => new Promise((_resolve, reject) => {
      clock += 4000;
      manualDue = true;
      signal.addEventListener('abort', () => reject(Error('ABORTED')), { once: true });
    }),
  });
  await midYield.tick({ names: ['account'], until: clock + 100000, yieldToManual: () => manualDue });
  saved = JSON.parse(await fs.readFile(midYield.file, 'utf8'));
  assert.equal(saved.attemptedToday, 3);
});

test('profile enrichment shares PROFILE_ENRICH_MAX_BATCH and propagates IG_PROFILE_DOC_ID through guard', async () => {
  assert.equal(ENRICH_MAX_BATCH, PROFILE_ENRICH_MAX_BATCH);
  assert.equal(PROFILE_ENRICH_MAX_BATCH, 50);
  const now = 1200000000000;
  const customDoc = '99887766554433221';
  const candidates = Array.from({ length: PROFILE_ENRICH_MAX_BATCH }, (_, i) => candidate(String(i + 1)));
  const queries = validateEnrichmentPlan({ candidates, deadline: now + 50000, delayMs: 8000, structureErrors: 0 }, now, customDoc);
  assert.equal(queries.length, PROFILE_ENRICH_MAX_BATCH);
  assert.equal(queries[0].doc, customDoc);
  assert.equal(relationshipProfileRequest('123', customDoc).doc, customDoc);
  assert.throws(() => relationshipProfileRequest('123', 'not-a-doc'), /^Error: CATALOG_INVALID_DOC_ID$/);

  const context = { route: async () => {} };
  await installCatalogGuard(context, queries[0], { profileQueries: queries.slice(1), profileDoc: customDoc });
  await assert.rejects(
    () => installCatalogGuard(context, queries[0], { profileQueries: queries.slice(1) }),
    /^Error: CATALOG_PROFILE_ENRICH_GUARD_REJECTED$/,
  );
  await assert.rejects(
    () => installCatalogGuard(context, queries[0], { profileQueries: [...queries.slice(1), relationshipProfileRequest('999', customDoc)], profileDoc: customDoc }),
    /^Error: CATALOG_PROFILE_ENRICH_GUARD_REJECTED$/,
  );
});

test('relationshipArchive enforces timeout with SIGTERM->SIGKILL and captures safe error codes without leaking stderr', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'ig-rel-archive-proc-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));

  const hangScript = path.join(dir, 'hang.py');
  await fs.writeFile(hangScript, 'import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(30)\n');
  await assert.rejects(
    relationshipArchive({ op: 'hang' }, undefined, { script: hangScript, timeoutMs: 120, killGraceMs: 80 }),
    /^Error: IG_RELATIONSHIP_ARCHIVE_TIMEOUT$/,
  );

  const failScript = path.join(dir, 'fail.py');
  await fs.writeFile(failScript, 'import sys\nsys.stderr.write("Traceback:\\n  File /secret/user/path.py\\nsqlite3.OperationalError: database is locked for @alice\\n")\nsys.exit(1)\n');
  await assert.rejects(
    relationshipArchive({ op: 'fail' }, undefined, { script: failScript, timeoutMs: 5000 }),
    err => {
      assert.equal(err.message, 'IG_RELATIONSHIP_ARCHIVE_FAILED');
      assert.equal(err.code, 'PYTHON_OPERATIONAL_ERROR');
      assert.equal(err.message.includes('alice'), false);
      assert.equal(err.message.includes('/secret/'), false);
      return true;
    },
  );
});
