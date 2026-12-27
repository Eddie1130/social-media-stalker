import { ensureTargetUserId } from './target-user.mjs';
import { chromium } from 'playwright-core';
import fs from 'node:fs';
import { INSTAGRAM_CHROMIUM_ARGS } from './chromium-args.mjs';
import { installNetworkGuard } from './network-guard.mjs';
import { fetchMode, readTestSession, launchFallbackContext } from './fetch-policy.mjs';
import { checkTrialResponse } from './catalog-http.mjs';
import { requestStoryHttp, parseStoryResponse, StoryFailure } from './story-http.mjs';

const PROFILE_DIR = '/data/profile';
const LOG_FILE = '/app/logs/audit.log';
const CHROMIUM = '/usr/bin/chromium';

const TARGET_USERNAME = process.env.IG_TARGET_USERNAME || '';
let TARGET_USER_ID;

const STORY_FRIENDLY_NAME = 'PolarisStoriesV3ReelPageStandaloneQuery';
const STORY_DOC_ID = '29184890191114309';

fs.mkdirSync('/app/logs', { recursive: true });

function log(event, data = {}) {
  const row = { ts: new Date().toISOString(), event, ...data };
  const line = JSON.stringify(row);
  console.log(line);
  // The parent needs the ID manifest for IPC. Keep it out of the audit file.
  const audit = event === 'STORY_FETCH_SUCCESS'
    ? JSON.stringify({ ts: row.ts, event, storyCount: row.storyCount, guard: row.guard }) : line;
  fs.appendFileSync(LOG_FILE, audit + '\n');
}

function fail(code, event, data = {}) {
  log(event, data);
  process.exitCode = code;
}

let context;

async function requestStoryBrowser(mode) {
  const options = {
    executablePath: CHROMIUM,
    headless: true,
    serviceWorkers: 'block',
    viewport: { width: 1280, height: 900 },
    args: [...INSTAGRAM_CHROMIUM_ARGS],
  };
  if (mode === 'fallback') {
    context = await launchFallbackContext(chromium, options, process.env);
  } else {
    fs.mkdirSync(PROFILE_DIR, { recursive: true });
    context = await chromium.launchPersistentContext(PROFILE_DIR, options);
  }

  const guard = await installNetworkGuard(context, event => log(event), {
    mode: 'runtime',
    allowedGraphqlRules: [
      {
        friendlyName: STORY_FRIENDLY_NAME,
        docId: STORY_DOC_ID,
        targetUserId: TARGET_USER_ID,
      },
    ],
    blockSubresources: true,
  });

  const page = context.pages()[0] ?? await context.newPage();

  // Establish origin/session and read current CSRF/LSD tokens.
  const response = await page.goto('https://www.instagram.com/accounts/edit/', {
    waitUntil: 'domcontentloaded',
    timeout: 60000,
  });

  const status = response?.status() ?? null;
  const finalUrl = page.url();

  if (/\/(?:challenge|checkpoint)(?:\/|$)/i.test(finalUrl)) {
    fail(2, 'SESSION_INVALID_CHECKPOINT_REQUIRED', { status, guard });
    throw new Error('Instagram checkpoint required');
  }

  if (/\/accounts\/login(?:\/|$)/i.test(finalUrl) || (mode === 'fallback' && status === 401)) {
    fail(2, mode === 'fallback' ? 'STORY_HTTP_SESSION_ERROR' : 'SESSION_INVALID', { status, guard });
    throw new Error('Instagram session invalid/challenge');
  }

  if (status !== 200 || finalUrl !== 'https://www.instagram.com/accounts/edit/') {
    fail(4, 'BOOTSTRAP_HTTP_ERROR', { status, guard });
    throw new Error(`Bootstrap HTTP ${status}`);
  }

  const tokens = await page.evaluate(() => {
    const csrfCookie = document.cookie
      .split(';')
      .map(c => c.trim())
      .find(c => c.startsWith('csrftoken='));

    const csrf = csrfCookie
      ? csrfCookie.slice('csrftoken='.length)
      : '';

    let lsd = '';

    for (const script of document.querySelectorAll('script')) {
      const text = script.textContent || '';

      const m1 = text.match(/"LSD",\[\],\{"token":"([^"]+)"/);
      if (m1) {
        lsd = m1[1];
        break;
      }

      const m2 = text.match(/"name":"LSD".*?"token":"([^"]+)"/);
      if (m2) {
        lsd = m2[1];
        break;
      }
    }

    // HAR_AUTH_V2
    let fbDtsg = '';
    for (const script of document.querySelectorAll('script')) {
      const text = script.textContent || '';
      const pattern =
        /"DTSGInitialData"\s*,\s*\[\s*\]\s*,\s*(\{[^}]*\})/g;

      for (const match of text.matchAll(pattern)) {
        try {
          const data = JSON.parse(match[1]);
          if (typeof data.token === 'string' && data.token) {
            fbDtsg = data.token;
            break;
          }
        } catch {}
      }
      if (fbDtsg) break;
    }

    return { csrf, lsd, fbDtsg };
  });

  log('BOOTSTRAP_TOKENS', {
    csrfPresent: Boolean(tokens.csrf),
    lsdPresent: Boolean(tokens.lsd),
    fbDtsgPresent: Boolean(tokens.fbDtsg),
  });

  if (!tokens.csrf || !tokens.lsd || !tokens.fbDtsg) {
    fail(5, 'BOOTSTRAP_TOKEN_ERROR', {
      csrfPresent: Boolean(tokens.csrf),
      lsdPresent: Boolean(tokens.lsd),
      fbDtsgPresent: Boolean(tokens.fbDtsg),
      guard,
    });
    throw new Error('Missing CSRF, LSD or fb_dtsg token');
  }

  const result = await page.evaluate(
    async ({
      targetUserId,
      csrf,
      lsd,
      fbDtsg,
      friendlyName,
      docId,
    }) => {
      const params = new URLSearchParams();

      // HAR_REQUEST_ENVELOPE_V1
      params.set('__a', '1');
      params.set('__d', 'www');
      params.set('__user', '0');
      params.set('__comet_req', '7');
      params.set('fb_api_caller_class', 'RelayModern');
      params.set('server_timestamps', 'true');
      params.set('lsd', lsd);
      params.set('fb_api_req_friendly_name', friendlyName);
      params.set(
        'variables',
        JSON.stringify({
          reel_ids_arr: [String(targetUserId)],
          __relay_internal__pv__PolarisCommunityNoteStoriesLabelEnabledrelayprovider: true,
        }),
      );
      params.set('doc_id', docId);
      params.set('fb_dtsg', fbDtsg);

      let tokenSum = 0;
      for (let i = 0; i < fbDtsg.length; i++) {
        tokenSum += fbDtsg.charCodeAt(i);
      }
      params.set('jazoest', '2' + tokenSum);

      const resp = await fetch('/graphql/query', {
        method: 'POST',
        credentials: 'include',
        redirect: 'error',
        signal: AbortSignal.timeout(45000),
        headers: {
          'Content-Type': 'application/x-www-form-urlencoded',
          'X-CSRFToken': csrf,
          'X-IG-App-ID': '936619743392459',
          'X-ASBD-ID': '359341',
          'X-FB-Friendly-Name': friendlyName,
          'X-FB-LSD': lsd,
          'X-IG-Max-Touch-Points': '0',
          'X-Root-Field-Name': 'xdt_api__v1__feed__reels_media',
        },
        body: params.toString(),
      });

      return {
        status: resp.status,
        url: resp.url,
        redirected: resp.redirected,
        contentType: resp.headers.get('content-type') || '',
        text: await resp.text(),
      };
    },
    {
      targetUserId: TARGET_USER_ID,
      csrf: tokens.csrf,
      lsd: tokens.lsd,
      fbDtsg: tokens.fbDtsg,
      friendlyName: STORY_FRIENDLY_NAME,
      docId: STORY_DOC_ID,
    },
  );

  return { result, guard };
}

let mode;
try {
  mode = fetchMode('story');
  const direct = mode === 'http' || mode === 'auto';
  // Direct and isolated fallback trials must never launch a profile to resolve an ID.
  TARGET_USER_ID = mode === 'browser'
    ? await ensureTargetUserId(process.env, event => log(event))
    : process.env.IG_TARGET_USER_ID;
  if (!/^[1-9]\d{0,29}$/.test(TARGET_USER_ID || '')) throw new StoryFailure('CONFIG_ERROR', 1);
  log('STORY_FETCH_START', { mode });
  const { result, guard } = direct
    ? {
        result: await requestStoryHttp({ target: TARGET_USER_ID, session: readTestSession() }),
        guard: { allowed: 1, allowedGraphql: 1, blockedReadReceipt: 0 },
      }
    : await requestStoryBrowser(mode);
  log('STORY_HTTP_RESULT', { status: result.status, guard });
  if (guard.blockedReadReceipt > 0) throw new StoryFailure('CRITICAL_GUARD_INVARIANT_FAILURE', 10);
  if (guard.allowedGraphql !== 1) throw new StoryFailure('CRITICAL_GUARD_INVARIANT_FAILURE', 10);
  if (mode === 'fallback') checkTrialResponse(result.status, result.text);
  const { media, stories, owner } = parseStoryResponse(result, TARGET_USER_ID, TARGET_USERNAME, {
    requireAllMedia: mode !== 'browser',
  });

  // The parent accepts this private file only after successful process exit.
  if (process.env.IG_STORY_RESULT_FILE) {
    fs.writeFileSync(process.env.IG_STORY_RESULT_FILE, JSON.stringify(media), {
      mode: 0o600, flag: 'wx',
    });
  }
  log('STORY_FETCH_SUCCESS', {
    targetUsername: owner || null,
    targetUserId: TARGET_USER_ID,
    storyCount: stories.length,
    stories,
    guard,
  });
} catch (error) {
  if (!process.exitCode) {
    if (error instanceof StoryFailure) {
      // The normal session recovery probe uses the shared profile. It cannot
      // revalidate the independently supplied test session.
      const event = error.message === 'SESSION_INVALID' && mode !== 'browser'
        ? 'STORY_HTTP_SESSION_ERROR' : error.message;
      fail(error.exitCode, event, { status: error.status });
    }
    else if (error?.message === 'TARGET_SESSION_INVALID_CHECKPOINT_REQUIRED') fail(2, 'SESSION_INVALID_CHECKPOINT_REQUIRED');
    else if (error?.message === 'TARGET_SESSION_INVALID') fail(2, 'SESSION_INVALID');
    else if (error?.message === 'CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED') fail(6, 'SESSION_INVALID_CHECKPOINT_REQUIRED');
    else if (['CATALOG_HTTP_SESSION_UNAVAILABLE', 'CATALOG_HTTP_SESSION_INVALID', 'CATALOG_SESSION_INVALID'].includes(error?.message)) fail(1, 'STORY_HTTP_SESSION_ERROR');
    else if (/^CATALOG_HTTP_\d{3}$/.test(error?.message)) fail(6, 'STORY_HTTP_ERROR', { status: Number(error.message.slice(-3)) });
    else fail(1, 'STORY_FETCH_FATAL');
  }
} finally {
  if (context) {
    try {
      await context.close();
    } catch {
      log('BROWSER_CLOSE_ERROR');
      if (!process.exitCode) process.exitCode = 1;
    }
  }
}
