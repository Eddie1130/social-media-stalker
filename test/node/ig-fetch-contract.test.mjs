import assert from 'node:assert/strict';
import test from 'node:test';
import {
  decodeResponse, installCatalogGuard, makeRequest, normalizeResponse,
} from '../../src/instagram/catalog-api.mjs';
import { buildMediaResult, enqueue } from '../../src/instagram/story-media.mjs';

const config = { target: '99', username: 'alice' };
const posts = { kind: 'posts', cursor: 'page-2' };

function parse(body, plan) {
  const decoded = decodeResponse({ status: 200, text: JSON.stringify(body) });
  return normalizeResponse(decoded, plan, config.target);
}

test('IG Catalog distinguishes a terminal empty page from incomplete or challenged HTTP 200 responses', () => {
  const page = connection => ({
    data: { xdt_api__v1__feed__user_timeline_graphql_connection: connection },
  });
  const terminal = page({ edges: [], page_info: { has_next_page: false } });
  assert.deepEqual(parse(terminal, posts), { kind: 'posts', posts: [], hasNext: false, cursor: null });
  assert.throws(() => parse({ ...terminal, message: 'checkpoint_required' }, posts), /CHECKPOINT_REQUIRED/);
  assert.throws(() => parse({ ...terminal, errors: [{ code: 1 }] }, posts), /GRAPHQL_ERROR/);
  assert.throws(() => parse(page({ edges: [] }), posts), /POSTS_SCHEMA_ERROR/);
  assert.throws(() => parse(page({ edges: [], page_info: { has_next_page: true, end_cursor: 'page-3' } }), posts),
    /PAGINATION_INVALID/);
});

test('IG Catalog guard binds a one-time read to origin, method, path, document and nested variables', async () => {
  const spec = makeRequest(posts, config);
  let intercept;
  const guard = await installCatalogGuard({ route: async (_, handler) => { intercept = handler; } }, spec);
  const endpoint = 'https://www.instagram.com' + spec.path;
  const form = new URLSearchParams({
    fb_api_req_friendly_name: spec.friendly, doc_id: spec.doc, variables: JSON.stringify(spec.variables),
  });
  async function request({ url = endpoint, method = 'POST', fields = {}, suffix = '' } = {}) {
    const body = new URLSearchParams(form);
    for (const [key, value] of Object.entries(fields)) body.set(key, value);
    const decisions = [];
    await intercept({
      request: () => ({
        url: () => url, method: () => method, postData: () => body.toString() + suffix,
        resourceType: () => 'fetch', isNavigationRequest: () => false,
      }),
      abort: async () => { decisions.push('blocked'); },
      continue: async () => { decisions.push('allowed'); },
    });
    assert.equal(decisions.length, 1);
    return decisions[0];
  }
  const variables = { ...spec.variables, data: { ...spec.variables.data, count: 100 } };
  for (const change of [
    { url: 'https://example.com' + spec.path }, { url: endpoint + '?extra=1' },
    { url: 'https://www.instagram.com/api/graphql' }, { method: 'GET' },
    { fields: { doc_id: '1' } }, { suffix: '&doc_id=1' },
    { fields: { variables: JSON.stringify(variables) } },
    { fields: { fb_api_req_friendly_name: 'PolarisStoriesV3SeenMutation' } },
  ]) {
    assert.equal(await request(change), 'blocked', JSON.stringify(change));
  }
  assert.equal(guard.blockedReadReceipt, 1);
  assert.equal(await request(), 'allowed');
  assert.equal(await request(), 'blocked');
  assert.equal(guard.allowedQuery, 1);
});

test('IG Story and Highlight preserve the best video, but only live stories enter the delivery queue', () => {
  const best = { width: 720, height: 1280, bitrate: 2000, url: 'https://s.cdninstagram.com/high.mp4' };
  const video = {
    pk: '11', taken_at: 100, expiring_at: 200, media_type: 2,
    video_versions: [{ ...best, bitrate: 1000, url: 'https://s.cdninstagram.com/low.mp4' }, best],
  };
  const items = [video, { ...video, pk: '12', taken_at: 110, expiring_at: 210 }];
  const story = buildMediaResult(items, config.target, config.username, config.target);
  const state = { pending: {}, sent: {} };
  enqueue(state, story, 200_000);
  assert.deepEqual(Object.keys(state.pending), ['12']);

  const highlight = pageInfo => parse({
    data: { xdt_api__v1__feed__reels_media__connection: {
      edges: [{ node: { id: 'highlight:77', user: { pk: config.target }, items } }],
      page_info: pageInfo,
    } },
  }, { kind: 'highlight', id: '77' });
  const complete = { has_next_page: false, has_previous_page: false };
  const { media } = highlight(complete);
  const summary = ({ id, takenAt, width, height, mediaUrl }) => [id, takenAt, width, height, mediaUrl];
  assert.deepEqual(media.map(summary), [['11', 100, 720, 1280, best.url], ['12', 110, 720, 1280, best.url]]);
  assert.deepEqual(story.stories.map(summary), media.map(summary));
  assert.throws(() => highlight({ has_next_page: false }), /CONNECTION_SCHEMA_ERROR/);
  for (const key of Object.keys(complete)) {
    assert.throws(() => highlight({ ...complete, [key]: true }), /HIGHLIGHTS_PAGINATION_REQUIRED/);
  }
});
