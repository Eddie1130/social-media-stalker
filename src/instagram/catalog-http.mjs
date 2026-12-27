import { decodeResponse, makeRequest, normalizeResponse, PAGE_DOC, POST_DOC } from './catalog-api.mjs';
import { hasReadReceiptMarker, validateReadOnlyCatalogSpec } from './network-guard.mjs';

const ORIGIN = 'https://www.instagram.com';
const BODY_LIMIT = 8 * 1024 * 1024;
const CHECKPOINT = 'CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED';
const PLAN_FIELDS = new Map([
  ['posts', ['kind', 'cursor', 'latest']], ['tray', ['kind']], ['highlight', ['kind', 'id']],
]);

function checkTarget(id) {
  if (typeof id !== 'string' || !/^\d{1,30}$/.test(id)) throw Error('CATALOG_INVALID_TARGET');
}

// Project a narrow plan into the browser's trusted query builder. Never send a caller-supplied spec.
function catalogSpec(plan, config) {
  checkTarget(config?.target);
  if (typeof config.username !== 'string' || !/^[A-Za-z0-9_.]{1,30}$/.test(config.username) ||
      ['.', '..'].includes(config.username)) throw Error('CATALOG_INVALID_TARGET');
  const fields = PLAN_FIELDS.get(plan.kind);
  if (!fields || Object.keys(plan).some(key => !fields.includes(key))) throw Error('CATALOG_INVALID_PLAN');
  if (plan.kind === 'highlight') checkTarget(plan.id);
  if (plan.kind === 'posts' && ((config.postDoc && config.postDoc !== POST_DOC) ||
      (config.pageDoc && config.pageDoc !== PAGE_DOC))) throw Error('CATALOG_INVALID_DOC_ID');
  return makeRequest(plan, { target: config.target, username: config.username });
}

function requestOptions(spec, session, signal) {
  if (session == null) throw Error('CATALOG_HTTP_SESSION_UNAVAILABLE');
  const { sessionid, csrftoken, lsd, fbDtsg } = session;
  for (const value of [sessionid, csrftoken, lsd, fbDtsg]) {
    if (typeof value !== 'string' || !/^[A-Za-z0-9._~%+=:/-]{1,4096}$/.test(value)) {
      throw Error('CATALOG_SESSION_INVALID');
    }
  }
  const headers = {
    Cookie: 'sessionid=' + sessionid + '; csrftoken=' + csrftoken,
    'Content-Type': 'application/x-www-form-urlencoded',
    'X-CSRFToken': csrftoken, 'X-IG-App-ID': spec.app, 'X-ASBD-ID': '359341',
    'X-FB-Friendly-Name': spec.friendly, 'X-FB-LSD': lsd,
  };
  if (spec.rootField) headers['X-Root-Field-Name'] = spec.rootField;
  if (spec.story) headers['X-IG-Max-Touch-Points'] = '0';
  else headers['X-Requested-With'] = 'XMLHttpRequest';

  const body = new URLSearchParams({
    __a: '1', __d: 'www', __user: '0', __comet_req: '7',
    fb_api_caller_class: 'RelayModern', server_timestamps: 'true',
    lsd, fb_dtsg: fbDtsg, jazoest: '2' + [...fbDtsg].reduce((sum, ch) => sum + ch.charCodeAt(0), 0),
    fb_api_req_friendly_name: spec.friendly, doc_id: spec.doc, variables: JSON.stringify(spec.variables),
  }).toString();
  if (hasReadReceiptMarker(body)) throw Error('CATALOG_READONLY_GUARD_REJECTED');
  return { method: 'POST', redirect: 'manual', headers, body, signal };
}

function redirectReason(response) {
  const location = response.headers.get('location');
  if (location && URL.canParse(location, ORIGIN)) {
    const { origin, pathname } = new URL(location, ORIGIN);
    if (origin === ORIGIN) {
      if (/^\/(?:checkpoint|challenge)(?:\/|$)/i.test(pathname)) return CHECKPOINT;
      if (/^\/accounts\/login(?:\/|$)/i.test(pathname)) return 'CATALOG_SESSION_INVALID';
    }
  }
  return 'CATALOG_HTTP_REDIRECT_REJECTED';
}

function networkFailure(signal) {
  if (!signal.aborted) return Error('CATALOG_HTTP_NETWORK_ERROR');
  return Error(signal.reason?.name === 'TimeoutError' ? 'CATALOG_HTTP_TIMEOUT' : 'CATALOG_HTTP_ABORTED');
}

async function readText(response, signal) {
  if (!response.body) return '';
  let size = 0;
  const chunks = [];
  try {
    for await (const chunk of response.body) {
      size += chunk.byteLength;
      if (size > BODY_LIMIT) break;
      chunks.push(chunk);
    }
  } catch {
    throw networkFailure(signal);
  }
  if (size > BODY_LIMIT) throw Error('CATALOG_HTTP_RESPONSE_TOO_LARGE');
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(chunks));
  } catch {
    throw Error('CATALOG_NON_JSON_RESPONSE');
  }
}

export function checkTrialResponse(status, text) {
  let body;
  try {
    body = JSON.parse(text.replace(/^\s*for\s*\(\s*;\s*;\s*\)\s*;\s*/, ''));
  } catch {
    if (status === 200) throw Error('CATALOG_NON_JSON_RESPONSE');
  }
  if (body?.challenge || body?.two_factor_required || body?.checkpoint_url || body?.captcha_required ||
      ['checkpoint_required', 'challenge_required', 'captcha_required', 'two_factor_required'].includes(body?.message)) {
    throw Error(CHECKPOINT);
  }
  if (status === 401 || body?.message === 'login_required') throw Error('CATALOG_SESSION_INVALID');
  if (status !== 200) throw Error('CATALOG_HTTP_' + status);
}

async function send(spec, { session, signal, timeoutMs = 45000, fetchImpl = fetch }) {
  validateReadOnlyCatalogSpec(spec);
  if (spec.method !== 'POST' || !['/graphql/query', '/api/graphql'].includes(spec.path)) {
    throw Error('CATALOG_READONLY_GUARD_REJECTED');
  }
  if (!Number.isInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 45000) throw Error('CATALOG_INVALID_TIMEOUT');
  const deadline = AbortSignal.timeout(timeoutMs);
  const combined = signal ? AbortSignal.any([signal, deadline]) : deadline;
  if (combined.aborted) throw networkFailure(combined);
  const url = ORIGIN + spec.path;
  const options = requestOptions(spec, session, combined);
  let response;
  try {
    response = await fetchImpl(url, options);
  } catch (error) {
    if (!combined.aborted && ['EAI_AGAIN', 'ENOTFOUND'].includes(error?.cause?.code)) {
      throw Error('CATALOG_HTTP_DNS_ERROR');
    }
    throw networkFailure(combined);
  }

  const { status } = response;
  if (response.redirected || (response.url && response.url !== url) || (status >= 300 && status < 400)) {
    await response.body?.cancel().catch(() => {});
    throw Error(redirectReason(response));
  }
  const text = await readText(response, combined);
  if (combined.aborted) throw networkFailure(combined);
  checkTrialResponse(status, text);
  return { status, text };
}

export async function fetchCatalogHttp({ plan, config, ...transport }) {
  const current = { ...plan };
  const identity = { ...config };
  const spec = catalogSpec(current, identity);
  const response = await send(spec, transport);
  const decoded = decodeResponse(response, { allowPostLocationImageError: current.kind === 'posts' });
  const normalized = normalizeResponse(decoded, current, identity.target);
  if (normalized.cursor && (normalized.cursor.length > 8192 || hasReadReceiptMarker(normalized.cursor))) {
    throw Error('CATALOG_PAGINATION_INVALID');
  }
  const guard = { allowedQuery: 1, blockedWrite: 0, blockedReadReceipt: 0 };
  return { version: 1, target: identity.target, guard, ...normalized };
}

export async function fetchStoryHttpResponse({ target, ...transport }) {
  checkTarget(target);
  return send({
    story: true, method: 'POST', path: '/graphql/query', app: '936619743392459',
    friendly: 'PolarisStoriesV3ReelPageStandaloneQuery', doc: '29184890191114309',
    rootField: 'xdt_api__v1__feed__reels_media',
    variables: {
      reel_ids_arr: [target],
      __relay_internal__pv__PolarisCommunityNoteStoriesLabelEnabledrelayprovider: true,
    },
  }, transport);
}
