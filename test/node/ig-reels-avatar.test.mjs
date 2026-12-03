import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import {
  REELS_NAME,
  REELS_PAGE_NAME,
  REELS_DOC,
  REELS_PAGE_DOC,
  REELS_PROVIDER,
  PROFILE_NAME,
  PROFILE_DOC,
  makeRequest,
  normalizeResponse,
  installCatalogGuard,
  validAvatarUrl,
  avatarVersionId,
} from '../../src/instagram/catalog-api.mjs';
import { installNetworkGuard, validateReadOnlyCatalogSpec } from '../../src/instagram/network-guard.mjs';
import { CatalogWatcher } from '../../src/instagram/catalog-watch.mjs';

const config = { target: '99', username: 'alice_test' };
const wrap = r => ({ version: 1, target: '99', guard: { allowedQuery: 1, blockedReadReceipt: 0 }, ...r });

const reelVideoNode = (id, code = 'R' + id, { complete = true, takenAt = 1792080000, caption = 'reel caption' } = {}) => ({
  node: {
    media: complete
      ? {
          pk: id,
          code,
          media_type: 2,
          taken_at: takenAt,
          user: { pk: '99' },
          caption: { text: caption },
          video_versions: [{ url: `https://video.cdninstagram.com/v/${id}.mp4`, width: 720, height: 1280 }],
        }
      : { pk: id, code },
  },
});

const reelsBody = (edges = [reelVideoNode('501')], hasNext = false, cursor = null, userId = '99') => ({
  data: {
    fetch__XDTUserDict: {
      id: userId,
      clips_connection: {
        edges,
        page_info: { has_next_page: hasNext, end_cursor: cursor },
      },
    },
  },
});

function createWatcher(t, options = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'ig-reels-avatar-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const media = path.join(root, 'media');
  fs.mkdirSync(media);
  const log = [];
  const args = {
    root: media,
    stateDir: root,
    target: '99',
    username: 'alice_test',
    log: (event, data) => log.push({ event, ...data }),
    ...options,
  };
  return { root, media, log, args, watch: new CatalogWatcher(args) };
}

test('reels requests separate initial and pagination operations and reject invalid inputs', () => {
  const initial = makeRequest({ kind: 'reels', cursor: null }, config);
  assert.equal(initial.method, 'POST');
  assert.equal(initial.path, '/api/graphql');
  assert.equal(initial.friendly, REELS_NAME);
  assert.equal(initial.doc, REELS_DOC);
  assert.equal(initial.referer, 'https://www.instagram.com/alice_test/reels/');
  assert.deepEqual(initial.variables, {
    data: { include_feed_video: true, page_size: 12, target_user_id: '99' },
    user_id: '99',
    [REELS_PROVIDER]: true,
  });

  const paged = makeRequest({ kind: 'reels', cursor: 'cursor-2' }, config);
  assert.equal(paged.friendly, REELS_PAGE_NAME);
  assert.equal(paged.doc, REELS_PAGE_DOC);
  assert.equal(paged.variables.id, '99');
  assert.equal(paged.variables.after, 'cursor-2');
  assert.equal(paged.variables.first, 3);
  assert.equal('user_id' in paged.variables, false);
  assert.equal(paged.variables[REELS_PROVIDER], true);

  assert.throws(() => makeRequest({ kind: 'reels', cursor: '' }, config), /INVALID_CURSOR/);
  assert.throws(() => makeRequest({ kind: 'reels', cursor: null }, { target: 'abc', username: 'alice' }), /INVALID_TARGET/);
  assert.throws(() => makeRequest({ kind: 'reels', cursor: null }, { target: '99', username: '..' }), /INVALID_TARGET/);
});

test('reels normalization enforces strict schema, identity, owner, duplicate, and pagination checks', () => {
  const full = normalizeResponse(reelsBody([reelVideoNode('501', 'CODE501')], true, 'next-1'), { kind: 'reels', cursor: null }, '99');
  assert.equal(full.reels.length, 1);
  assert.equal(full.reels[0].complete, true);
  assert.equal(full.reels[0].code, 'CODE501');
  assert.equal(full.hasNext, true);
  assert.equal(full.cursor, 'next-1');

  const summary = normalizeResponse(reelsBody([reelVideoNode('502', 'CODE502', { complete: false })], false, null), { kind: 'reels', cursor: null }, '99');
  assert.equal(summary.reels[0].complete, false);
  assert.equal(summary.reels[0].id, '502');

  // Empty final page is valid
  const emptyFinal = normalizeResponse(reelsBody([], false, null), { kind: 'reels', cursor: null }, '99');
  assert.deepEqual(emptyFinal.reels, []);
  assert.equal(emptyFinal.hasNext, false);

  // Fail-closed on schema errors
  for (const invalid of [
    {},
    { data: {} },
    { data: { fetch__XDTUserDict: {} } },
    { data: { fetch__XDTUserDict: { clips_connection: { edges: [], page_info: { has_next_page: 0 } } } } },
  ]) {
    assert.throws(() => normalizeResponse(invalid, { kind: 'reels', cursor: null }, '99'), /REELS_SCHEMA_ERROR/);
  }
  assert.throws(() => normalizeResponse(reelsBody([], true, 'next'), { kind: 'reels', cursor: null }, '99'), /PAGINATION_INVALID/);
  assert.throws(() => normalizeResponse(reelsBody([reelVideoNode('501')], true, null), { kind: 'reels', cursor: null }, '99'), /PAGINATION_INVALID/);
  assert.throws(() => normalizeResponse(reelsBody([reelVideoNode('501')], true, 'same'), { kind: 'reels', cursor: 'same' }, '99'), /PAGINATION_INVALID/);
  assert.throws(() => normalizeResponse(reelsBody([reelVideoNode('501'), reelVideoNode('501')]), { kind: 'reels', cursor: null }, '99'), /DUPLICATE_IDS/);
  assert.throws(() => normalizeResponse(reelsBody([reelVideoNode('bad', 'OK')]), { kind: 'reels', cursor: null }, '99'), /MEDIA_IDENTITY/);
  assert.throws(() => normalizeResponse(reelsBody([reelVideoNode('501', 'bad/code')]), { kind: 'reels', cursor: null }, '99'), /MEDIA_IDENTITY/);
  assert.throws(() => normalizeResponse(reelsBody([reelVideoNode('501')], false, null, '100'), { kind: 'reels', cursor: null }, '99'), /OWNER_MISMATCH/);
});

test('network-guard and installCatalogGuard admit read-only Reels/Avatar queries and block writes or tampering', async () => {
  const reelsSpec = makeRequest({ kind: 'reels', cursor: null }, config);
  const avatarSpec = makeRequest({ kind: 'avatar' }, config);
  assert.equal(validateReadOnlyCatalogSpec(reelsSpec), true);
  assert.equal(validateReadOnlyCatalogSpec(avatarSpec), true);
  assert.throws(() => validateReadOnlyCatalogSpec({ method: 'POST', path: '/api/graphql', friendly: 'PolarisStoriesV3SeenMutation', doc: '1', variables: {} }), /READONLY_GUARD_REJECTED/);
  assert.throws(() => validateReadOnlyCatalogSpec({ method: 'POST', path: '/api/graphql', friendly: 'UnknownWriteMutation', doc: '1', variables: {} }), /READONLY_GUARD_REJECTED/);

  let handler;
  const stats = await installNetworkGuard(
    { route: async (_, h) => { handler = h; } },
    () => {},
    {
      mode: 'runtime',
      allowedGraphqlRules: [{
        path: '/api/graphql',
        friendlyName: reelsSpec.friendly,
        docId: reelsSpec.doc,
        variables: reelsSpec.variables,
      }],
    },
  );
  const send = async (url, method, body) => {
    let outcome;
    await handler({
      request: () => ({ url: () => url, method: () => method, postData: () => body, resourceType: () => 'fetch', isNavigationRequest: () => false }),
      abort: async () => { outcome = 'blocked'; },
      continue: async () => { outcome = 'allowed'; },
    });
    return outcome;
  };
  const validForm = new URLSearchParams({
    fb_api_req_friendly_name: reelsSpec.friendly,
    doc_id: reelsSpec.doc,
    variables: JSON.stringify(reelsSpec.variables),
  }).toString();
  assert.equal(await send('https://www.instagram.com/api/graphql', 'POST', validForm), 'allowed');

  const tamperedForm = new URLSearchParams({
    fb_api_req_friendly_name: reelsSpec.friendly,
    doc_id: reelsSpec.doc,
    variables: JSON.stringify({ ...reelsSpec.variables, user_id: '100' }),
  }).toString();
  assert.equal(await send('https://www.instagram.com/api/graphql', 'POST', tamperedForm), 'blocked');
  assert.equal(await send('https://www.instagram.com/api/graphql', 'POST', new URLSearchParams({ fb_api_req_friendly_name: 'PolarisStoriesV3SeenMutation', doc_id: '1', variables: '{}' }).toString()), 'blocked');
  assert.equal(stats.blockedReadReceipt, 1);

  // Catalog guard rejects unregistered operations before installing
  await assert.rejects(
    () => installCatalogGuard({ route: async () => {} }, { method: 'POST', path: '/api/graphql', friendly: 'MutationBad', doc: '1', variables: {} }),
    /READONLY_GUARD_REJECTED/,
  );
});

test('reels watcher deduplicates against main posts, resolves standalone summary reels, and enforces page budget and repeated-page checks', async t => {
  const calls = [];
  const f = createWatcher(t, {
    avatarEnabled: false,
    reelsEnabled: true,
    reelsMaxPages: 2,
    downloader: async (root, base) => ({ relativePath: base + '.mp4', bytes: 2048 }),
    fetcher: async plan => {
      calls.push(plan);
      if (plan.kind === 'reels' && plan.cursor === null) {
        return wrap(normalizeResponse(reelsBody([
          reelVideoNode('1', 'POST1', { complete: false }), // already in main posts
          reelVideoNode('501', 'REEL501', { complete: false }), // standalone reel
        ], true, 'r-page-2'), plan, '99'));
      }
      if (plan.kind === 'reels' && plan.cursor === 'r-page-2') {
        return wrap(normalizeResponse(reelsBody([
          reelVideoNode('502', 'REEL502', { complete: true }),
        ], false, null), plan, '99'));
      }
      if (plan.kind === 'reelMedia') {
        return wrap(normalizeResponse({
          items: [{
            pk: '501',
            code: 'REEL501',
            media_type: 2,
            taken_at: 1792080100,
            user: { pk: '99' },
            caption: { text: 'standalone reel text' },
            video_versions: [{ url: 'https://video.cdninstagram.com/v/501.mp4', width: 720, height: 1280 }],
          }],
        }, plan, '99'));
      }
      throw Error('UNEXPECTED_PLAN_' + plan.kind);
    },
  });
  const w = f.watch;
  // Pre-seed main post id=1 so reels scan skips fetching it again.
  w.state.posts.baseline = true;
  w.state.posts.nextAt = Date.now() + 1e9;
  w.state.highlights.nextAt = Date.now() + 1e9;
  w.state.posts.records['1'] = { index: 1, folder: 'posts/00001_20261016_010000_JST', parts: { '11': 1 }, nextPart: 2, takenAt: 1792080000 };
  w.state.posts.nextIndex = 2;

  const signal = new AbortController().signal;
  await w.check(signal); // page 1 -> adds 501 to todo, skips 1
  assert.equal(w.state.reels.cursor, 'r-page-2');
  assert.deepEqual(w.state.reels.todo.map(item => item.id), ['501']);

  await w.check(signal); // resolves todo 501 via reelMedia
  assert.equal(w.state.reels.todo.length, 0);
  assert.ok(w.state.posts.records['501']);
  assert.equal(w.state.posts.records['501'].isReel, true);
  assert.equal(calls.filter(c => c.kind === 'reelMedia').length, 1);

  await w.check(signal); // page 2 -> complete reel 502, baseline done
  assert.equal(w.state.reels.baseline, true);
  assert.equal(w.state.reels.cursor, null);
  assert.ok(w.state.posts.records['502']);

  // Baseline reels are archived quietly (no telegram notification)
  const sent = [];
  await w.deliver(signal, async (method, body, meta) => sent.push({ method, body, meta }));
  assert.equal(sent.length, 0);
  assert.equal(w.state.assets['post:501:501'].archiveDone, true);
  assert.equal(w.state.assets['post:502:502'].archiveDone, true);

  // New standalone reel after baseline notifies with [Instagram Reel] and /reel/ link
  w.ingest({ kind: 'reels', cursor: null }, wrap(normalizeResponse(reelsBody([
    reelVideoNode('503', 'NEWREEL', { complete: true, caption: 'fresh reel' }),
  ], false, null), { kind: 'reels', cursor: null }, '99')));
  await w.deliver(signal, async (method, body, meta) => sent.push({ method, body, meta }));
  assert.equal(sent.length, 1);
  assert.equal(sent[0].meta.kind, 'post');
  assert.equal(sent[0].body.caption, '@alice_test\n[Instagram Reel]\n503\n2026-10-16 01:00:00 JST\nfresh reel\nhttps://www.instagram.com/reel/NEWREEL/');

  // Repeated page and page budget exhaustion fail closed
  const b = createWatcher(t, { avatarEnabled: false, reelsEnabled: true, reelsMaxPages: 2 });
  b.watch.ingest({ kind: 'reels', cursor: null }, wrap(normalizeResponse(reelsBody([reelVideoNode('601')], true, 'c2'), { kind: 'reels', cursor: null }, '99')));
  assert.throws(
    () => b.watch.ingest({ kind: 'reels', cursor: 'c2' }, wrap(normalizeResponse(reelsBody([reelVideoNode('601')], true, 'c3'), { kind: 'reels', cursor: 'c2' }, '99'))),
    /CATALOG_REELS_REPEATED_PAGE/,
  );
  assert.throws(
    () => b.watch.ingest({ kind: 'reels', cursor: 'c2' }, wrap(normalizeResponse(reelsBody([reelVideoNode('602')], true, 'c3'), { kind: 'reels', cursor: 'c2' }, '99'))),
    /CATALOG_REELS_PAGE_BUDGET_REACHED/,
  );
  assert.equal(b.watch.state.reels.baseline, false);
});

test('avatar version tracking prefers profile_pic_id, falls back to uid+stripped CDN path SHA-256, validates hosts, and tracks history', async t => {
  // Host allowlist checks
  assert.equal(validAvatarUrl('https://scontent.cdninstagram.com/v/t51/pic.jpg?oh=abc'), true);
  assert.equal(validAvatarUrl('https://scontent.fbcdn.net/v/t51/pic.jpg?oe=123'), true);
  assert.equal(validAvatarUrl('http://scontent.cdninstagram.com/pic.jpg'), false);
  assert.equal(validAvatarUrl('https://user:pass@scontent.cdninstagram.com/pic.jpg'), false);
  assert.equal(validAvatarUrl('https://evilcdninstagram.com/pic.jpg'), false);
  assert.equal(validAvatarUrl('https://example.com/pic.jpg'), false);

  // Version identity with profile_pic_id
  const withId = avatarVersionId('99', '345678901234_99', 'https://scontent.cdninstagram.com/v/p1.jpg?oh=1');
  assert.equal(withId.versionId, '345678901234');
  assert.equal(withId.versionSource, 'profile_pic_id');

  // Fallback without profile_pic_id strips rotating signature query params and keys by uid+path
  const f1 = avatarVersionId('99', null, 'https://scontent.cdninstagram.com/v/t51/img_a.jpg?oh=sig1&oe=111');
  const f2 = avatarVersionId('99', '', 'https://scontent.cdninstagram.com/v/t51/img_a.jpg?oh=sig2&oe=222');
  const otherUid = avatarVersionId('100', null, 'https://scontent.cdninstagram.com/v/t51/img_a.jpg?oh=sig1&oe=111');
  assert.equal(f1.versionSource, 'cdn_path_sha256');
  assert.equal(f1.versionId, f2.versionId);
  assert.notEqual(f1.versionId, otherUid.versionId);

  // Request and normalization
  const spec = makeRequest({ kind: 'avatar' }, config);
  assert.equal(spec.friendly, PROFILE_NAME);
  assert.equal(spec.doc, PROFILE_DOC);

  const profilePayload = (overrides = {}) => ({
    data: {
      user: {
        pk: '99',
        username: 'alice_test',
        profile_pic_id: '777001_99',
        hd_profile_pic_url_info: {
          url: 'https://scontent.cdninstagram.com/v/t51/hd1.jpg?oh=aaa',
          width: 1080,
          height: 1080,
        },
        profile_pic_url: 'https://scontent.cdninstagram.com/v/t51/small.jpg',
        ...overrides,
      },
    },
  });

  const n1 = normalizeResponse(profilePayload(), { kind: 'avatar' }, '99');
  assert.equal(n1.avatar.versionId, '777001');
  assert.equal(n1.avatar.mediaUrl, 'https://scontent.cdninstagram.com/v/t51/hd1.jpg?oh=aaa');
  assert.throws(() => normalizeResponse(profilePayload({ pk: '100' }), { kind: 'avatar' }, '99'), /OWNER_MISMATCH/);
  assert.throws(() => normalizeResponse(profilePayload({ hd_profile_pic_url_info: { url: 'https://evil.example/a.jpg' } }), { kind: 'avatar' }, '99'), /UNEXPECTED_CDN_URL/);
  assert.throws(() => normalizeResponse(profilePayload({ hd_profile_pic_url_info: null, hd_profile_pic_versions: [], profile_pic_url_hd: null, profile_pic_url: null }), { kind: 'avatar' }, '99'), /AVATAR_URL_MISSING/);

  // Watcher deduplication, change tracking, revert tracking, and history.json persistence
  let downloads = 0;
  let step = 0;
  const responses = [
    profilePayload({ profile_pic_id: null, hd_profile_pic_url_info: { url: 'https://scontent.cdninstagram.com/v/t51/a1.jpg?oh=rot1', width: 640, height: 640 } }),
    profilePayload({ profile_pic_id: null, hd_profile_pic_url_info: { url: 'https://scontent.cdninstagram.com/v/t51/a1.jpg?oh=rot2', width: 640, height: 640 } }),
    profilePayload({ profile_pic_id: '888002_99', hd_profile_pic_url_info: { url: 'https://scontent.cdninstagram.com/v/t51/a2.jpg?oh=rot3', width: 1080, height: 1080 } }),
    profilePayload({ profile_pic_id: null, hd_profile_pic_url_info: { url: 'https://scontent.cdninstagram.com/v/t51/a1.jpg?oh=rot4', width: 640, height: 640 } }),
  ];
  const f = createWatcher(t, {
    reelsEnabled: false,
    avatarEnabled: true,
    downloader: async (root, base) => {
      downloads++;
      const dest = path.join(root, base + '.jpg');
      fs.mkdirSync(path.dirname(dest), { recursive: true });
      fs.writeFileSync(dest, Buffer.from([0xff, 0xd8, 0xff, 0xe0, 0, 1, 2, 3, 4, 5, 6, 7]));
      return { relativePath: base + '.jpg', bytes: 12 };
    },
    fetcher: async plan => {
      assert.equal(plan.kind, 'avatar');
      return wrap(normalizeResponse(responses[step++], plan, '99'));
    },
  });
  const w = f.watch;
  w.state.posts.nextAt = Date.now() + 1e9;
  w.state.highlights.nextAt = Date.now() + 1e9;
  const signal = new AbortController().signal;

  // Step 1: initial avatar (no profile_pic_id -> path hash)
  await w.check(signal);
  await w.deliver(signal, async () => assert.fail('avatar is quiet'));
  assert.equal(downloads, 1);
  assert.equal(Object.keys(w.state.avatar.records).length, 1);
  assert.equal(w.state.avatar.history.length, 1);

  // Step 2: same avatar path with rotated query signature -> deduplicated, no second download
  w.state.avatar.nextAt = 0;
  await w.check(signal);
  await w.deliver(signal, async () => assert.fail('avatar is quiet'));
  assert.equal(downloads, 1);
  assert.equal(Object.keys(w.state.avatar.records).length, 1);
  assert.equal(w.state.avatar.history.length, 1);

  // Step 3: avatar changed -> downloads version 2
  w.state.avatar.nextAt = 0;
  await w.check(signal);
  await w.deliver(signal, async () => assert.fail('avatar is quiet'));
  assert.equal(downloads, 2);
  assert.equal(Object.keys(w.state.avatar.records).length, 2);
  assert.equal(w.state.avatar.history.length, 2);
  assert.equal(w.state.avatar.currentVersion, '888002');

  // Step 4: reverted back to first avatar -> recorded in history without re-downloading
  w.state.avatar.nextAt = 0;
  await w.check(signal);
  await w.deliver(signal, async () => assert.fail('avatar is quiet'));
  assert.equal(downloads, 2);
  assert.equal(w.state.avatar.history.length, 3);
  assert.equal(w.state.avatar.history[2].reverted, true);

  const historyFile = path.join(f.media, 'avatar', 'history.json');
  const persisted = JSON.parse(fs.readFileSync(historyFile, 'utf8'));
  assert.equal(persisted.versions.length, 2);
  assert.equal(persisted.history.length, 3);
  assert.ok(persisted.versions.every(v => v.relativePath?.startsWith('avatar/')));

  // Restart with legacy state (without reels/avatar fields) upgrades cleanly
  const legacyFile = path.join(f.root, 'catalog-99.json');
  const rawLegacy = JSON.parse(fs.readFileSync(legacyFile, 'utf8'));
  delete rawLegacy.reels;
  delete rawLegacy.avatar;
  rawLegacy.assets = {};
  fs.writeFileSync(legacyFile, JSON.stringify(rawLegacy));
  const reloaded = new CatalogWatcher(f.args);
  assert.equal(reloaded.state.reels.baseline, false);
  assert.equal(reloaded.state.avatar.baseline, false);
});

test('one-time automatic Reels history backfill runs for previously archived accounts without cutoff truncation, while fresh monitorOnly accounts wait for explicit backfill', async t => {
  const cutoff = 1792080000000;
  // 1. Previously archived account: pre-cutoff standalone reel is recovered automatically and quietly once.
  const f1 = createWatcher(t, {
    avatarEnabled: false,
    reelsEnabled: true,
    subscriptionPolicy: () => ({ cutoff, historyAt: 0, previouslyArchived: true }),
    fetcher: async plan => {
      if (plan.kind === 'reels' && plan.cursor === null) {
        return wrap(normalizeResponse(reelsBody([
          reelVideoNode('701', 'OLDREEL', { complete: false }),
        ], false, null), plan, '99'));
      }
      if (plan.kind === 'reelMedia') {
        return wrap(normalizeResponse({
          items: [{
            pk: '701',
            code: 'OLDREEL',
            media_type: 2,
            taken_at: 1700000000, // older than cutoff
            user: { pk: '99' },
            caption: { text: 'old standalone reel' },
            video_versions: [{ url: 'https://video.cdninstagram.com/v/701.mp4', width: 720, height: 1280 }],
          }],
        }, plan, '99'));
      }
      throw Error('UNEXPECTED_' + plan.kind);
    },
  });
  const w1 = f1.watch;
  w1.state.posts.baseline = true;
  w1.state.posts.nextAt = Date.now() + 1e9;
  w1.state.highlights.baseline = true;
  w1.state.highlights.nextAt = Date.now() + 1e9;
  const signal = new AbortController().signal;

  await w1.check(signal); // triggers auto backfill + fetches page 1 -> adds 701 to todo
  assert.equal(w1.state.reels.autoHistoryTriggered, true);
  assert.equal(w1.state.reels.backfill, true);
  assert.equal(w1.state.reels.historyCompleted, false);
  await w1.check(signal); // resolves reelMedia 701 despite taken_at < cutoff
  assert.ok(w1.state.posts.records['701']);
  assert.equal(w1.state.assets['post:701:701'].telegramDone, true, 'historical reels stay quiet');
  assert.equal(w1.state.posts.historyCompleted, true);
  assert.equal(w1.state.highlights.historyCompleted, true);
  assert.equal(w1.state.reels.historyCompleted, true);
  assert.equal(w1.state.reels.backfill, false);

  // 2. Fresh monitorOnly account (never archived history): skips pre-cutoff reels and stays historyCompleted !== true
  const f2 = createWatcher(t, {
    avatarEnabled: false,
    reelsEnabled: true,
    subscriptionPolicy: () => ({ cutoff, historyAt: 0, previouslyArchived: false }),
    fetcher: async plan => {
      if (plan.kind === 'reels') {
        return wrap(normalizeResponse(reelsBody([
          reelVideoNode('801', 'PRE801', { complete: true, takenAt: 1700000000 }),
        ], false, null), plan, '99'));
      }
      throw Error('UNEXPECTED_' + plan.kind);
    },
  });
  const w2 = f2.watch;
  w2.state.posts.nextAt = Date.now() + 1e9;
  w2.state.highlights.nextAt = Date.now() + 1e9;
  await w2.check(signal);
  assert.equal(w2.state.posts.records['801'], undefined);
  assert.equal(w2.state.reels.baseline, true);
  assert.notEqual(w2.state.reels.historyCompleted, true);
});
