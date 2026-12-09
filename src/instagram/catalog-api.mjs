import { createHash } from 'node:crypto';
import { validMediaUrl } from './story-media.mjs';
import { checkpointResponse } from './targets.mjs';
import { validMediaDimensions } from '../shared/video-attributes.mjs';
import { isOfficialCount } from '../shared/official-counts.mjs';
import { validateReadOnlyCatalogSpec } from './network-guard.mjs';
export const POSTS_NAME = 'PolarisProfilePostsQuery';
export const PAGE_NAME = 'PolarisProfilePostsTabContentQuery_connection';
export const POST_DOC = '28322872020710458';
export const PAGE_DOC = '39535953862670189';
export const REELS_NAME = 'PolarisProfileReelsTabContentQuery';
export const REELS_PAGE_NAME = 'PolarisProfileReelsTabContentQuery_connection';
export const REELS_DOC = '39368442709468666';
export const REELS_PAGE_DOC = '28614481434846159';
export const REELS_PROVIDER = '__relay_internal__pv__PolarisShortDramaEnabledrelayprovider';
export const REELS_MAX_PAGES = 120;
export const PROFILE_NAME = 'PolarisProfilePageContentQuery';
export const PROFILE_DOC = '27937681195819736';
export const PROFILE_ENRICH_MAX_BATCH = 50;
export function resolveProfileDoc(profileDoc) {
  if (profileDoc === undefined || profileDoc === null || profileDoc === '') return PROFILE_DOC;
  const doc = String(profileDoc);
  if (!/^\d{1,30}$/.test(doc)) throw Error('CATALOG_INVALID_DOC_ID');
  return doc;
}
export const idOK = value => typeof value === 'string' && /^\d+(?:_\d+)?$/.test(value);
export const avatarIdOK = value => typeof value === 'string' && /^(?:\d{1,30}|sha256_[a-f0-9]{32})$/.test(value);
const numericId = value => typeof value === 'string' && /^\d{1,30}$/.test(value);
const validShortcode = value => typeof value === 'string' && /^[A-Za-z0-9_-]{1,32}$/.test(value);
const validReelsUsername = value => typeof value === 'string' && /^[A-Za-z0-9_.]{1,30}$/.test(value) && value !== '.' && value !== '..';

export function instagramOfficialCounts(user, observedAt = Date.now()) {
  const counts = Object.fromEntries([
    ['posts', user?.media_count], ['followers', user?.follower_count], ['following', user?.following_count],
  ].filter(([, value]) => isOfficialCount(value)));
  return Object.keys(counts).length ? { ...counts, observedAt, source: 'profile_query' } : undefined;
}

export function validAvatarUrl(value) {
  try {
    const u = new URL(value);
    const host = u.hostname.toLowerCase();
    return u.protocol === 'https:' && !u.username && !u.password &&
      (!u.port || u.port === '443') && (host.endsWith('.cdninstagram.com') || host.endsWith('.fbcdn.net'));
  } catch { return false; }
}

export function avatarVersionId(uid, profilePicId, avatarUrl) {
  if (!numericId(String(uid || ''))) throw Error('CATALOG_OWNER_MISMATCH');
  if (!validAvatarUrl(avatarUrl)) throw Error('CATALOG_UNEXPECTED_CDN_URL');
  const parsed = new URL(avatarUrl);
  // Strip rotating signature query parameters; hash uid + immutable CDN path.
  const pathHash = createHash('sha256').update(`avatar:${uid}:${parsed.pathname}`).digest('hex');
  const picId = String(profilePicId || '').split('_')[0];
  if (numericId(picId)) {
    return { versionId: picId, versionSource: 'profile_pic_id', pathHash };
  }
  return { versionId: `sha256_${pathHash.slice(0, 32)}`, versionSource: 'cdn_path_sha256', pathHash };
}
export const highlightId = value => {
  const id = String(value || '').replace(/^highlight:/, '');
  if (!/^\d+$/.test(id)) throw Error('CATALOG_INVALID_HIGHLIGHT_ID');
  return id;
};
export function makeRequest(plan, config) {
  if (!/^\d+$/.test(config.target) || !/^[A-Za-z0-9_.]{1,64}$/.test(config.username)) throw Error('CATALOG_INVALID_TARGET');
  if (plan.kind === 'posts') {
    if (plan.cursor !== null && (typeof plan.cursor !== 'string' || !plan.cursor || plan.cursor.length > 8192)) throw Error('CATALOG_INVALID_CURSOR');
    const variables = {
      data: {count:12,include_reel_media_seen_timestamp:true,include_relationship_info:true,latest_besties_reel_media:true,latest_reel_media:true},
      username: config.username,
      __relay_internal__pv__PolarisMultiCaptionCarouselEnabledrelayprovider:true,
      __relay_internal__pv__PolarisShortDramaEnabledrelayprovider:false,
      __relay_internal__pv__PolarisReelsRecoDebugOverlayEnabledrelayprovider:false,
    };
    if (plan.cursor) Object.assign(variables,{after:plan.cursor,before:null,first:12,last:null});
    return {method:'POST',path:'/graphql/query',friendly:plan.cursor?PAGE_NAME:POSTS_NAME,
      doc:plan.cursor?(config.pageDoc || PAGE_DOC):(config.postDoc || POST_DOC),variables,app:'936619743392459'};
  }
  if (plan.kind === 'reels') {
    if (!numericId(config.target) || !validReelsUsername(config.username)) throw Error('CATALOG_INVALID_TARGET');
    if (plan.cursor !== null && plan.cursor !== undefined && (typeof plan.cursor !== 'string' || !plan.cursor || plan.cursor.length > 8192)) throw Error('CATALOG_INVALID_CURSOR');
    const data = { include_feed_video: true, page_size: 12, target_user_id: config.target };
    const paginated = typeof plan.cursor === 'string' && plan.cursor.length > 0;
    // Separate initial and pagination queries because Relay uses distinct doc_id and variable names.
    const variables = paginated
      ? { data, id: config.target, after: plan.cursor, first: 3, [REELS_PROVIDER]: true }
      : { data, user_id: config.target, [REELS_PROVIDER]: true };
    return {
      method: 'POST',
      path: '/api/graphql',
      friendly: paginated ? REELS_PAGE_NAME : REELS_NAME,
      doc: paginated ? (config.reelsPageDoc || REELS_PAGE_DOC) : (config.reelsDoc || REELS_DOC),
      variables,
      app: '936619743392459',
      referer: `https://www.instagram.com/${config.username}/reels/`,
    };
  }
  if (plan.kind === 'reelMedia') {
    const id = String(plan.id || '').split('_')[0];
    if (!numericId(id)) throw Error('CATALOG_INVALID_REEL_ID');
    return {
      method: 'GET',
      path: `/api/v1/media/${id}/info/`,
      app: '936619743392459',
    };
  }
  if (plan.kind === 'avatar') {
    if (!numericId(config.target)) throw Error('CATALOG_INVALID_TARGET');
    return {
      method: 'POST',
      path: '/api/graphql',
      friendly: PROFILE_NAME,
      doc: resolveProfileDoc(config.profileDoc),
      app: '936619743392459',
      variables: {
        id: config.target,
        render_surface: 'PROFILE',
        __relay_internal__pv__PolarisCannesGuardianExperienceEnabledrelayprovider: true,
        __relay_internal__pv__PolarisCASB976ProfileEnabledrelayprovider: false,
        __relay_internal__pv__PolarisRepostsConsumptionEnabledrelayprovider: false,
        __relay_internal__pv__PolarisWebSchoolsEnabledrelayprovider: false,
        enable_integrity_filters: true,
      },
    };
  }
  if (plan.kind === 'tray') return {
    method:'POST',path:'/api/graphql',friendly:'PolarisProfileStoryHighlightsTrayContentQuery',
    doc:'26970053832668570',variables:{user_id:config.target},app:'936619743392459'
  };
  if (plan.kind === 'highlight') {
    const reel='highlight:'+highlightId(plan.id);
    return {method:'POST',path:'/graphql/query',friendly:'PolarisStoriesV3HighlightsPageQuery',
      doc:'39400183649572570',app:'936619743392459',
      rootField:'xdt_api__v1__feed__reels_media__connection',
      variables:{initial_reel_id:reel,reel_ids:[reel],first:3,last:2,
        __relay_internal__pv__PolarisCommunityNoteStoriesLabelEnabledrelayprovider:true}};
  }
  throw Error('CATALOG_INVALID_PLAN');
}
function optionalLocationImageError(body, error) {
  const path = error?.path;
  if (error?.message !== 'A server error field_exception occured. Check server logs for details.' || error.severity !== 'ERROR' ||
      !Array.isArray(path) || path.length !== 6 || path[0] !== 'xdt_api__v1__feed__user_timeline_graphql_connection' ||
      path[1] !== 'edges' || !Number.isSafeInteger(path[2]) || path[2] < 0 || path[3] !== 'node' ||
      path[4] !== 'location' || path[5] !== 'profile_pic_url') return false;
  const edges = body.data?.xdt_api__v1__feed__user_timeline_graphql_connection?.edges;
  return Array.isArray(edges) && !!edges[path[2]]?.node;
}
export function decodeResponse(result, { allowPostLocationImageError = false } = {}) {
  if (checkpointResponse(result)) throw Error('CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED');
  if (result.status !== 200) throw Error(`CATALOG_HTTP_${result.status}`);
  let body;
  try {body=JSON.parse(result.text.replace(/^\s*for\s*\(\s*;\s*;\s*\)\s*;\s*/,''));}
  catch {throw Error('CATALOG_NON_JSON_RESPONSE');}
  if (!body || typeof body !== 'object' || body.error || body.status === 'fail') throw Error('CATALOG_SERVER_OR_GRAPHQL_ERROR');
  // Location avatars are not archived. All required post/media fields still pass normalizeResponse's strict checks.
  if (body.errors !== undefined && (!Array.isArray(body.errors) ||
      body.errors.some(error => !allowPostLocationImageError || !optionalLocationImageError(body, error)))) throw Error('CATALOG_SERVER_OR_GRAPHQL_ERROR');
  return body;
}
function media(item, fallbackTime) {
  const id=String(item?.pk ?? item?.id ?? '');
  const type=Number(item?.media_type);
  const ts=Number(item?.taken_at ?? fallbackTime);
  if (!idOK(id) || ![1,2].includes(type) || !Number.isFinite(ts) || ts<=0) throw Error('CATALOG_MEDIA_SCHEMA_ERROR');
  const variants=type===2?item.video_versions:item.image_versions2?.candidates;
  const best=Array.isArray(variants)?variants.filter(v=>v && typeof v.url==='string').sort((a,b)=>(Number(b.width)||0)*(Number(b.height)||0)-(Number(a.width)||0)*(Number(a.height)||0) || (Number(b.bitrate)||0)-(Number(a.bitrate)||0))[0]:null;
  if (!best) throw Error(type===2?'CATALOG_VIDEO_VARIANT_MISSING':'CATALOG_IMAGE_VARIANT_MISSING');
  if (!validMediaUrl(best.url)) throw Error('CATALOG_UNEXPECTED_CDN_URL');
  const width = Number(best.width), height = Number(best.height);
  return {id,mediaType:type,mediaUrl:best.url,takenAt:ts,...(validMediaDimensions(width,height)?{width,height}:{})};
}
function owner(item,target,{coauthors=false}={}) {
  const user=item?.user;
  const id=String(user?.pk ?? user?.id ?? '');
  if (id===target) return;
  // Profile timelines include accepted collaboration posts owned by the other
  // producer. An invitation alone is not proof that the target owns the post.
  if (/^\d+$/.test(id) && coauthors && Array.isArray(item?.coauthor_producers) &&
      item.coauthor_producers.some(u=>String(u?.pk ?? u?.id ?? '')===target)) return;
  throw Error('CATALOG_OWNER_MISMATCH');
}
function unique(items) {if(new Set(items.map(x=>x.id)).size!==items.length) throw Error('CATALOG_DUPLICATE_IDS');return items;}
function parsePostNode(p, target) {
  owner(p, target, { coauthors: true });
  const id = String(p?.pk ?? p?.id ?? ''), takenAt = Number(p?.taken_at), type = Number(p?.media_type);
  if (!idOK(id) || !Number.isFinite(takenAt) || takenAt <= 0 || ![1, 2, 8].includes(type)) throw Error('CATALOG_POST_SCHEMA_ERROR');
  const children = type === 8 ? p.carousel_media : [p];
  if (!Array.isArray(children) || !children.length) throw Error('CATALOG_CAROUSEL_EMPTY');
  if (p.carousel_media_count != null && Number(p.carousel_media_count) !== children.length) throw Error('CATALOG_CAROUSEL_INCOMPLETE');
  const caption = typeof p.caption === 'string' ? p.caption : p.caption?.text ?? '';
  if (typeof caption !== 'string') throw Error('CATALOG_CAPTION_SCHEMA_ERROR');
  return {
    id,
    takenAt,
    caption,
    code: /^[A-Za-z0-9_-]+$/.test(p.code || p.shortcode || '') ? (p.code || p.shortcode) : null,
    media: unique(children.map(c => media(c, takenAt))),
  };
}
function hasCompleteMediaPayload(m) {
  const takenAt = Number(m?.taken_at), type = Number(m?.media_type);
  if (!Number.isFinite(takenAt) || takenAt <= 0) return false;
  if (type === 2) return Array.isArray(m?.video_versions) && m.video_versions.length > 0;
  if (type === 1) return Array.isArray(m?.image_versions2?.candidates) && m.image_versions2.candidates.length > 0;
  if (type === 8) return Array.isArray(m?.carousel_media) && m.carousel_media.length > 0;
  return false;
}
export function normalizeResponse(body,plan,target) {
  if(plan.kind==='posts') {
    const conn=body.data?.xdt_api__v1__feed__user_timeline_graphql_connection;
    if(!Array.isArray(conn?.edges) || typeof conn.page_info?.has_next_page!=='boolean') throw Error('CATALOG_POSTS_SCHEMA_ERROR');
    const posts=unique(conn.edges.map(edge=>parsePostNode(edge?.node,target)));
    const more=conn.page_info.has_next_page,cursor=conn.page_info.end_cursor;
    if(more && (!posts.length||typeof cursor!=='string'||!cursor||cursor===plan.cursor)) throw Error('CATALOG_PAGINATION_INVALID');
    return {kind:'posts',posts,hasNext:more,cursor:more?cursor:null};
  }
  if (plan.kind === 'reels') {
    const user = body.data?.fetch__XDTUserDict;
    const conn = user?.clips_connection;
    if (!user || typeof user !== 'object' || !conn || typeof conn !== 'object' || !Array.isArray(conn.edges) || typeof conn.page_info?.has_next_page !== 'boolean') {
      throw Error('CATALOG_REELS_SCHEMA_ERROR');
    }
    const containerId = user.pk ?? user.id;
    if (containerId !== undefined && containerId !== null && numericId(String(containerId)) && String(containerId) !== target) {
      throw Error('CATALOG_OWNER_MISMATCH');
    }
    const reels = unique(conn.edges.map(edge => {
      const node = edge?.node;
      const m = node?.media;
      if (!m || typeof m !== 'object' || Array.isArray(m)) throw Error('CATALOG_REELS_MEDIA_IDENTITY_ERROR');
      const rawId = String(m.pk ?? m.id ?? '');
      const identity = m.pk != null ? String(m.pk) : rawId.split('_')[0];
      const code = m.code ?? m.shortcode;
      if (!numericId(identity) || !validShortcode(code)) throw Error('CATALOG_REELS_MEDIA_IDENTITY_ERROR');
      if (m.user !== undefined && m.user !== null) owner(m, target, { coauthors: true });
      if (hasCompleteMediaPayload(m)) {
        const parsed = parsePostNode({ ...m, pk: identity, code, user: m.user ?? { pk: target } }, target);
        return { ...parsed, id: identity, code, complete: true };
      }
      return { id: identity, code, complete: false };
    }));
    const more = conn.page_info.has_next_page, cursor = conn.page_info.end_cursor;
    if (more && (!reels.length || typeof cursor !== 'string' || !cursor || cursor === plan.cursor)) {
      throw Error('CATALOG_PAGINATION_INVALID');
    }
    return { kind: 'reels', reels, hasNext: more, cursor: more ? cursor : null };
  }
  if (plan.kind === 'reelMedia') {
    const expectedId = String(plan.id || '').split('_')[0];
    if (!numericId(expectedId)) throw Error('CATALOG_INVALID_REEL_ID');
    const items = body?.items;
    if (!Array.isArray(items) || items.length !== 1) throw Error('CATALOG_REEL_MEDIA_SCHEMA_ERROR');
    const item = items[0];
    const parsed = parsePostNode(item, target);
    if (String(parsed.id).split('_')[0] !== expectedId) throw Error('CATALOG_REEL_MEDIA_ID_MISMATCH');
    return { kind: 'reelMedia', post: { ...parsed, id: expectedId, code: parsed.code || (validShortcode(plan.code) ? plan.code : null) } };
  }
  if (plan.kind === 'avatar') {
    const user = body.data?.user;
    if (!user || typeof user !== 'object' || Array.isArray(user)) throw Error('CATALOG_AVATAR_SCHEMA_ERROR');
    const uid = String(user.pk ?? user.id ?? '');
    if (!numericId(uid) || uid !== target) throw Error('CATALOG_OWNER_MISMATCH');
    if (user.username !== undefined && (typeof user.username !== 'string' || !user.username)) throw Error('CATALOG_AVATAR_SCHEMA_ERROR');
    const versions = Array.isArray(user.hd_profile_pic_versions)
      ? [...user.hd_profile_pic_versions]
        .filter(item => item && typeof item === 'object' && typeof item.url === 'string' && item.url)
        .sort((a, b) => (Number(b.width) || 0) * (Number(b.height) || 0) - (Number(a.width) || 0) * (Number(a.height) || 0))
      : [];
    const candidates = [
      user.hd_profile_pic_url_info,
      ...versions,
      { url: user.profile_pic_url_hd, width: 0, height: 0 },
      { url: user.profile_pic_url, width: 0, height: 0 },
    ];
    const chosen = candidates.find(item => item && typeof item === 'object' && typeof item.url === 'string' && item.url.trim());
    if (!chosen) throw Error('CATALOG_AVATAR_URL_MISSING');
    const { versionId, versionSource, pathHash } = avatarVersionId(uid, user.profile_pic_id, chosen.url);
    const width = Number(chosen.width), height = Number(chosen.height);
    const officialCounts = instagramOfficialCounts(user);
    return {
      kind: 'avatar',
      ...(officialCounts ? { officialCounts } : {}),
      avatar: {
        id: versionId,
        versionId,
        versionSource,
        pathHash,
        mediaType: 1,
        mediaUrl: chosen.url,
        ...(validMediaDimensions(width, height) ? { width, height } : {}),
        username: typeof user.username === 'string' ? user.username : null,
      },
    };
  }
  if(plan.kind==='tray') {
    const conn=body.data?.highlights;
    if(!Array.isArray(conn?.edges)) throw Error('CATALOG_TRAY_SCHEMA_ERROR');
    completeConnection(conn);
    return {kind:'tray',highlights:unique(conn.edges.map(edge=>{
      const h=edge?.node;
      owner(h,target);
      if(typeof h?.title!=='string' && h?.title!=null) throw Error('CATALOG_HIGHLIGHT_TITLE_ERROR');
      return {id:highlightId(h?.id),title:h.title||'highlight'};
    }))};
  }
  if(plan.kind!=='highlight') throw Error('CATALOG_INVALID_PLAN');
  const id=highlightId(plan.id);
  const conn=body.data?.xdt_api__v1__feed__reels_media__connection;
  if(!Array.isArray(conn?.edges)) throw Error('CATALOG_HIGHLIGHT_SCHEMA_ERROR');
  completeConnection(conn);
  const reels=unique(conn.edges.map(edge=>{
    const reel=edge?.node;
    owner(reel,target);
    return {...reel,id:highlightId(reel?.id)};
  }));
  const reel=reels.find(r=>r.id===id);
  if(!reel || !Array.isArray(reel.items)) throw Error('CATALOG_HIGHLIGHT_SCHEMA_ERROR');
  if(reels.length!==1) throw Error('CATALOG_UNEXPECTED_HIGHLIGHT_REELS');
  return {kind:'highlight',id,media:unique(reel.items.map(i=>media(i)))};
}
function completeConnection(conn) {
  if(typeof conn.page_info?.has_next_page!=='boolean' ||
     typeof conn.page_info?.has_previous_page!=='boolean')
    throw Error('CATALOG_CONNECTION_SCHEMA_ERROR');
  // Fail visibly rather than marking a partial collection as a complete baseline.
  if(conn.page_info.has_next_page || conn.page_info.has_previous_page)
    throw Error('CATALOG_HIGHLIGHTS_PAGINATION_REQUIRED');

}
// Permit each constructed read request once. Relationship continuations stay on the same list path.
export async function installCatalogGuard(context,spec,{bootstrapPath='/accounts/edit/',additionalQuery=null,relationshipBatch=false,
  profileQueries=[],profileDoc}={}) {
  const stats={allowedQuery:0,blockedReadReceipt:0,blockedWrite:0};
  Object.defineProperty(stats, 'sessionRedirect', { writable: true, value: null });
  const permitted = [spec, ...(additionalQuery ? [additionalQuery] : []), ...profileQueries];
  for (const query of permitted) validateReadOnlyCatalogSpec(query);
  if (profileQueries.length) {
    const expectedProfileDoc = resolveProfileDoc(profileDoc);
    if (permitted.length > PROFILE_ENRICH_MAX_BATCH || additionalQuery || relationshipBatch ||
        permitted.some(query => query.method !== 'POST' || query.path !== '/api/graphql' ||
          query.friendly !== PROFILE_NAME || query.doc !== expectedProfileDoc || !numericId(query.variables.id)) ||
        new Set(permitted.map(query => query.variables.id)).size !== permitted.length) {
      throw Error('CATALOG_PROFILE_ENRICH_GUARD_REJECTED');
    }
  }
  const used = new Set();
  let listQuery = spec;
  if (relationshipBatch && spec.method === 'GET' && /^\/api\/v1\/friendships\/\d+\/(followers|following)\/$/.test(spec.path)) {
    Object.defineProperty(stats, 'allowRelationshipPage', { value(query) {
      validateReadOnlyCatalogSpec(query);
      const base = new URLSearchParams(spec.search);
      const next = new URLSearchParams(query.search);
      const cursor = next.get('max_id');
      base.delete('max_id');
      next.delete('max_id');
      if (!used.has(listQuery) || stats.allowedQuery >= 3 || query.method !== 'GET' ||
          query.path !== spec.path || !cursor || new URLSearchParams(query.search).getAll('max_id').length !== 1 || cursor.length > 8192 ||
          base.toString() !== next.toString() || permitted.some(item => item.search === query.search)) {
        throw Error('CATALOG_RELATIONSHIP_GUARD_REJECTED');
      }
      listQuery = query;
      permitted.push(query);
    } });
  }

  await context.route('**/*',async route=>{
    const r=route.request(),url=new URL(r.url()),method=r.method().toUpperCase(),body=r.postData()||'';
    let decoded=body;try{decoded=decodeURIComponent(body);}catch{}
    if(/SeenMutation|MarkThreadAsRead|\/seen\/?|\/mark_seen\/?/i.test(url.pathname+' '+decoded)) {stats.blockedReadReceipt++;return route.abort('blockedbyclient');}
    if(['script','image','media','font','stylesheet'].includes(r.resourceType())) return route.abort('blockedbyclient');
    if(url.origin!=='https://www.instagram.com') return route.abort('blockedbyclient');
    for (const query of permitted) {
      if (used.has(query)) continue;
      let match=method===query.method && url.pathname===query.path && url.search===(query.search || '');
      if(match && query.friendly) {
        const form=new URLSearchParams(body);
        let v;try{v=JSON.parse(form.get('variables'));}catch{}
        match=form.get('doc_id')===String(query.doc) && form.get('fb_api_req_friendly_name')===query.friendly && JSON.stringify(v)===JSON.stringify(query.variables);
        const allowed=new Set(['__a','__d','__user','__comet_req','fb_api_caller_class','server_timestamps','lsd','fb_dtsg','jazoest','fb_api_req_friendly_name','doc_id','variables']);
        match=match && [...form.keys()].every(k=>allowed.has(k)) && [...form.keys()].length===new Set(form.keys()).size;
      }
      if(match){used.add(query);if(query!==additionalQuery) stats.allowedQuery++;return route.continue();}
    }
    if(method==='GET' && r.isNavigationRequest()) {
      if (url.pathname===bootstrapPath && !url.search) return route.continue();
      if (/^\/(?:checkpoint|challenge)(?:\/|$)/i.test(url.pathname)) {
        stats.sessionRedirect = 'CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED';
      } else if (/^\/accounts\/login(?:\/|$)/i.test(url.pathname)) {
        stats.sessionRedirect = 'CATALOG_SESSION_INVALID';
      }
    }
    if(!['GET','HEAD'].includes(method)) stats.blockedWrite++;
    return route.abort('blockedbyclient');
  });
  return stats;
}
