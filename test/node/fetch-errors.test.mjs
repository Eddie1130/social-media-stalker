import test from 'node:test';
import assert from 'node:assert/strict';
import * as media from '../../src/instagram/story-media.mjs';
import fs from 'node:fs/promises';
import vm from 'node:vm';
import { decodeResponse } from '../../src/instagram/catalog-api.mjs';
import { INSTAGRAM_CHROMIUM_ARGS } from '../../src/instagram/chromium-args.mjs';
import { checkpointRequired, checkpointResponse } from '../../src/instagram/targets.mjs';
import { fetchStories, save } from '../../src/instagram/watch-story.mjs';
import os from 'node:os';
import path from 'node:path';

// Execute the real catalog bootstrap against a controlled browser boundary.
async function catalogBootstrap(status, finalUrl) {
  const source = (await fs.readFile(new URL('../../src/instagram/fetch-catalog.mjs', import.meta.url), 'utf8'))
    .replace(/^import .*;\n/gm, '');
  const rows = [];
  const page = { goto: async () => ({ status: () => status }), url: () => finalUrl,
    evaluate: async () => { throw Error('STOP_AFTER_BOOTSTRAP'); } };
  const context = { pages: () => [page], close: async () => {} };
  const sandbox = vm.createContext({
    chromium: { launchPersistentContext: async () => context },
    INSTAGRAM_CHROMIUM_ARGS,
    installCatalogGuard: async () => ({}), makeRequest: () => ({ doc: '123' }),
    process: { env: {} }, URL, console: { log: line => rows.push(JSON.parse(line)) },
  });
  await vm.runInContext(`(async () => { ${source} })()`, sandbox);
  return rows.find(row => row.event === 'CATALOG_FETCH_ERROR')?.reason;
}

test('catalog reports 503 as an HTTP failure rather than an expired session', async () => {
  assert.equal(await catalogBootstrap(503, 'https://www.instagram.com/accounts/edit/'), 'CATALOG_BOOTSTRAP_HTTP_503');
});

test('catalog distinguishes rate limiting, login redirects, checkpoint redirects and unexpected redirects', async () => {
  assert.equal(await catalogBootstrap(429, 'https://www.instagram.com/accounts/edit/'), 'CATALOG_BOOTSTRAP_HTTP_429');
  assert.equal(await catalogBootstrap(200, 'https://www.instagram.com/accounts/login/'), 'CATALOG_SESSION_INVALID');
  for (const route of ['challenge/', 'checkpoint/']) {
    assert.equal(await catalogBootstrap(200, `https://www.instagram.com/${route}`), 'CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED');
  }
  assert.equal(await catalogBootstrap(200, 'https://www.instagram.com/'), 'CATALOG_BOOTSTRAP_UNEXPECTED_REDIRECT');
});

test('media alerts preserve the original fetch failure and numeric diagnostics', () => {
  assert.equal(media.mediaFailureReason(Error('BOOTSTRAP_HTTP_ERROR:http=503:exit=4')), 'BOOTSTRAP_HTTP_ERROR:http=503:exit=4');
  assert.equal(media.mediaFailureReason(Error('SESSION_INVALID:http=200:exit=2')), 'SESSION_INVALID:http=200:exit=2');
  assert.equal(media.mediaFailureReason(Error('FETCH_TIMEOUT')), 'FETCH_TIMEOUT');
  assert.equal(media.mediaFailureReason(Error('UNTRUSTED_MEDIA_RESULT')), 'UNTRUSTED_MEDIA_RESULT');
});

test('media alerts never expose arbitrary exception text or URLs', () => {
  for (const message of ['ENOENT: open /private/result.json', 'BOOTSTRAP_HTTP_ERROR:https://secret.example', 'FETCH_ERROR:secret']) {
    assert.equal(media.mediaFailureReason(Error(message)), 'MEDIA_RESULT_READ_FAILED');
  }
});

test('explicit Instagram HTTP 200/400/403 checkpoint responses pause monitoring', () => {
  const text = JSON.stringify({ message: 'checkpoint_required', status: 'fail' });
  for (const status of [200, 400, 403]) {
    assert.equal(checkpointResponse({ status, text }), true);
    assert.throws(() => decodeResponse({ status, text }), /^Error: CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED$/);
  }
  assert.equal(checkpointResponse({ status: 500, text }), false);
  assert.equal(checkpointResponse({ status: 400, text: '<html>checkpoint_required</html>' }), false);
  assert.throws(() => decodeResponse({ status: 400, text: '{"message":"other_error"}' }), /^Error: CATALOG_HTTP_400$/);
  for (const msg of [
    'SESSION_INVALID_CHECKPOINT_REQUIRED:http=200:exit=6',
    'SESSION_INVALID_CHECKPOINT_REQUIRED:http=400:exit=6',
    'SESSION_INVALID_CHECKPOINT_REQUIRED:http=403:exit=6',
    'CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED',
    'TARGET_SESSION_INVALID_CHECKPOINT_REQUIRED',
    'MANUAL_SESSION_INVALID_CHECKPOINT_REQUIRED',
  ]) {
    assert.equal(checkpointRequired(Error(msg)), true);
  }
  assert.equal(checkpointRequired(Error('TARGET_SESSION_INVALID')), false);
});

test('Story fetch subprocess preserves the checkpoint response code', async t => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'ig-fetch-errors-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const script = path.join(dir, 'worker.mjs');
  await fs.writeFile(script, `console.log(JSON.stringify({ event: 'SESSION_INVALID_CHECKPOINT_REQUIRED', status: 400 }));
console.log(JSON.stringify({ event: 'BROWSER_CLOSE_ERROR' }));
process.exitCode = 6;`);
  await assert.rejects(fetchStories(script), /^Error: SESSION_INVALID_CHECKPOINT_REQUIRED:http=400:exit=6$/);
});


test('Instagram Story caption starts with account, type and ID, and JST time', () => {
  const { body } = media.mediaRequest({
    username: 'alice', id: '123_999', takenAt: 1792080000,
    mediaUrl: 'https://example.cdninstagram.com/story.jpg',
  }, '1');
  assert.equal(body.caption, '@alice\n[Instagram Story]\n123_999\n2026-10-16 01:00:00 JST\nhttps://www.instagram.com/stories/alice/123/');
  const video = media.mediaRequest({
    username: 'alice', id: '124', mediaType: 2, takenAt: 1792080000, width: 720, height: 1280,
    mediaUrl: 'https://example.cdninstagram.com/story.mp4',
  }, '1');
  assert.equal(video.method, 'sendVideo');
  assert.equal(video.body.width, 720);
  assert.equal(video.body.height, 1280);
  assert.equal(video.body.caption, '@alice\n[Instagram Story]\n124\n2026-10-16 01:00:00 JST\nhttps://www.instagram.com/stories/alice/124/');
});

test('buildMediaResult rejects unknown media_type and filters valid CDN URLs before resolution/bitrate ranking', () => {
  assert.throws(
    () => media.buildMediaResult([{ pk: '1', media_type: 8, taken_at: 1700000000 }], '101', 'alice', '101'),
    /^Error: MEDIA_UNSUPPORTED_TYPE$/,
  );
  assert.throws(
    () => media.buildMediaResult([{ pk: '1', taken_at: 1700000000 }], '101', 'alice', '101'),
    /^Error: MEDIA_UNSUPPORTED_TYPE$/,
  );
  assert.throws(
    () => media.buildMediaResult([{
      pk: '1', media_type: 1, taken_at: 1700000000,
      image_versions2: { candidates: [{ url: 'https://evil.example/huge.jpg', width: 4000, height: 4000 }] },
    }], '101', 'alice', '101'),
    /^Error: MEDIA_UNEXPECTED_CDN_URL$/,
  );
  const res = media.buildMediaResult([{
    pk: '2', media_type: 2, taken_at: 1700000000,
    video_versions: [
      { url: 'https://evil.example/4k.mp4', width: 3840, height: 2160, bitrate: 9999999 },
      { url: 'https://scontent.cdninstagram.com/hd-low.mp4', width: 1080, height: 1920, bitrate: 500000 },
      { url: 'https://scontent.cdninstagram.com/hd-high.mp4', width: 1080, height: 1920, bitrate: 2500000 },
      { url: 'https://scontent.cdninstagram.com/sd.mp4', width: 720, height: 1280, bitrate: 3000000 },
    ],
  }], '101', 'alice', '101');
  assert.equal(res.stories.length, 1);
  assert.equal(res.stories[0].mediaUrl, 'https://scontent.cdninstagram.com/hd-high.mp4');
});

test('browser entrypoints block service workers, fetch-story enforces guard order and redacts raw error bodies', async t => {
  for (const rel of ['fetch-story.mjs', 'check-session.mjs', 'login.mjs']) {
    const src = await fs.readFile(new URL(`../../src/instagram/${rel}`, import.meta.url), 'utf8');
    assert.match(src, /serviceWorkers:\s*'block'/, `${rel} must block service workers`);
  }
  const fetchStorySrc = await fs.readFile(new URL('../../src/instagram/fetch-story.mjs', import.meta.url), 'utf8');
  assert.match(fetchStorySrc, /redirect:\s*'error'/);
  assert.match(fetchStorySrc, /AbortSignal\.timeout\(/);
  assert.equal(fetchStorySrc.includes('bodyPreview'), false, 'fetch-story must not log bodyPreview');
  assert.equal(fetchStorySrc.includes('errors: payload.errors'), false, 'fetch-story must not log raw payload.errors');
  const guardCheckIdx = fetchStorySrc.indexOf('if (guard.blockedReadReceipt > 0)');
  const writeResultIdx = fetchStorySrc.indexOf('IG_STORY_RESULT_FILE');
  const successLogIdx = fetchStorySrc.indexOf("log('STORY_FETCH_SUCCESS'");
  assert.ok(guardCheckIdx > 0 && guardCheckIdx < writeResultIdx && writeResultIdx < successLogIdx);

  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'ig-save-atomic-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const stateFile = path.join(dir, 'watch-media-101.json');
  save(stateFile, { version: 2, ok: true });
  assert.deepEqual(JSON.parse(await fs.readFile(stateFile, 'utf8')), { version: 2, ok: true });
  assert.deepEqual(await fs.readdir(dir), ['watch-media-101.json']);
});
