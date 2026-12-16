import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {
  canonicalXHeaderUrl,
  extractFxAvatar,
  extractFxHeader,
  isDefaultXAvatarUrl,
  normalizeFxProfileAvatar,
  normalizeFxProfileHeader,
  normalizeVxProfileAvatar,
  originalXAvatarUrl,
  validXAvatarUrl,
  validXHeaderUrl,
  xAvatarCandidateUrls,
  xAvatarVersionId,
  xHeaderCandidateUrls,
  xHeaderVersionId,
} from '../../src/x/x-model.mjs';
import { XArchive, xAvatarFile, xHeaderFile } from '../../src/x/x-archive.mjs';
import { XWatcher } from '../../src/x/x-watch.mjs';

const jpeg = Buffer.from([0xff, 0xd8, 0xff, 0xe0, ...Array(28).fill(1)]);
const png = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10, ...Array(24).fill(2)]);
const sub = generation => ({
  generation,
  joinedAt: 1,
  notifications: Object.fromEntries(['post', 'repost', 'reply', 'quote'].map(k => [k, { enabled: true, since: 1 }])),
});

function tempDir(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'x-avatar-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

test('X avatar URL validation, default detection, high-res normalization, and version identity', () => {
  const normal = 'https://pbs.twimg.com/profile_images/1955359038532653056/OSHY3ewP_normal.jpg';
  const sized = 'https://pbs.twimg.com/profile_images/1955359038532653056/OSHY3ewP_200x200.jpg?tag=1';
  const orig = 'https://pbs.twimg.com/profile_images/1955359038532653056/OSHY3ewP.jpg';

  assert.equal(validXAvatarUrl(normal), true);
  assert.equal(validXAvatarUrl(orig), true);
  assert.equal(isDefaultXAvatarUrl('https://abs.twimg.com/sticky/default_profile_images/default_profile_normal.png'), true);
  assert.equal(validXAvatarUrl('https://abs.twimg.com/sticky/default_profile_images/default_profile_normal.png'), false);

  for (const bad of [
    'http://pbs.twimg.com/profile_images/1/a.jpg',
    'https://pbs.twimg.com:443/profile_images/1/a.jpg',
    'https://user:pass@pbs.twimg.com/profile_images/1/a.jpg',
    'https://pbs.twimg.com/media/abc.jpg',
    'https://pbs.twimg.com/profile_images/../media/abc.jpg',
    'https://pbs.twimg.com/profile_images/%2e%2e/media/abc.jpg',
    'https://evil.example/profile_images/1/a.jpg',
  ]) {
    assert.equal(validXAvatarUrl(bad), false, bad);
    assert.throws(() => originalXAvatarUrl(bad), /X_UNEXPECTED_CDN_URL/);
  }

  assert.equal(originalXAvatarUrl(normal), orig);
  assert.equal(originalXAvatarUrl(sized), orig);
  assert.deepEqual(xAvatarCandidateUrls(normal), [
    orig,
    'https://pbs.twimg.com/profile_images/1955359038532653056/OSHY3ewP_400x400.jpg',
    normal,
  ]);

  const v1 = xAvatarVersionId('alice', normal);
  const v2 = xAvatarVersionId('alice', sized);
  assert.equal(v1.versionId, '1955359038532653056');
  assert.equal(v1.versionSource, 'profile_image_id');
  assert.equal(v1.pathHash, v2.pathHash);

  const hashV1 = xAvatarVersionId('alice', 'https://pbs.twimg.com/profile_images/legacy_folder/abc_bigger.png');
  const hashV2 = xAvatarVersionId('alice', 'https://pbs.twimg.com/profile_images/legacy_folder/abc_400x400.png');
  const otherUser = xAvatarVersionId('bob', 'https://pbs.twimg.com/profile_images/legacy_folder/abc_bigger.png');
  assert.equal(hashV1.versionSource, 'cdn_path_sha256');
  assert.equal(hashV1.versionId, hashV2.versionId);
  assert.notEqual(hashV1.versionId, otherUser.versionId);
});

test('Fx timeline and profile avatar extractors prioritize target user and fail closed on invalid payloads', () => {
  const rows = [
    { author: { screen_name: 'bob', avatar_url: 'https://pbs.twimg.com/profile_images/999/bob_normal.jpg' } },
    {
      author: { screen_name: 'charlie', avatar_url: 'https://pbs.twimg.com/profile_images/888/c_normal.jpg' },
      reposted_by: { screen_name: 'Alice', id: '42', avatar_url: 'https://pbs.twimg.com/profile_images/111/repost_200x200.jpg' },
    },
    {
      author: { screen_name: 'Alice', id: '42', avatar_url: 'https://pbs.twimg.com/profile_images/222/own_normal.jpg' },
    },
  ];
  const fromTimeline = extractFxAvatar(rows, 'alice');
  assert.equal(fromTimeline.versionId, '222');
  assert.equal(fromTimeline.userId, '42');
  assert.equal(fromTimeline.mediaUrl, 'https://pbs.twimg.com/profile_images/222/own.jpg');

  const fromRepostOnly = extractFxAvatar(rows.slice(0, 2), 'alice');
  assert.equal(fromRepostOnly.versionId, '111');

  assert.equal(extractFxAvatar([{ author: { screen_name: 'alice' } }], 'alice'), null);
  assert.throws(
    () => extractFxAvatar([{ author: { screen_name: 'alice', avatar_url: 'https://evil.example/a.jpg' } }], 'alice'),
    /X_UNEXPECTED_CDN_URL/,
  );

  const profile = normalizeFxProfileAvatar({
    code: 200,
    user: {
      screen_name: 'Alice',
      id: '42',
      avatar_url: 'https://pbs.twimg.com/profile_images/333/prof_normal.png',
      followers: 10,
      following: 5,
      tweets: 7,
    },
  }, 'alice', 1700000000000);
  assert.equal(profile.versionId, '333');
  assert.equal(profile.officialCounts.followers, 10);

  const defaultProfile = normalizeFxProfileAvatar({
    code: 200,
    user: {
      screen_name: 'alice',
      id: '42',
      avatar_url: 'https://abs.twimg.com/sticky/default_profile_images/default_profile_normal.png',
    },
  }, 'alice');
  assert.equal(defaultProfile.isDefault, true);

  assert.throws(() => normalizeFxProfileAvatar({ code: 404 }, 'alice'), /X_INVALID_PROFILE_RESPONSE/);
  assert.throws(() => normalizeFxProfileAvatar({ code: 200, user: { screen_name: 'bob', avatar_url: 'https://pbs.twimg.com/profile_images/1/a.jpg' } }, 'alice'), /X_PROFILE_USER_MISMATCH/);
  assert.throws(() => normalizeFxProfileAvatar({ code: 200, user: { screen_name: 'alice' } }, 'alice'), /X_AVATAR_URL_MISSING/);
});

test('XArchive downloads original avatar, falls back on 404, reuses existing files, and blocks unsafe paths or redirects', async t => {
  const root = tempDir(t);
  const requested = [];
  const archive = new XArchive({
    root,
    fetchImpl: async url => {
      requested.push(url);
      if (url.endsWith('/OSHY3ewP.jpg')) return new Response(null, { status: 404 });
      if (url.endsWith('/OSHY3ewP_400x400.jpg')) return new Response(png);
      return new Response(null, { status: 500 });
    },
  });
  const base = 'x/alice/avatar/00001_20261205_150000_JST_1955359038532653056';
  const item = {
    base,
    mediaUrl: 'https://pbs.twimg.com/profile_images/1955359038532653056/OSHY3ewP.jpg',
    fallbackUrls: [
      'https://pbs.twimg.com/profile_images/1955359038532653056/OSHY3ewP_400x400.jpg',
      'https://pbs.twimg.com/profile_images/1955359038532653056/OSHY3ewP_normal.jpg',
    ],
  };

  const first = await archive.downloadAvatar('alice', item);
  assert.equal(first.relativePath, `${base}.png`);
  assert.equal(first.bytes, png.length);
  assert.equal(first.reused, false);
  assert.equal(requested.length, 2);
  assert.equal(xAvatarFile(root, first), path.join(root, first.relativePath));

  const second = await archive.downloadAvatar('alice', item);
  assert.equal(second.reused, true);
  assert.equal(second.relativePath, first.relativePath);
  assert.equal(requested.length, 2);

  // Reject unsafe base and SSRF redirect
  await assert.rejects(
    archive.downloadAvatar('alice', { ...item, base: 'x/alice/avatar/../posts/1' }),
    /X_UNSAFE_PATH/,
  );
  const redirectArchive = new XArchive({
    root,
    fetchImpl: async () => new Response(null, { status: 302, headers: { location: 'https://127.0.0.1/secret.jpg' } }),
  });
  await assert.rejects(
    redirectArchive.downloadAvatar('alice', {
      base: 'x/alice/avatar/00002_20261205_150100_JST_999',
      mediaUrl: 'https://pbs.twimg.com/profile_images/999/a.jpg',
      fallbackUrls: [],
    }),
    /X_UNEXPECTED_CDN_URL/,
  );
});

test('XWatcher tracks avatar versions from timeline quietly, deduplicates, records reverts, and writes history.json', async t => {
  const dir = tempDir(t);
  const stateDir = path.join(dir, 'state');
  const root = path.join(dir, 'downloads');
  fs.mkdirSync(root);
  const settings = { ownerId: '100', allowedIds: ['100'], users: { 100: { xTargets: { alice: sub('gen1') } } }, xRequests: {} };

  const avatarUrls = [
    'https://pbs.twimg.com/profile_images/1001/first_200x200.jpg',
    'https://pbs.twimg.com/profile_images/1001/first_normal.jpg',
    'https://pbs.twimg.com/profile_images/2002/second_200x200.jpg',
    'https://pbs.twimg.com/profile_images/1001/first_400x400.jpg',
  ];
  let step = 0;
  let profileCalls = 0;
  let downloadCalls = 0;
  const fetchImpl = async url => {
    if (url.startsWith('https://api.fxtwitter.com/2/profile/alice/statuses')) {
      const avatarUrl = avatarUrls[step++];
      return new Response(JSON.stringify({
        code: 200,
        results: [{
          type: 'status',
          id: String(10 + step),
          author: { screen_name: 'alice', id: '42', avatar_url: avatarUrl },
          text: `post ${step}`,
          created_timestamp: 1700000000 + step,
        }],
      }));
    }
    if (url === 'https://api.fxtwitter.com/alice') {
      profileCalls++;
      return new Response(JSON.stringify({ code: 200, user: { screen_name: 'alice' } }));
    }
    if (url.startsWith('https://pbs.twimg.com/profile_images/')) {
      downloadCalls++;
      return new Response(jpeg);
    }
    throw Error('UNEXPECTED_URL_' + url);
  };

  const watcher = new XWatcher({
    stateDir,
    root,
    settings: () => settings,
    fetchImpl,
    env: { X_CHECK_INTERVAL_SECONDS: '60', X_AVATAR_ENABLED: '1', X_HEADER_ENABLED: '0', X_AVATAR_INTERVAL_SECONDS: '3600' },
  });

  const baseTime = Date.parse('2026-12-05T06:00:00Z');
  for (let i = 0; i < 4; i++) {
    const now = baseTime + i * 65000;
    await watcher.pollAccount('alice', now);
    await watcher.pollAvatar('alice', now);
    await watcher.archiveAvatars(now);
  }

  assert.equal(profileCalls, 0, 'timeline avatar extraction avoids extra profile API calls');
  assert.equal(downloadCalls, 2, 'same version deduplicates and revert does not redownload');

  const avatar = watcher.account('alice').avatar;
  assert.equal(avatar.baseline, true);
  assert.equal(avatar.currentVersion, '1001');
  assert.equal(Object.keys(avatar.records).length, 2);
  assert.equal(avatar.history.length, 3);
  assert.equal(avatar.history[2].reverted, true);
  assert.equal(avatar.historyDirty, false);

  const historyPath = path.join(root, 'x/alice/avatar/history.json');
  const history = JSON.parse(fs.readFileSync(historyPath, 'utf8'));
  assert.equal(history.platform, 'x');
  assert.equal(history.username, 'alice');
  assert.equal(history.userId, '42');
  assert.equal(history.currentVersion, '1001');
  assert.equal(history.versions.length, 2);
  assert.equal(history.history.length, 3);
  assert.ok(history.versions.every(v => v.relativePath?.startsWith('avatar/') && fs.existsSync(path.join(root, 'x/alice', v.relativePath))));

  // Avatar archiving is quiet: no Telegram events emitted for avatars.
  const eventDir = path.join(stateDir, 'x/events');
  const emitted = fs.existsSync(eventDir) ? fs.readdirSync(eventDir) : [];
  assert.equal(emitted.length, 0);

  const healthTarget = watcher.health(baseTime + 300000).targets[0];
  assert.equal(healthTarget.failures, 0);
  assert.equal(healthTarget.avatar.versions, 2);
  assert.equal(healthTarget.avatar.pending, 0);
  assert.equal(healthTarget.avatar.currentVersion, '1001');
});

test('XWatcher polls profile API for zero-post accounts, isolates failures, handles defaults, and validates persisted avatar state', async t => {
  const dir = tempDir(t);
  const stateDir = path.join(dir, 'state');
  const root = path.join(dir, 'downloads');
  fs.mkdirSync(root);
  const settings = { ownerId: '100', allowedIds: ['100'], users: { 100: { xTargets: { alice: sub('gen1') } } }, xRequests: {} };

  let mode = 'profile';
  const fetchImpl = async url => {
    if (url.startsWith('https://api.fxtwitter.com/2/profile/alice/statuses')) {
      return new Response(JSON.stringify({ code: 200, results: [] }));
    }
    if (url === 'https://api.fxtwitter.com/alice') {
      if (mode === 'error') return new Response('{}', { status: 503 });
      if (mode === 'default') {
        return new Response(JSON.stringify({
          code: 200,
          user: { screen_name: 'alice', id: '77', avatar_url: 'https://abs.twimg.com/sticky/default_profile_images/default_profile_normal.png' },
        }));
      }
      return new Response(JSON.stringify({
        code: 200,
        user: { screen_name: 'alice', id: '77', avatar_url: 'https://pbs.twimg.com/profile_images/555/zero_normal.jpg', followers: 12 },
      }));
    }
    if (url === 'https://pbs.twimg.com/profile_images/555/zero.jpg') return new Response(jpeg);
    throw Error('UNEXPECTED_' + url);
  };

  assert.throws(
    () => new XWatcher({ stateDir, root, settings: () => settings, fetchImpl, env: { X_AVATAR_INTERVAL_SECONDS: '10' } }),
    /X_INVALID_AVATAR_INTERVAL/,
  );

  const watcher = new XWatcher({
    stateDir,
    root,
    settings: () => settings,
    fetchImpl,
    env: { X_CHECK_INTERVAL_SECONDS: '60', X_AVATAR_ENABLED: '1', X_AVATAR_INTERVAL_SECONDS: '300' },
  });

  const t0 = Date.parse('2026-12-05T07:00:00Z');
  await watcher.pollAccount('alice', t0);
  await watcher.pollAvatar('alice', t0);
  await watcher.archiveAvatars(t0);
  assert.equal(watcher.account('alice').avatar.currentVersion, '555');
  assert.equal(watcher.account('alice').officialCounts.followers, 12);

  // Profile failure is isolated from post monitor failures.
  mode = 'error';
  const t1 = t0 + 301000;
  await watcher.pollAvatar('alice', t1);
  assert.equal(watcher.account('alice').failures, 0);
  assert.equal(watcher.account('alice').avatar.failures, 1);

  // Reset to default avatar clears currentVersion and records history without downloading.
  mode = 'default';
  const t2 = watcher.account('alice').avatar.nextAt;
  await watcher.pollAvatar('alice', t2);
  await watcher.archiveAvatars(t2);
  assert.equal(watcher.account('alice').avatar.currentVersion, null);
  assert.equal(watcher.account('alice').avatar.history.at(-1).isDefault, true);

  // Legacy state without avatar upgrades cleanly; corrupt avatar state fails closed.
  const workerFile = path.join(stateDir, 'x/worker.json');
  const saved = JSON.parse(fs.readFileSync(workerFile, 'utf8'));
  delete saved.accounts.alice.avatar;
  fs.writeFileSync(workerFile, JSON.stringify(saved));
  const upgraded = new XWatcher({ stateDir, root, settings: () => settings, fetchImpl, env: { X_CHECK_INTERVAL_SECONDS: '60' } });
  assert.equal(upgraded.account('alice').avatar, undefined);

  saved.accounts.alice.avatar = { broken: true };
  fs.writeFileSync(workerFile, JSON.stringify(saved));
  assert.throws(
    () => new XWatcher({ stateDir, root, settings: () => settings, fetchImpl, env: { X_CHECK_INTERVAL_SECONDS: '60' } }),
    /X_WORKER_HISTORY_INVALID/,
  );
});

test('X header_photo validates banner URLs, prefers 1500x500 with fallback, tracks changes/reverts/clear, and shares zero-post profile fetch', async t => {
  const base = 'https://pbs.twimg.com/profile_banners/783214/1690175171';
  assert.equal(validXHeaderUrl(base), true);
  assert.equal(validXHeaderUrl(`${base}/1500x500`), true);
  for (const bad of [
    'http://pbs.twimg.com/profile_banners/783214/1690175171',
    'https://pbs.twimg.com/profile_images/783214/a.jpg',
    'https://pbs.twimg.com/profile_banners/783214',
    'https://pbs.twimg.com/profile_banners/783214/../1690175171',
    'https://evil.example/profile_banners/783214/1690175171',
  ]) {
    assert.equal(validXHeaderUrl(bad), false, bad);
    assert.throws(() => canonicalXHeaderUrl(bad), /X_UNEXPECTED_CDN_URL/);
  }
  assert.equal(canonicalXHeaderUrl(`${base}/web_retina?tag=1`), base);
  assert.deepEqual(xHeaderCandidateUrls(base), [
    `${base}/1500x500`,
    `${base}/1080x360`,
    `${base}/600x200`,
    base,
  ]);
  const v1 = xHeaderVersionId('alice', `${base}/600x200`);
  assert.equal(v1.versionId, '1690175171');
  assert.equal(v1.versionSource, 'profile_banner_id');
  const vHash = xHeaderVersionId('alice', 'https://pbs.twimg.com/profile_banners/783214/legacy_key/600x200');
  assert.equal(vHash.versionSource, 'cdn_path_sha256');

  assert.equal(extractFxHeader([{ author: { screen_name: 'alice' } }], 'alice'), null);
  assert.equal(
    extractFxHeader([{ author: { screen_name: 'alice', avatar_url: 'https://pbs.twimg.com/profile_images/1/a.jpg' } }], 'alice'),
    null,
    'avatar_url alone without banner_url/profile_banner_url must not falsely report isEmpty',
  );
  assert.equal(extractFxHeader([{ author: { screen_name: 'alice', banner_url: null } }], 'alice').isEmpty, true);
  assert.throws(
    () => extractFxHeader([{ author: { screen_name: 'alice', banner_url: 'https://evil.example/profile_banners/1/2' } }], 'alice'),
    /X_UNEXPECTED_CDN_URL/,
  );
  assert.equal(
    normalizeFxProfileHeader({ code: 200, user: { screen_name: 'alice', banner_url: null } }, 'alice').isEmpty,
    true,
  );

  // Download fallback: 1500x500 -> 404 -> 1080x360 succeeds
  const root = tempDir(t);
  const urls = [];
  const archive = new XArchive({
    root,
    fetchImpl: async url => {
      urls.push(url);
      if (url.endsWith('/1500x500')) return new Response(null, { status: 404 });
      if (url.endsWith('/1080x360')) return new Response(jpeg);
      return new Response(null, { status: 500 });
    },
  });
  const headerBase = 'x/alice/header/00001_20261205_153000_JST_1690175171';
  const savedHeader = await archive.downloadHeader('alice', {
    base: headerBase,
    mediaUrl: `${base}/1500x500`,
    fallbackUrls: [`${base}/1080x360`, `${base}/600x200`, base],
  });
  assert.equal(savedHeader.relativePath, `${headerBase}.jpg`);
  assert.equal(urls.length, 2);
  assert.equal(xHeaderFile(root, savedHeader), path.join(root, savedHeader.relativePath));

  // Watcher timeline + change + revert + clear + zero-post shared profile poll
  const dir = tempDir(t);
  const stateDir = path.join(dir, 'state');
  const dlRoot = path.join(dir, 'downloads');
  fs.mkdirSync(dlRoot);
  const settings = {
    ownerId: '100',
    allowedIds: ['100'],
    users: { 100: { xTargets: { alice: sub('gen1'), bob: sub('gen2') } } },
    xRequests: {},
  };
  const aliceBanners = [
    'https://pbs.twimg.com/profile_banners/42/1700000001',
    'https://pbs.twimg.com/profile_banners/42/1700000001/600x200',
    'https://pbs.twimg.com/profile_banners/42/1700000002',
    'https://pbs.twimg.com/profile_banners/42/1700000001',
    null,
  ];
  let step = 0;
  let bobProfileCalls = 0;
  let headerDownloads = 0;
  const fetchImpl = async url => {
    if (url.startsWith('https://api.fxtwitter.com/2/profile/alice/statuses')) {
      const banner = aliceBanners[step++];
      return new Response(JSON.stringify({
        code: 200,
        results: [{
          type: 'status',
          id: String(100 + step),
          author: {
            screen_name: 'alice',
            id: '42',
            avatar_url: 'https://pbs.twimg.com/profile_images/1001/a_normal.jpg',
            banner_url: banner,
          },
          text: `post ${step}`,
          created_timestamp: 1700000000 + step,
        }],
      }));
    }
    if (url.startsWith('https://api.fxtwitter.com/2/profile/bob/statuses')) {
      return new Response(JSON.stringify({ code: 200, results: [] }));
    }
    if (url === 'https://api.fxtwitter.com/bob') {
      bobProfileCalls++;
      return new Response(JSON.stringify({
        code: 200,
        user: {
          screen_name: 'bob',
          id: '99',
          avatar_url: 'https://pbs.twimg.com/profile_images/2001/b_normal.jpg',
          banner_url: 'https://pbs.twimg.com/profile_banners/99/1700000099',
        },
      }));
    }
    if (url.startsWith('https://pbs.twimg.com/profile_images/')) return new Response(jpeg);
    if (url.startsWith('https://pbs.twimg.com/profile_banners/')) {
      headerDownloads++;
      return new Response(png);
    }
    throw Error('UNEXPECTED_' + url);
  };

  assert.throws(
    () => new XWatcher({ stateDir, root: dlRoot, settings: () => settings, fetchImpl, env: { X_HEADER_INTERVAL_SECONDS: '10' } }),
    /X_INVALID_HEADER_INTERVAL/,
  );

  const watcher = new XWatcher({
    stateDir,
    root: dlRoot,
    settings: () => settings,
    fetchImpl,
    env: { X_CHECK_INTERVAL_SECONDS: '60', X_AVATAR_ENABLED: '1', X_HEADER_ENABLED: '1', X_HEADER_INTERVAL_SECONDS: '3600' },
  });

  const t0 = Date.parse('2026-12-05T07:30:00Z');
  for (let i = 0; i < aliceBanners.length; i++) {
    const now = t0 + i * 65000;
    await watcher.pollAccount('alice', now);
    await watcher.pollAvatar('alice', now);
    await watcher.archiveAvatars(now);
    await watcher.archiveHeaders(now);
  }
  await watcher.pollAccount('bob', t0);
  await watcher.pollAvatar('bob', t0);
  await watcher.archiveAvatars(t0);
  await watcher.archiveHeaders(t0);

  assert.equal(bobProfileCalls, 1, 'avatar and header share a single profile API call for zero-post accounts');
  assert.equal(headerDownloads, 3, '2 versions for alice + 1 version for bob');

  const aliceHeader = watcher.account('alice').header;
  assert.equal(aliceHeader.currentVersion, null);
  assert.equal(Object.keys(aliceHeader.records).length, 2);
  assert.equal(aliceHeader.history.length, 4);
  assert.equal(aliceHeader.history[2].reverted, true);
  assert.equal(aliceHeader.history[3].isEmpty, true);
  assert.equal(aliceHeader.historyDirty, false);

  const history = JSON.parse(fs.readFileSync(path.join(dlRoot, 'x/alice/header/history.json'), 'utf8'));
  assert.equal(history.kind, 'header');
  assert.equal(history.versions.length, 2);
  assert.ok(history.versions.every(v => v.relativePath?.startsWith('header/') && fs.existsSync(path.join(dlRoot, 'x/alice', v.relativePath))));

  const bobHealth = watcher.health(t0 + 1000).targets.find(item => item.username === 'bob');
  assert.equal(bobHealth.header.versions, 1);
  assert.equal(bobHealth.header.currentVersion, '1700000099');

  // Corrupt persisted header state fails closed.
  const workerFile = path.join(stateDir, 'x/worker.json');
  const persisted = JSON.parse(fs.readFileSync(workerFile, 'utf8'));
  persisted.accounts.bob.header = { broken: true };
  fs.writeFileSync(workerFile, JSON.stringify(persisted));
  assert.throws(
    () => new XWatcher({ stateDir, root: dlRoot, settings: () => settings, fetchImpl, env: { X_CHECK_INTERVAL_SECONDS: '60' } }),
    /X_WORKER_HISTORY_INVALID/,
  );
});

test('vxTwitter profile fallback recovers avatar on FxTwitter 404, guards stale cache, and preserves header state', async t => {
  const vxOk = normalizeVxProfileAvatar({
    screen_name: 'Alice',
    id: 1234567890123456789,
    profile_image_url: 'https://pbs.twimg.com/profile_images/444/vx_normal.jpg',
    tweet_count: 88,
    followers_count: 120,
    following_count: 45,
    fetched_on: 1700000100,
  }, 'alice', 1700000200000);
  assert.equal(vxOk.versionId, '444');
  assert.equal(vxOk.userId, null, 'numeric vxTwitter id is ignored to avoid 64-bit precision loss');
  assert.equal(vxOk.fetchedAt, 1700000100000);
  assert.equal(vxOk.officialCounts.posts, 88);
  assert.equal(vxOk.officialCounts.followers, 120);
  assert.equal(vxOk.officialCounts.source, 'profile_query');

  assert.throws(() => normalizeVxProfileAvatar({ screen_name: 'bob', profile_image_url: 'https://pbs.twimg.com/profile_images/1/a.jpg' }, 'alice'), /X_PROFILE_USER_MISMATCH/);
  assert.throws(() => normalizeVxProfileAvatar({ screen_name: 'alice' }, 'alice'), /X_AVATAR_URL_MISSING/);
  assert.throws(() => normalizeVxProfileAvatar({ screen_name: 'alice', profile_image_url: 'https://evil.example/a.jpg' }, 'alice'), /X_UNEXPECTED_CDN_URL/);

  const dir = tempDir(t);
  const stateDir = path.join(dir, 'state');
  const root = path.join(dir, 'downloads');
  fs.mkdirSync(root);
  const settings = { ownerId: '100', allowedIds: ['100'], users: { 100: { xTargets: { alice: sub('gen1') } } }, xRequests: {} };

  const t0 = Date.parse('2026-12-05T08:00:00Z');
  let vxCalls = 0;
  let vxAvatar = 'https://pbs.twimg.com/profile_images/6001/fresh_normal.jpg';
  let vxFetchedOn = Math.floor(t0 / 1000) + 100;
  let vxTweets = 50;
  const fetchImpl = async url => {
    if (url.startsWith('https://api.fxtwitter.com/2/profile/alice/statuses')) {
      return new Response(JSON.stringify({
        code: 200,
        results: [{
          type: 'status',
          id: '10',
          author: {
            screen_name: 'alice',
            id: '42',
            avatar_url: 'https://pbs.twimg.com/profile_images/5001/init_normal.jpg',
            banner_url: 'https://pbs.twimg.com/profile_banners/42/1700000050',
            tweets: 49,
          },
          text: 'hello',
          created_timestamp: Math.floor(t0 / 1000),
        }],
      }));
    }
    if (url === 'https://api.fxtwitter.com/alice') {
      return new Response(JSON.stringify({ code: 404, message: 'User not found' }), { status: 404 });
    }
    if (url.startsWith('https://api.vxtwitter.com/alice?t=')) {
      vxCalls++;
      return new Response(JSON.stringify({
        screen_name: 'alice',
        profile_image_url: vxAvatar,
        tweet_count: vxTweets,
        followers_count: 300,
        fetched_on: vxFetchedOn,
      }));
    }
    if (url.startsWith('https://pbs.twimg.com/profile_images/')) return new Response(jpeg);
    if (url.startsWith('https://pbs.twimg.com/profile_banners/')) return new Response(png);
    throw Error('UNEXPECTED_' + url);
  };

  const watcher = new XWatcher({
    stateDir,
    root,
    settings: () => settings,
    fetchImpl,
    env: { X_CHECK_INTERVAL_SECONDS: '60', X_AVATAR_ENABLED: '1', X_HEADER_ENABLED: '1', X_AVATAR_INTERVAL_SECONDS: '300', X_HEADER_INTERVAL_SECONDS: '300' },
  });

  // Establish initial avatar + header from FxTwitter timeline
  await watcher.pollAccount('alice', t0);
  await watcher.archiveAvatars(t0);
  await watcher.archiveHeaders(t0);
  assert.equal(watcher.account('alice').avatar.currentVersion, '5001');
  assert.equal(watcher.account('alice').header.currentVersion, '1700000050');

  // Next profile poll: FxTwitter profile returns 404 -> vxTwitter recovers fresh avatar without clearing header
  const t1 = t0 + 301000;
  vxFetchedOn = Math.floor(t1 / 1000);
  await watcher.pollAvatar('alice', t1);
  await watcher.archiveAvatars(t1);
  assert.equal(vxCalls, 1);
  assert.equal(watcher.account('alice').avatar.failures, 0);
  assert.equal(watcher.account('alice').avatar.currentVersion, '6001');
  assert.equal(watcher.account('alice').officialCounts.posts, 50);
  assert.equal(watcher.account('alice').header.currentVersion, '1700000050', 'vxTwitter fallback must never clear existing banner');
  assert.equal(watcher.account('alice').header.failures, 1);

  // Stale vxTwitter edge cache (older fetched_on) must NOT revert current avatar or regress official counts
  const t2 = t1 + 301000;
  vxAvatar = 'https://pbs.twimg.com/profile_images/5001/init_normal.jpg';
  vxFetchedOn = Math.floor(t0 / 1000) - 3600;
  vxTweets = 45;
  await watcher.pollAvatar('alice', t2);
  assert.equal(vxCalls, 2);
  assert.equal(watcher.account('alice').avatar.currentVersion, '6001', 'stale vxTwitter cache must not revert avatar');
  assert.equal(watcher.account('alice').avatar.failures, 0);
  assert.equal(watcher.account('alice').officialCounts.posts, 50, 'stale vxTwitter cache must not regress tweet count');
});

test('avatar and header check failures retry every 5 minutes without exponential backoff while successes keep 1-hour interval', async t => {
  const dir = tempDir(t);
  const stateDir = path.join(dir, 'state');
  const root = path.join(dir, 'downloads');
  fs.mkdirSync(root);
  const settings = { ownerId: '100', allowedIds: ['100'], users: { 100: { xTargets: { alice: sub('gen1') } } }, xRequests: {} };

  let mode = 'http_error';
  const fetchImpl = async url => {
    if (url === 'https://api.fxtwitter.com/alice') {
      if (mode === 'http_error') return new Response('{}', { status: 503 });
      if (mode === 'parse_error') return new Response(JSON.stringify({ code: 200, user: { screen_name: 'alice', banner_url: 'https://evil.example/profile_banners/1/2' } }));
      return new Response(JSON.stringify({
        code: 200,
        user: {
          screen_name: 'alice',
          id: '42',
          avatar_url: 'https://pbs.twimg.com/profile_images/7001/ok_normal.jpg',
          banner_url: 'https://pbs.twimg.com/profile_banners/42/1700000070',
        },
      }));
    }
    if (url.startsWith('https://api.vxtwitter.com/alice?t=')) {
      return new Response('{}', { status: 503 });
    }
    throw Error('UNEXPECTED_' + url);
  };

  const watcher = new XWatcher({
    stateDir,
    root,
    settings: () => settings,
    fetchImpl,
    env: { X_CHECK_INTERVAL_SECONDS: '300', X_AVATAR_ENABLED: '1', X_HEADER_ENABLED: '1', X_AVATAR_INTERVAL_SECONDS: '3600', X_HEADER_INTERVAL_SECONDS: '3600' },
  });

  let now = Date.parse('2026-12-10T03:00:00Z');
  for (let i = 1; i <= 5; i++) {
    mode = i === 5 ? 'parse_error' : 'http_error';
    await watcher.pollAvatar('alice', now);
    const acc = watcher.account('alice');
    assert.equal(acc.avatar.failures, i);
    assert.equal(acc.header.failures, i);
    assert.equal(acc.avatar.nextAt, now + 300000, `avatar failure #${i} must retry in 5 minutes`);
    assert.equal(acc.header.nextAt, now + 300000, `header failure #${i} must retry in 5 minutes`);
    now += 300000;
  }

  mode = 'ok';
  await watcher.pollAvatar('alice', now);
  const acc = watcher.account('alice');
  assert.equal(acc.avatar.failures, 0);
  assert.equal(acc.header.failures, 0);
  assert.equal(acc.avatar.nextAt, now + 3600000, 'successful avatar check stays at 1 hour');
  assert.equal(acc.header.nextAt, now + 3600000, 'successful header check stays at 1 hour');
});
