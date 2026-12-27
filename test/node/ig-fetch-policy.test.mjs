import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import test from 'node:test';
import { fetchMode, launchFallbackContext, readTestSession, runFetchPolicy } from '../../src/instagram/fetch-policy.mjs';
import { fetchCatalog } from '../../src/instagram/catalog-watch.mjs';
import { checkTrialResponse } from '../../src/instagram/catalog-http.mjs';
import { main } from '../../src/instagram/watch-media.mjs';

const target = { IG_HTTP_TEST_TARGET_ID: '12', IG_TARGET_USER_ID: '12', IG_TARGET_USERNAME: 'alice' };
const session = { sessionid: 'fixture%3A1', csrftoken: 'fixture-csrf', lsd: 'fixture-lsd', fbDtsg: 'fixture-token' };

function fixture(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ig-policy-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'session.json');
  fs.writeFileSync(file, JSON.stringify(session), { mode: 0o600 });
  return { dir, file, env: {
    ...target, IG_HTTP_SESSION_FILE: file, IG_POSTS_FETCH_MODE: 'auto', IG_HTTP_ALLOW_FALLBACK: '1',
  } };
}

test('trial modes require an explicit target and leave other kinds and accounts unchanged', () => {
  assert.equal(fetchMode('posts', {}), 'browser');
  const env = { ...target, IG_POSTS_FETCH_MODE: 'http', IG_HIGHLIGHT_FETCH_MODE: 'auto' };
  assert.equal(fetchMode('posts', env), 'http');
  assert.equal(fetchMode('highlight', env), 'auto');
  assert.equal(fetchMode('tray', env), 'auto');
  assert.equal(fetchMode('story', env), 'browser');
  assert.equal(fetchMode('relationships', env), 'browser');
  assert.equal(fetchMode('posts', { ...env, IG_TARGET_USER_ID: '13' }), 'browser');
  assert.throws(() => fetchMode('posts', { IG_POSTS_FETCH_MODE: 'http' }), /INVALID_TEST_TARGET/);
  assert.throws(() => fetchMode('posts', { ...env, IG_POSTS_FETCH_MODE: 'fallback' }), /MODE_INVALID/);
});

test('test credentials are narrowly scoped, private, bounded and fail closed', t => {
  const { dir, file, env } = fixture(t);
  assert.deepEqual(readTestSession(env), session);
  assert.throws(() => readTestSession({ ...env, IG_TARGET_USER_ID: '13' }), /INVALID_TEST_TARGET/);
  const link = path.join(dir, 'link');
  fs.symlinkSync(file, link);
  assert.throws(() => readTestSession({ ...env, IG_HTTP_SESSION_FILE: link }), /SESSION_INVALID/);
  fs.chmodSync(file, 0o640);
  assert.throws(() => readTestSession(env), /SESSION_INVALID/);
  fs.chmodSync(file, 0o600);
  for (const body of ['fixture-secret', 'x'.repeat(65537), '{}',
    JSON.stringify({ ...session, csrftoken: 'x;new=1' })]) {
    fs.writeFileSync(file, body);
    assert.throws(() => readTestSession(env), /^Error: CATALOG_HTTP_SESSION_INVALID$/);
  }
  fs.unlinkSync(file);
  assert.throws(() => readTestSession(env), /^Error: CATALOG_HTTP_SESSION_UNAVAILABLE$/);
});

test('no retry after an attempted query, challenge, missing credentials, cancellation or ambiguous failure', async t => {
  const { env } = fixture(t);
  for (const reason of ['CATALOG_HTTP_429', 'CATALOG_HTTP_TIMEOUT',
    'CATALOG_POSTS_SCHEMA_ERROR', 'CATALOG_HTTP_REDIRECT_REJECTED', 'CATALOG_HTTP_SESSION_UNAVAILABLE']) {
    let calls = 0;
    await assert.rejects(runFetchPolicy({
      kind: 'posts', env, report() {}, run() { calls++; throw Error(reason); },
    }), { message: reason });
    assert.equal(calls, 1);
  }
  for (const change of [{ IG_HTTP_ALLOW_FALLBACK: '0' }, { IG_POSTS_FETCH_MODE: 'http' }]) {
    let calls = 0;
    await assert.rejects(runFetchPolicy({
      kind: 'posts', env: { ...env, ...change }, report() {}, run() { calls++; throw Error('CATALOG_HTTP_DNS_ERROR'); },
    }), /DNS_ERROR/);
    assert.equal(calls, 1);
  }
  await assert.rejects(runFetchPolicy({
    kind: 'posts', env, report() {}, signal: AbortSignal.abort(), run: () => assert.fail('cancelled'),
  }), { name: 'AbortError' });
});

test('only pre-send DNS errors allow one temporary browser, with shared cooldown and stable identity', async t => {
  const { env, file } = fixture(t);
  const calls = [], reports = [];
  let clock = 1000;
  const options = {
    kind: 'posts', env, now: () => clock, report: row => reports.push(row),
    run: child => { calls.push(child); throw Error('CATALOG_HTTP_DNS_ERROR'); },
  };
  await assert.rejects(runFetchPolicy(options), /DNS_ERROR/);
  assert.equal(calls.length, 2);
  assert.equal(fetchMode('posts', calls[1]), 'fallback');
  assert.equal(reports[0].fallback, true);
  assert.doesNotMatch(JSON.stringify(reports), /fixture|alice|session.json/);
  let cookies;
  const chromium = { async launchPersistentContext(dir, options) {
    assert.equal(dir, '');
    assert.equal(options.serviceWorkers, 'block');
    return { addCookies: async values => { cookies = values; } };
  } };
  await launchFallbackContext(chromium, {}, calls[1]);
  assert.deepEqual(cookies.map(c => c.value), [session.sessionid, session.csrftoken]);
  assert.ok(cookies.every(c => c.url === 'https://www.instagram.com/' && c.secure));
  fs.writeFileSync(file, JSON.stringify({ ...session, sessionid: 'different-session' }));
  await assert.rejects(launchFallbackContext(chromium, {}, calls[1]), /SESSION_INVALID/);
  await assert.rejects(runFetchPolicy(options), /DNS_ERROR/);
  assert.equal(calls.length, 3);
  assert.equal(reports[1].fallback, false);
  clock += 300000;
  await assert.rejects(runFetchPolicy(options), /DNS_ERROR/);
  assert.equal(calls.length, 5);
});

test('real catalog CLI publishes only normalized guarded results using an offline mock', async t => {
  const { env, dir } = fixture(t);
  const stub = path.join(dir, 'stub.mjs');
  const script = fileURLToPath(new URL('../../src/instagram/fetch-catalog.mjs', import.meta.url));
  const playwright = import.meta.resolve('playwright-core');
  fs.writeFileSync(stub, `
    import { chromium } from ${JSON.stringify(playwright)};
    chromium.launchPersistentContext = () => { throw Error('CATALOG_BROWSER_FORBIDDEN'); };
    globalThis.fetch = async () => Response.json({
      data: { xdt_api__v1__feed__user_timeline_graphql_connection: {
        edges: [], page_info: { has_next_page: false },
      } },
    }, { status: Number(process.env.FIXTURE_STATUS) });
  `);
  const plan = { kind: 'posts', cursor: null, latest: true };
  const run = status => fetchCatalog(plan, { script, env: {
    ...env, NODE_OPTIONS: '--import=' + pathToFileURL(stub).href, FIXTURE_STATUS: String(status),
  } });
  const result = await run(200);
  assert.deepEqual(result.posts, []);
  assert.equal(result.guard.allowedQuery, 1);
  assert.equal(result.guard.blockedReadReceipt, 0);
  assert.doesNotMatch(JSON.stringify(result), /fixture/);
  await assert.rejects(run(429), /^Error: CATALOG_HTTP_429$/);
  await assert.rejects(run(401), /^Error: IG_HTTP_TRIAL_RELOGIN_REQUIRED$/);
});

test('trial fallback challenges pause only the failed credential across kinds and worker restarts', async t => {
  const { env, dir, file } = fixture(t);
  const trial = { ...env, IG_STATE_DIR: dir, IG_STORY_FETCH_MODE: 'auto' };
  let calls = 0;
  const run = child => {
    calls++;
    if (!child.IG_INTERNAL_FALLBACK) throw Error('CATALOG_HTTP_DNS_ERROR');
    return checkTrialResponse(403, JSON.stringify({ two_factor_required: true }));
  };
  const options = { kind: 'posts', env: trial, run, now: () => 1_000_000, report() {} };
  await assert.rejects(runFetchPolicy(options), /IG_HTTP_TRIAL_CHECKPOINT_REQUIRED/);
  assert.equal(calls, 2);
  const marker = path.join(dir, 'ig-http-trial-pause.json');
  assert.doesNotMatch(fs.readFileSync(marker, 'utf8'), /fixture|sessionid|alice/);
  const fresh = await import('../../src/instagram/fetch-policy.mjs?restart');
  await assert.rejects(fresh.runFetchPolicy({ ...options, kind: 'story' }), /IG_HTTP_TRIAL_CHECKPOINT_REQUIRED/);
  assert.equal(calls, 2);
  const success = { ...options, run: () => 'ok' };
  assert.equal(await runFetchPolicy({ ...success, env: { ...trial, IG_TARGET_USER_ID: '13' } }), 'ok');
  fs.writeFileSync(file, JSON.stringify({ ...session, sessionid: 'rotated' }));
  assert.equal(await runFetchPolicy(success), 'ok');
  fs.writeFileSync(marker, '{broken');
  await assert.rejects(runFetchPolicy(success), /IG_HTTP_TRIAL_STATE_ERROR/);
  assert.equal(fs.readFileSync(marker, 'utf8'), '{broken');
});

test('a Story trial checkpoint notifies once and leaves the second target and shared session healthy', async t => {
  const { dir, env } = fixture(t);
  const sent = [], calls = [];
  const oldExit = process.exitCode;
  t.after(() => { process.exitCode = oldExit; });
  t.mock.method(globalThis, 'fetch', async (_, request) => {
    sent.push(JSON.parse(request.body).text);
    return { ok: true, json: async () => ({ ok: true }) };
  });
  await main({
    env: { ...env, IG_TARGET_USERNAMES: 'alice,bob', TELEGRAM_BOT_TOKEN: '123:abc',
      TELEGRAM_CHAT_ID: '123', IG_STORY_FETCH_MODE: 'http' },
    args: ['--once'], dir, sleepImpl: async () => {},
    resolve: async config => config.username === 'alice' ? '12' : '13',
    checkSession: async () => assert.fail('shared profile probe'),
    fetcher: (_script, _child, _timeout, childEnv) => runFetchPolicy({
      kind: 'story', env: childEnv, report() {},
      run: child => {
        const targetUserId = child.IG_TARGET_USER_ID;
        calls.push(targetUserId);
        if (targetUserId === '12') throw Error('SESSION_INVALID_CHECKPOINT_REQUIRED:http=403:exit=6');
        const result = { version: 1, targetUserId, stories: [], skippedIds: [], storyCount: 0 };
        fs.writeFileSync(child.IG_STORY_RESULT_FILE, JSON.stringify(result));
        return { ...result, guard: { blockedReadReceipt: 0 } };
      },
    }),
  });
  assert.deepEqual(calls, ['12', '13']);
  assert.equal(sent.length, 1);
  assert.match(sent[0], /IG_HTTP_TRIAL_CHECKPOINT_REQUIRED/);
  const health = JSON.parse(fs.readFileSync(path.join(dir, 'health.json')));
  assert.equal(health.sessionOk, true);
  assert.equal(health.targets[1].failures, 0);
  assert.equal(fs.existsSync(path.join(dir, 'instagram-checkpoint.json')), false);
});
