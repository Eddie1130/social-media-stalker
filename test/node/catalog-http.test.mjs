import assert from 'node:assert/strict';
import test from 'node:test';
import { decodeResponse, makeRequest, normalizeResponse } from '../../src/instagram/catalog-api.mjs';
import { fetchCatalogHttp, fetchStoryHttpResponse } from '../../src/instagram/catalog-http.mjs';

const config = { target: '99', username: 'alice' };
const plan = { kind: 'posts', cursor: null };
const session = { sessionid: 'fixture%3A1', csrftoken: 'fixture-csrf', lsd: 'fixture-lsd', fbDtsg: 'fixture-dtsg' };
const post = {
  pk: '10', media_type: 1, user: { pk: '99' }, taken_at: 100,
  image_versions2: { candidates: [{ width: 720, height: 1280, url: 'https://s.cdninstagram.com/high.jpg' }] },
};
function timeline(nodes = [], cursor = null) {
  return { data: { xdt_api__v1__feed__user_timeline_graphql_connection: {
    edges: nodes.map(node => ({ node })), page_info: { has_next_page: cursor !== null, end_cursor: cursor },
  } } };
}
function query(fetchImpl, options) {
  return fetchCatalogHttp({ config, plan, session, fetchImpl, ...options });
}

test('HTTP posts use exactly the browser query and normalization for both pages', async () => {
  for (const [current, payload] of [
    [{ ...plan, latest: true }, timeline([post], 'next')],
    [{ ...plan, cursor: 'next' }, timeline()],
  ]) {
    const calls = [];
    const result = await query(async (...args) => {
      calls.push(args);
      return Response.json(payload);
    }, { plan: current });
    assert.equal(calls.length, 1);
    const [[url, options]] = calls;
    const spec = makeRequest(current, config);
    assert.equal(url, 'https://www.instagram.com/graphql/query');
    assert.equal(options.method, 'POST');
    assert.equal(options.redirect, 'manual');
    const headers = new Headers(options.headers);
    assert.equal(headers.get('cookie'), 'sessionid=fixture%3A1; csrftoken=fixture-csrf');
    assert.equal(headers.get('x-fb-friendly-name'), spec.friendly);
    const fields = new URLSearchParams(options.body);
    assert.deepEqual(fields.getAll('doc_id'), [spec.doc]);
    assert.deepEqual(fields.getAll('fb_api_req_friendly_name'), [spec.friendly]);
    assert.deepEqual(fields.getAll('variables'), [JSON.stringify(spec.variables)]);
    const decoded = decodeResponse({ status: 200, text: JSON.stringify(payload) });
    assert.deepEqual(result, {
      version: 1, target: config.target, guard: { allowedQuery: 1, blockedWrite: 0, blockedReadReceipt: 0 },
      ...normalizeResponse(decoded, current, config.target),
    });
    assert.doesNotMatch(JSON.stringify(result), /fixture/);
  }
});

test('HTTP posts fail closed before sending when plan, target, document or authorization is invalid', async () => {
  let calls = 0;
  const send = async () => { calls++; return Response.json(timeline()); };
  await assert.rejects(query(send, { session: null }), /CATALOG_HTTP_SESSION_UNAVAILABLE/);
  for (const change of [
    { kind: 'avatar' }, { url: 'https://example.com/' }, { method: 'PUT' }, { path: '/api/graphql' },
    { doc: '1' }, { friendly: 'PolarisStoriesV3SeenMutation' }, { variables: { username: 'bob' } },
    { cursor: '%2Fseen%2F' }, { cursor: 'MarkThreadAsRead' }, { cursor: 1 },
  ]) await assert.rejects(query(send, { plan: { ...plan, ...change } }), /^Error: CATALOG_/);
  for (const change of [{ target: '' }, { username: '../alice' }, { postDoc: '1' }]) {
    await assert.rejects(query(send, { config: { ...config, ...change } }), /^Error: CATALOG_/);
  }
  for (const change of [{ lsd: '' }, { sessionid: 'invalid; other=1' }, { csrftoken: 'invalid\r\nx: a' }]) {
    await assert.rejects(query(send, { session: { ...session, ...change } }), /CATALOG_SESSION_INVALID$/);
  }
  await assert.rejects(query(send, { signal: AbortSignal.abort() }), /CATALOG_HTTP_ABORTED/);
  assert.equal(calls, 0);
});

test('HTTP posts never follow redirects or retry errors, and preserve safe classifications', async () => {
  for (const [response, reason] of [
    [Response.redirect('https://example.com/', 307), 'CATALOG_HTTP_REDIRECT_REJECTED'],
    [Response.redirect('https://www.instagram.com/accounts/login/'), 'CATALOG_SESSION_INVALID'],
    [Response.redirect('https://www.instagram.com/challenge/'), 'CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED'],
    [new Response(null, { status: 401 }), 'CATALOG_SESSION_INVALID'],
    [new Response(null, { status: 429 }), 'CATALOG_HTTP_429'],
    [Response.json({ ...timeline(), message: 'checkpoint_required' }), 'CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED'],
    [Response.json({ ...timeline(), message: 'login_required' }), 'CATALOG_SESSION_INVALID'],
    [Response.json({ ...timeline(), two_factor_required: true }), 'CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED'],
    [Response.json({ data: {} }), 'CATALOG_POSTS_SCHEMA_ERROR'],
    [Response.json(timeline([{ ...post, user: { pk: '11' } }])), 'CATALOG_OWNER_MISMATCH'],
    [Response.json(timeline([post], 'x'.repeat(8193))), 'CATALOG_PAGINATION_INVALID'],
    [Response.json(timeline([post], 'previous')), 'CATALOG_PAGINATION_INVALID'],
    [new Response('private'), 'CATALOG_NON_JSON_RESPONSE'],
    [new Response(new Uint8Array(8 * 1024 * 1024 + 1)), 'CATALOG_HTTP_RESPONSE_TOO_LARGE'],
  ]) {
    let calls = 0;
    await assert.rejects(query(async () => { calls++; return response; }, {
      plan: { ...plan, cursor: 'previous' },
    }), { message: reason });
    assert.equal(calls, 1);
  }
  await assert.rejects(query(async () => { throw Error('private'); }), { message: 'CATALOG_HTTP_NETWORK_ERROR' });
});

test('only an initial DNS failure can be classified as unsent, never a stream error', async () => {
  for (const code of ['EAI_AGAIN', 'ENOTFOUND']) {
    const error = new Error('private', { cause: { code } });
    await assert.rejects(query(async () => { throw error; }), { message: 'CATALOG_HTTP_DNS_ERROR' });
    const broken = new ReadableStream({ start(controller) { controller.error(error); } });
    await assert.rejects(query(async () => new Response(broken)), { message: 'CATALOG_HTTP_NETWORK_ERROR' });
  }
  const signal = AbortSignal.abort(new DOMException('private', 'TimeoutError'));
  await assert.rejects(query(async () => Response.json(timeline()), { signal }), { message: 'CATALOG_HTTP_TIMEOUT' });
});

test('HTTP tray and highlight use pinned queries and reject partial pages and mismatched owners', async () => {
  for (const [current, field] of [
    [{ kind: 'tray' }, 'highlights'],
    [{ kind: 'highlight', id: '12' }, 'xdt_api__v1__feed__reels_media__connection'],
  ]) {
    const response = (owner, partial) => Response.json({ data: { [field]: {
      edges: [{ node: { id: 'highlight:12', user: { pk: owner }, title: 'First', items: [post] } }],
      page_info: { has_next_page: partial, has_previous_page: false },
    } } });
    const spec = makeRequest(current, config);
    const calls = [];
    const result = await query(async (...args) => {
      calls.push(args);
      return response(config.target, false);
    }, { plan: current });
    assert.equal(result.kind, current.kind);
    assert.equal(calls.length, 1);
    const [[url, options]] = calls;
    assert.equal(url, 'https://www.instagram.com' + spec.path);
    const fields = new URLSearchParams(options.body);
    assert.equal(fields.get('doc_id'), spec.doc);
    assert.deepEqual(JSON.parse(fields.get('variables')), spec.variables);
    await assert.rejects(query(async () => response('11', false), { plan: current }), /OWNER_MISMATCH/);
    await assert.rejects(query(async () => response(config.target, true), { plan: current }), /PAGINATION_REQUIRED/);
  }
});

test('HTTP Story binds a single target and reports checkpoints even on HTTP 403', async () => {
  const calls = [];
  const invoke = (target, response) => fetchStoryHttpResponse({
    target, session, fetchImpl: async (...args) => { calls.push(args); return response; },
  });
  await assert.rejects(invoke(['99'], Response.json({})), /INVALID_TARGET/);
  const reply = await invoke('99', Response.json({ data: {} }));
  assert.deepEqual(reply, { status: 200, text: '{"data":{}}' });
  assert.equal(calls.length, 1);
  const [[url, options]] = calls;
  assert.equal(url, 'https://www.instagram.com/graphql/query');
  const fields = new URLSearchParams(options.body);
  assert.equal(fields.get('doc_id'), '29184890191114309');
  assert.equal(fields.get('fb_api_req_friendly_name'), 'PolarisStoriesV3ReelPageStandaloneQuery');
  assert.deepEqual(JSON.parse(fields.get('variables')), {
    reel_ids_arr: ['99'], __relay_internal__pv__PolarisCommunityNoteStoriesLabelEnabledrelayprovider: true,
  });
  await assert.rejects(invoke('99', Response.json({ message: 'checkpoint_required' }, { status: 403 })),
    /SESSION_INVALID_CHECKPOINT_REQUIRED/);
});
