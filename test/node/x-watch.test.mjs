import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { EventEmitter } from 'node:events';
import { XWatcher } from '../../src/x/x-watch.mjs';
import { XArchive } from '../../src/x/x-archive.mjs';

const sub = generation => ({generation, joinedAt: 1, notifications: Object.fromEntries(['post','repost','reply','quote'].map(k => [k,{enabled:true,since:1}]))});
const post = id => ({type:'status',id,author:{screen_name:'alice'},text:'hello',created_timestamp:1700000000,url:`https://x.com/alice/status/${id}`});
function fixture(t) {
  const base=fs.mkdtempSync(path.join(os.tmpdir(),'x-watch-')); t.after(()=>fs.rmSync(base,{recursive:true,force:true}));
  const stateDir=path.join(base,'state'),root=path.join(base,'downloads'); fs.mkdirSync(root);
  const settings={ownerId:'100',allowedIds:['100','200'],users:{100:{xTargets:{alice:sub('one')}},200:{xTargets:{}}},xRequests:{}};
  let payload={code:200,results:[post('1')]},fail=false;
  const fetchImpl=async()=>{if(fail) throw Error('NETWORK'); return new Response(JSON.stringify(payload));};
  const saves=[];
  const archive={save:async event=>{saves.push(event);return {username:'alice',kind:event.kind,contentId:event.statusId,url:event.url,caption:event.text,files:[],errors:[]};}};
  const env={X_CHECK_INTERVAL_SECONDS:'60'};
  const watcher=new XWatcher({stateDir,root,settings:()=>settings,fetchImpl,archive,env});
  return {stateDir,root,settings,watcher,archive,env,fetchImpl,saves,set:v=>payload={code:200,results:v},fail:v=>fail=v};
}
const events = f => fs.existsSync(path.join(f.stateDir,'x/events')) ? fs.readdirSync(path.join(f.stateDir,'x/events')).map(n=>JSON.parse(fs.readFileSync(path.join(f.stateDir,'x/events',n)))) : [];

test('X counts target-only Fx observations and ready manifests by unique status ID', async t => {
  const f = fixture(t), { watcher } = f;
  watcher.archive = new XArchive({ root: f.root });
  const postsDir = path.join(f.root, 'x/alice/posts');
  fs.mkdirSync(postsDir, { recursive: true });
  const manifest = (statusId, kind, authorUsername, sourceId, errors = []) => fs.writeFileSync(path.join(postsDir, statusId + '.json'), JSON.stringify({
    version: 1,
    event: { targetUsername: 'alice', authorUsername, statusId, kind, media: [{ sourceId }] },
    result: { contentId: statusId, errors },
  }));
  manifest('17', 'quote', 'alice', '99');
  manifest('18', 'repost', 'alice', '18'); // self-repost still addresses the existing own-media manifest
  manifest('23', 'repost', 'bob', '23');
  manifest('24', 'post', 'alice', '24', [{}]);
  fs.writeFileSync(path.join(postsDir, '25.json'), 'null');
  Object.assign(watcher.account('alice').seen, { 'post:18': 1, 'repost:18': 1, 'repost:23': 1 });

  const alice = post('1');
  f.set([{ ...post('2'), author: { screen_name: 'bob', statuses: 500, tweets: 500 } },
    { ...alice, author: { ...alice.author, statuses: 120, followers: 0, media_count: 9 } }]);
  await watcher.pollAccount('alice', 1000);
  f.set([{ ...alice, author: { ...alice.author, statuses: null, tweets: null, followers: false, following: 3 } }]);
  await watcher.pollAccount('alice', 62000);
  await watcher.refreshArchiveCoverage(62000);

  const { officialCounts: counts, coverage, saved } = watcher.health(62000).targets[0];
  assert.deepEqual(coverage, { uniquePosts: 3, nonRepostPosts: 2, reposts: 1, ownMediaPosts: 1 });
  assert.equal(saved, 3);
  assert.equal(counts.posts, 120);
  assert.equal(counts.followers, 0);
  assert.equal(counts.following, 3);
  assert.equal(counts.fieldObservedAt.posts, 1000);
  f.set([{ ...alice, author: { ...alice.author, tweets: 125 } }]);
  await watcher.pollAccount('alice', 124000);
  assert.equal(watcher.health(124000).targets[0].officialCounts.posts, 125);
  assert.deepEqual(JSON.parse(fs.readFileSync(watcher.file, 'utf8')).accounts.alice.coverage, coverage);
});

test('X relationship scans give the next pool window to the account waiting longest', t => {
  const { watcher, env, settings } = fixture(t);
  env.X_RELATIONSHIPS_ENABLED = '1';
  settings.users['100'].xTargets.bob = sub('two');
  const starts = [];
  watcher.spawnRelationship = name => {
    starts.push(name);
    return new EventEmitter();
  };

  watcher.pollRelationships(Date.now());
  assert.deepEqual(starts, ['alice']);
  watcher.relationshipProcess.emit('close', 4);
  const unlock = watcher.relationshipPoolRetryAt;
  watcher.pollRelationships(unlock - 1);
  assert.deepEqual(starts, ['alice']);
  watcher.pollRelationships(unlock);
  assert.deepEqual(starts, ['alice', 'bob']);
  watcher.relationshipProcess.emit('close', 3);
  assert.equal(watcher.relationshipPoolRetryAt, unlock);
  watcher.pollRelationships(unlock + 1);
  assert.deepEqual(starts, ['alice', 'bob', 'alice']);
});
test('X relationship cooldown follows a freshly reported pool unlock', t => {
  const { watcher, env } = fixture(t);
  env.X_RELATIONSHIPS_ENABLED = '1';
  const attempts = [];
  watcher.spawnRelationship = name => {
    attempts.push(name);
    return new EventEmitter();
  };

  const now = Date.now();
  watcher.state.pool = { checkedAt: now, nextAvailableAt: now + 60000 };
  watcher.pollRelationships(now);
  watcher.relationshipProcess.emit('close', 4);
  assert.equal(watcher.relationshipPoolRetryAt, now + 61000);
  assert.equal(watcher.state.poolNextAt, 0);

  watcher.state.pool = { checkedAt: now + 1000, nextAvailableAt: now + 120000 };
  watcher.pollRelationships(now + 61000);
  assert.deepEqual(attempts, ['alice']);
  assert.equal(watcher.relationshipDue.get('alice'), now + 121000);
  watcher.state.pool = { checkedAt: now + 62000, available: 1, nextAvailableAt: null };
  watcher.pollRelationships(now + 62000);
  assert.deepEqual(attempts, ['alice', 'alice']);
});
test('idle request synchronization never rewrites durable worker state',t=>{
  const f=fixture(t);let writes=0;
  f.watcher.persist=()=>{writes++;};
  f.watcher.syncRequests(1000);f.watcher.syncRequests(2000);
  assert.equal(writes,0);
});
test('legacy pending payloads move off heap and survive restart with recipients intact',async t=>{
  const f=fixture(t),a=f.watcher.account('alice');
  const event={statusId:'9',kind:'post',raw:{text:'x'.repeat(100000)}};
  a.seen['post:9']=1;a.pending['post:9']={event,at:1,recipients:[{userId:'100',generation:'one'}]};
  f.watcher.persist();
  const restarted=new XWatcher({...f,settings:()=>f.settings});
  assert.ok(fs.statSync(restarted.file).size<10000,'payload must not be serialized into worker.json');
  assert.equal(restarted.account('alice').pending['post:9'].event,undefined,'payload must not remain on heap');
  await restarted.archivePending(1000);
  assert.deepEqual(f.saves,[event]);
  assert.deepEqual(events(f).find(e=>e.type==='post').recipients,[{userId:'100',generation:'one'}]);
  assert.deepEqual(fs.readdirSync(path.join(restarted.dir,'pending')),[],'completed payloads are reclaimed after commit');
});
test('archive batch checkpoints once and preserves every unfinished item on restart',async t=>{
  const f=fixture(t),a=f.watcher.account('alice');
  for(let i=1;i<=52;i++)a.pending[`post:${i}`]={event:{statusId:String(i)},at:1,recipients:[]};
  let writes=0;const persist=f.watcher.persist.bind(f.watcher);
  f.watcher.persist=()=>{writes++;persist();};
  await f.watcher.archivePending(1000);
  assert.equal(writes,1);
  const restarted=new XWatcher({...f,settings:()=>f.settings});
  assert.deepEqual(Object.keys(restarted.account('alice').pending),['post:51','post:52']);
});
test('interrupted migration preserves version 1 state and can resume safely',t=>{
  const f=fixture(t),a=f.watcher.account('alice');
  for(const id of ['1','2'])a.pending[`post:${id}`]={event:{statusId:id},at:1,recipients:[]};
  f.watcher.state.version=1;f.watcher.persist();
  const before=fs.readFileSync(f.watcher.file,'utf8');
  // A non-file at the content-addressed destination simulates a failed payload write.
  const ref=f.watcher.pendingStore.put('alice','post:2',a.pending['post:2'].event);
  const file=f.watcher.pendingStore.file(ref);fs.rmSync(file);fs.mkdirSync(file);
  assert.throws(()=>new XWatcher({...f,settings:()=>f.settings}),/X_PENDING_PAYLOAD_INVALID/);
  assert.equal(fs.readFileSync(f.watcher.file,'utf8'),before);
  fs.rmdirSync(file);
  const resumed=new XWatcher({...f,settings:()=>f.settings});
  assert.equal(resumed.state.version,2);assert.equal(Object.keys(resumed.account('alice').pending).length,2);
});
test('failed batch checkpoint keeps payloads for replay; restart reclaims only orphan files',async t=>{
  const f=fixture(t);await f.watcher.importHistory('alice',[{id:'9',username:'alice',text:'old',date:'2020-01-01',media:{images:[]}}],1000);
  const ref=f.watcher.account('alice').pending['post:9'].eventRef;
  const orphan=f.watcher.pendingStore.put('alice','post:10',{statusId:'10'});
  f.watcher.persist=()=>{throw Error('ENOSPC');};
  await assert.rejects(f.watcher.archivePending(1001),/ENOSPC/);
  assert.ok(fs.existsSync(f.watcher.pendingStore.file(ref)));
  const resumed=new XWatcher({...f,settings:()=>f.settings});
  assert.ok(fs.existsSync(resumed.pendingStore.file(ref)));
  assert.equal(fs.existsSync(resumed.pendingStore.file(orphan)),false);
  await resumed.archivePending(2000);
  assert.equal(Object.keys(resumed.account('alice').pending).length,0);
});
test('first snapshots and new subscribers are quiet; subsequent discoveries notify only eligible users',async t=>{
  const f=fixture(t);await f.watcher.cycle(1000);
  assert.equal(events(f).filter(e=>e.type==='post').length,0);assert.equal(f.saves.length,1);
  f.settings.users['200'].xTargets.alice=sub('two');f.set([post('2'),post('1')]);await f.watcher.cycle(62000);
  let sent=events(f).filter(e=>e.type==='post');assert.equal(sent.length,1);assert.deepEqual(sent[0].recipients.map(r=>r.userId),['100']);
  f.set([post('3'),post('2')]);await f.watcher.cycle(123000);
  sent=events(f).filter(e=>e.type==='post');assert.equal(sent.length,2);assert.deepEqual(sent[1].recipients.map(r=>r.userId).sort(),['100','200']);
  const restarted=new XWatcher({...f,settings:()=>f.settings});await restarted.cycle(184000);
  assert.equal(events(f).filter(e=>e.type==='post').length,2);
});
test('sustained fetch failures preserve baseline and recover with a durable quiet gap backfill',async t=>{
  const f=fixture(t);await f.watcher.cycle(1700000000000);f.fail(true);await f.watcher.cycle(1700000061000);
  await f.watcher.cycle(1700000121000);await f.watcher.cycle(1700000181000);
  assert.ok(f.watcher.state.accounts.alice.gapStart);
  f.fail(false);f.set(Array.from({length:100},(_,i)=>post(String(i+2))));await f.watcher.cycle(1700004000000);
  assert.ok(Object.values(f.watcher.state.history).some(j=>j.username==='alice'&&j.gap));
  assert.ok(events(f).some(e=>e.type==='notice'&&/恢復/.test(e.text)));
  assert.equal(events(f).filter(e=>e.type==='post').length,0,'recovery snapshots stay quiet');
});
test('same-target history requests share durable queue, revoked requests cannot start work',async t=>{
  const f=fixture(t); f.settings.users['200'].xTargets.alice=sub('two');
  for(const id of ['100','200']) f.settings.xRequests[`${id}-10-0`]={id:`${id}-10-0`,userId:id,type:'history',username:'alice',at:10};
  f.settings.xRequests['999-11-0']={id:'999-11-0',userId:'999',type:'history',username:'alice',at:10};
  f.watcher.syncRequests(1700000000000);
  const jobs=Object.values(f.watcher.state.history);assert.equal(jobs.length,1);assert.equal(jobs[0].requestIds.length,2);
  const restarted=new XWatcher({...f,settings:()=>f.settings});restarted.syncRequests(1700000000000);
  assert.equal(Object.keys(restarted.state.history).length,1);
});
test('archive retries preserve notification intent across restarts and history import does not notify',async t=>{
  const f=fixture(t);await f.watcher.cycle(1000);f.set([post('2')]);
  f.archive.save=async()=>{throw Error('ENOSPC');};await f.watcher.cycle(62000);
  assert.equal(events(f).filter(e=>e.type==='post').length,0);
  f.archive.save=async e=>({username:'alice',contentId:e.statusId,url:e.url,caption:e.text,files:[],errors:[]});
  const restarted=new XWatcher({...f,settings:()=>f.settings});await restarted.cycle(400000);
  assert.equal(events(f).filter(e=>e.type==='post').length,1);
  await restarted.importHistory('alice',[{id:'3',username:'alice',text:'old',date:'2020-01-01T00:00:00Z',media:{images:[]}}],400001);
  assert.equal(events(f).filter(e=>e.type==='post').length,1);
});
test('prototype-looking handles remain own account entries',t=>{
  const f=fixture(t);
  for(const name of ['__proto__','constructor']) {
    const a=f.watcher.account(name);assert.equal(a.baseline,false);assert.ok(a.pending);
    assert.ok(Object.hasOwn(f.watcher.state.accounts,name));
  }
  assert.equal(Object.prototype.baseline,undefined);
});
test('backed-off archive items do not starve later posts or other accounts',async t=>{
  const f=fixture(t),a=f.watcher.account('alice');
  for(let i=1;i<=7;i++)a.pending[`post:${i}`]={event:{statusId:String(i)},at:1,recipients:[],retryAt:i<=5?100000:0};
  await f.watcher.archivePending(1000);
  assert.deepEqual(f.saves.map(e=>e.statusId),['6','7']);
});
test('history runner completes metadata import quietly and shared requests see result',async t=>{
  const f=fixture(t);const id='100-1-0';
  f.settings.xRequests[id]={id,userId:'100',username:'alice',type:'history',at:1};
  f.watcher.env={...f.env,X_HISTORY_ENABLED:'1'};
  f.watcher.historyRunner=async(job,{out})=>{
    fs.writeFileSync(path.join(out,'alice_posts.jsonl'),JSON.stringify({id:'99',username:'alice',text:'archive',date:'2020-01-01T00:00:00Z',media:{images:[]}})+'\n');
    return {status:'partial',start:'2020-01-01'};
  };
  f.watcher.syncRequests(1700000000000);f.watcher.startNextHistory(1700000000000);
  await f.watcher.historyTask;
  const job=Object.values(f.watcher.state.history)[0];assert.equal(job.status,'partial');assert.equal(job.posts,1);
  await f.watcher.archivePending(1700000000001);
  f.watcher.child=async()=>{};
  await f.watcher.finishHistories();
  assert.ok(fs.existsSync(path.join(f.root,'x/alice/media_manifest.json')));
  assert.ok(events(f).some(e=>e.type==='notice'&&/部分完成/.test(e.text)));
  assert.equal(events(f).filter(e=>e.type==='post').length,0);
  assert.equal(JSON.parse(fs.readFileSync(path.join(f.stateDir,'x/jobs',id+'.json'))).status,'partial');
});
test('missing start date is actionable and failed history retries without losing queue',async t=>{
  const f=fixture(t);f.watcher.env={...f.env,X_HISTORY_ENABLED:'1'};
  f.watcher.enqueueHistory({username:'alice',userId:'100'},1000);
  f.watcher.historyRunner=async()=>({status:'needs_start',reason:'X_START_DATE_REQUIRED'});
  f.watcher.startNextHistory(1000);await f.watcher.historyTask;await f.watcher.finishHistories();
  assert.equal(Object.values(f.watcher.state.history)[0].status,'needs_start');
  assert.ok(events(f).some(e=>/無法取得帳號建立日期/.test(e.text)));
  const retry=f.watcher.enqueueHistory({username:'alice',userId:'100',start:'2020-01-01'},2000);
  f.watcher.historyRunner=async()=>{throw Error('X_NO_ACCOUNT_AVAILABLE');};
  f.watcher.startNextHistory(2000);await f.watcher.historyTask;
  assert.equal(retry.status,'retry');assert.equal(retry.attempts,0,'pool rate locks do not consume the failure budget');
  assert.equal(events(f).filter(e=>/歷史回補暫停/.test(e.text||'')).length,0);
});
test('container downtime uses the normal timeline when it covers the gap',async t=>{
  const f=fixture(t);await f.watcher.cycle(1700000000000);f.set([post('2')]);
  const restarted=new XWatcher({...f,settings:()=>f.settings});await restarted.cycle(1700010000000);
  assert.equal(Object.values(restarted.state.history).filter(j=>j.gap).length,0);
  assert.equal(events(f).filter(e=>e.type==='post').length,0);
});
test('removing the last authorized requester cancels a running history before further import',async t=>{
  const f=fixture(t);f.watcher.env={...f.env,X_HISTORY_ENABLED:'1'};
  const job=f.watcher.enqueueHistory({username:'alice',userId:'100'},1700000000000);
  let finish;f.watcher.historyRunner=()=>new Promise(resolve=>{finish=resolve;});
  f.watcher.startNextHistory(1700000000000);
  f.settings.users['100'].xTargets={};
  await f.watcher.cycle(1700000000001);finish({status:'complete'});await f.watcher.historyTask;
  assert.equal(job.status,'cancelled');assert.equal(Object.keys(f.watcher.account('alice').pending).length,0);
});
test('manual post download produces a durable requester-only event independent of subscriptions',async t=>{
  const f=fixture(t);const id='200-8-0';
  f.settings.xRequests[id]={id,userId:'200',type:'manual',username:'alice',url:'https://x.com/alice/status/8',at:100};
  f.watcher.fetchImpl=async()=>new Response(JSON.stringify({code:200,tweet:post('8')}));
  f.watcher.syncRequests(1000);await f.watcher.manualRequests(1000);
  const e=events(f).find(e=>e.manual);assert.equal(e.requestId,id);assert.deepEqual(e.recipients,[{userId:'200'}]);
  assert.equal(f.watcher.state.requests[id].status,'complete');
});
test('pool counts refresh during historical work and retries wait for the actual unlock',async t=>{
  const f=fixture(t),now=1700000000000,unlock=now+720000;
  f.watcher.env={...f.env,X_HISTORY_ENABLED:'1'};
  f.watcher.historyTask=Promise.resolve();
  const job=f.watcher.enqueueHistory({username:'alice',userId:'100',requestId:'100-1-0'},now);
  job.status='retry';job.reason='X_NO_ACCOUNT_AVAILABLE';job.retryAt=now+300000;
  let reads=0;
  f.watcher.child=async(_args,options)=>{reads++;assert.equal(options.track,false);return JSON.stringify({active:3,locked:3,available:0,nextAvailableAt:unlock});};
  await f.watcher.refreshPool(now);
  assert.equal(reads,1);assert.equal(f.watcher.state.pool.available,0);assert.equal(f.watcher.state.pool.locked,3);
  assert.equal(job.retryAt,unlock+1000);
  assert.equal(JSON.parse(fs.readFileSync(path.join(f.stateDir,'x/jobs/100-1-0.json'))).retryAt,unlock+1000);
  assert.equal(f.watcher.state.pool.checkedAt,now);
  await f.watcher.refreshPool(now+31000);assert.equal(reads,2,'pool count cache is at most 30 seconds');
  f.watcher.child=async()=>JSON.stringify({active:3,locked:0,available:3,nextAvailableAt:null});
  await f.watcher.refreshPool(now+62000);
  assert.equal(job.retryAt,now+62000,'restored usable accounts resume a rate-limited job immediately');
});
test('a known fully locked pool waits without starting another scraper process',t=>{
  const f=fixture(t),now=1700000000000,unlock=now+600000;
  f.watcher.env={...f.env,X_HISTORY_ENABLED:'1'};
  f.watcher.state.pool={active:3,locked:3,available:0,nextAvailableAt:unlock,checkedAt:now};
  const job=f.watcher.enqueueHistory({username:'alice',userId:'100'},now);
  f.watcher.historyRunner=()=>assert.fail('must honor the saved rate limit');
  f.watcher.startNextHistory(now);
  assert.equal(f.watcher.historyTask,undefined);assert.equal(job.status,'retry');assert.equal(job.retryAt,unlock+1000);
});
test('history reports retain detailed progress and omit private fields',t=>{
  const f=fixture(t),job=f.watcher.enqueueHistory({username:'alice',userId:'100',requestId:'100-1-0'},1700000000000);
  job.status='working';
  const progress={stage:'search',lastWorkStage:'search',start:'2017-09-19',end:'2026-11-13',posts:10052,at:1700000000100,
    totalWindows:1196,completedWindows:983,remainingWindows:213,currentPass:'search_verify',windowStart:'2022-10-01',windowEnd:'2022-10-08',
    passes:[{name:'search_verify',total:478,completed:265,partial:0,failed:0}],cookies:'must-not-leak'};
  fs.mkdirSync(path.join(f.stateDir,'x/progress'),{recursive:true});fs.writeFileSync(path.join(f.stateDir,'x/progress',job.id+'.json'),JSON.stringify(progress));
  const report=f.watcher.historyReport(job,1700000000200);
  assert.equal(report.phase,'search');assert.equal(report.start,'2017-09-19');assert.equal(report.progress.totalWindows,1196);
  assert.equal(report.progress.currentPass,'search_verify');assert.equal(report.progress.windowStart,'2022-10-01');assert.equal(report.progressUpdatedAt,progress.at);
  assert.equal(report.requestedAt,job.at);assert.equal(report.posts,10052);
  assert.equal(JSON.stringify(report).includes('must-not-leak'),false);assert.equal(Object.hasOwn(report,'userIds'),false);
  const health=f.watcher.health(1700000000200);assert.equal(health.historyJobs[0].id,job.id);
});
test('history archival progress counts posts independently of search completion',async t=>{
  const f=fixture(t);await f.watcher.cycle(1000);
  const job=f.watcher.enqueueHistory({username:'alice',userId:'100'},1700000000000);job.status='importing';
  const records=['1','2'].map(id=>({id,username:'alice',text:'saved',date:'2020-01-01T00:00:00Z',media:{images:[]}}));
  await f.watcher.importHistory('alice',records,2000,()=>true,job);job.fetchDone=true;job.status='complete';
  let report=f.watcher.historyReport(job,3000);assert.equal(report.phase,'archive');
  assert.deepEqual(report.archive,{total:2,done:1,remaining:1,failed:0,unit:'post'});assert.equal(report.importedPosts,2);
  await f.watcher.archivePending(4000);report=f.watcher.historyReport(job,5000);assert.equal(report.archive.done,2);
  f.watcher.account('alice').seen['post:999']=4000;
  f.watcher.account('alice').pending['post:999']={event:{statusId:'999'},at:4000,recipients:[],failed:true,retryAt:99999999};
  await f.watcher.finishHistories();
  assert.equal(job.reported,true,'unrelated daily retry must not block this completed historical batch');
  assert.equal(f.watcher.historyReport(job,6000).phase,'finished');
});
test('legacy active history progress can rebuild membership without fetching or downloading',async t=>{
  const f=fixture(t);await f.watcher.cycle(1000);
  const job=f.watcher.enqueueHistory({username:'alice',userId:'100'},1700000000000);job.fetchDone=true;job.status='complete';
  const records=[{id:'1',username:'alice',text:'old',date:'2020-01-01T00:00:00Z',media:{images:[]}}];
  const dir=f.watcher.historyDirectory('alice');fs.writeFileSync(path.join(dir,'alice_posts.jsonl'),JSON.stringify(records[0])+'\n');
  await f.watcher.hydrateArchiveProgress();
  assert.equal(f.saves.length,1);assert.equal(job.archiveKeys.length,1);assert.equal(f.watcher.historyReport(job).archive.done,1);
});

test('new manual requests explicitly save into the manual namespace', async t => {
  const f=fixture(t),id='200-8-0'; let options;
  f.settings.xRequests[id]={id,userId:'200',type:'manual',username:'alice',url:'https://x.com/alice/status/8',at:100};
  f.archive.save=async (event,opts)=>{options=opts;return{username:'alice',kind:event.kind,contentId:event.statusId,url:event.url,caption:event.text,files:[],errors:[]};};
  f.watcher.fetchImpl=async()=>new Response(JSON.stringify({code:200,tweet:post('8')}));
  f.watcher.syncRequests(1000);await f.watcher.manualRequests(1000);
  assert.deepEqual(options,{manual:true});
});

test('legacy completed manual requests retain their identified archive without replaying events', async t => {
  const f=fixture(t),id='200-8-0';let retained=0;
  f.settings.xRequests[id]={id,userId:'200',type:'manual',username:'alice',url:'https://x.com/alice/status/8',at:100};
  f.watcher.state.requests[id]={status:'complete',attempts:1};
  const result={username:'alice',kind:'post',contentId:'8',url:'https://x.com/alice/status/8',caption:'old',files:[],errors:[]};
  f.watcher.emit({type:'post',username:'alice',kind:'post',statusId:'8',at:100,manual:true,requestId:id,userId:'200',recipients:[{userId:'200'}],result},`manual:${id}`);
  const original=events(f).find(e=>e.manual);
  f.archive.retainManual=async saved=>{retained++;assert.deepEqual(saved,result);return saved;};
  f.settings.allowedIds=[]; // Archival retention is independent of current delivery authorization.
  await f.watcher.manualRequests(1000);await f.watcher.manualRequests(2000);
  assert.equal(retained,1);assert.deepEqual(events(f).find(e=>e.manual),original);
  assert.equal(f.watcher.state.requests[id].status,'complete');
  assert.equal(f.watcher.state.requests[id].manualArchiveVersion,1);
});

test('legacy manual requests without trustworthy events remain unchanged with a migration reason', async t => {
  const f=fixture(t),id='200-8-0';
  f.settings.xRequests[id]={id,userId:'200',type:'manual',username:'alice',url:'https://x.com/alice/status/8',at:100};
  f.watcher.state.requests[id]={status:'complete',attempts:1};
  f.archive.retainManual=async()=>assert.fail('no reliable source event');
  await f.watcher.manualRequests(1000);
  assert.equal(f.watcher.state.requests[id].status,'complete');
  assert.equal(f.watcher.state.requests[id].manualArchiveReason,'X_MANUAL_MIGRATION_EVENT_MISSING');
});

test('timeline falls back to 20 on a 404 without masking a missing old anchor',async t=>{
  const f=fixture(t);
  const start=1700000000000;
  await f.watcher.pollAccount('alice',start);
  const counts=[];
  f.watcher.fetchImpl=async url=>{
    const count=new URL(url).searchParams.get('count');
    counts.push(count);
    return count==='100' ? new Response('{}',{status:404}) :
      new Response(JSON.stringify({code:200,results:[post('2')]}));
  };
  await f.watcher.pollAccount('alice',start+60000);
  assert.deepEqual(counts,['100','20']);
  const account=f.watcher.account('alice');
  assert.equal(account.failures,0);
  assert.ok(account.pending['post:2']);
  const gaps=Object.values(f.watcher.state.history).filter(job=>job.gap);
  assert.equal(gaps.length,1);
  assert.equal(gaps[0].gapAnchor,'post:1');
});

test('404 stays healthy until three consecutive polls, persists and resets on success',async t=>{
  const f=fixture(t);let missing=false;
  f.watcher.fetchImpl=async()=>new Response(JSON.stringify(missing?{code:404,results:[]}:{code:200,results:[post('1')]}),{status:missing?404:200});
  await f.watcher.pollAccount('alice',1000);missing=true;
  await f.watcher.pollAccount('alice',61000);
  await f.watcher.pollAccount('alice',121000);
  let a=f.watcher.account('alice');assert.equal(a.failures,0);assert.equal(a.consecutive404,2);assert.equal(a.nextAt,181000);
  assert.equal(events(f).filter(e=>e.type==='notice').length,0);
  const restarted=new XWatcher({...f,settings:()=>f.settings});
  restarted.fetchImpl=f.watcher.fetchImpl;
  await restarted.pollAccount('alice',181000);a=restarted.account('alice');
  assert.equal(a.failures,1);assert.equal(a.consecutive404,3);
  assert.equal(events(f).filter(e=>e.type==='notice'&&/監控異常/.test(e.text)).length,1);
  missing=false;await restarted.pollAccount('alice',a.nextAt);
  assert.equal(a.failures,0);assert.equal(a.consecutive404,0);
  missing=true;await restarted.pollAccount('alice',a.nextAt);
  assert.equal(a.failures,0);assert.equal(a.consecutive404,1);
});
test('a tolerated 404 does not hide a later downtime gap',async t=>{
  const f=fixture(t);await f.watcher.pollAccount('alice',1700000000000);
  f.watcher.fetchImpl=async()=>new Response('{}',{status:404});
  await f.watcher.pollAccount('alice',1700000060000);
  f.watcher.fetchImpl=f.fetchImpl;
  await f.watcher.pollAccount('alice',1700100000000);
  assert.equal(Object.values(f.watcher.state.history).length,0);
});

for(const status of [500,502,503,429,'network'])test(`${status} waits for three consecutive failures across restarts`,async t=>{
  const f=fixture(t);await f.watcher.pollAccount('alice',1000);
  const fail=async()=>{if(status==='network')throw Error('offline');return new Response('{}',{status});};
  f.watcher.fetchImpl=fail;
  await f.watcher.pollAccount('alice',61000);await f.watcher.pollAccount('alice',121000);
  assert.equal(f.watcher.account('alice').failures,0);assert.equal(events(f).length,0);
  const restarted=new XWatcher({...f,settings:()=>f.settings,fetchImpl:fail});
  await restarted.pollAccount('alice',181000);
  assert.equal(restarted.account('alice').failures,1);assert.equal(events(f).filter(e=>/監控異常/.test(e.text)).length,1);
});
test('short transient failures recover silently and reset the streak',async t=>{
  const f=fixture(t);await f.watcher.pollAccount('alice',1000);
  f.watcher.fetchImpl=async()=>new Response('{}',{status:500});
  await f.watcher.pollAccount('alice',61000);await f.watcher.pollAccount('alice',121000);
  f.watcher.fetchImpl=f.fetchImpl;await f.watcher.pollAccount('alice',181000);
  assert.equal(events(f).length,0);assert.equal(Object.keys(f.watcher.state.history).length,0);
  f.watcher.fetchImpl=async()=>new Response('{}',{status:500});await f.watcher.pollAccount('alice',241000);
  assert.equal(f.watcher.account('alice').failures,0);
});
test('history transient failures retry quietly six times and notify only at exhaustion',async t=>{
  const f=fixture(t);f.watcher.env={...f.env,X_HISTORY_ENABLED:'1'};
  const job=f.watcher.enqueueHistory({username:'alice',userId:'100'},1000);
  f.watcher.historyRunner=async()=>{throw Error('X_NETWORK_ERROR');};
  for(let i=1;i<=6;i++){
    f.watcher.startNextHistory(i===1?1000:job.retryAt);await f.watcher.historyTask;
    assert.equal(job.status,i<6?'retry':'failed');
    assert.equal(events(f).filter(e=>/歷史回補(?:暫停|失敗)/.test(e.text)).length,i<6?0:1);
  }
});
test('archive transient failures wait three attempts and share one alert per target',async t=>{
  const f=fixture(t),a=f.watcher.account('alice');
  for(const id of ['2','3'])a.pending[`post:${id}`]={event:{statusId:id},at:1,recipients:[]};
  f.archive.save=async()=>{throw Error('X_MEDIA_DOWNLOAD_INCOMPLETE');};
  for(let i=0;i<3;i++){
    await f.watcher.archivePending(1000+i*300000);
    assert.equal(events(f).filter(e=>/封存失敗/.test(e.text)).length,i<2?0:1);
  }
  f.archive.save=async()=>({errors:[]});await f.watcher.archivePending(901000);
  assert.equal(events(f).filter(e=>/封存已恢復/.test(e.text)).length,1);
});
test('temporary pool read errors do not notify before three failed checks',async t=>{
  const f=fixture(t);f.watcher.env={...f.env,X_HISTORY_ENABLED:'1'};
  f.watcher.child=async()=>{throw Error('X_HISTORY_PROCESS_FAILED');};
  await f.watcher.refreshPool(1000);await f.watcher.refreshPool(31000);
  assert.equal(events(f).length,0);
  await f.watcher.refreshPool(61000);assert.equal(events(f).length,1);
});

test('alternating recoverable errors share a consecutive failure streak',async t=>{
  const f=fixture(t);await f.watcher.pollAccount('alice',1000);
  for(const [i,status] of [404,500,502].entries()){
    f.watcher.fetchImpl=async()=>new Response('{}',{status});await f.watcher.pollAccount('alice',61000+i*60000);
    assert.equal(f.watcher.account('alice').failures,i<2?0:1);
  }
  assert.equal(events(f).filter(e=>/監控異常/.test(e.text)).length,1);
});
test('manual transient errors get six attempts and keep the requester informed only at exhaustion',async t=>{
  const f=fixture(t),id='200-8-0';
  f.settings.xRequests[id]={id,userId:'200',type:'manual',username:'alice',url:'https://x.com/alice/status/8',at:100};
  f.watcher.fetchImpl=async()=>new Response('{}',{status:500});f.watcher.syncRequests(1000);
  for(let i=1;i<=6;i++){
    await f.watcher.manualRequests(1000+(i-1)*30000);
    assert.equal(f.watcher.state.requests[id].status,i<6?'retry':'failed');
    assert.equal(events(f).length,i<6?0:1);
  }
  assert.deepEqual(events(f)[0].recipients,[{userId:'200'}]);
});
test('persistent empty pools alert once and send one recovery',async t=>{
  const f=fixture(t);f.watcher.env={...f.env,X_HISTORY_ENABLED:'1'};
  f.watcher.child=async()=>JSON.stringify({active:0,locked:0});
  for(let i=0;i<4;i++){
    await f.watcher.refreshPool(1000+i*30000);assert.equal(events(f).length,i<2?0:1);
  }
  f.watcher.child=async()=>JSON.stringify({active:1,locked:0});
  await f.watcher.refreshPool(121000);await f.watcher.refreshPool(151000);
  assert.equal(events(f).length,2);
});
test('automatic gap backfill start and success are silent',async t=>{
  const f=fixture(t);f.watcher.env={...f.env,X_HISTORY_ENABLED:'1'};
  const job=f.watcher.enqueueHistory({username:'alice',userId:'100',gap:true},1000);
  f.watcher.historyRunner=async(_job,{out})=>{
    fs.writeFileSync(path.join(out,'alice_posts.jsonl'),'');return {status:'complete'};
  };
  f.watcher.child=async()=>{};
  f.watcher.startNextHistory(1000);await f.watcher.historyTask;await f.watcher.finishHistories();
  assert.equal(job.reported,true);assert.equal(events(f).length,0);
});
test('disk full still alerts immediately while downloads remain queued',async t=>{
  const f=fixture(t),a=f.watcher.account('alice');
  a.pending['post:2']={event:{statusId:'2'},at:1,recipients:[]};
  f.archive.save=async()=>{throw Error('ENOSPC');};await f.watcher.archivePending(1000);
  assert.equal(events(f).length,1);assert.equal(a.pending['post:2'].failed,true);
});

for(const gapFirst of [true,false])test(`explicit history merged with gap retains completion notice (gapFirst=${gapFirst})`,async t=>{
  const f=fixture(t);f.watcher.env={...f.env,X_HISTORY_ENABLED:'1'};
  const background={username:'alice',userId:'100',gap:true};
  const explicit={username:'alice',userId:'100',requestId:'100-1-0'};
  const job=f.watcher.enqueueHistory(gapFirst?background:explicit,1000);
  assert.equal(f.watcher.enqueueHistory(gapFirst?explicit:background,1000),job);
  f.watcher.historyRunner=async(_job,{out})=>{fs.writeFileSync(path.join(out,'alice_posts.jsonl'),'');return {status:'complete'};};
  f.watcher.child=async()=>{};
  f.watcher.startNextHistory(1000);await f.watcher.historyTask;await f.watcher.finishHistories();
  assert.equal(events(f).filter(e=>/歷史回補已開始/.test(e.text)).length,1);
  assert.equal(events(f).filter(e=>/搜尋流程已完成/.test(e.text)).length,1);
});
test('real history worker timeout responses get six quiet attempts',async t=>{
  const f=fixture(t);f.watcher.env={...f.env,X_HISTORY_ENABLED:'1'};
  const job=f.watcher.enqueueHistory({username:'alice',userId:'100'},1000);
  f.watcher.historyRunner=async()=>({status:'failed',reason:'X_HISTORY_TIMEOUT'});
  for(let i=1;i<=6;i++){
    f.watcher.startNextHistory(i===1?1000:job.retryAt);await f.watcher.historyTask;
    assert.equal(job.status,i<6?'retry':'failed');
    assert.equal(events(f).filter(e=>/歷史回補失敗/.test(e.text)).length,i<6?0:1);
  }
});


test('a full recovery timeline reconnects to the saved checkpoint across restart', async t=>{
  const f=fixture(t),now=1700000000000;
  await f.watcher.pollAccount('alice',now);
  f.set([...Array.from({length:99},(_,i)=>post(String(i+2))),post('1')]);
  const restarted=new XWatcher({...f,settings:()=>f.settings});
  await restarted.pollAccount('alice',now+3600000);
  assert.equal(Object.keys(restarted.state.history).length,0);
  assert.equal(Object.keys(restarted.account('alice').pending).length,100);
});

test('legacy automatic queued gaps are rechecked but explicit requests are preserved',async t=>{
  const f=fixture(t),now=1700000000000;
  await f.watcher.pollAccount('alice',now);
  const auto=f.watcher.enqueueHistory({username:'alice',start:'2023-11-14',end:'2023-11-15',gap:true},now);
  auto.status='retry';auto.reason='X_NO_ACCOUNT_AVAILABLE';
  const explicit=f.watcher.enqueueHistory({username:'alice',userId:'100',requestId:'100-1-0',start:'2020-01-01'},now);
  f.set([post('2'),post('1')]);await f.watcher.pollAccount('alice',now+60000);
  assert.equal(auto.status,'cancelled');
  assert.equal(auto.reason,'X_GAP_COVERED_BY_TIMELINE');
  assert.equal(explicit.status,'queued');
});

test('uncovered gaps merge only pending automatic work and retain the earliest checkpoint',async t=>{
  const f=fixture(t),now=1700000000000;
  await f.watcher.pollAccount('alice',now);
  f.set(Array.from({length:100},(_,i)=>post(String(i+2))));
  await f.watcher.pollAccount('alice',now+86400000);
  const job=Object.values(f.watcher.state.history)[0];
  f.set(Array.from({length:100},(_,i)=>post(String(i+102))));
  await f.watcher.pollAccount('alice',now+172800000);
  assert.equal(Object.keys(f.watcher.state.history).length,1);
  assert.equal(job.start,'2023-11-14');assert.equal(job.end,'2023-11-17');
  assert.equal(job.gapSince,now);
});

test('empty timelines cannot silently discard a gap',async t=>{
  const f=fixture(t),now=1700000000000;await f.watcher.pollAccount('alice',now);
  f.set([]);await f.watcher.pollAccount('alice',now+3600000);
  assert.equal(Object.values(f.watcher.state.history).filter(j=>j.gap).length,1);
});

test('multiple legacy automatic queues consolidate without widening a running search',async t=>{
  const f=fixture(t),now=1700000000000;
  const first=f.watcher.enqueueHistory({username:'alice',start:'2023-11-10',end:'2023-11-11',gap:true},now);
  const second=f.watcher.enqueueHistory({username:'alice',start:'2023-11-12',end:'2023-11-13',gap:true},now+1);
  const running=f.watcher.enqueueHistory({username:'alice',start:'2023-11-09',end:'2023-11-10',gap:true},now+2);
  running.status='working';
  f.set(Array.from({length:100},(_,i)=>post(String(i+2))));
  await f.watcher.pollAccount('alice',now+3);
  assert.equal(first.start,'2023-11-10');assert.equal(first.end,'2023-11-13');
  assert.equal(second.status,'cancelled');assert.equal(second.reason,'X_GAP_MERGED');
  assert.equal(running.status,'working');assert.equal(running.end,'2023-11-10');
});

test('live notifications bypass history backlog while reserving history progress',async t=>{
  const f=fixture(t),a=f.watcher.account('alice');
  for(let i=1;i<=10;i++)a.pending[`post:${i}`]={event:{statusId:String(i)},at:1,recipients:[]};
  for(let i=11;i<=16;i++)a.pending[`post:${i}`]={event:{statusId:String(i)},at:2,recipients:[{userId:'100',generation:'one'}]};
  await f.watcher.archivePending(1000);
  assert.deepEqual(f.saves.map(e=>e.statusId),['11','12','1','13','14','15','16','2','3','4','5','6','7','8','9','10']);
  assert.equal(events(f).filter(e=>e.type==='post').length,6);
  await f.watcher.archivePending(2000);
  assert.deepEqual(f.saves.slice(16).map(e=>e.statusId),[]);
});
test('backed-off live notifications do not block eligible live or history work',async t=>{
  const f=fixture(t),a=f.watcher.account('alice');
  a.pending['post:1']={event:{statusId:'1'},at:1,recipients:[{userId:'100'}],retryAt:10000};
  a.pending['post:2']={event:{statusId:'2'},at:2,recipients:[]};
  a.pending['post:3']={event:{statusId:'3'},at:3,recipients:[{userId:'100'}]};
  await f.watcher.archivePending(1000);
  assert.deepEqual(f.saves.map(e=>e.statusId),['3','2']);
});

test('manual history progress notices reuse one scope and are throttled', t => {
  const f = fixture(t), job = f.watcher.enqueueHistory({ username: 'alice', userId: '100', requestId: '100-1-0' }, 1000);
  job.status = 'working';
  f.watcher.writeJob(job, 100000);
  f.watcher.writeJob(job, 110000);
  let progress = events(f).filter(e => e.noticeKind === 'progress');
  assert.equal(progress.length, 1);
  f.watcher.writeJob(job, 160001);
  progress = events(f).filter(e => e.noticeKind === 'progress');
  assert.equal(progress.length, 2);
  assert.ok(progress.every(e => e.noticeKey === `history:${job.id}`));
  assert.ok(progress.every(e => /預計完成：/.test(e.text)));
});

test('archive dispatch stops at the time budget with at most three saves in flight',async t=>{
  const f=fixture(t),a=f.watcher.account('alice');
  for(let i=1;i<=10;i++)a.pending[`post:${i}`]={event:{statusId:String(i)},at:1,recipients:i===10?[]:[{userId:'100'}]};
  let clock=0,active=0,peak=0,calls=0;
  t.mock.method(performance,'now',()=>clock);
  f.archive.save=async()=>{calls++;active++;peak=Math.max(peak,active);await Promise.resolve();clock=15001;active--;return {errors:[]};};
  await f.watcher.archivePending(1000);
  assert.equal(calls,3);assert.equal(peak,3);assert.equal(active,0);
  assert.equal(a.pending['post:10'],undefined,'history gets a slot before the budget expires');
  assert.equal(Object.keys(a.pending).length,7);
});

test('unchanged account-pool checks refresh health without rewriting worker history',async t=>{
  const f=fixture(t);f.env.X_HISTORY_ENABLED='1';
  f.watcher.child=async()=>JSON.stringify({active:3,locked:0});
  await f.watcher.refreshPool(1000);
  const before=fs.readFileSync(f.watcher.file,'utf8'),persist=f.watcher.persist.bind(f.watcher);let writes=0;
  f.watcher.persist=()=>{writes++;persist();};
  await f.watcher.refreshPool(31000);
  assert.equal(writes,0);assert.equal(fs.readFileSync(f.watcher.file,'utf8'),before);
  assert.equal(f.watcher.health(31000).pool.checkedAt,31000);
  assert.equal(f.watcher.state.poolNextAt,61000);
});

test('idle X heartbeat writes are bounded while changes publish immediately',t=>{
  const f=fixture(t),sync=fs.fsyncSync;let writes=0;
  try{
    fs.fsyncSync=(...args)=>{writes++;return sync(...args);};
    for(let now=1000;now<=20000;now+=1000)f.watcher.health(now);
    assert.equal(writes,2);
    f.watcher.account('alice').failures=1;f.watcher.health(20001);
    assert.equal(writes,3);
  }finally{fs.fsyncSync=sync;}
});

test('stable pool failures stop rewriting after alert threshold and recovery persists',async t=>{
 const f=fixture(t);f.env.X_HISTORY_ENABLED='1';f.watcher.child=async()=>{throw Error('X_POOL_INVALID');};
 for(const now of [1000,31000,61000])await f.watcher.refreshPool(now);
 assert.equal(f.watcher.state.poolFailures,3);assert.equal(f.watcher.state.poolWarned,true);
 const original=f.watcher.persist.bind(f.watcher);let writes=0;f.watcher.persist=()=>{writes++;original();};
 await f.watcher.refreshPool(91000);assert.equal(writes,0);
 f.watcher.child=async()=>JSON.stringify({active:3,locked:0});await f.watcher.refreshPool(121000);
 assert.equal(writes,1);const saved=JSON.parse(fs.readFileSync(f.watcher.file));
 assert.equal(saved.poolFailures,0);assert.equal(saved.poolWarned,false);assert.equal(saved.pool.available,3);
});
test('pool retry decisions remain dirty after checkpoint failure and are saved on retry',async t=>{
 const f=fixture(t);f.env.X_HISTORY_ENABLED='1';f.watcher.child=async()=>JSON.stringify({active:3,locked:0});
 await f.watcher.refreshPool(1000);
 const job=f.watcher.enqueueHistory({username:'alice',userId:'100',requestId:'100-1-0'},1000);
 job.status='retry';job.reason='X_NO_ACCOUNT_AVAILABLE';job.retryAt=1000000;f.watcher.persist();
 const original=f.watcher.persist.bind(f.watcher);f.watcher.persist=()=>{throw Error('DISK_FAILURE');};
 await assert.rejects(f.watcher.refreshPool(31000),/DISK_FAILURE/);assert.equal(job.retryAt,31000);
 f.watcher.persist=original;await f.watcher.refreshPool(61000);
 assert.equal(JSON.parse(fs.readFileSync(f.watcher.file)).history[job.id].retryAt,31000);
 assert.equal(f.watcher.poolDirty,false);
});

test('X history and relationship scans are strictly mutually exclusive', async t => {
  const f = fixture(t);
  f.env.X_HISTORY_ENABLED = '1';
  f.env.X_RELATIONSHIPS_ENABLED = '1';
  const relStarts = [];
  let releaseHistory;
  f.watcher.spawnRelationship = name => {
    relStarts.push(name);
    return new EventEmitter();
  };
  f.watcher.historyRunner = () => new Promise(resolve => { releaseHistory = resolve; });

  // Active history task blocks relationship scan
  f.watcher.enqueueHistory({ username: 'alice', userId: '100', requestId: '100-10-0' }, 1000);
  f.watcher.startNextHistory(1000);
  assert.ok(f.watcher.historyTask);
  f.watcher.pollRelationships(1000);
  assert.deepEqual(relStarts, []);

  // Even a queued runnable history job takes precedence over relationships
  releaseHistory({ status: 'failed', reason: 'X_ACCOUNT_SUSPECTED_BANNED' });
  await f.watcher.historyTask;

  // Running relationship scan blocks history start until finished
  f.watcher.pollRelationships(2000);
  assert.deepEqual(relStarts, ['alice']);
  assert.ok(f.watcher.relationshipProcess);
  const job2 = f.watcher.enqueueHistory({ username: 'alice', userId: '100', requestId: '100-11-0' }, 2000);
  f.watcher.startNextHistory(2000);
  assert.equal(job2.status, 'queued');
  assert.equal(f.watcher.historyTask, null);

  f.watcher.relationshipProcess.emit('close', 0);
  assert.equal(f.watcher.relationshipProcess, null);
  f.watcher.startNextHistory(3000);
  assert.equal(job2.status, 'working');
  releaseHistory({ status: 'failed', reason: 'X_SEARCH_CIRCUIT_OPEN' });
  await f.watcher.historyTask;
});

test('X relationship schedules persist across restarts and handle budget and ban exit codes', t => {
  const f = fixture(t);
  f.env.X_RELATIONSHIPS_ENABLED = '1';
  const starts = [];
  f.watcher.spawnRelationship = name => {
    starts.push(name);
    return new EventEmitter();
  };

  const now = Date.now();
  f.watcher.pollRelationships(now);
  assert.deepEqual(starts, ['alice']);
  f.watcher.relationshipProcess.emit('close', 0);

  // Restarted watcher loads persisted relationshipDue and does not re-scan immediately
  const restarted = new XWatcher({ ...f, settings: () => f.settings });
  restarted.spawnRelationship = name => {
    starts.push(name);
    return new EventEmitter();
  };
  restarted.pollRelationships(now + 1000);
  assert.deepEqual(starts, ['alice']);

  // Daily budget reached (exit code 6) defers cleanly until next window
  restarted.relationshipDue.set('alice', now);
  restarted.pollRelationships(now + 2000);
  assert.deepEqual(starts, ['alice', 'alice']);
  restarted.relationshipProcess.emit('close', 6);
  assert.ok(restarted.relationshipPoolRetryAt >= Date.now() + 3500000);

  // Suspected ban (exit code 7) backs off 6h and emits a Telegram alert notice
  restarted.relationshipPoolRetryAt = 0;
  restarted.relationshipDue.set('alice', 0);
  restarted.pollRelationships(now + 3000);
  restarted.relationshipProcess.emit('close', 7);
  assert.ok(restarted.relationshipPoolRetryAt >= Date.now() + 5 * 3600000);
  const eventsDir = path.join(f.stateDir, 'x', 'events');
  const notices = fs.readdirSync(eventsDir).map(name => JSON.parse(fs.readFileSync(path.join(eventsDir, name), 'utf8')));
  assert.ok(notices.some(n => n.type === 'notice' && n.text.includes('404/AbortReqError')));
});

test('X history circuit-breaker errors fail immediately without retry loops', async t => {
  const f = fixture(t);
  f.env.X_HISTORY_ENABLED = '1';
  f.watcher.historyRunner = async () => ({ status: 'failed', reason: 'X_ACCOUNT_SUSPECTED_BANNED' });
  const job = f.watcher.enqueueHistory({ username: 'alice', userId: '100', requestId: '100-99-0' }, 1000);
  f.watcher.startNextHistory(1000);
  await f.watcher.historyTask;
  assert.equal(job.status, 'failed');
  assert.equal(job.reason, 'X_ACCOUNT_SUSPECTED_BANNED');
  assert.equal(job.attempts, 1);
  const eventsDir = path.join(f.stateDir, 'x', 'events');
  const notices = fs.readdirSync(eventsDir).map(name => JSON.parse(fs.readFileSync(path.join(eventsDir, name), 'utf8')));
  assert.ok(notices.some(n => n.type === 'notice' && n.text.includes('防封熔斷')));
});

test('archive drops permanently gone CDN 404/410 media after one retry and still delivers post', async t => {
  const f = fixture(t), a = f.watcher.account('alice');
  a.pending['post:2'] = {
    event: { targetUsername: 'alice', statusId: '2', authorUsername: 'alice', kind: 'post', url: 'https://x.com/alice/status/2', text: 'hello', publishedAt: 1000, media: [] },
    at: 1,
    recipients: [{ userId: '100', generation: 'one' }],
  };
  f.archive.save = async () => ({ username: 'alice', kind: 'post', contentId: '2', url: 'https://x.com/alice/status/2', caption: 'hello', files: [], errors: [{ sourceId: '2', index: 1, reason: 'X_HTTP_404' }] });
  await f.watcher.archivePending(1000);
  assert.equal(a.pending['post:2'].attempts, 1);
  assert.equal(events(f).length, 0);

  f.archive.save = async () => ({ username: 'alice', kind: 'post', contentId: '2', url: 'https://x.com/alice/status/2', caption: 'hello', files: [], errors: [{ sourceId: '2', index: 1, reason: 'X_HTTP_410' }] });
  await f.watcher.archivePending(301000);
  assert.equal(a.pending['post:2'], undefined);
  assert.ok(!a.archiveWarned);
  const delivered = events(f);
  assert.equal(delivered.length, 1);
  assert.equal(delivered[0].type, 'post');
  assert.equal(delivered[0].statusId, '2');
});

test('archive keeps retrying when CDN 404 is mixed with transient media errors', async t => {
  const f = fixture(t), a = f.watcher.account('alice');
  a.pending['post:3'] = {
    event: { targetUsername: 'alice', statusId: '3', authorUsername: 'alice', kind: 'post', url: 'https://x.com/alice/status/3', text: 'mixed', publishedAt: 1000, media: [] },
    at: 1,
    recipients: [],
  };
  f.archive.save = async () => ({
    username: 'alice', kind: 'post', contentId: '3', url: 'https://x.com/alice/status/3', caption: 'mixed', files: [],
    errors: [{ sourceId: '3', index: 1, reason: 'X_HTTP_404' }, { sourceId: '3', index: 2, reason: 'X_HTTP_503' }],
  });
  for (let i = 0; i < 3; i++) {
    await f.watcher.archivePending(1000 + i * 300000);
  }
  assert.equal(a.pending['post:3'].attempts, 3);
  assert.equal(a.pending['post:3'].failed, true);
  assert.equal(events(f).filter(e => /封存失敗/.test(e.text)).length, 1);
});

test('json() wraps body stream disconnect as X_FETCH_FAILED and handles null body without X_WATCH_FATAL', async t => {
  const f = fixture(t);
  await f.watcher.pollAccount('alice', 1000);
  // Simulate mid-stream socket reset carrying a Node error.code
  f.watcher.fetchImpl = async () => ({
    ok: true,
    status: 200,
    headers: new Headers(),
    body: {
      async *[Symbol.asyncIterator]() {
        yield Buffer.from('{"code":200');
        const err = Error('socket hang up');
        err.code = 'ECONNRESET';
        throw err;
      },
    },
  });
  await assert.rejects(f.watcher.json('https://api.fxtwitter.com/alice'), /X_FETCH_FAILED/);
  // pollAccount must handle it as a recoverable error instead of crashing with error.code
  await f.watcher.pollAccount('alice', 61000);
  assert.equal(f.watcher.account('alice').consecutiveTransient, 1);
  assert.equal(f.watcher.account('alice').failures, 0);

  // HTTP 204 with null body throws X_INVALID_RESPONSE cleanly without TypeError
  f.watcher.fetchImpl = async () => ({ ok: true, status: 204, headers: new Headers(), body: null });
  await assert.rejects(f.watcher.json('https://api.fxtwitter.com/alice'), /X_INVALID_RESPONSE/);
});

test('real fs ENOSPC error code triggers immediate archive alert', async t => {
  const f = fixture(t), a = f.watcher.account('alice');
  a.pending['post:2'] = { event: { statusId: '2' }, at: 1, recipients: [] };
  f.archive.save = async () => {
    const err = Error('ENOSPC: no space left on device, write');
    err.code = 'ENOSPC';
    throw err;
  };
  await f.watcher.archivePending(1000);
  assert.equal(a.pending['post:2'].reason, 'ENOSPC');
  assert.equal(a.pending['post:2'].failed, true);
  assert.equal(events(f).filter(e => /ENOSPC/.test(e.text)).length, 1);
});

test('running history gap metadata is not overwritten, explicit gap anchor is not dismissed by shortTimeline, and finished jobs release archiveKeys', async t => {
  const f = fixture(t), now = 1700000000000;
  // Running job must keep its original gapSince/gapAnchor when another gap overlaps
  const running = f.watcher.enqueueHistory({ username: 'alice', start: '2023-11-10', end: '2023-11-20', gap: true, gapSince: 1000, gapAnchor: 'post:1' }, now);
  running.status = 'working';
  const reused = f.watcher.enqueueHistory({ username: 'alice', start: '2023-11-12', end: '2023-11-15', gap: true, gapSince: 9999, gapAnchor: 'post:99' }, now + 1000);
  assert.equal(reused, running);
  assert.equal(running.gapSince, 1000);
  assert.equal(running.gapAnchor, 'post:1');

  // Queued gap with explicit gapAnchor must NOT be cancelled when a short timeline omits that anchor
  const queued = f.watcher.enqueueHistory({ username: 'alice', start: '2023-11-21', end: '2023-11-25', gap: true, gapSince: 2000, gapAnchor: 'post:50' }, now + 2000);
  f.set([post('60'), post('59')]);
  await f.watcher.pollAccount('alice', now + 3000);
  assert.equal(queued.status, 'queued');

  // When the anchor actually appears, the queued gap is cancelled
  f.set([post('60'), post('50')]);
  await f.watcher.pollAccount('alice', now + 64000);
  assert.equal(queued.status, 'cancelled');
  assert.equal(queued.reason, 'X_GAP_COVERED_BY_TIMELINE');

  // relationshipProcess error clears handle so scans never deadlock
  f.env.X_RELATIONSHIPS_ENABLED = '1';
  const relChild = new EventEmitter();
  f.watcher.spawnRelationship = () => relChild;
  running.status = 'complete';
  running.fetchDone = true;
  running.archiveKeys = ['post:60'];
  running.archiveKeysReady = true;
  f.watcher.pollRelationships(now + 65000);
  assert.equal(f.watcher.relationshipProcess, relChild);
  relChild.emit('error', Error('ENOENT'));
  assert.equal(f.watcher.relationshipProcess, null);

  // finishHistories releases archiveKeys while preserving archiveSummary in historyReport
  delete f.watcher.account('alice').pending['post:60'];
  f.watcher.account('alice').seen['post:60'] = now;
  await f.watcher.finishHistories();
  assert.equal(running.reported, true);
  assert.equal(running.archiveKeys, undefined);
  assert.deepEqual(f.watcher.historyReport(running, now + 66000).archive, { total: 1, done: 1, remaining: 0, failed: 0, unit: 'post' });
});

test('health() avoids rewriting unchanged job files on idle ticks', t => {
  const f = fixture(t);
  const job = f.watcher.enqueueHistory({ username: 'alice', userId: '100', requestId: '100-7-0' }, 1000);
  job.status = 'queued';
  f.watcher.health(1000);
  const jobPath = path.join(f.stateDir, 'x/jobs/100-7-0.json');
  assert.ok(fs.existsSync(jobPath));
  const originalSync = fs.fsyncSync;
  let syncs = 0;
  t.after(() => { fs.fsyncSync = originalSync; });
  fs.fsyncSync = (...args) => { syncs++; return originalSync(...args); };
  f.watcher.health(2000);
  f.watcher.health(3000);
  assert.equal(syncs, 0, 'unchanged job and throttled health must not trigger disk fsync');
});

test('timeline falls back to count=20 on HTTP 5xx just like 404', async t => {
  const f = fixture(t);
  const start = 1700000000000;
  await f.watcher.pollAccount('alice', start);
  const counts = [];
  f.watcher.fetchImpl = async url => {
    const count = new URL(url).searchParams.get('count');
    counts.push(count);
    return count === '100'
      ? new Response('{}', { status: 500 })
      : new Response(JSON.stringify({ code: 200, results: [post('2'), post('1')] }));
  };
  await f.watcher.pollAccount('alice', start + 60000);
  assert.deepEqual(counts, ['100', '20']);
  assert.equal(f.watcher.account('alice').failures, 0);
  assert.ok(f.watcher.account('alice').pending['post:2']);
});

test('degraded vxTwitter fallback tracks avatar and tweet count delta during FxTwitter outage, keeps fixed retry interval, and clears on recovery or double failure', async t => {
  const f = fixture(t);
  const base = Date.parse('2026-12-10T00:00:00Z');
  let fxOk = true;
  let vxOk = true;
  let vxCalls = 0;
  let vxTweets = 100;
  let vxAvatar = 'https://pbs.twimg.com/profile_images/2000/new_normal.jpg';
  f.watcher.fetchImpl = async url => {
    if (url.startsWith('https://api.fxtwitter.com/2/profile/alice/statuses')) {
      if (!fxOk) return new Response('{}', { status: 404 });
      return new Response(JSON.stringify({
        code: 200,
        results: [{
          ...post('10'),
          author: { screen_name: 'alice', id: '42', avatar_url: 'https://pbs.twimg.com/profile_images/1000/old_normal.jpg', tweets: 100 },
        }],
      }));
    }
    if (url.startsWith('https://api.vxtwitter.com/alice?t=')) {
      vxCalls++;
      if (!vxOk) return new Response('{}', { status: 503 });
      return new Response(JSON.stringify({
        screen_name: 'alice',
        profile_image_url: vxAvatar,
        tweet_count: vxTweets,
        followers_count: 500,
        fetched_on: Math.floor((base + 500000) / 1000),
      }));
    }
    return new Response('{}', { status: 404 });
  };

  await f.watcher.pollAccount('alice', base);
  assert.equal(f.watcher.account('alice').officialCounts.posts, 100);
  assert.equal(vxCalls, 0);

  // First two transient failures stay silent and do not call vxTwitter
  fxOk = false;
  await f.watcher.pollAccount('alice', base + 60000);
  await f.watcher.pollAccount('alice', base + 120000);
  assert.equal(vxCalls, 0);
  assert.equal(f.watcher.account('alice').failures, 0);

  // Third consecutive failure activates vxTwitter degraded fallback, detects +2 posts, updates avatar, and keeps fixed retry interval
  vxTweets = 102;
  const t3 = base + 180000;
  await f.watcher.pollAccount('alice', t3);
  const acc = f.watcher.account('alice');
  assert.equal(vxCalls, 1);
  assert.equal(acc.failures, 1);
  assert.equal(acc.fallback.source, 'vxtwitter_profile');
  assert.equal(acc.fallback.tweetCountDelta, 2);
  assert.equal(acc.officialCounts.posts, 102);
  assert.equal(acc.avatar.currentVersion, '2000');
  assert.equal(acc.nextAt, t3 + f.watcher.interval, 'failed timeline poll retries at configured interval even with vx fallback');
  assert.equal(events(f).filter(e => e.type === 'notice' && /監控異常/.test(e.text)).length, 1);

  const degradedHealth = f.watcher.health(t3 + 1000).targets[0];
  assert.equal(degradedHealth.failures, 1);
  assert.equal(degradedHealth.fallbackActive, true);
  assert.equal(degradedHealth.fallback.tweetCountDelta, 2);

  // If vxTwitter also fails on a later poll, fallbackActive is cleared so healthcheck fails honestly
  vxOk = false;
  const t4 = acc.nextAt;
  await f.watcher.pollAccount('alice', t4);
  assert.equal(acc.failures, 2);
  assert.equal(acc.fallback, undefined);
  assert.equal(acc.nextAt, t4 + f.watcher.interval, 'failed timeline poll keeps fixed retry interval when vx fallback also fails');
  assert.equal(f.watcher.health(t4 + 1000).targets[0].fallbackActive, undefined);
  assert.equal(events(f).filter(e => e.type === 'notice' && /監控異常/.test(e.text)).length, 1, 'no Telegram spam on repeated failure');

  // Recovery clears fallback and resets failures
  fxOk = true;
  await f.watcher.pollAccount('alice', acc.nextAt);
  assert.equal(acc.failures, 0);
  assert.equal(acc.fallback, undefined);
  assert.equal(events(f).filter(e => e.type === 'notice' && /監控已恢復/.test(e.text)).length, 1);
});

test('manualRequests falls back to vxTwitter single-post API when FxTwitter returns 404/500 and preserves altText and quote', async t => {
  const f = fixture(t);
  const id = '200-99-0';
  f.settings.xRequests[id] = { id, userId: '200', type: 'manual', username: 'alice', url: 'https://x.com/alice/status/99', at: 100 };
  let savedEvent = null;
  f.archive.save = async (event, opts) => {
    savedEvent = { event, opts };
    return { username: event.targetUsername, kind: event.kind, contentId: event.statusId, url: event.url, caption: event.text, files: [], errors: [] };
  };
  const calls = [];
  f.watcher.fetchImpl = async url => {
    calls.push(url);
    if (url === 'https://api.fxtwitter.com/alice/status/99') {
      return new Response(JSON.stringify({ code: 404, message: 'NOT_FOUND' }), { status: 404 });
    }
    if (url === 'https://api.vxtwitter.com/alice/status/99') {
      return new Response(JSON.stringify({
        tweetID: '99',
        user_screen_name: 'Alice',
        user_name: 'Alice Display',
        date_epoch: 1700000500,
        text: 'hello from vx fallback',
        media_extended: [{
          type: 'image',
          url: 'https://pbs.twimg.com/media/Abc123.jpg',
          altText: 'descriptive alt text',
          size: { width: 1200, height: 800 },
        }],
        qrt: {
          tweetID: '88',
          user_screen_name: 'bob',
          date_epoch: 1700000100,
          text: 'quoted body',
          media_extended: [{
            type: 'video',
            url: 'https://video.twimg.com/ext_tw_video/88/pu/vid/720x1280/clip.mp4',
            size: { width: 720, height: 1280 },
          }],
        },
      }));
    }
    throw Error('UNEXPECTED_' + url);
  };

  f.watcher.syncRequests(1000);
  await f.watcher.manualRequests(1000);
  assert.deepEqual(calls, ['https://api.fxtwitter.com/alice/status/99', 'https://api.vxtwitter.com/alice/status/99']);
  assert.equal(f.watcher.state.requests[id].status, 'complete');
  assert.equal(savedEvent.opts.manual, true);
  assert.equal(savedEvent.event.kind, 'quote');
  assert.equal(savedEvent.event.statusId, '99');
  assert.equal(savedEvent.event.media.length, 2);
  assert.equal(savedEvent.event.media[0].url, 'https://pbs.twimg.com/media/Abc123.jpg?name=orig');
  assert.equal(savedEvent.event.media[1].mediaType, 2);
  assert.equal(savedEvent.event.raw.media.all[0].altText, 'descriptive alt text');
  const emitted = events(f).find(e => e.manual);
  assert.equal(emitted.quote.author, 'bob');
  assert.equal(emitted.quote.statusId, '88');
  assert.equal(emitted.quote.text, 'quoted body');
});

test('timeline failures retry at fixed 5-minute interval regardless of high failure count or vx fallback outcome', async t => {
  const f = fixture(t);
  const interval = 300000;
  let vxMode = 'ok_same';
  let fxOk = true;
  const base = Date.parse('2026-12-10T01:00:00Z');
  const fetchImpl = async url => {
    if (url.startsWith('https://api.fxtwitter.com/2/profile/alice/statuses')) {
      if (!fxOk) return new Response('{}', { status: 404 });
      return new Response(JSON.stringify({
        code: 200,
        results: [{
          ...post('10'),
          author: { screen_name: 'alice', id: '42', avatar_url: 'https://pbs.twimg.com/profile_images/1000/old_normal.jpg', tweets: 100 },
        }],
      }));
    }
    if (url.startsWith('https://api.vxtwitter.com/alice?t=')) {
      if (vxMode === 'fail') return new Response('{}', { status: 503 });
      return new Response(JSON.stringify({
        screen_name: 'alice',
        profile_image_url: 'https://pbs.twimg.com/profile_images/1000/old_normal.jpg',
        tweet_count: vxMode === 'ok_delta' ? 105 : 100,
        fetched_on: Math.floor((base + 3600000) / 1000),
      }));
    }
    return new Response('{}', { status: 404 });
  };
  const watcher = new XWatcher({
    stateDir: f.stateDir,
    root: f.root,
    settings: () => f.settings,
    fetchImpl,
    archive: f.archive,
    env: { X_CHECK_INTERVAL_SECONDS: '300' },
  });

  await watcher.pollAccount('alice', base);
  fxOk = false;
  let now = base + interval;
  // First two recoverable failures stay silent with failures=0 and retry in 5 minutes
  for (let i = 0; i < 2; i++) {
    await watcher.pollAccount('alice', now);
    assert.equal(watcher.account('alice').failures, 0);
    assert.equal(watcher.account('alice').nextAt, now + interval);
    now = watcher.account('alice').nextAt;
  }

  // Sustained failures up to failures=8 keep exact now + 300000 across vx fallback modes
  const modes = ['ok_same', 'ok_delta', 'fail', 'ok_same', 'fail', 'ok_delta', 'fail', 'ok_same'];
  for (let i = 0; i < modes.length; i++) {
    vxMode = modes[i];
    await watcher.pollAccount('alice', now);
    const acc = watcher.account('alice');
    assert.equal(acc.failures, i + 1);
    assert.equal(acc.nextAt, now + interval, `failure #${i + 1} (${vxMode}) must schedule fixed 5-min retry`);
    now = acc.nextAt;
  }
  assert.equal(events(f).filter(e => e.type === 'notice' && /監控異常/.test(e.text)).length, 1);

  fxOk = true;
  await watcher.pollAccount('alice', now);
  assert.equal(watcher.account('alice').failures, 0);
  assert.equal(watcher.account('alice').nextAt, now + interval);
  assert.equal(events(f).filter(e => e.type === 'notice' && /監控已恢復/.test(e.text)).length, 1);
});

test('persisted long backoff nextAt for failed accounts is clamped on startup and poll without altering healthy schedules', async t => {
  const f = fixture(t);
  const interval = 300000;
  const nowReal = Date.now();
  const healthyAvatarNextAt = nowReal + 2400000;
  const a = f.watcher.account('alice');
  a.baseline = true;
  a.lastSuccess = nowReal - 7200000;
  a.failures = 5;
  a.reason = 'X_HTTP_404';
  a.nextAt = nowReal + 3600000;
  a.avatar = {
    baseline: true,
    nextAt: healthyAvatarNextAt,
    lastCheckedAt: nowReal - 1200000,
    failures: 0,
    nextIndex: 1,
    currentVersion: null,
    userId: null,
    records: {},
    history: [],
    historyDirty: false,
  };
  a.header = {
    baseline: true,
    nextAt: nowReal + 3600000,
    lastCheckedAt: nowReal - 7200000,
    failures: 4,
    nextIndex: 1,
    currentVersion: null,
    userId: null,
    records: {},
    history: [],
    historyDirty: false,
  };
  f.watcher.persist();

  const beforeStart = Date.now();
  const restarted = new XWatcher({
    stateDir: f.stateDir,
    root: f.root,
    settings: () => f.settings,
    fetchImpl: f.fetchImpl,
    archive: f.archive,
    env: { X_CHECK_INTERVAL_SECONDS: '300', X_AVATAR_INTERVAL_SECONDS: '3600', X_HEADER_INTERVAL_SECONDS: '3600' },
  });
  const afterStart = Date.now();

  const reloaded = restarted.account('alice');
  assert.ok(reloaded.nextAt >= beforeStart + interval && reloaded.nextAt <= afterStart + interval, 'failed timeline nextAt clamped on startup');
  assert.ok(reloaded.header.nextAt >= beforeStart + interval && reloaded.header.nextAt <= afterStart + interval, 'failed header nextAt clamped on startup');
  assert.equal(reloaded.avatar.nextAt, healthyAvatarNextAt, 'healthy avatar 1-hour schedule must not be clamped');

  const persisted = JSON.parse(fs.readFileSync(restarted.file, 'utf8'));
  assert.equal(persisted.accounts.alice.nextAt, reloaded.nextAt);
  assert.equal(persisted.accounts.alice.header.nextAt, reloaded.header.nextAt);

  // Also verify clamping during pollAccount / pollAvatar for synthetic timestamps
  const synthNow = Date.parse('2026-12-10T02:00:00Z');
  reloaded.nextAt = synthNow + 3600000;
  reloaded.avatar.failures = 3;
  reloaded.avatar.nextAt = synthNow + 3600000;
  reloaded.header.nextAt = synthNow + 3600000;
  let timelineCalls = 0;
  let profileCalls = 0;
  restarted.archive = new XArchive({ root: f.root, fetchImpl: async () => new Response('{}', { status: 404 }) });
  restarted.fetchImpl = async url => {
    if (url.startsWith('https://api.fxtwitter.com/2/profile/alice/statuses')) {
      timelineCalls++;
      return new Response('{}', { status: 404 });
    }
    if (url === 'https://api.fxtwitter.com/alice') {
      profileCalls++;
      return new Response('{}', { status: 404 });
    }
    return new Response('{}', { status: 404 });
  };

  await restarted.pollAccount('alice', synthNow);
  await restarted.pollAvatar('alice', synthNow);
  assert.equal(timelineCalls, 0);
  assert.equal(profileCalls, 0);
  assert.equal(reloaded.nextAt, synthNow + interval);
  assert.equal(reloaded.avatar.nextAt, synthNow + interval);
  assert.equal(reloaded.header.nextAt, synthNow + interval);

  await restarted.pollAccount('alice', synthNow + interval);
  await restarted.pollAvatar('alice', synthNow + interval);
  assert.ok(timelineCalls > 0, 'clamped timeline account polls after 5 minutes');
  assert.equal(profileCalls, 1, 'clamped avatar/header poll after 5 minutes');
  assert.equal(reloaded.nextAt, synthNow + interval * 2);
  assert.equal(reloaded.avatar.nextAt, synthNow + interval * 2);
  assert.equal(reloaded.header.nextAt, synthNow + interval * 2);
});

test('pool alerting supports low-active threshold, escalation to active=0, recovery, and flap cooldown', async t => {
  const f = fixture(t);
  assert.throws(() => new XWatcher({ ...f, settings: () => f.settings, env: { ...f.env, X_POOL_MIN_ACTIVE: '0' } }), /X_INVALID_POOL_MIN_ACTIVE/);
  assert.throws(() => new XWatcher({ ...f, settings: () => f.settings, env: { ...f.env, X_POOL_ALERT_COOLDOWN_SECONDS: '-1' } }), /X_INVALID_POOL_ALERT_COOLDOWN/);

  const watcher = new XWatcher({
    ...f,
    settings: () => f.settings,
    env: { ...f.env, X_HISTORY_ENABLED: '1', X_POOL_MIN_ACTIVE: '2', X_POOL_ALERT_COOLDOWN_SECONDS: '3600' },
  });
  let poolReply = { status: 'ready', total: 3, active: 1, inactive: 2, locked: 0, available: 1, nextAvailableAt: null };
  watcher.child = async () => JSON.stringify(poolReply);

  // 1) Low-active threshold (< 2): 2 checks silent, 3rd check alerts once, 4th check deduplicated
  const sortedPoolNotices = () => events(f).filter(e => e.noticeKey === 'pool').sort((a, b) => a.at - b.at);
  for (let i = 0; i < 4; i++) {
    await watcher.refreshPool(1000 + i * 30000);
  }
  let poolNotices = sortedPoolNotices();
  assert.equal(poolNotices.length, 1);
  assert.equal(poolNotices[0].noticeKind, 'error');
  assert.match(poolNotices[0].text, /active=1 < 門檻 2/);
  assert.equal(watcher.state.pool.degraded, true);
  assert.equal(watcher.state.poolAlertLevel, 'low');

  // 2) Escalation to active=0 updates alert immediately without being suppressed by low-water warning
  poolReply = { status: 'unavailable', total: 3, active: 0, inactive: 3, locked: 0, available: 0, nextAvailableAt: null };
  await watcher.refreshPool(121000);
  await watcher.refreshPool(151000); // deduplicated while still active=0
  poolNotices = sortedPoolNotices();
  assert.equal(poolNotices.length, 2);
  assert.equal(poolNotices[1].noticeKind, 'error');
  assert.match(poolNotices[1].text, /active=0 \/ total=3，inactive=3/);
  assert.match(poolNotices[1].text, /FxTwitter／vxTwitter 監控不受影響/);
  assert.equal(watcher.state.poolAlertLevel, 'empty');

  // 3) Partial recovery and repeated flapping stay quiet during cooldown
  poolReply = { status: 'ready', total: 4, active: 1, inactive: 3, locked: 0, available: 1, nextAvailableAt: null };
  await watcher.refreshPool(181000);
  poolReply = { active: 0, locked: 0 };
  await watcher.refreshPool(211000);
  assert.equal(sortedPoolNotices().length, 2);

  // 4) Full recovery (active >= 2) emits one recovery notice and clears warned state
  poolReply = { status: 'ready', total: 5, active: 2, inactive: 3, locked: 0, available: 2, nextAvailableAt: null };
  await watcher.refreshPool(241000);
  poolNotices = sortedPoolNotices();
  assert.equal(poolNotices.length, 3);
  assert.equal(poolNotices[2].noticeKind, 'recovery');
  assert.match(poolNotices[2].text, /active=2/);
  assert.equal(watcher.state.poolWarned, false);
  assert.equal(watcher.state.pool.degraded, false);

  // 5) Rapid flap back to active=0 within 3600s cooldown does not spam alerts; alerts again after cooldown
  poolReply = { status: 'unavailable', total: 5, active: 0, inactive: 5, locked: 0, available: 0, nextAvailableAt: null };
  for (let i = 0; i < 3; i++) {
    await watcher.refreshPool(271000 + i * 30000);
  }
  assert.equal(events(f).filter(e => e.noticeKey === 'pool').length, 3, 'cooldown suppresses rapid flap re-alert');
  await watcher.refreshPool(121000 + 3600000 + 1000);
  assert.equal(events(f).filter(e => e.noticeKey === 'pool').length, 4, 'alert fires again once cooldown expires');
});

test('active=0 defers history backfill and relationship scans cleanly without crash loops while daily monitoring continues, then auto-resumes on active>=1', async t => {
  const f = fixture(t);
  f.env.X_HISTORY_ENABLED = '1';
  f.env.X_RELATIONSHIPS_ENABLED = '1';
  const base = Date.parse('2026-12-20T00:00:00Z');
  let poolReply = { status: 'unavailable', total: 3, active: 0, inactive: 3, locked: 0, available: 0, nextAvailableAt: null };
  let historyRuns = 0;
  const relSpawns = [];
  f.watcher.child = async () => JSON.stringify(poolReply);
  f.watcher.historyRunner = async (job, { out }) => {
    historyRuns++;
    fs.writeFileSync(path.join(out, `${job.username}_posts.jsonl`), JSON.stringify({
      id: '500', username: job.username, text: 'from backfill', date: '2025-01-01T00:00:00Z', media: { images: [] },
    }) + '\n');
    return { status: 'complete', start: '2025-01-01' };
  };
  f.watcher.spawnRelationship = name => {
    relSpawns.push(name);
    return new EventEmitter();
  };

  // Enqueue both an explicit history request and an uncovered downtime gap backfill
  const reqId = '100-50-0';
  f.settings.xRequests[reqId] = { id: reqId, userId: '100', type: 'history', username: 'alice', at: base };
  const gapJob = f.watcher.enqueueHistory({ username: 'alice', start: '2026-12-18', end: '2026-12-20', gap: true, gapSince: base - 86400000, gapAnchor: 'post:999999' }, base + 1);

  // Run several cycles across 35 minutes while active=0: daily monitoring still succeeds, zero history/relationship spawns
  await f.watcher.cycle(base);
  f.set([post('2'), post('1')]);
  await f.watcher.cycle(base + 60000);
  await f.watcher.cycle(base + 120000);
  await f.watcher.cycle(base + 180000);
  await f.watcher.cycle(base + 2100000); // past 15-min fallback deferral window

  assert.equal(historyRuns, 0, 'must not spawn history subprocess while pool active=0');
  assert.deepEqual(relSpawns, [], 'must not spawn relationship subprocess while pool active=0');
  assert.equal(events(f).filter(e => e.type === 'post').length, 1, 'daily FxTwitter monitoring stays operational');
  assert.equal(events(f).filter(e => /歷史回補已開始/.test(e.text || '')).length, 0, 'no false started notice while active=0');
  assert.equal(events(f).filter(e => e.noticeKey === 'pool' && e.noticeKind === 'error').length, 1, 'exactly one pool alert');

  const explicitJob = Object.values(f.watcher.state.history).find(j => j.requestIds.includes(reqId));
  assert.equal(explicitJob.status, 'retry');
  assert.equal(explicitJob.reason, 'X_NO_ACCOUNT_AVAILABLE');
  assert.equal(explicitJob.attempts, 0, 'deferral does not consume retry budget');
  assert.equal(gapJob.status, 'retry');
  assert.equal(gapJob.reason, 'X_NO_ACCOUNT_AVAILABLE');
  const progressNoticesWhileWaiting = events(f).filter(e => e.noticeKey === `history:${explicitJob.id}`).length;
  assert.ok(progressNoticesWhileWaiting <= 1, 'deferred history progress notice must not spam');

  const degradedHealth = f.watcher.health(base + 2100000);
  assert.equal(degradedHealth.pool.active, 0);
  assert.equal(degradedHealth.pool.degraded, true);
  assert.equal(degradedHealth.relationships.status, 'deferred');
  assert.equal(degradedHealth.relationships.reason, 'X_NO_ACCOUNT_AVAILABLE');
  assert.equal(degradedHealth.relationships.pendingTargets, 1);

  // Operator adds a valid account (active=1, available=1): both history and relationships auto-resume cleanly
  poolReply = { status: 'ready', total: 4, active: 1, inactive: 3, locked: 0, available: 1, nextAvailableAt: null };
  const recoverAt = base + 2160000;
  await f.watcher.cycle(recoverAt);
  await f.watcher.historyTask;
  assert.equal(historyRuns, 1, 'history job resumes immediately on active>=1');
  assert.equal(events(f).filter(e => e.noticeKey === 'pool' && e.noticeKind === 'recovery').length, 1);

  // Drain second deferred job (gapJob), then relationships automatically resume once history finishes
  await f.watcher.cycle(recoverAt + 31000);
  await f.watcher.historyTask;
  assert.equal(historyRuns, 2);
  await f.watcher.cycle(recoverAt + 62000);
  assert.deepEqual(relSpawns, ['alice'], 'relationship scan auto-resumes once active>=1 and history is clear');
  f.watcher.relationshipProcess.emit('close', 0);
  assert.equal(f.watcher.health(recoverAt + 63000).relationships.status, 'idle');
});

test('relationship scans auto-resume immediately when active returns after exit code 4 or 7 with active=0', async t => {
  const f = fixture(t);
  f.env.X_RELATIONSHIPS_ENABLED = '1';
  const spawns = [];
  f.watcher.spawnRelationship = name => {
    spawns.push(name);
    return new EventEmitter();
  };
  let poolReply = { status: 'unavailable', total: 3, active: 0, inactive: 3, locked: 0, available: 0, nextAvailableAt: null };
  f.watcher.child = async () => JSON.stringify(poolReply);

  const now = Date.now();
  // Case 1: child exits 4 before pool was known empty, then refreshPool observes active=0, then active=1
  f.watcher.pollRelationships(now);
  assert.deepEqual(spawns, ['alice']);
  f.watcher.relationshipProcess.emit('close', 4);
  await f.watcher.refreshPool(now + 1000);
  assert.equal(f.watcher.relationshipPoolWait.waitingForActive, true);
  poolReply = { status: 'ready', total: 4, active: 1, inactive: 3, locked: 0, available: 1, nextAvailableAt: null };
  await f.watcher.refreshPool(now + 32000);
  f.watcher.pollRelationships(now + 32000);
  assert.deepEqual(spawns, ['alice', 'alice'], 'resumes immediately after active=0 -> active=1 without waiting 15m');

  // Case 2: child exits 7 (suspected ban 6h backoff), pool drops to active=0, then new account restores active=1
  f.watcher.relationshipProcess.emit('close', 7);
  assert.ok(f.watcher.relationshipPoolRetryAt >= now + 5 * 3600000);
  poolReply = { status: 'unavailable', total: 4, active: 0, inactive: 4, locked: 0, available: 0, nextAvailableAt: null };
  await f.watcher.refreshPool(now + 64000);
  poolReply = { status: 'ready', total: 5, active: 1, inactive: 4, locked: 0, available: 1, nextAvailableAt: null };
  await f.watcher.refreshPool(now + 95000);
  f.watcher.pollRelationships(now + 95000);
  assert.deepEqual(spawns, ['alice', 'alice', 'alice'], 'fresh active account wakes 6h ban backoff');
});

test('pool read failures and ordinary lock expiries preserve suspected-ban backoff', async t => {
  const { watcher, env } = fixture(t);
  env.X_RELATIONSHIPS_ENABLED = '1';
  const now = Date.now();
  let starts = 0;
  watcher.spawnRelationship = () => { starts++; return new EventEmitter(); };
  watcher.child = async () => JSON.stringify({ active: 1, locked: 0 });
  await watcher.refreshPool(now);
  watcher.pollRelationships(now);
  watcher.relationshipProcess.emit('close', 7);
  const deadline = watcher.relationshipPoolRetryAt;
  watcher.child = async () => { throw Error('X_POOL_INVALID'); };
  await watcher.refreshPool(now + 31000);
  watcher.pollRelationships(now + 31000);
  assert.equal(watcher.state.pool.status, 'error');
  assert.equal(watcher.poolKnownEmpty(), false);
  for (const [delay, locked] of [[62000, 0], [93000, 1], [124000, 0]]) {
    watcher.child = async () => JSON.stringify({ active: 1, locked, nextAvailableAt: now + 120000 });
    await watcher.refreshPool(now + delay);
    watcher.pollRelationships(now + delay);
    assert.equal(watcher.relationshipPoolRetryAt, deadline);
    assert.equal(starts, 1);
  }
  watcher.pollRelationships(deadline);
  assert.equal(starts, 2);
});

test('idle pool check syncs refreshed cookies before dispatch, busy checks stay read-only', async t => {
  const { watcher, env, root } = fixture(t);
  env.X_HISTORY_ENABLED = '1';
  env.X_ACCOUNTS_DB = path.join(root, 'accounts.db');
  env.X_COOKIE_FILE = path.join(root, 'cookie.txt');
  const original = process.env.X_COOKIE_FILE;
  const account = process.env.X_COOKIE_ACCOUNT;
  process.env.X_COOKIE_ACCOUNT = 'archive01';
  t.after(() => {
    if (account === undefined) delete process.env.X_COOKIE_ACCOUNT;
    else process.env.X_COOKIE_ACCOUNT = account;
    if (original === undefined) delete process.env.X_COOKIE_FILE;
    else process.env.X_COOKIE_FILE = original;
  });
  process.env.X_COOKIE_FILE = env.X_COOKIE_FILE;
  const now = Date.now();
  watcher.historyTask = Promise.resolve();
  await watcher.refreshPool(now);
  assert.equal(watcher.state.pool.status, 'missing');
  watcher.historyTask = null;
  const job = watcher.enqueueHistory({ username: 'alice', userId: '100', requestId: '100-1-0' }, now);
  watcher.startNextHistory(now);
  assert.equal(job.reason, 'X_NO_ACCOUNT_AVAILABLE');
  fs.writeFileSync(env.X_COOKIE_FILE, 'auth_token=sample; ct0=example');
  await watcher.refreshPool(now + 31000);
  assert.equal(watcher.state.pool.available, 1);
  assert.equal(watcher.hasRunnableHistory(now + 31000), true);
});

test('confirmed pool recovery does not reset the daily relationship budget', async t => {
  const { watcher, env } = fixture(t);
  env.X_RELATIONSHIPS_ENABLED = '1';
  const now = Date.now();
  watcher.spawnRelationship = () => new EventEmitter();
  watcher.pollRelationships(now);
  watcher.relationshipProcess.emit('close', 6);
  const deadline = watcher.relationshipPoolRetryAt;
  for (const active of [0, 1]) {
    watcher.child = async () => JSON.stringify({ active, locked: 0 });
    const at = now + (active + 1) * 31000;
    await watcher.refreshPool(at);
    watcher.pollRelationships(at);
    assert.equal(watcher.relationshipPoolRetryAt, deadline);
    assert.equal(watcher.relationshipProcess, null);
  }
});

test('X recovery publishes only after a complete poll checkpoint and replays failed publication', async t => {
  const f = fixture(t), x = f.watcher;
  const a = x.account('alice');
  Object.assign(a, { baseline: true, lastSuccess: 1000, gapStart: 1000, failures: 1 });
  x.persist();
  const snapshots = [];
  const persist = x.persist.bind(x);
  x.persist = opts => {
    persist(opts);
    snapshots.push(JSON.parse(fs.readFileSync(x.file)).accounts.alice);
  };
  x.emit = () => { throw Object.assign(Error('PUBLISH_FAILED'), { code: 'EIO' }); };
  await assert.rejects(x.pollAccount('alice', 62000), /PUBLISH_FAILED/);
  assert.equal(snapshots.length, 1);
  assert.equal(snapshots[0].failures, 0);
  assert.equal(snapshots[0].lastSuccess, 62000);
  assert.equal(snapshots[0].gapStart, undefined);
  assert.ok(snapshots[0].pending['post:1'].eventRef);
  const restarted = new XWatcher({ ...f, settings: () => f.settings });
  await restarted.pollAccount('alice', 63000);
  const [published] = events(f);
  assert.equal(published.noticeKind, 'recovery');
  assert.equal(published.at, snapshots[0].pendingRecovery.at);
  assert.deepEqual(restarted.account('alice').pending['post:1'].recipients, []);
  // Simulate a second restart before clearing the durable intent.
  const replay = new XWatcher({ ...f, settings: () => f.settings });
  await replay.pollAccount('alice', 64000);
  assert.deepEqual(events(f), [published]);
  replay.flushDirty();
  assert.equal(JSON.parse(fs.readFileSync(x.file)).accounts.alice.pendingRecovery, undefined);
});

test('malformed pending recovery fails closed before worker state is replaced', t => {
  const f = fixture(t), x = f.watcher;
  x.account('alice').pendingRecovery = { since: 1, covered: true, at: 100, userIds: [null] };
  x.persist();
  const before = fs.readFileSync(x.file);
  assert.throws(() => new XWatcher({ ...f, settings: () => f.settings }), /X_WORKER_HISTORY_INVALID/);
  assert.deepEqual(fs.readFileSync(x.file), before);
});
