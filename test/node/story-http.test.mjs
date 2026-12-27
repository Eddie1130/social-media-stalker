import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { parseStoryResponse, requestStoryHttp } from '../../src/instagram/story-http.mjs';
import { fetchStories } from '../../src/instagram/watch-story.mjs';
import { enqueue } from '../../src/instagram/story-media.mjs';

const session = { sessionid: 'fixture', csrftoken: 'csrf', lsd: 'lsd', fbDtsg: 'dtsg' };
const video = {
  pk: '123', media_type: 2, taken_at: 100, expiring_at: 200,
  video_versions: [
    { url: 'https://s.cdninstagram.com/low', width: 640, height: 360 },
    { url: 'https://s.cdninstagram.com/high', width: 1280, height: 720 },
  ],
};
const reel = { id: '99', user: { pk: '99', username: 'alice' }, items: [video] };
const payload = reels => ({ data: { xdt_api__v1__feed__reels_media: { reels_media: reels } } });
const parse = (data, requireAllMedia = true) => parseStoryResponse(
  { status: 200, text: JSON.stringify(data) }, '99', 'alice', { requireAllMedia }
);

test('Story HTTP issues one fixed read and uses the browser media contract', async () => {
  const calls = [];
  const response = await requestStoryHttp({
    target: '99', session,
    fetchImpl: async (...args) => { calls.push(args); return Response.json(payload([reel])); },
  });
  assert.equal(calls.length, 1);
  const [[url, options]] = calls;
  assert.equal(url, 'https://www.instagram.com/graphql/query');
  assert.equal(options.redirect, 'manual');
  assert.equal(options.method, 'POST');
  const fields = new URLSearchParams(options.body);
  assert.deepEqual(fields.getAll('doc_id'), ['29184890191114309']);
  assert.deepEqual(fields.getAll('fb_api_req_friendly_name'), ['PolarisStoriesV3ReelPageStandaloneQuery']);
  assert.deepEqual(JSON.parse(fields.get('variables')), {
    reel_ids_arr: ['99'], __relay_internal__pv__PolarisCommunityNoteStoriesLabelEnabledrelayprovider: true,
  });
  const parsed = parseStoryResponse(response, '99', 'alice', { requireAllMedia: true });
  assert.deepEqual(parsed, parse(payload([reel]), false));
  assert.equal(parsed.media.stories[0].mediaUrl, video.video_versions[1].url);
  assert.equal(parsed.media.stories[0].expiringAt, 200);
  assert.equal(parse(payload([])).media.storyCount, 0);
});

test('Story rejects truncated results, incorrect owners, duplicate IDs and unusable media', () => {
  for (const data of [
    {}, payload(null), payload([null]), payload([reel, reel]),
    payload([{ ...reel, user: { pk: '100' } }]), payload([{ id: '99' }]),
    payload([{ ...reel, items: [video, video] }]),
    { ...payload([]), errors: [{ message: 'private' }] }, { ...payload([]), status: 'fail' },
  ]) assert.throws(() => parse(data), /^Error: STORY_/);
  const incomplete = payload([{ ...reel, items: [{ ...video, video_versions: [] }] }]);
  assert.throws(() => parse(incomplete), /STORY_MEDIA_INCOMPLETE_ERROR/);
  assert.deepEqual(parse(incomplete, false).media.skippedIds, ['123']);
  assert.throws(() => parseStoryResponse({ status: 200, text: 'private' }, '99', 'alice'),
    { message: 'STORY_JSON_PARSE_ERROR' });
  assert.throws(() => parseStoryResponse({ status: 200, text: JSON.stringify(payload([])), redirected: true },
    '99', 'alice'), { message: 'STORY_HTTP_ERROR' });
});

test('Story trials require integer publication and expiry times before queueing', () => {
  const data = fields => payload([{ ...reel, items: [{ ...video, ...fields }] }]);
  for (const key of ['taken_at', 'expiring_at']) {
    for (const value of [undefined, null, 0, -1, 123.4, '123', Number.MAX_SAFE_INTEGER + 1]) {
      assert.throws(() => parse(data({ [key]: value })), { message: 'STORY_MEDIA_TIMESTAMP_ERROR' });
    }
  }
  for (const expiring_at of [99, 100]) {
    assert.throws(() => parse(data({ expiring_at })), { message: 'STORY_MEDIA_TIMESTAMP_ERROR' });
  }
  const state = { pending: {}, sent: {} };
  enqueue(state, parse(data({})).media, 200000);
  assert.deepEqual(state.pending, {});
  assert.equal(parse(data({ expiring_at: undefined }), false).media.stories[0].expiringAt, null);
});

test('Story transport classifies failures without forwarding private diagnostics or following redirects', async () => {
  for (const [response, message, status] of [
    [Response.redirect('https://example.com/private'), 'STORY_HTTP_ERROR'],
    [Response.json({ message: 'checkpoint_required' }, { status: 403 }), 'SESSION_INVALID_CHECKPOINT_REQUIRED'],
    [Response.json({ message: 'two_factor_required' }), 'SESSION_INVALID_CHECKPOINT_REQUIRED'],
    [new Response(null, { status: 401 }), 'SESSION_INVALID'],
    [new Response(null, { status: 429 }), 'STORY_HTTP_ERROR', 429],
    [Error('private'), 'STORY_HTTP_ERROR'],
    [Error('private', { cause: { code: 'EAI_AGAIN' } }), 'STORY_HTTP_DNS_ERROR'],
  ]) {
    let calls = 0;
    await assert.rejects(requestStoryHttp({
      target: '99', session, fetchImpl: async () => {
        calls++;
        if (response instanceof Error) throw response;
        return response;
      },
    }), { message, status });
    assert.equal(calls, 1);
  }
  let sent = false;
  await assert.rejects(requestStoryHttp({
    target: '99', session: { ...session, lsd: 'PolarisStoriesV3SeenMutation' },
    fetchImpl: async () => { sent = true; },
  }), { message: 'STORY_HTTP_ERROR' });
  assert.equal(sent, false);
});

test('Story child writes only complete trial results; missing credentials and challenges never launch the shared browser', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ig-story-trial-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const script = fileURLToPath(new URL('../../src/instagram/fetch-story.mjs', import.meta.url));
  const preload = path.join(dir, 'fixture.mjs');
  const audit = path.join(dir, 'audit');
  const result = path.join(dir, 'media.json');
  const sessionFile = path.join(dir, 'session.json');
  fs.writeFileSync(sessionFile, JSON.stringify(session), { mode: 0o600 });
  fs.writeFileSync(preload, `
    import fs from 'node:fs';
    const append = fs.appendFileSync;
    fs.mkdirSync = name => { if (name !== '/app/logs') throw Error('Unexpected profile access'); };
    fs.appendFileSync = (_, line) => append(process.env.TEST_AUDIT, line);
    globalThis.fetch = async () => Response.json(JSON.parse(process.env.TEST_REPLY));
  `);
  const env = {
    IG_TARGET_USER_ID: '99', IG_TARGET_USERNAME: 'alice', IG_HTTP_TEST_TARGET_ID: '99',
    IG_STORY_FETCH_MODE: 'http', IG_HTTP_SESSION_FILE: sessionFile, IG_STORY_RESULT_FILE: result,
    TEST_AUDIT: audit, NODE_OPTIONS: '--import=' + preload,
  };
  const run = (reply, changes = {}) => fetchStories(script, undefined, 10000,
    { ...env, TEST_REPLY: JSON.stringify(reply), ...changes });
  await assert.rejects(run({ message: 'checkpoint_required' }), /IG_HTTP_TRIAL_CHECKPOINT_REQUIRED/);
  await assert.rejects(run(payload([])), /IG_HTTP_TRIAL_CHECKPOINT_REQUIRED/);
  fs.writeFileSync(sessionFile, JSON.stringify({ ...session, sessionid: 'new-credential' }));
  await assert.rejects(run({ message: 'login_required' }), /IG_HTTP_TRIAL_RELOGIN_REQUIRED/);
  fs.writeFileSync(sessionFile, JSON.stringify({ ...session, sessionid: 'renewed-credential' }));
  await assert.rejects(run(payload([]), { IG_HTTP_SESSION_FILE: '' }), /CATALOG_HTTP_SESSION_UNAVAILABLE/);
  await assert.rejects(run(payload([{ ...reel, items: [{ ...video, video_versions: [] }] }])),
    /STORY_MEDIA_INCOMPLETE_ERROR/);
  assert.equal(fs.existsSync(result), false);
  const summary = await run(payload([reel]));
  assert.equal(summary.guard.allowedGraphql, 1);
  assert.equal(summary.guard.blockedReadReceipt, 0);
  assert.equal(summary.stories[0].id, '123');
  assert.equal(JSON.parse(fs.readFileSync(result)).stories[0].mediaUrl, video.video_versions[1].url);
  assert.doesNotMatch(fs.readFileSync(audit, 'utf8'), /fixture|cdninstagram|alice|sessionid/);
});
