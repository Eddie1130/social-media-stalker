import { createHash } from 'node:crypto';
import { isOfficialCount } from '../shared/official-counts.mjs';

export const xKinds = ['post', 'repost', 'reply', 'quote'];
export const validXUsername = name => typeof name === 'string' && /^[a-z0-9_]{1,15}$/.test(name);
export const xAvatarIdOK = value => typeof value === 'string' && /^(?:\d{1,30}|sha256_[a-f0-9]{32})$/.test(value);
export const xHeaderIdOK = xAvatarIdOK;
const object = value => value && typeof value === 'object' && !Array.isArray(value);
const reserved = new Set(['home', 'explore', 'search', 'settings', 'messages', 'notifications', 'i', 'intent', 'login', 'logout', 'signup', 'share', 'compose', 'privacy', 'tos']);
const handle = value => String(value || '').replace(/^@/, '').toLowerCase();
const hasExplicitPort = value => /^https:\/\/[^/]+:\d+(?:\/|$)/i.test(value);
const hasTraversal = pathname => pathname.split('/').some(part => part === '.' || part === '..') || /%2e/i.test(pathname);
const avatarSizeSuffix = /_(?:normal|bigger|mini|x96|\d+x\d+)(?=\.[a-z0-9]+$)/i;
const bannerSizeSuffix = /\/(?:1500x500|1080x360|600x200|300x100|web|web_retina|mobile|mobile_retina|ipad|ipad_retina)$/i;
function id(value) {
  // Reject numeric IDs: precision might already have been lost by JSON parsing.
  if (typeof value !== 'string' || !/^[1-9]\d{0,24}$/.test(value)) throw Error('X_INVALID_STATUS_ID');
  return value;
}
function username(value) { const name = handle(value); if (!validXUsername(name)) throw Error('X_INVALID_USERNAME'); return name; }

export function parseXLink(value) {
  if (typeof value !== 'string' || /[\\\s]/.test(value) || hasExplicitPort(value) || /\/(?:\.|%2e){1,2}(?:\/|%2f|$)/i.test(value)) throw Error('X_INVALID_LINK');
  let url;
  try { url = new URL(value); } catch { throw Error('X_INVALID_LINK'); }
  const hostname = url.hostname.replace(/^(?:www|mobile|m)\./, '');
  if (url.protocol !== 'https:' || url.username || url.password || url.port || !['x.com', 'twitter.com', 'fxtwitter.com'].includes(hostname)) throw Error('X_INVALID_LINK');
  const match = /^\/([A-Za-z0-9_]{1,15})(?:\/status\/([1-9]\d{0,24}))?\/?$/.exec(url.pathname);
  if (!match) throw Error('X_INVALID_LINK');
  const name = match[1].toLowerCase();
  if (reserved.has(name) && !(name === 'i' && match[2])) throw Error('X_INVALID_LINK');
  return match[2] ? { kind: 'post', username: name, statusId: match[2], url: `https://x.com/${name}/status/${match[2]}` }
    : { kind: 'profile', username: name, url: `https://x.com/${name}` };
}

export function xLinks(text) {
  const urls = String(text).match(/https?:\/\/[^\s<>]+/gi) || [];
  const relevant = urls.filter(value => {
    try { return /^(?:(?:www|mobile|m)\.)?(?:x\.com|twitter\.com|fxtwitter\.com)$/i.test(new URL(value).hostname); } catch { return false; }
  });
  if (relevant.length > 10) throw Error('X_TOO_MANY_LINKS');
  return relevant.map(value => parseXLink(value.replace(/[),.!?;，。！？」】]+$/, '')));
}

function timestamp(value) {
  if (typeof value === 'number' && Number.isFinite(value)) return value >= 1e12 ? value : value * 1000;
  if (typeof value === 'string' && /^\d+(?:\.\d+)?$/.test(value)) return timestamp(Number(value));
  const ms = typeof value === 'string' ? Date.parse(value) : NaN;
  return Number.isFinite(ms) ? ms : null;
}
export function quotedPost(raw) {
  const quote = raw?.quote ?? raw?.quoted_tweet;
  if (!object(quote)) return undefined;
  const author = handle(quote.author?.screen_name ?? quote.username);
  return {
    author: validXUsername(author) ? author : undefined,
    statusId: typeof quote.id === 'string' && /^[1-9]\d{0,24}$/.test(quote.id) ? quote.id : undefined,
    publishedAt: timestamp(quote.created_timestamp ?? quote.created_at ?? quote.date),
    text: quote.text ?? quote.raw_text?.text,
  };
}

function originalPhoto(value) {
  try { const url = new URL(value); if (url.hostname === 'pbs.twimg.com') url.searchParams.set('name', 'orig'); return url.href; }
  catch { return String(value || ''); }
}
const isPlaylistUrl = value => typeof value === 'string' && /\.m3u8(?:\?|$)/i.test(value);
function bestVideo(video) {
  const variants = (Array.isArray(video?.variants) ? video.variants : [])
    .filter(v => object(v) && typeof v.url === 'string' && !isPlaylistUrl(v.url) && (/mp4/i.test(v.content_type || v.contentType || '') || /\.mp4(?:\?|$)/i.test(v.url)))
    .sort((a, b) => Number(b.bitrate || 0) - Number(a.bitrate || 0));
  if (variants[0]?.url) return variants[0].url;
  for (const candidate of [video?.best_url, video?.video_url, video?.url]) {
    if (typeof candidate === 'string' && candidate && !isPlaylistUrl(candidate)) return candidate;
  }
  return null;
}
function mediaBlock(media, sourceId) {
  if (!object(media)) return [];
  let rows;
  if (Array.isArray(media.all)) rows = media.all;
  else if (Array.isArray(media.ordered)) rows = media.ordered;
  else rows = [...(media.photos || media.images || []).map(photo => typeof photo === 'string' ? { type: 'photo', url: photo } : { ...photo, type: 'photo' }),
    ...(media.videos || []).map(video => ({ ...video, type: 'video' })), ...(media.animated_gifs || []).map(video => ({ ...video, type: 'video' }))];
  // Python's historical format groups images/videos. Per-type identities allow
  // that format to reuse Fx's interleaved media without shifting later files.
  let photoIndex = 0, videoIndex = 1000;
  return rows.map(row => {
    if (!object(row)) throw Error('X_INVALID_MEDIA');
    const mediaType = ['photo', 'image'].includes(row.type) ? 1 : ['video', 'gif', 'animated_gif'].includes(row.type) ? 2 : null;
    if (!mediaType) throw Error('X_UNSUPPORTED_MEDIA');
    const url = mediaType === 1 ? originalPhoto(row.url) : bestVideo(row);
    if (typeof url !== 'string' || !url) throw Error('X_INVALID_MEDIA');
    return { url, mediaType, sourceId, index: mediaType === 1 ? ++photoIndex : ++videoIndex, ...(Number.isFinite(row.width) ? { width: row.width } : {}), ...(Number.isFinite(row.height) ? { height: row.height } : {}) };
  });
}
function collectFxMedia(post) {
  const result = mediaBlock(post.media, id(post.id));
  if (object(post.quote) && post.quote.id) result.push(...mediaBlock(post.quote.media, id(post.quote.id)));
  return result;
}
function fxEvent(post, target, { manual = false } = {}) {
  if (!object(post)) throw Error('X_INVALID_STATUS');
  const statusId = id(post.id), author = username(post.author?.screen_name);
  const reposter = handle(post.reposted_by?.screen_name), repost = reposter === target;
  if (!manual && !repost && author !== target) return null;
  const rawText = String(post.raw_text?.text ?? post.text ?? '');
  const isReply = !!post.replying_to?.status || (Number(post.raw_text?.display_text_range?.[0]) > 0 && /^@[A-Za-z0-9_]+(?:\s|$)/.test(rawText));
  const kind = repost ? 'repost' : isReply ? 'reply' : post.quote ? 'quote' : 'post';
  return { targetUsername: target, statusId, authorUsername: author, kind, text: String(post.text ?? rawText),
    url: `https://x.com/${author}/status/${statusId}`, publishedAt: timestamp(post.created_timestamp ?? post.created_at),
    media: collectFxMedia(post), raw: post };
}

export function normalizeFxTimeline(payload, targetUsername) {
  const target = username(targetUsername);
  if (!object(payload) || (payload.code !== undefined && ![200, 204].includes(Number(payload.code))) || !Array.isArray(payload.results)) throw Error('X_INVALID_TIMELINE_RESPONSE');
  const rows = payload.results.flatMap(row => {
    if (row?.type === 'thread') { if (!Array.isArray(row.statuses)) throw Error('X_INVALID_TIMELINE_RESPONSE'); return row.statuses; }
    return [row];
  });
  const output = [], seen = new Set();
  for (const row of rows) {
    if (row?.type && row.type !== 'status') continue;
    const event = fxEvent(row, target);
    if (event && !seen.has(`${event.kind}:${event.statusId}`)) { output.push(event); seen.add(`${event.kind}:${event.statusId}`); }
  }
  return output;
}

export function fxOfficialCounts(rows, target, observedAt = Date.now()) {
  const counts = {}, extra = {};
  for (const row of rows) {
    for (const author of [row?.author, row?.reposted_by]) {
      if (!author || handle(author.screen_name) !== target) continue;
      const candidates = {
        posts: [author.statuses, author.tweets, author.statuses_count], mediaPosts: [author.media_count],
        followers: [author.followers, author.followers_count],
        following: [author.following, author.friends_count], likes: [author.likes, author.favourites_count],
      };
      for (const [key, values] of Object.entries(candidates)) {
        const count = values.find(isOfficialCount);
        if (count !== undefined) counts[key] ??= count;
      }
      if (isOfficialCount(author.listed_count)) extra.listed ??= author.listed_count;
    }
  }
  if (!Object.keys(counts).length && !Object.keys(extra).length) return undefined;
  return { ...counts, observedAt, source: 'fxtwitter_timeline', ...(Object.keys(extra).length ? { extra } : {}) };
}

export function xArchiveCategory(event) {
  if (!xKinds.includes(event?.kind) || !Array.isArray(event.media)) return undefined;
  if (event.kind === 'repost' && event.authorUsername !== event.targetUsername) return 'reposts';
  return event.media.some(item => item?.sourceId === event.statusId) ? 'ownMediaPosts' : 'nonRepostPosts';
}

export function normalizeFxPost(payload, link) {
  if (!object(payload) || (payload.code !== undefined && Number(payload.code) !== 200) || link?.kind !== 'post') throw Error('X_INVALID_POST_RESPONSE');
  const event = fxEvent(payload.tweet, username(link.username), { manual: true });
  if (event.statusId !== link.statusId) throw Error('X_POST_ID_MISMATCH');
  return event;
}

function vxMediaToFx(mediaExtended) {
  if (!Array.isArray(mediaExtended)) return { all: [] };
  const all = mediaExtended.map(item => {
    if (!object(item)) throw Error('X_INVALID_MEDIA');
    const type = item.type === 'image' ? 'photo' : item.type;
    return {
      type,
      url: item.url,
      ...(Number.isFinite(item.size?.width) ? { width: item.size.width } : {}),
      ...(Number.isFinite(item.size?.height) ? { height: item.size.height } : {}),
      ...(typeof item.altText === 'string' && item.altText.trim() ? { altText: item.altText } : {}),
    };
  });
  return { all };
}

function vxTweetToFx(tweet, depth = 0) {
  if (!object(tweet)) throw Error('X_INVALID_STATUS');
  const fx = {
    source: 'vxtwitter',
    id: id(tweet.tweetID),
    author: {
      screen_name: username(tweet.user_screen_name),
      ...(typeof tweet.user_name === 'string' ? { name: tweet.user_name } : {}),
      ...(typeof tweet.user_profile_image_url === 'string' ? { avatar_url: tweet.user_profile_image_url } : {}),
    },
    text: String(tweet.text ?? ''),
    created_timestamp: timestamp(tweet.date_epoch ?? tweet.date),
    ...(tweet.replyingToID ? {
      replying_to: {
        status: String(tweet.replyingToID),
        ...(typeof tweet.replyingTo === 'string' ? { screen_name: tweet.replyingTo } : {}),
      },
    } : {}),
    media: vxMediaToFx(tweet.media_extended),
  };
  if (depth < 1 && object(tweet.qrt) && tweet.qrt.tweetID) {
    fx.quote = vxTweetToFx(tweet.qrt, depth + 1);
  }
  return fx;
}

export function normalizeVxPost(payload, link) {
  if (!object(payload) || link?.kind !== 'post' || typeof payload.tweetID !== 'string') throw Error('X_INVALID_POST_RESPONSE');
  const event = fxEvent(vxTweetToFx(payload), username(link.username), { manual: true });
  if (event.statusId !== link.statusId) throw Error('X_POST_ID_MISMATCH');
  return event;
}

export function vxOfficialCounts(payload, target, observedAt = Date.now()) {
  if (!object(payload) || handle(payload.screen_name) !== target) return undefined;
  const counts = {};
  const candidates = {
    posts: [payload.tweet_count],
    mediaPosts: [payload.media_count],
    followers: [payload.followers_count],
    following: [payload.following_count],
    likes: [payload.likes_count],
  };
  for (const [key, values] of Object.entries(candidates)) {
    const count = values.find(isOfficialCount);
    if (count !== undefined) counts[key] = count;
  }
  if (!Object.keys(counts).length) return undefined;
  return { ...counts, observedAt, source: 'profile_query' };
}

export function normalizeVxProfileAvatar(payload, targetUsername, observedAt = Date.now()) {
  const target = username(targetUsername);
  if (!object(payload) || typeof payload.screen_name !== 'string') {
    throw Error('X_INVALID_PROFILE_RESPONSE');
  }
  if (username(payload.screen_name) !== target) throw Error('X_PROFILE_USER_MISMATCH');
  // Omit vxTwitter's numeric user id: JSON numbers lose 64-bit snowflake precision.
  const candidate = buildAvatarCandidate({ profile_image_url_https: payload.profile_image_url }, target, 'vxtwitter_profile');
  if (!candidate) throw Error('X_AVATAR_URL_MISSING');
  const fetchedAt = timestamp(payload.fetched_on);
  const effectiveObservedAt = Number.isSafeInteger(fetchedAt) && fetchedAt > 0 ? fetchedAt : observedAt;
  const officialCounts = vxOfficialCounts(payload, target, effectiveObservedAt);
  return {
    ...candidate,
    ...(Number.isSafeInteger(fetchedAt) && fetchedAt > 0 ? { fetchedAt } : {}),
    ...(officialCounts ? { officialCounts } : {}),
  };
}

export function normalizeHistory(record, targetUsername) {
  const target = username(targetUsername);
  if (!object(record) || username(record.username) !== target) throw Error('X_HISTORY_AUTHOR_MISMATCH');
  const repost = object(record.retweeted_tweet), source = repost ? record.retweeted_tweet : record;
  const statusId = id(source.id), author = username(source.username || target);
  const media = mediaBlock(historyMedia(source), statusId);
  const quote = source.quoted_tweet || (!repost && record.quoted_tweet);
  if (object(quote) && quote.id) media.push(...mediaBlock(quote.media, id(quote.id)));
  return { targetUsername: target, statusId, authorUsername: author,
    kind: repost ? 'repost' : record.is_reply ? 'reply' : quote ? 'quote' : 'post', text: String(source.text || ''),
    url: `https://x.com/${author}/status/${statusId}`, publishedAt: timestamp(source.date || record.date), media, raw: record };
}

function historyMedia(record) {
  if (Array.isArray(record.media?.all) || Array.isArray(record.media?.ordered)) return record.media;
  const raw = record.raw_twscrape;
  if (Array.isArray(raw?.media?.all) || Array.isArray(raw?.media?.ordered)) return raw.media;
  if (Array.isArray(raw?.extended_entities?.media)) return { all: raw.extended_entities.media.map(item => ({ ...item, url: item.media_url_https || item.media_url, variants: item.video_info?.variants })) };
  return record.media;
}

export function isDefaultXAvatarUrl(value) {
  if (typeof value !== 'string' || !value || /[\s\0]/.test(value) || hasExplicitPort(value)) return false;
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && !url.username && !url.password && !url.port &&
      ['abs.twimg.com', 'pbs.twimg.com'].includes(url.hostname) &&
      !hasTraversal(url.pathname) && url.pathname.includes('/default_profile_images/');
  } catch { return false; }
}

export function validXAvatarUrl(value) {
  if (typeof value !== 'string' || !value || /[\s\0]/.test(value) || hasExplicitPort(value)) return false;
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && !url.username && !url.password && !url.port &&
      url.hostname === 'pbs.twimg.com' && url.pathname.startsWith('/profile_images/') &&
      !hasTraversal(url.pathname) && !url.pathname.includes('/default_profile_images/');
  } catch { return false; }
}

export function originalXAvatarUrl(value) {
  if (!validXAvatarUrl(value)) throw Error('X_UNEXPECTED_CDN_URL');
  const url = new URL(value);
  url.search = '';
  url.hash = '';
  url.pathname = url.pathname.replace(avatarSizeSuffix, '');
  if (!validXAvatarUrl(url.href)) throw Error('X_UNEXPECTED_CDN_URL');
  return url.href;
}

export function xAvatarCandidateUrls(value) {
  const canonical = originalXAvatarUrl(value);
  const clean = new URL(value);
  clean.search = '';
  clean.hash = '';
  const sized400 = new URL(canonical);
  const replaced = sized400.pathname.replace(/(\.[a-z0-9]+)$/i, '_400x400$1');
  const list = [canonical];
  if (replaced !== sized400.pathname) {
    sized400.pathname = replaced;
    if (validXAvatarUrl(sized400.href) && !list.includes(sized400.href)) list.push(sized400.href);
  }
  if (validXAvatarUrl(clean.href) && !list.includes(clean.href)) list.push(clean.href);
  return list;
}

export function xAvatarVersionId(targetUsername, avatarUrl) {
  const name = username(targetUsername);
  const canonicalUrl = originalXAvatarUrl(avatarUrl);
  const parsed = new URL(canonicalUrl);
  const pathHash = createHash('sha256').update(`x-avatar:${name}:${parsed.pathname}`).digest('hex');
  const match = /^\/profile_images\/([1-9]\d{0,29})\/[^/]+$/.exec(parsed.pathname);
  if (match) {
    return { versionId: match[1], versionSource: 'profile_image_id', pathHash, canonicalUrl };
  }
  return { versionId: `sha256_${pathHash.slice(0, 32)}`, versionSource: 'cdn_path_sha256', pathHash, canonicalUrl };
}

function buildAvatarCandidate(user, target, source) {
  const rawUrl = typeof user?.avatar_url === 'string'
    ? user.avatar_url.trim()
    : typeof user?.profile_image_url_https === 'string'
      ? user.profile_image_url_https.trim()
      : '';
  if (!rawUrl) return null;
  const userId = typeof user?.id === 'string' && /^[1-9]\d{0,24}$/.test(user.id) ? user.id : null;
  if (isDefaultXAvatarUrl(rawUrl)) return { isDefault: true, userId, source };
  const { versionId, versionSource, pathHash, canonicalUrl } = xAvatarVersionId(target, rawUrl);
  const candidates = xAvatarCandidateUrls(rawUrl);
  return {
    isDefault: false,
    userId,
    versionId,
    versionSource,
    pathHash,
    mediaUrl: canonicalUrl,
    fallbackUrls: candidates.slice(1),
    source,
  };
}

export function extractFxAvatar(rows, targetUsername) {
  const target = username(targetUsername);
  if (!Array.isArray(rows)) return null;
  for (const field of ['author', 'reposted_by']) {
    for (const row of rows) {
      const user = row?.[field];
      if (!object(user) || handle(user.screen_name) !== target) continue;
      const candidate = buildAvatarCandidate(user, target, 'fxtwitter_timeline');
      if (candidate) return candidate;
    }
  }
  return null;
}

export function normalizeFxProfileAvatar(payload, targetUsername, observedAt = Date.now()) {
  const target = username(targetUsername);
  if (!object(payload) || (payload.code !== undefined && Number(payload.code) !== 200) || !object(payload.user)) {
    throw Error('X_INVALID_PROFILE_RESPONSE');
  }
  if (username(payload.user.screen_name) !== target) throw Error('X_PROFILE_USER_MISMATCH');
  const candidate = buildAvatarCandidate(payload.user, target, 'fxtwitter_profile');
  if (!candidate) throw Error('X_AVATAR_URL_MISSING');
  const officialCounts = fxOfficialCounts([{ author: payload.user }], target, observedAt);
  return { ...candidate, ...(officialCounts ? { officialCounts } : {}) };
}

export function validXHeaderUrl(value) {
  if (typeof value !== 'string' || !value || /[\s\0]/.test(value) || hasExplicitPort(value)) return false;
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && !url.username && !url.password && !url.port &&
      url.hostname === 'pbs.twimg.com' && !hasTraversal(url.pathname) &&
      /^\/profile_banners\/[^/]+\/[^/]+(?:\/[^/]+)?\/?$/.test(url.pathname);
  } catch { return false; }
}

export function canonicalXHeaderUrl(value) {
  if (!validXHeaderUrl(value)) throw Error('X_UNEXPECTED_CDN_URL');
  const url = new URL(value);
  url.search = '';
  url.hash = '';
  url.pathname = url.pathname.replace(/\/+$/, '').replace(bannerSizeSuffix, '');
  if (!validXHeaderUrl(url.href)) throw Error('X_UNEXPECTED_CDN_URL');
  return url.href;
}

export function xHeaderCandidateUrls(value) {
  const canonical = canonicalXHeaderUrl(value);
  const clean = new URL(value);
  clean.search = '';
  clean.hash = '';
  clean.pathname = clean.pathname.replace(/\/+$/, '');
  const candidates = [
    `${canonical}/1500x500`,
    `${canonical}/1080x360`,
    `${canonical}/600x200`,
    canonical,
    clean.href,
  ];
  const list = [];
  for (const candidate of candidates) {
    if (validXHeaderUrl(candidate) && !list.includes(candidate)) list.push(candidate);
  }
  return list;
}

export function xHeaderVersionId(targetUsername, headerUrl) {
  const name = username(targetUsername);
  const canonicalUrl = canonicalXHeaderUrl(headerUrl);
  const parsed = new URL(canonicalUrl);
  const pathHash = createHash('sha256').update(`x-header:${name}:${parsed.pathname}`).digest('hex');
  const match = /^\/profile_banners\/[1-9]\d{0,24}\/([1-9]\d{0,29})$/.exec(parsed.pathname);
  if (match) {
    return { versionId: match[1], versionSource: 'profile_banner_id', pathHash, canonicalUrl };
  }
  return { versionId: `sha256_${pathHash.slice(0, 32)}`, versionSource: 'cdn_path_sha256', pathHash, canonicalUrl };
}

function buildHeaderCandidate(user, target, source, { allowMissingKey = false } = {}) {
  const hasBannerKey = object(user) && (
    Object.hasOwn(user, 'banner_url') ||
    Object.hasOwn(user, 'profile_banner_url')
  );
  const raw = typeof user?.banner_url === 'string'
    ? user.banner_url.trim()
    : typeof user?.profile_banner_url === 'string'
      ? user.profile_banner_url.trim()
      : '';
  const userId = typeof user?.id === 'string' && /^[1-9]\d{0,24}$/.test(user.id) ? user.id : null;
  if (!raw) {
    if (hasBannerKey || allowMissingKey) return { isEmpty: true, userId, source };
    return null;
  }
  const { versionId, versionSource, pathHash } = xHeaderVersionId(target, raw);
  const candidates = xHeaderCandidateUrls(raw);
  return {
    isEmpty: false,
    userId,
    versionId,
    versionSource,
    pathHash,
    mediaUrl: candidates[0],
    fallbackUrls: candidates.slice(1),
    source,
  };
}

export function extractFxHeader(rows, targetUsername) {
  const target = username(targetUsername);
  if (!Array.isArray(rows)) return null;
  for (const field of ['author', 'reposted_by']) {
    for (const row of rows) {
      const user = row?.[field];
      if (!object(user) || handle(user.screen_name) !== target) continue;
      const candidate = buildHeaderCandidate(user, target, 'fxtwitter_timeline');
      if (candidate) return candidate;
    }
  }
  return null;
}

export function normalizeFxProfileHeader(payload, targetUsername) {
  const target = username(targetUsername);
  if (!object(payload) || (payload.code !== undefined && Number(payload.code) !== 200) || !object(payload.user)) {
    throw Error('X_INVALID_PROFILE_RESPONSE');
  }
  if (username(payload.user.screen_name) !== target) throw Error('X_PROFILE_USER_MISMATCH');
  return buildHeaderCandidate(payload.user, target, 'fxtwitter_profile', { allowMissingKey: true });
}
