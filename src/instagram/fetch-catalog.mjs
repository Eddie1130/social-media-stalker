import { chromium } from 'playwright-core';
import fs from 'node:fs';
import { INSTAGRAM_CHROMIUM_ARGS } from './chromium-args.mjs';
import { makeRequest, decodeResponse, normalizeResponse, installCatalogGuard, instagramOfficialCounts } from './catalog-api.mjs';
import { checkTrialResponse, fetchCatalogHttp } from './catalog-http.mjs';
import { fetchMode, readTestSession, launchFallbackContext } from './fetch-policy.mjs';
import { relationshipRequest, relationshipPage, relationshipProfileRequest, exactRelationshipCount, fetchRelationshipBatch } from './ig-relationships.mjs';
import { fetchProfileEnrichmentBatch, validateEnrichmentPlan } from './ig-profile-enrichment.mjs';
const log=(event,data={})=>{
  const line=JSON.stringify({ts:new Date().toISOString(),event,...data});
  console.log(line);
  if(event==='CATALOG_OWNER_DIAGNOSTIC') {
    try { fs.appendFileSync('/app/logs/catalog-diagnostics.log',line+'\n',{mode:0o600}); }
    catch { console.log(JSON.stringify({ts:new Date().toISOString(),event:'CATALOG_DIAGNOSTIC_STORAGE_ERROR'})); }
  }
};
let context, stage='CONFIG';
const startedAt=Date.now();
try {
  log('CATALOG_REQUEST_VERSION',{version:'HIGHLIGHTS_GRAPHQL_V1'});
  const plan=JSON.parse(process.env.IG_CATALOG_PLAN || '{}');
  const config={target:process.env.IG_TARGET_USER_ID,username:process.env.IG_TARGET_USERNAME,postDoc:process.env.IG_POSTS_DOC_ID,pageDoc:process.env.IG_POSTS_PAGE_DOC_ID,reelsDoc:process.env.IG_REELS_DOC_ID,reelsPageDoc:process.env.IG_REELS_PAGE_DOC_ID,profileDoc:process.env.IG_PROFILE_DOC_ID};
  const relationship=plan.kind==='relationships';
  const enrichment=plan.kind==='profile-enrich';
  const queries=enrichment ? validateEnrichmentPlan(plan,Date.now(),config.profileDoc) : [];
  const spec=enrichment ? queries[0] : relationship ? relationshipRequest(plan,config.target) : makeRequest(plan,config);
  if(relationship && !/^[A-Za-z0-9_.]{1,30}$/.test(config.username)) throw Error('CATALOG_RELATIONSHIP_INVALID_USERNAME');
  const profileQuery=relationship ? relationshipProfileRequest(config.target,config.profileDoc) : null;
  const bootstrapPath=relationship ? '/'+config.username+'/' : '/accounts/edit/';
  if(!/^\d+$/.test(spec.doc || '0')) throw Error('CATALOG_INVALID_DOC_ID');
  const mode = ['posts', 'tray', 'highlight'].includes(plan.kind) ? fetchMode(plan.kind) : 'browser';
  const result = mode === 'http' || mode === 'auto'
    ? await requestHttp()
    : await requestBrowser({ plan, config, relationship, enrichment, queries, spec, profileQuery, bootstrapPath, mode });
  const { guard } = result;
  const minQueries=relationship ? result.pages.length : enrichment ? result.attempted.length : 1;
  const maxQueries=relationship ? 3 : minQueries;
  // Both transports must prove the expected read count before publishing a result.
  if(guard.blockedReadReceipt !== 0 || !Number.isInteger(guard.allowedQuery) ||
      guard.allowedQuery<minQueries || guard.allowedQuery>maxQueries) throw Error('CATALOG_GUARD_INVARIANT_FAILED');
  fs.writeFileSync(process.env.IG_CATALOG_RESULT_FILE,JSON.stringify(result),{mode:0o600,flag:'wx'});
  log('CATALOG_FETCH_SUCCESS',{kind:plan.kind,itemCount:enrichment ? Object.keys(result.profiles).length : (result.highlights||result.media||result.posts||result.reels||(result.post?[result.post]:result.avatar?[result.avatar]:[])).length,guard});

  async function requestHttp() {
    stage = 'HTTP';
    // Keep scheduler metadata (retry timers, titles) out of the transport contract.
    const query = { kind: plan.kind };
    if (plan.kind === 'posts') query.cursor = plan.cursor;
    if (plan.kind === 'highlight') query.id = plan.id;
    return fetchCatalogHttp({ plan: query, config, session: readTestSession() });
  }

}catch(e){log('CATALOG_FETCH_ERROR',{reason:/^CATALOG_[A-Z0-9_]+$/.test(e.message)?e.message:`CATALOG_${stage}_BROWSER_OR_NETWORK_ERROR`});process.exitCode=1;}
finally{if(context)try{await context.close();}catch{if(!process.exitCode)log('CATALOG_FETCH_ERROR',{reason:'CATALOG_BROWSER_CLOSE_ERROR'});process.exitCode=1;}}

async function requestBrowser({ plan, config, relationship, enrichment, queries, spec, profileQuery, bootstrapPath, mode }) {
  stage='BROWSER_START';
  const options = {executablePath:'/usr/bin/chromium',headless:true,serviceWorkers:'block',args:[...INSTAGRAM_CHROMIUM_ARGS]};
  context = mode === 'fallback'
    ? await launchFallbackContext(chromium, options)
    : await chromium.launchPersistentContext('/data/profile', options);
  const guard=await installCatalogGuard(context,spec,{bootstrapPath,additionalQuery:profileQuery,
    relationshipBatch:relationship && plan.batchPages===true,profileQueries:queries.slice(1),profileDoc:config.profileDoc});
  const page=context.pages()[0] ?? await context.newPage();
  stage='BOOTSTRAP';
  const response=await page.goto('https://www.instagram.com'+bootstrapPath,{waitUntil:'domcontentloaded',
    timeout:enrichment ? Math.max(1, Math.min(15000, plan.deadline-Date.now())) : 45000}).catch(error=>{
    if (guard.sessionRedirect) throw Error(guard.sessionRedirect);
    throw error;
  });
  const status=response?.status();
  const pathname=new URL(page.url()).pathname;
  if(/^\/(?:challenge|checkpoint)(?:\/|$)/i.test(pathname)) throw Error('CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED');
  if(/^\/accounts\/login(?:\/|$)/i.test(pathname)) throw Error('CATALOG_SESSION_INVALID');
  if(mode === 'fallback' && status === 401) throw Error('CATALOG_SESSION_INVALID');
  if(status!==200) throw Error(Number.isInteger(status)?`CATALOG_BOOTSTRAP_HTTP_${status}`:'CATALOG_BOOTSTRAP_HTTP_ERROR');
  if(pathname.toLowerCase()!==bootstrapPath.toLowerCase()) throw Error('CATALOG_BOOTSTRAP_UNEXPECTED_REDIRECT');
  if((relationship || enrichment) && !(await context.cookies('https://www.instagram.com')).some(cookie=>cookie.name==='sessionid' && cookie.value)) {
    throw Error('CATALOG_SESSION_INVALID');
  }
  stage='TOKENS';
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
  if(!tokens.csrf || (spec.friendly && (!tokens.lsd||!tokens.fbDtsg))) throw Error('CATALOG_BOOTSTRAP_TOKEN_ERROR');
  stage='GRAPHQL';
  const request=(query,timeout=45000,manualRedirect=false)=>page.evaluate(async({spec,tokens,timeout,manualRedirect})=>{
    const headers={'X-CSRFToken':tokens.csrf,'X-IG-App-ID':spec.app,'X-Requested-With':'XMLHttpRequest','Accept':'*/*'};
    if(spec.rootField) headers['X-Root-Field-Name']=spec.rootField;
    let body;
    if(spec.friendly){
      Object.assign(headers,{'Content-Type':'application/x-www-form-urlencoded','X-ASBD-ID':'359341','X-FB-Friendly-Name':spec.friendly,'X-FB-LSD':tokens.lsd});
      const form={__a:'1',__d:'www',__user:'0',__comet_req:'7',fb_api_caller_class:'RelayModern',server_timestamps:'true',lsd:tokens.lsd,fb_dtsg:tokens.fbDtsg,jazoest:'2'+[...tokens.fbDtsg].reduce((n,c)=>n+c.charCodeAt(0),0),fb_api_req_friendly_name:spec.friendly,doc_id:spec.doc,variables:JSON.stringify(spec.variables)};
      body=new URLSearchParams(form).toString();
    }
    const response=await fetch(spec.path+(spec.search || ''),{method:spec.method,headers,body,credentials:'include',redirect:manualRedirect?'manual':'error',...(spec.referer?{referrer:spec.referer}:{}),signal:AbortSignal.timeout(timeout)});
    return {status:response.status,text:await response.text(),redirect:response.type==='opaqueredirect'};
  },{spec:query,tokens,timeout,manualRedirect});
  let normalized, decoded;
  try {
    if(relationship) {
      let officialCounts;
      normalized=await fetchRelationshipBatch({
        plan,target:config.target,first:spec,allowNext:guard.allowRelationshipPage,
        continueBatch:()=>Date.now()-startedAt<55000,
        waitBetween:()=>new Promise(resolve=>setTimeout(resolve,1800)),
        requestList:async query=>{
          stage='RELATIONSHIP_LIST';
          return relationshipPage(decodeResponse(await request(query,12000)));
        },
        requestCount:async()=>{
          stage='RELATIONSHIP_PROFILE_QUERY';
          if(!tokens.lsd || !tokens.fbDtsg) throw Error('CATALOG_RELATIONSHIP_PROFILE_TOKEN_MISSING');
          const profile=decodeResponse(await request(profileQuery,20000));
          const count=exactRelationshipCount(profile.data?.user,config.target,config.username,plan.direction);
          officialCounts=instagramOfficialCounts(profile.data.user);
          return count;
        },
      });
      if (officialCounts) normalized.officialCounts=officialCounts;
    } else if (enrichment) {
      stage='PROFILE_ENRICH';
      normalized=await fetchProfileEnrichmentBatch({plan,queries,requestProfile:async(query,timeout)=>{
        const response=await request(query,timeout,true);
        if (response.redirect || response.status===401) throw Error('CATALOG_SESSION_INVALID');
        if ([200,400,403].includes(response.status)) {
          let message;
          try { message=JSON.parse(response.text.replace(/^\s*for\s*\(\s*;\s*;\s*\)\s*;\s*/, '')).message; } catch {}
          if (message==='checkpoint_required') throw Error('CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED');
          if (message==='login_required') throw Error('CATALOG_SESSION_INVALID');
        }
        return decodeResponse(response).data?.user;
      }});
    } else {
      const result=await request(spec);
      stage='RESPONSE';
      if (mode === 'fallback') checkTrialResponse(result.status, result.text);
      decoded=decodeResponse(result,{allowPostLocationImageError:plan.kind==='posts'});
      normalized=normalizeResponse(decoded,plan,config.target);
    }
  }
  catch (error) {
    if (mode === 'browser' && error.message === 'CATALOG_OWNER_MISMATCH' && plan.kind === 'posts') {
      const numeric = value => /^\d+$/.test(String(value || '')) ? String(value) : null;
      log('CATALOG_OWNER_DIAGNOSTIC', { target: config.target, username: config.username,
        paginated: !!plan.cursor, owners: (decoded.data?.xdt_api__v1__feed__user_timeline_graphql_connection?.edges || []).slice(0, 12).map(edge => { const p=edge?.node; return ({
          post: numeric(p?.pk), owner: numeric(p?.user?.pk ?? p?.user?.id),
          coauthors: (Array.isArray(p?.coauthor_producers) ? p.coauthor_producers : []).map(u => numeric(u?.pk ?? u?.id)).filter(Boolean),
          invited: (Array.isArray(p?.invited_coauthor_producers) ? p.invited_coauthor_producers : []).map(u => numeric(u?.pk ?? u?.id)).filter(Boolean),
          ownerKeys: Object.keys(p?.user || {}).filter(k => /^[a-z_]+$/.test(k)).slice(0, 25),
        }); }) });
    }
    throw error;
  }
  return {version:1,...(!enrichment ? {target:config.target} : {}),guard,...normalized};
}
