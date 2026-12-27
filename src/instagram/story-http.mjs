import { fetchStoryHttpResponse } from './catalog-http.mjs';
import { checkpointResponse } from './targets.mjs';
import { buildMediaResult } from './story-media.mjs';

// Only these pre-defined diagnostics may leave the child. Never forward an
// exception, HTML, server message or a signed URL through the audit logger.
export class StoryFailure extends Error {
  constructor(event, exitCode, status) {
    super(event);
    this.exitCode = exitCode;
    this.status = status;
  }
}

export async function requestStoryHttp(options) {
  try {
    return await fetchStoryHttpResponse(options);
  } catch (error) {
    const code = error?.message;
    if (code === 'CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED') {
      throw new StoryFailure('SESSION_INVALID_CHECKPOINT_REQUIRED', 6);
    }
    if (code === 'CATALOG_SESSION_INVALID') throw new StoryFailure('SESSION_INVALID', 6);
    if (code === 'CATALOG_HTTP_DNS_ERROR') throw new StoryFailure('STORY_HTTP_DNS_ERROR', 6);
    const status = /^CATALOG_HTTP_(\d{3})$/.exec(code)?.[1];
    throw new StoryFailure('STORY_HTTP_ERROR', 6, status ? Number(status) : undefined);
  }
}

export function parseStoryResponse(result, target, username, { requireAllMedia = false } = {}) {
  const { status, text } = result;
  if (checkpointResponse(result)) throw new StoryFailure('SESSION_INVALID_CHECKPOINT_REQUIRED', 6, status);
  if (result.redirected || (result.url && result.url !== 'https://www.instagram.com/graphql/query')) {
    throw new StoryFailure('STORY_HTTP_ERROR', 6, status);
  }
  if (status === 401) throw new StoryFailure('SESSION_INVALID', 6, status);
  if (status !== 200) throw new StoryFailure('STORY_HTTP_ERROR', 6, status);
  if (typeof text !== 'string') throw new StoryFailure('STORY_SCHEMA_ERROR', 11);
  if (/text\/html/i.test(result.contentType) || /^\s*(?:<!doctype\b|<html\b)/i.test(text)) {
    throw new StoryFailure('STORY_HTML_REDIRECT_OR_FALLBACK', 7, status);
  }
  let payload;
  try {
    payload = JSON.parse(text.replace(/^\s*for\s*\(\s*;\s*;\s*\)\s*;\s*/, ''));
  } catch {
    throw new StoryFailure('STORY_JSON_PARSE_ERROR', 8);
  }
  if (payload?.message === 'login_required') throw new StoryFailure('SESSION_INVALID', 6, status);
  if (['challenge_required', 'captcha_required', 'two_factor_required'].includes(payload?.message) ||
      payload?.challenge || payload?.two_factor_required) {
    throw new StoryFailure('SESSION_INVALID_CHECKPOINT_REQUIRED', 6, status);
  }
  if (payload?.error || payload?.status === 'fail') throw new StoryFailure('STORY_SERVER_ERROR', 12);
  if (payload?.errors != null && (!Array.isArray(payload.errors) || payload.errors.length)) {
    throw new StoryFailure('STORY_GRAPHQL_ERROR', 9);
  }

  const reels = payload?.data?.xdt_api__v1__feed__reels_media?.reels_media;
  if (!Array.isArray(reels)) throw new StoryFailure('STORY_SCHEMA_ERROR', 11);
  const [reel] = reels;
  if (reels.length && (reels.length !== 1 || !Array.isArray(reel?.items) ||
      String(reel.id ?? reel.user?.pk ?? '') !== target ||
      (reel.user?.pk != null && String(reel.user.pk) !== target))) {
    throw new StoryFailure('STORY_REEL_SCHEMA_OR_TARGET_ERROR', 11);
  }
  const items = reel?.items ?? [];
  // A missing expiry becomes null during normalization and would bypass the
  // delivery queue's expiration check. Validate the raw trial data first.
  if (requireAllMedia && items.some(item =>
    !Number.isSafeInteger(item?.taken_at) || item.taken_at <= 0 ||
    !Number.isSafeInteger(item.expiring_at) || item.expiring_at <= item.taken_at
  )) throw new StoryFailure('STORY_MEDIA_TIMESTAMP_ERROR', 11);
  const owner = reel?.user?.username || username;
  let media;
  try {
    media = buildMediaResult(items, target, owner, String(reel?.id ?? reel?.user?.pk ?? ''));
  } catch {
    throw new StoryFailure('STORY_MEDIA_SCHEMA_ERROR', 11);
  }
  // The established browser path accounts for missing variants via skippedIds.
  // A trial must prove complete media coverage before reporting success.
  if (requireAllMedia && media.skippedIds.length) throw new StoryFailure('STORY_MEDIA_INCOMPLETE_ERROR', 11);
  const stories = items.map(item => ({
    id: String(item.pk ?? item.id),
    takenAt: item.taken_at ?? null,
    expiringAt: item.expiring_at ?? null,
    mediaType: item.media_type ?? null,
    hasAudio: item.has_audio ?? null,
    videoCount: Array.isArray(item.video_versions) ? item.video_versions.length : 0,
    imageCount: Array.isArray(item.image_versions2?.candidates) ? item.image_versions2.candidates.length : 0,
  }));
  if (new Set(stories.map(item => item.id)).size !== stories.length) {
    throw new StoryFailure('STORY_MEDIA_SCHEMA_ERROR', 11);
  }
  return { media, stories, owner };
}
