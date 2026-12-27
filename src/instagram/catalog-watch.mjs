import { archiveLimits } from '../shared/archive-pressure.mjs';
import { AtomicStateStore } from '../shared/atomic-state-store.mjs';
import { ArchiveProgress } from '../shared/archive-progress.mjs';
import { record } from '../shared/performance-metrics.mjs';
import { archiveBatch } from '../shared/archive-batch.mjs';
import { mergeOfficialCounts } from '../shared/official-counts.mjs';
import fs from 'node:fs';
import fsp from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import readline from 'node:readline';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { atomic } from '../shared/error-monitor.mjs';
import { downloadStory, archiveReason } from './story-archive.mjs';
import { formatJST } from '../shared/time-jst.mjs';
import { validMediaUrl } from './story-media.mjs';
import { splitCaption } from '../telegram/telegram-text.mjs';
import { validMediaDimensions } from '../shared/video-attributes.mjs';
import { checkpointRequired, sessionInvalid } from './targets.mjs';
import { idOK, avatarIdOK, validAvatarUrl, highlightId, REELS_MAX_PAGES } from './catalog-api.mjs';
import { runFetchPolicy, trialPaused } from './fetch-policy.mjs';

export function dateJST(seconds) {
  const d=new Date(Number(seconds)*1000+9*3600000);
  if(!Number.isFinite(d.getTime())||Number(seconds)<=0) throw Error('CATALOG_INVALID_TIME');
  return d.toISOString().slice(0,19).replaceAll('-','').replace('T','_').replaceAll(':','')+'_JST';
}
export function safeTitle(text) {
  return [...String(text||'highlight').replace(/[\\/:*?"<>|\x00-\x1f\x7f]/g,'_').replace(/\s+/g,' ').trim().replace(/^[. ]+|[. ]+$/g,'')].slice(0,50).join('')||'highlight';
}
const hash=text=>createHash('sha256').update(text).digest('hex');
const obj=v=>v && typeof v==='object' && !Array.isArray(v);
const safeReason=e=>/^CATALOG_[A-Z0-9_]+$/.test(e?.message||'')?e.message:archiveReason(e);
const sequence=n=>String(n).padStart(5,'0');
export async function fetchCatalog(plan,{signal,onChild=()=>{},script='/app/src/instagram/fetch-catalog.mjs',env=process.env}={}) {
  return runFetchPolicy({ kind: plan.kind, env, signal,
    run: childEnv => fetchCatalogChild(plan, { signal, onChild, script, env: childEnv }) });
}
async function fetchCatalogChild(plan, { signal, onChild, script, env }) {
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'ig-catalog-')),result=path.join(dir,'result.json');
  try {
    await new Promise((resolve,reject)=>{
      const child=spawn(process.execPath,[script],{detached:true,stdio:['ignore','pipe','pipe'],env:{...env,IG_CATALOG_PLAN:JSON.stringify(plan),IG_CATALOG_RESULT_FILE:result}});
      onChild(child);let success=false,reason='CATALOG_FETCH_FAILED';
      const kill=()=>{try{process.kill(-child.pid,'SIGKILL');}catch{}};
      const timer=setTimeout(()=>{if(!checkpointRequired(Error(reason)))reason='CATALOG_FETCH_TIMEOUT';kill();},115000);
      signal?.addEventListener('abort',kill,{once:true});if(signal?.aborted)kill();
      readline.createInterface({input:child.stdout}).on('line',line=>{try{const r=JSON.parse(line);if(r.event==='CATALOG_OWNER_DIAGNOSTIC')console.log(JSON.stringify({ts:new Date().toISOString(),event:r.event,target:env.IG_TARGET_USER_ID,username:env.IG_TARGET_USERNAME,paginated:r.paginated,owners:r.owners}));if(r.event==='CATALOG_FETCH_SUCCESS')success=true;if(r.event==='CATALOG_FETCH_ERROR'&&/^CATALOG_[A-Z0-9_]+$/.test(r.reason))reason=r.reason;}catch{}});
      child.stderr.resume();
      child.on('error',()=>{reason='CATALOG_PROCESS_START_ERROR';});
      child.on('close',code=>{clearTimeout(timer);signal?.removeEventListener('abort',kill);onChild(null);if(code===0&&success&&!signal?.aborted)resolve();else reject(Error(reason));});
    });
    return JSON.parse(fs.readFileSync(result,'utf8'));
  } finally {fs.rmSync(dir,{recursive:true,force:true});}
}
export class CatalogWatcher {
  constructor({root,stateDir,target,username,log,subscriptionPolicy,fetcher=fetchCatalog,downloader=downloadStory,postsInterval=900,highlightsInterval=900,reelsEnabled=true,reelsInterval=postsInterval,reelsMaxPages=REELS_MAX_PAGES,avatarEnabled=true,avatarInterval=3600}) {
    if(!path.isAbsolute(root)||!/^\d+$/.test(target))throw Error('CATALOG_INVALID_CONFIG');
    for(const n of [postsInterval,highlightsInterval,reelsInterval,avatarInterval])if(!Number.isInteger(n)||n<300||n>86400)throw Error('CATALOG_INVALID_INTERVAL');
    if(!Number.isInteger(reelsMaxPages)||reelsMaxPages<1||reelsMaxPages>REELS_MAX_PAGES)throw Error('CATALOG_INVALID_CONFIG');
    Object.assign(this,{root,target,username,log,subscriptionPolicy,fetcher,downloader,postsInterval,highlightsInterval,reelsEnabled:Boolean(reelsEnabled),reelsInterval,reelsMaxPages,avatarEnabled:Boolean(avatarEnabled),avatarInterval});
    this.file=path.join(stateDir,`catalog-${target}.json`);this.required=this.file+'.required';
    if(fs.existsSync(this.required)&&!fs.existsSync(this.file))throw Error('CATALOG_HISTORY_MISSING');
    try{this.state=JSON.parse(fs.readFileSync(this.file,'utf8'));}
    catch(e){if(e.code!=='ENOENT')throw Error('CATALOG_HISTORY_READ_OR_PARSE_ERROR');this.state={version:1,target,
      posts:{baseline:false,cursor:null,cursors:[],nextAt:0,failures:0,nextIndex:1,records:{}},
      reels:{baseline:false,cursor:null,cursors:[],seenIds:[],pageCount:0,todo:[],nextAt:0,failures:0,latestScan:{nextAt:0,failures:0}},
      avatar:{baseline:false,nextAt:0,failures:0,nextIndex:1,currentVersion:null,records:{},history:[],historyDirty:false},
      highlights:{baseline:false,todo:[],nextAt:0,failures:0,nextIndex:1,records:{}},assets:{},captions:{}};}
    const s=this.state;
    if(s.version!==1||s.target!==target||!obj(s.posts)||!obj(s.highlights)||!obj(s.assets)||!obj(s.captions))throw Error('CATALOG_INVALID_HISTORY');
    for(const group of [s.posts,s.highlights])if(!obj(group.records)||typeof group.baseline!=='boolean'||!Number.isInteger(group.nextIndex)||group.nextIndex<1||!Number.isFinite(group.nextAt)||!Number.isInteger(group.failures)||group.failures<0)throw Error('CATALOG_INVALID_HISTORY');
    if(!Array.isArray(s.highlights.todo)||!Array.isArray(s.posts.cursors)||(s.posts.cursor!==null&&typeof s.posts.cursor!=='string'))throw Error('CATALOG_INVALID_HISTORY');
    s.posts.latestScan ??= {nextAt:0,failures:0};
    if(!obj(s.posts.latestScan)||!Number.isFinite(s.posts.latestScan.nextAt)||!Number.isInteger(s.posts.latestScan.failures)||s.posts.latestScan.failures<0)throw Error('CATALOG_INVALID_HISTORY');
    s.reels ??= {baseline:false,cursor:null,cursors:[],seenIds:[],pageCount:0,todo:[],nextAt:0,failures:0,latestScan:{nextAt:0,failures:0}};
    if(!obj(s.reels)||typeof s.reels.baseline!=='boolean'||!Number.isFinite(s.reels.nextAt)||!Number.isInteger(s.reels.failures)||s.reels.failures<0||!Array.isArray(s.reels.cursors)||!Array.isArray(s.reels.seenIds)||!Array.isArray(s.reels.todo)||!Number.isInteger(s.reels.pageCount)||s.reels.pageCount<0||(s.reels.cursor!==null&&typeof s.reels.cursor!=='string'))throw Error('CATALOG_INVALID_HISTORY');
    s.reels.latestScan ??= {nextAt:0,failures:0};
    if(!obj(s.reels.latestScan)||!Number.isFinite(s.reels.latestScan.nextAt)||!Number.isInteger(s.reels.latestScan.failures)||s.reels.latestScan.failures<0)throw Error('CATALOG_INVALID_HISTORY');
    s.avatar ??= {baseline:false,nextAt:0,failures:0,nextIndex:1,currentVersion:null,records:{},history:[],historyDirty:false};
    if(!obj(s.avatar)||typeof s.avatar.baseline!=='boolean'||!Number.isFinite(s.avatar.nextAt)||!Number.isInteger(s.avatar.failures)||s.avatar.failures<0||!Number.isInteger(s.avatar.nextIndex)||s.avatar.nextIndex<1||!obj(s.avatar.records)||!Array.isArray(s.avatar.history)||(s.avatar.currentVersion!==null&&typeof s.avatar.currentVersion!=='string'))throw Error('CATALOG_INVALID_HISTORY');
    for(const record of Object.values(s.posts.records))this.full(record.folder);
    for(const record of Object.values(s.highlights.records))this.full(record.folder);
    for(const record of Object.values(s.avatar.records))this.full(record.base);
    for(const asset of Object.values(s.assets)) {
      this.full(asset.base);
      const validAssetId = asset.kind === 'avatar' ? avatarIdOK(asset.id) : idOK(asset.id);
      const validUrl = asset.kind === 'avatar' ? validAvatarUrl(asset.mediaUrl) : validMediaUrl(asset.mediaUrl);
      if(!validUrl||!validAssetId||![1,2].includes(asset.mediaType)||typeof asset.archiveDone!=='boolean'||typeof asset.telegramDone!=='boolean')throw Error('CATALOG_INVALID_ASSET_HISTORY');
    }
    for(const caption of Object.values(s.captions)){this.full(caption.file);if(typeof caption.text!=='string')throw Error('CATALOG_INVALID_CAPTION_HISTORY');}
    this.persist();
  }
  full(relative) {
    if(typeof relative!=='string'||! /^(posts|highlight|avatar)\//.test(relative)||relative.split(/[\\/]/).some(x=>!x||x==='.'||x==='..')||path.isAbsolute(relative))throw Error('CATALOG_INVALID_PATH');
    const file=path.resolve(this.root,relative);
    if(!file.startsWith(path.resolve(this.root)+path.sep))throw Error('CATALOG_INVALID_PATH');return file;
  }
  persist(){this.coverageCache=null;atomic(this.file,this.state);this.asyncStore=null;if(!fs.existsSync(this.required))fs.writeFileSync(this.required,'required',{flag:'wx',mode:0o600});}
  async persistAsync(){
    this.coverageCache = null;
    this.asyncStore ||= new AtomicStateStore({file:this.file,initial:this.state});
    const snapshot=structuredClone(this.state),started=performance.now();
    await this.asyncStore.transact(()=>snapshot);
    record('settings_commit',performance.now()-started,{platform:'ig',outcome:'ok'});
  }
  async observeOfficialCounts(observation) {
    const previous = this.state.officialCounts;
    const merged = mergeOfficialCounts(previous, observation);
    if (merged === previous) return;
    this.asyncStore ||= new AtomicStateStore({ file: this.file, initial: this.state });
    this.state.officialCounts = merged;
    try { await this.persistAsync(); }
    catch (error) {
      this.state.officialCounts = previous;
      this.coverageCache = null;
      this.asyncStore = null;
      throw error;
    }
  }
  coverage() {
    if (this.coverageCache) return this.coverageCache;
    const { posts, highlights, avatar, assets, officialCounts } = this.state;
    const coverage = { mainGridPosts: 0, reelsOnlyPosts: 0, unknownGridPosts: 0, highlightSets: 0, highlightMedia: 0, avatarVersions: 0 };
    for (const [id, item] of Object.entries(posts.records)) {
      const parts = Object.keys(item.parts || {});
      if (!parts.length || !parts.every(part => assets[`post:${id}:${part}`]?.archiveDone)) continue;
      if (item.mainGrid === true || (item.mainGrid == null && !item.isReel)) coverage.mainGridPosts++;
      else if (item.mainGrid === false) coverage.reelsOnlyPosts++;
      else coverage.unknownGridPosts++;
    }
    for (const [id, item] of Object.entries(highlights.records)) {
      const parts = Object.keys(item.parts || {});
      const ready = parts.filter(part => assets[`highlight:${id}:${part}`]?.archiveDone).length;
      coverage.highlightMedia += ready;
      if (ready && ready === parts.length) coverage.highlightSets++;
    }
    for (const id of Object.keys(avatar.records)) if (assets[`avatar:${this.target}:${id}`]?.archiveDone) coverage.avatarVersions++;
    if (officialCounts) coverage.officialCounts = officialCounts;
    this.coverageCache = coverage;
    return this.coverageCache;
  }
  addAsset(kind,parent,part,record,title,code,quiet,{isReel=false}={}) {
    if(!idOK(part.id)||!validMediaUrl(part.mediaUrl)||![1,2].includes(part.mediaType))throw Error('CATALOG_INVALID_MEDIA');
    const key=`${kind}:${parent}:${part.id}`,old=this.state.assets[key];
    const index=record.parts[part.id] ?? (record.parts[part.id]=record.nextPart++);
    const base=kind==='post'?`${record.folder}/${String(index).padStart(2,'0')}`:`${record.folder}/${String(index).padStart(3,'0')}_${dateJST(part.takenAt)}`;
    this.full(base);
    this.state.assets[key]={...old,...part,key,kind,parent,title,code,base:old?.base||base,archiveDone:old?.archiveDone??false,telegramDone:old?.telegramDone??quiet,detectedAt:old?.detectedAt??Date.now(),lastAttemptAt:old?.lastAttemptAt??0,...(old?.isReel||isReel?{isReel:true}:{})};
  }
  ingestPostItem(post,{quiet,isReel=false}={}) {
    if(!idOK(post?.id)||!Array.isArray(post.media)||!post.media.length||typeof post.caption!=='string')throw Error('CATALOG_INVALID_POST');
    const {posts}=this.state;
    let record=posts.records[post.id];
    const existed=Boolean(record);
    if(!record){const index=posts.nextIndex++;record=posts.records[post.id]={index,folder:`posts/${sequence(index)}_${dateJST(post.takenAt)}`,parts:{},nextPart:1,...(isReel?{isReel:true}:{})};}
    if (!isReel || !existed) record.mainGrid = !isReel;
    record.takenAt=post.takenAt;
    this.state.captions[post.id]={...this.state.captions[post.id],file:record.folder+'/caption.txt',text:post.caption,hash:hash(post.caption)};
    for(const part of post.media)this.addAsset('post',post.id,part,record,'',post.code,quiet,{isReel:existed?Boolean(record.isReel):isReel});
  }
  ingest(plan,result) {
    if(result.version!==1||result.target!==this.target||result.kind!==plan.kind||result.guard?.blockedReadReceipt!==0||result.guard?.allowedQuery!==1)throw Error('CATALOG_UNTRUSTED_RESULT');
    this.coverageCache = null;
    const {posts,reels,avatar,highlights}=this.state;
    if(plan.kind==='posts') {
      if(!Array.isArray(result.posts)||typeof result.hasNext!=='boolean')throw Error('CATALOG_INVALID_POSTS_RESULT');
      if(result.hasNext && (typeof result.cursor!=='string'||!result.cursor||(!plan.latest&&posts.cursors.includes(result.cursor))))throw Error('CATALOG_PAGINATION_LOOP');
      for(const post of result.posts) {
        if(!idOK(post.id)||!Array.isArray(post.media)||!post.media.length||typeof post.caption!=='string')throw Error('CATALOG_INVALID_POST');
        if (this.cutoff && post.takenAt*1000 < this.cutoff && !posts.backfill) {
          if (posts.records[post.id]) posts.records[post.id].mainGrid = true;
          continue;
        }
        this.ingestPostItem(post,{quiet:this.cutoff ? post.takenAt*1000 < this.cutoff : !posts.baseline});
      }
      if(plan.cursor===null)posts.latestScan={nextAt:Date.now()+this.postsInterval*1000,failures:0};
      // Latest-page refreshes ingest media without changing the history checkpoint.
      if(plan.latest)return;
      const more=result.hasNext && (!this.cutoff || posts.backfill || result.posts.length && result.posts.at(-1).takenAt*1000>=this.cutoff && !posts.previousHead?.includes(result.posts.at(-1).id));
      if(plan.cursor===null)posts.pendingHead=result.posts.map(p=>p.id);
      posts.cursor=more?result.cursor:null;
      if(more){posts.cursors.push(result.cursor);posts.nextAt=0;}
      else{
        if(!this.cutoff||posts.backfill){posts.historyCompleted=true;posts.historyCompletedAt=this.state.historyAt||Date.now();}
        posts.previousHead=posts.pendingHead;posts.backfill=false;posts.cursors=[];posts.nextAt=Date.now()+this.postsInterval*1000;posts.baseline=true;
      }
      posts.failures=0;
    }else if(plan.kind==='reels'){
      if(!Array.isArray(result.reels)||typeof result.hasNext!=='boolean')throw Error('CATALOG_INVALID_REELS_RESULT');
      if(result.hasNext && (typeof result.cursor!=='string'||!result.cursor||(!plan.latest&&reels.cursors.includes(result.cursor))))throw Error('CATALOG_PAGINATION_LOOP');
      const seenSet=new Set(plan.cursor===null?[]:reels.seenIds);
      const fresh=plan.latest?result.reels:result.reels.filter(item=>!seenSet.has(item?.id));
      if(!plan.latest&&result.reels.length>0&&fresh.length===0)throw Error('CATALOG_REELS_REPEATED_PAGE');
      const nextPageCount=plan.cursor===null?1:(reels.pageCount||0)+1;
      for(const item of fresh) {
        if(!idOK(item?.id)||typeof item.code!=='string'||!item.code)throw Error('CATALOG_INVALID_REEL');
        if(item.complete) {
          if(this.cutoff && item.takenAt*1000 < this.cutoff && !reels.backfill) continue;
          this.ingestPostItem(item,{quiet:this.cutoff ? item.takenAt*1000 < this.cutoff : !reels.baseline,isReel:true});
        } else if(!posts.records[item.id] && !reels.todo.some(entry=>entry.id===item.id)) {
          reels.todo.push({id:item.id,code:item.code,quiet:this.cutoff?false:!reels.baseline});
        }
      }
      if(plan.cursor===null)reels.latestScan={nextAt:Date.now()+this.reelsInterval*1000,failures:0};
      if(plan.latest)return;
      const last=result.reels.at(-1);
      const lastKnownTakenAt=last?.complete?last.takenAt:posts.records[last?.id]?.takenAt;
      const headHit=!reels.backfill&&Array.isArray(reels.previousHead)&&result.reels.length>0&&reels.previousHead.includes(last.id);
      const cutoffHit=Boolean(this.cutoff&&!reels.backfill&&Number.isFinite(lastKnownTakenAt)&&lastKnownTakenAt*1000<this.cutoff);
      const more=result.hasNext&&!headHit&&!cutoffHit;
      if(more&&nextPageCount>=this.reelsMaxPages)throw Error('CATALOG_REELS_PAGE_BUDGET_REACHED');
      if(plan.cursor===null)reels.pendingHead=result.reels.map(r=>r.id);
      for(const item of result.reels)seenSet.add(item.id);
      reels.seenIds=[...seenSet];
      reels.pageCount=nextPageCount;
      reels.cursor=more?result.cursor:null;
      if(more){reels.cursors.push(result.cursor);reels.nextAt=0;}
      else{
        reels.previousHead=reels.pendingHead;reels.cursors=[];reels.seenIds=[];reels.pageCount=0;
        if(!reels.todo.length){
          if(!this.cutoff||reels.backfill){reels.historyCompleted=true;reels.historyCompletedAt=this.state.historyAt||Date.now();}
          reels.backfill=false;reels.baseline=true;reels.nextAt=Date.now()+this.reelsInterval*1000;
        }
        else reels.nextAt=0;
      }
      reels.failures=0;
    }else if(plan.kind==='reelMedia'){
      if(!result.post||result.post.id!==plan.id)throw Error('CATALOG_INVALID_REEL_MEDIA_RESULT');
      if(!(this.cutoff && result.post.takenAt*1000 < this.cutoff && !reels.backfill)) {
        const quiet=this.cutoff ? result.post.takenAt*1000 < this.cutoff : (plan.quiet ?? !reels.baseline);
        this.ingestPostItem(result.post,{quiet,isReel:true});
      }
      reels.todo=reels.todo.filter(entry=>entry.id!==plan.id);reels.failures=0;
      if(!reels.todo.length && reels.cursor===null){
        if(!this.cutoff||reels.backfill){reels.historyCompleted=true;reels.historyCompletedAt=this.state.historyAt||Date.now();}
        reels.backfill=false;reels.baseline=true;reels.nextAt=Date.now()+this.reelsInterval*1000;
      }
      else reels.nextAt=0;
    }else if(plan.kind==='avatar'){
      const item=result.avatar;
      if(!item||typeof item!=='object'||!avatarIdOK(item.versionId)||!validAvatarUrl(item.mediaUrl)||item.mediaType!==1)throw Error('CATALOG_INVALID_AVATAR_RESULT');
      const now=Date.now(),versionId=item.versionId,key=`avatar:${this.target}:${versionId}`;
      const existing=avatar.records[versionId];
      if(existing) {
        existing.lastSeenAt=now;
        if(this.state.assets[key] && !this.state.assets[key].archiveDone) {
          this.state.assets[key]={...this.state.assets[key],mediaUrl:item.mediaUrl};
        }
        if(avatar.history.at(-1)?.versionId!==versionId) {
          avatar.history.push({versionId,versionSource:item.versionSource,pathHash:item.pathHash,detectedAt:now,index:existing.index,reverted:true});
          avatar.historyDirty=true;
        }
      } else {
        const index=avatar.nextIndex++;
        const base=`avatar/${sequence(index)}_${dateJST(Math.floor(now/1000))}_${versionId}`;
        this.full(base);
        avatar.records[versionId]={index,versionId,versionSource:item.versionSource,pathHash:item.pathHash,base,detectedAt:now,lastSeenAt:now};
        avatar.history.push({versionId,versionSource:item.versionSource,pathHash:item.pathHash,detectedAt:now,index});
        avatar.historyDirty=true;
        this.state.assets[key]={
          id:versionId,key,kind:'avatar',parent:this.target,mediaType:1,mediaUrl:item.mediaUrl,base,
          ...(validMediaDimensions(item.width,item.height)?{width:item.width,height:item.height}:{}),
          archiveDone:false,telegramDone:true,detectedAt:now,lastAttemptAt:0,versionSource:item.versionSource,pathHash:item.pathHash,
        };
      }
      avatar.currentVersion=versionId;
      avatar.lastCheckedAt=now;
      avatar.baseline=true;
      avatar.failures=0;
      avatar.nextAt=now+this.avatarInterval*1000;
      const counts = mergeOfficialCounts(this.state.officialCounts, result.officialCounts);
      if (counts) this.state.officialCounts = counts;
    }else if(plan.kind==='tray'){
      if(!Array.isArray(result.highlights))throw Error('CATALOG_INVALID_TRAY_RESULT');
      highlights.lastTrayAt=Date.now();
      highlights.todo=result.highlights.map(h=>({id:highlightId(h.id),title:String(h.title)}));
      if(!highlights.todo.length){
        if(!this.cutoff||highlights.backfill){highlights.historyCompleted=true;highlights.historyCompletedAt=this.state.historyAt||Date.now();}
        highlights.backfill=false;highlights.baseline=true;highlights.nextAt=Date.now()+this.highlightsInterval*1000;
      }
      else highlights.nextAt=0;
      highlights.failures=0;
    }else{
      if(result.id!==plan.id||!Array.isArray(result.media))throw Error('CATALOG_INVALID_REEL_RESULT');
      let record=highlights.records[plan.id];
      if(!record){const index=highlights.nextIndex++;record=highlights.records[plan.id]={index,folder:`highlight/${String(index).padStart(2,'0')}_${safeTitle(plan.title)}`,parts:{},nextPart:1};}
      for(const part of result.media.filter(part=>!this.cutoff || highlights.backfill || part.takenAt*1000>=this.cutoff))this.addAsset('highlight',plan.id,part,record,plan.title,null,this.cutoff ? part.takenAt*1000 < this.cutoff : !highlights.baseline);
      highlights.todo=highlights.todo.filter(h=>h.id!==plan.id);highlights.failures=0;
      if(!highlights.todo.length){
        if(!this.cutoff||highlights.backfill){highlights.historyCompleted=true;highlights.historyCompletedAt=this.state.historyAt||Date.now();}
        highlights.backfill=false;highlights.baseline=true;highlights.nextAt=Date.now()+this.highlightsInterval*1000;
      }
      else highlights.nextAt=0;
    }
  }
  async check(signal,onChild,{shouldYield=()=>false}={}) {
    const policy = this.subscriptionPolicy?.();
    this.cutoff = policy?.cutoff || 0;
    if (policy?.historyAt > (this.state.historyAt || 0)) {
      this.state.historyAt = policy.historyAt;
      Object.assign(this.state.posts, {cursor:null,cursors:[],nextAt:0,backfill:true,historyCompleted:false});
      Object.assign(this.state.reels, {baseline:false,cursor:null,cursors:[],seenIds:[],pageCount:0,todo:[],nextAt:0,backfill:true,historyCompleted:false,autoHistoryTriggered:true});
      Object.assign(this.state.highlights, {todo:[],nextAt:0,backfill:true,historyCompleted:false});
      this.persist();
    } else {
      // One-time automatic Reels history backfill for accounts whose Posts/Highlights history was archived before Reels scanning existed.
      const hasPreCutoffPosts = this.cutoff > 0 && Object.values(this.state.posts.records).some(r => Number.isFinite(r.takenAt) && r.takenAt * 1000 < this.cutoff);
      const hadHistoricalArchive = (this.state.historyAt || 0) > 0 || policy?.previouslyArchived === true || hasPreCutoffPosts;
      let migrated = false;
      if (hadHistoricalArchive) {
        if (this.state.posts.historyCompleted == null && this.state.posts.baseline === true && !this.state.posts.backfill && !this.state.posts.cursor) {
          this.state.posts.historyCompleted = true;
          migrated = true;
        }
        if (this.state.highlights.historyCompleted == null && this.state.highlights.baseline === true && !this.state.highlights.backfill && !this.state.highlights.todo.length) {
          this.state.highlights.historyCompleted = true;
          migrated = true;
        }
        if (this.reelsEnabled && this.state.reels.historyCompleted !== true && !this.state.reels.autoHistoryTriggered) {
          Object.assign(this.state.reels, {
            baseline: false,
            cursor: null,
            cursors: [],
            seenIds: [],
            pageCount: 0,
            todo: [],
            nextAt: 0,
            backfill: true,
            historyCompleted: false,
            autoHistoryTriggered: true,
          });
          migrated = true;
          this.log('CATALOG_REELS_AUTO_BACKFILL_STARTED');
        }
      }
      if (migrated) this.persist();
    }
    const tasks=['latestPosts','posts',...(this.reelsEnabled?['latestReels','reels']:[]),...(this.avatarEnabled?['avatar']:[]),'highlights'];
    for(const task of tasks) {
      if(shouldYield())break;
      const latest=task==='latestPosts'||task==='latestReels',group=task==='latestPosts'?'posts':task==='latestReels'?'reels':task;
      if(latest&&(!this.state[group].baseline||!this.state[group].cursor))continue;
      const state=latest?this.state[group].latestScan:this.state[group];if(signal.aborted||Date.now()<state.nextAt)continue;
      const historical=!latest&&(((group==='posts'||group==='reels')&&!!state.cursor)||(group==='highlights'&&!state.baseline));
      if(historical&&!archiveLimits().allowHistoricalDiscovery){if(Date.now()-(this.lastHistoricalQuery||0)<60000)continue;this.lastHistoricalQuery=Date.now();}
      const refreshFailedTray = group === 'highlights' && state.todo.length > 0 && state.todo.every(h => h.failures > 0) && Date.now() - (state.lastTrayAt || 0) >= this.highlightsInterval * 1000;
      const due = group === 'highlights' ? state.todo.find(h => !h.retryAt || Date.now() >= h.retryAt)
        : (group === 'reels' && !latest) ? state.todo.find(r => !r.retryAt || Date.now() >= r.retryAt) : null;
      if (group === 'highlights' && state.todo.length && !due && !refreshFailedTray) continue;
      if (group === 'reels' && !latest && state.todo.length && !due && !state.cursor) continue;
      const plan=group==='posts'?{kind:'posts',cursor:latest?null:state.cursor,...(latest?{latest:true}:{})}:
        group==='reels'?(latest?{kind:'reels',cursor:null,latest:true}:due?{kind:'reelMedia',...due}:{kind:'reels',cursor:state.cursor}):
        group==='avatar'?{kind:'avatar'}:
        refreshFailedTray?{kind:'tray'}:due?{kind:'highlight',...due}:{kind:'tray'};
      const scope=latest?`${group}:latest`:plan.kind==='highlight'?'highlight:'+plan.id:plan.kind==='reelMedia'?'reel:'+plan.id:group;
      this.log('CATALOG_CHECK_STARTED',{group,scope,kind:plan.kind});
      // Restore the previous in-memory snapshot if validation fails midway.
      const snapshot=JSON.stringify(this.state);
      try {const result=await this.fetcher(plan,{signal,onChild});this.ingest(plan,result);}
      catch(e){
        this.state=JSON.parse(snapshot);if(signal.aborted)return;
        if(checkpointRequired(e) || trialPaused(e))throw e;
        if(sessionInvalid(e))throw Error('SHARED_SESSION_INVALID');
        const failed=latest?this.state[group].latestScan:this.state[group];failed.failures++;
        failed.nextAt=Date.now()+Math.min(3600,300*2**Math.min(failed.failures,4))*1000;
        if (plan.kind === 'highlight' || plan.kind === 'reelMedia') {
          const entry=failed.todo.find(h=>h.id===plan.id);
          if(entry){
            entry.failures=(entry.failures||0)+1;
            entry.retryAt=Date.now()+Math.min(3600,300*2**Math.min(entry.failures,4))*1000;
            failed.nextAt=0;
          }
        }
        this.persist();this.log('CATALOG_CHECK_FAILED',{group,scope,reason:safeReason(e)});continue;
      }
      this.persist();this.log('CATALOG_CHECK_OK',{group,scope,kind:plan.kind,baselineComplete:this.state[group].baseline});
      if((group==='posts'||group==='reels')&&!latest&&plan.cursor===null)this.log('CATALOG_CHECK_OK',{group,scope:`${group}:latest`,kind:plan.kind,baselineComplete:this.state[group].baseline});
    }
  }
  async deliver(signal,sendTelegram,{shouldYield=()=>false}={}) {
    const started=Date.now();let ok=true,sends=0,tgBlocked=false;
    try { if (!(await fsp.stat(this.root)).isDirectory()) throw Error('CATALOG_ROOT_NOT_DIRECTORY'); }
    catch(e) { this.log('CATALOG_STORAGE_ERROR',{reason:safeReason(e)}); return false; }
    this.log('CATALOG_STORAGE_OK');
    this.asyncStore ||= new AtomicStateStore({file:this.file,initial:this.state});
    const progress=new ArchiveProgress({commit:()=>this.persistAsync()});
    const captions=[];
    for(const [id,caption] of Object.entries(this.state.captions).filter(([,c])=>c.savedHash!==c.hash&&Date.now()>=(c.retryAt||0)).sort(([,a],[,b])=>(a.lastAttemptAt||0)-(b.lastAttemptAt||0)).slice(0,10)) {
      if(signal.aborted||shouldYield())break;
      caption.lastAttemptAt=Date.now();
      try {
        const file=this.full(caption.file);await fsp.mkdir(path.dirname(file),{recursive:true});
        const temp=file+'.part';await fsp.writeFile(temp,caption.text,{mode:0o644});
        const handle=await fsp.open(temp,'r+');try{await handle.sync();}finally{await handle.close();}
        await fsp.rename(temp,file);caption.savedHash=caption.hash;caption.retryAt=0;
      }catch(e){ok=false;caption.retryAt=Date.now()+60000;await this.persistAsync();this.log('CATALOG_CAPTION_RETRY',{id,reason:archiveReason(e)});continue;}
      const completion=progress.complete('caption:'+id,{}).then(()=>this.log('CATALOG_CAPTION_SAVED',{id}));void completion.catch(()=>{});captions.push(completion);
    }
    await Promise.all([...captions,progress.flush()]);
    const pending=Object.values(this.state.assets).filter(a=>!a.archiveDone||!a.telegramDone).sort((a,b)=>(a.lastAttemptAt||0)-(b.lastAttemptAt||0));
    const completions=[];
    try { await archiveBatch(pending.filter(asset=>!asset.archiveDone&&Date.now()>=(asset.archiveRetryAt||0)),async asset=>{
      this.log('CATALOG_MEDIA_STARTED',{key:asset.key});
      let saved;
      try{saved=await this.downloader(this.root,asset.base,asset,{signal,timeoutMs:45000});}
      catch(e){if(signal.aborted||shouldYield())return;ok=false;asset.lastAttemptAt=Date.now();asset.archiveRetryAt=Date.now()+60000;await this.persistAsync();this.log('CATALOG_ARCHIVE_RETRY',{key:asset.key,reason:archiveReason(e)});}
      if(saved){
        asset.archiveDone=true;asset.archiveRetryAt=0;asset.relativePath=saved.relativePath;asset.bytes=saved.bytes;
        if(asset.kind==='avatar' && this.state.avatar.records[asset.id]) {
          this.state.avatar.records[asset.id].relativePath=saved.relativePath;
          this.state.avatar.records[asset.id].bytes=saved.bytes;
          this.state.avatar.historyDirty=true;
        }
        const completion=progress.complete(asset.key,{}).then(()=>this.log('CATALOG_MEDIA_SAVED',{key:asset.key,path:saved.relativePath,bytes:saved.bytes}));
        void completion.catch(()=>{});completions.push(completion);
      }
    },{signal,shouldYield,concurrency:archiveLimits().downloadConcurrency});
    } finally { await Promise.all([...completions,progress.flush()]); }
    if(this.state.avatar.historyDirty && !signal.aborted && !shouldYield()) {
      try {
        const file=this.full('avatar/history.json');
        await fsp.mkdir(path.dirname(file),{recursive:true});
        const temp=file+'.part';
        const payload={
          version:1,
          target:this.target,
          username:this.username,
          currentVersion:this.state.avatar.currentVersion,
          updatedAt:new Date().toISOString(),
          versions:Object.values(this.state.avatar.records).sort((a,b)=>a.index-b.index).map(({index,versionId,versionSource,pathHash,relativePath,bytes,detectedAt,lastSeenAt})=>({index,versionId,versionSource,pathHash,relativePath:relativePath||null,bytes:bytes||null,detectedAt,lastSeenAt})),
          history:this.state.avatar.history,
        };
        await fsp.writeFile(temp,JSON.stringify(payload,null,2),{mode:0o644});
        const handle=await fsp.open(temp,'r+');try{await handle.sync();}finally{await handle.close();}
        await fsp.rename(temp,file);
        this.state.avatar.historyDirty=false;
        await this.persistAsync();
        this.log('CATALOG_AVATAR_HISTORY_SAVED',{versions:Object.keys(this.state.avatar.records).length});
      } catch(e) {
        ok=false;
        this.log('CATALOG_AVATAR_HISTORY_RETRY',{reason:archiveReason(e)});
      }
    }
    const groups=[],posts=new Map();
    for(const asset of pending.filter(a=>!a.telegramDone)) {
      const key = asset.kind + ':' + asset.parent;
      if(!posts.has(key)){const group=[];posts.set(key,group);groups.push(group);}
      posts.get(key).push(asset);
    }
    const sentPostParents = new Set();
    for (const a of Object.values(this.state.assets)) {
      if (a.kind === 'post' && a.telegramDone) sentPostParents.add(a.parent);
    }
    groups.sort((a,b)=>(this.state.posts.records[a[0].parent]?.index??Infinity)-(this.state.posts.records[b[0].parent]?.index??Infinity));
    for(const group of groups) {
      const first=group[0];
      if(first.kind==='post')group.sort((a,b)=>this.state.posts.records[a.parent].parts[a.id]-this.state.posts.records[b.parent].parts[b.id]);
      for(let offset=0;offset<group.length;offset+=10) {
        if(signal.aborted||shouldYield()||Date.now()-started>=90000||tgBlocked||sends>=5)break;
        const batch=group.slice(offset,offset+10),asset=batch[0];
        const isPost=asset.kind==='post';
        const label=isPost?(asset.isReel?'[Instagram Reel]':'[Instagram Post]'):'[Instagram Highlight]';
        const takenAt=isPost?(this.state.posts.records[asset.parent].takenAt ?? asset.takenAt):asset.takenAt;
        const time=Number.isFinite(takenAt)&&takenAt>0?formatJST(takenAt*1000):'Published: Unknown';
        const text=isPost?this.state.captions[asset.parent]?.text||'':asset.title?`Highlight: ${asset.title}`:'';
        const link=isPost?(asset.code?`https://www.instagram.com/${asset.isReel?'reel':'p'}/${asset.code}/`:''):`https://www.instagram.com/stories/highlights/${asset.parent}/`;
        const caption=[`@${this.username}`,label,asset.parent,time,text,link].filter(Boolean).join('\n');
        const {caption:mediaCaption,tail:captionTail}=splitCaption(caption);
        const captionSent=asset.kind==='post'&&sentPostParents.has(asset.parent);
        const media=batch.map((a,index)=>{
          const dims=a.mediaType===2&&validMediaDimensions(a.width,a.height)?{width:a.width,height:a.height}:{};
          return {type:a.mediaType===2?'video':'photo',media:a.mediaUrl,
            ...(a.mediaType===2?{supports_streaming:true,...dims}:{}),...(!captionSent&&index===0?{caption:mediaCaption}:{})};
        });
        const method=media.length>1?'sendMediaGroup':asset.mediaType===2?'sendVideo':'sendPhoto';
        const firstDims=asset.mediaType===2&&validMediaDimensions(asset.width,asset.height)?{width:asset.width,height:asset.height}:{};
        const body=media.length>1?{media}:{[media[0].type]:media[0].media,...(media[0].caption!==undefined?{caption:media[0].caption}:{}),...(asset.mediaType===2?{supports_streaming:true,...firstDims}:{})};
        const ids=batch.map(a=>a.key),id=batch.length>1?`${asset.kind}:${asset.parent}:album:${batch.map(a=>a.id).join('-')}`:asset.key;
        for(const a of batch)this.log('CATALOG_TELEGRAM_STARTED',{key:a.key});
        let sent=false;sends++;
        try{await sendTelegram(method,body,{id,ids,...(asset.kind==='post'?{postId:asset.parent,postOrder:this.state.posts.records[asset.parent].parts[asset.id]}:{}),...(!captionSent&&captionTail.length?{captionTail}:{}),kind:asset.kind==='post'?'post':'highlight',detectedAt:Math.min(...batch.map(a=>a.detectedAt)),publishedAt:asset.takenAt*1000,publishedTimes:batch.map(a=>a.takenAt*1000)});sent=true;}
        catch(e){if(!e.message?.startsWith('TELEGRAM_'))throw e;ok=false;const reason=/^TELEGRAM_[A-Z0-9_]+$/.test(e.message)?e.message:'CATALOG_TELEGRAM_ERROR';for(const a of batch)this.log('CATALOG_TELEGRAM_RETRY',{key:a.key,reason});if(/_(401|403|429)$/.test(reason)||reason==='TELEGRAM_RETRY_WAIT')tgBlocked=true;}
        for(const a of batch){if(sent)a.telegramDone=true;a.lastAttemptAt=Date.now();}
        if(sent&&asset.kind==='post')sentPostParents.add(asset.parent);
        await this.persistAsync();
        if(sent)for(const a of batch)this.log('CATALOG_TELEGRAM_SENT',{key:a.key});
        // Keep a post's later chunks behind its failed chunk so captions and order stay stable.
        if(!sent)break;
      }
    }
    const pendingArchive=Object.values(this.state.assets).filter(a=>!a.archiveDone).length;
    const pendingTelegram=Object.values(this.state.assets).filter(a=>!a.telegramDone).length;
    const pendingCaptions=Object.values(this.state.captions).filter(c=>c.savedHash!==c.hash).length;
    this.log('CATALOG_STATUS',{posts:Object.keys(this.state.posts.records).length,highlights:Object.keys(this.state.highlights.records).length,pendingArchive,pendingTelegram,pendingCaptions,postsBaselineComplete:this.state.posts.baseline,highlightsBaselineComplete:this.state.highlights.baseline,...(this.reelsEnabled?{reelsBaselineComplete:this.state.reels.baseline}:{}),...(this.avatarEnabled?{avatars:Object.keys(this.state.avatar.records).length,avatarBaselineComplete:this.state.avatar.baseline}:{}),coverage:this.coverage()});
    const reelsOk=!this.reelsEnabled||(!this.state.reels.failures&&!this.state.reels.latestScan.failures&&!this.state.reels.todo.some(r=>r.failures));
    const avatarOk=!this.avatarEnabled||!this.state.avatar.failures;
    return ok&&!pendingArchive&&!pendingTelegram&&!pendingCaptions&&!this.state.posts.failures&&!this.state.posts.latestScan.failures&&reelsOk&&avatarOk&&!this.state.highlights.failures&&!this.state.highlights.todo.some(h=>h.failures);
  }
}
