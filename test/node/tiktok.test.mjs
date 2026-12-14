import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { initializeSettings } from '../../src/telegram/telegram-settings.mjs';
import { applyUpdate } from '../../src/telegram/telegram-menu.mjs';
import { TikTokDelivery } from '../../src/tiktok/tiktok-delivery.mjs';
import { telegramApiBase, telegramFileLimit } from '../../src/telegram/telegram-endpoint.mjs';
import { TelegramClient } from '../../src/telegram/telegram-client.mjs';
import { atomic } from '../../src/shared/error-monitor.mjs';
const msg = (n, id, text) => ({ update_id: n, message: { from: { id }, chat: { id, type: 'private' }, text } });
const cb = (n, id, data) => ({ update_id: n, callback_query: { id: ''+n, from: { id }, message: { chat: { id, type: 'private' } }, data } });
function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'tt-test-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const dir = path.join(root, 'control'), stateDir = path.join(root, 'state');
  const env = { TELEGRAM_CHAT_ID: '100', TELEGRAM_ALLOWED_USER_IDS: '200', IG_CONTROL_DIR: dir };
  const settings = initializeSettings(env, 1000);
  return { root, dir, stateDir, env, settings };
}
test('TikTok subscriptions are isolated, seeded once, generations reject stale buttons', t => {
  const f = fixture(t), s = f.settings;
  assert.deepEqual(s.users['100'].tiktokTargets, {});
  applyUpdate(s, msg(1, 999, '/ttadd alice'), 2000);
  assert.equal(s.users['100'].tiktokTargets.alice, undefined);
  applyUpdate(s, msg(2, 100, '/ttadd alice'), 2000);
  applyUpdate(s, msg(3, 200, '/ttadd alice'), 2000);
  const sub = s.users['100'].tiktokTargets.alice, gen = sub.generation.slice(0,8);
  applyUpdate(s, cb(4, 100, `tt:set:alice:video:0:${gen}`), 2100);
  assert.equal(sub.notifications.video.enabled, false);
  assert.equal(s.users['200'].tiktokTargets.alice.notifications.video.enabled, true);
  applyUpdate(s, cb(5, 100, `tt:delete:alice:${gen}`));
  applyUpdate(s, msg(6, 100, '/ttadd alice'), 2200);
  applyUpdate(s, cb(7, 100, `tt:delete:alice:${gen}`));
  assert.ok(s.users['100'].tiktokTargets.alice);
  delete s.users['100'].tiktokTargets.alice;
  atomic(path.join(f.dir, 'settings.json'), s);
  assert.equal(initializeSettings({ ...f.env, TIKTOK_TARGET_USERNAMES: 'alice' }).users['100'].tiktokTargets.alice, undefined);
});
test('Local API endpoint and upload size are configurable; credentials in endpoint rejected', async t => {
  const f = fixture(t);
  assert.equal(telegramFileLimit({}), 50_000_000);
  assert.equal(telegramFileLimit({ TELEGRAM_BOT_API_URL: 'http://telegram-bot-api:8081' }), 2_000_000_000);
  assert.throws(() => telegramApiBase({ TELEGRAM_BOT_API_URL: 'http://user:pass@host' }));
  let url;
  const client = new TelegramClient({ token: '123:abc', dir: f.dir, baseUrl: 'http://local:8081', fetchImpl: async u => { url = u; return { ok:true, json:async()=>({ok:true,result:[]}) }; } });
  await client.call('getUpdates', {}, { polling:true });
  assert.equal(url, 'http://local:8081/bot123:abc/getUpdates');
});
test('TikTok events share one local file, receipts persist, revoked users and old events are suppressed', async t => {
  const f = fixture(t), s = f.settings;
  applyUpdate(s, msg(1, 100, '/ttadd alice'), 1000);
  applyUpdate(s, msg(2, 200, '/ttadd alice'), 1000);
  const relative = 'tiktok/alice/live/test.mp4';
  fs.mkdirSync(path.dirname(path.join(f.root,relative)), { recursive:true });
  fs.writeFileSync(path.join(f.root,relative), Buffer.alloc(4096));
  const event = { username:'alice', kind:'video', at:2000, text:'complete', files:[relative], recipients:['100','200'].map(userId=>({userId,generation:s.users[userId].tiktokTargets.alice.generation})) };
  const eventFile = path.join(f.stateDir,'tiktok/events', 'a'.repeat(64)+'.json'); atomic(eventFile,event);
  const calls=[], client={ call:async(method,body,opts)=>{opts?.beforeRequest?.(); calls.push([method,body]); return {message_id:calls.length};} };
  s.allowedIds=['100'];
  const delivery = new TikTokDelivery({...f,settings:()=>s});
  assert.equal(await delivery.drain(client),true);
  assert.equal(calls.length,1);
  assert.ok(calls[0][1].video.startsWith('file://'));
  assert.equal(calls[0][1].chat_id,'100');
  assert.equal(calls[0][1].caption,'complete');
  const restarted = new TikTokDelivery({...f,settings:()=>s});
  atomic(eventFile,event); await restarted.drain(client);
  assert.equal(calls.length,1);
  assert.ok(fs.existsSync(path.join(f.root,relative)));
});
test('missing/corrupt TikTok events do not crash shared controller; disabled notifications cancel pending videos', async t => {
  const f=fixture(t), s=f.settings;
  applyUpdate(s,msg(1,100,'/ttadd alice'),1000);
  const event={username:'alice',kind:'video',at:2000,text:'complete',files:['tiktok/alice/live/missing.mp4'],recipients:[{userId:'100',generation:s.users['100'].tiktokTargets.alice.generation}]};
  atomic(path.join(f.stateDir,'tiktok/events','b'.repeat(64)+'.json'),event);
  const delivery=new TikTokDelivery({...f,settings:()=>s});
  const client={call:async(_m,_b,o)=>{o.beforeRequest?.();return{message_id:1};}};
  assert.equal(await delivery.drain(client),false);
  s.users['100'].tiktokTargets.alice.notifications.video.enabled=false;
  assert.equal(await delivery.drain(client),true);
});
test('notice lane can send LIVE start while video upload remains pending', async t => {
  const f=fixture(t),s=f.settings;
  applyUpdate(s,msg(1,100,'/ttadd alice'),1000);
  const recipients=[{userId:'100',generation:s.users['100'].tiktokTargets.alice.generation}];
  const relative='tiktok/alice/live/test.mp4';
  fs.mkdirSync(path.dirname(path.join(f.root,relative)),{recursive:true});fs.writeFileSync(path.join(f.root,relative),Buffer.alloc(4096));
  atomic(path.join(f.stateDir,'tiktok/events','c'.repeat(64)+'.json'),{username:'alice',kind:'video',at:2000,text:'video ready',files:[relative],recipients});
  atomic(path.join(f.stateDir,'tiktok/events','d'.repeat(64)+'.json'),{username:'alice',kind:'start',at:3000,text:'new LIVE',files:[],recipients});
  let release,entered;const waiting=new Promise(r=>{entered=r;}), upload=new Promise(r=>{release=r;});const seen=[];
  const client={call:async(method,body,opts)=>{opts.beforeRequest?.();seen.push(body.text||method);if(method==='sendVideo'){entered();await upload;}return{message_id:1};}};
  const delivery=new TikTokDelivery({...f,settings:()=>s});
  const video=delivery.drain(client,{lane:'video'});await waiting;
  await delivery.drain(client,{lane:'notice'});
  assert.ok(seen.includes('new LIVE'));release();await video;
});
test('legacy LIVE preferences migrate without resetting generation or prior choices', t => {
  const f=fixture(t),s=f.settings;
  applyUpdate(s,msg(1,100,'/ttadd alice'),1000);
  const sub=s.users['100'].tiktokTargets.alice;
  sub.notifications.video.enabled=false;
  const generation=sub.generation;
  for(const kind of ['post','repost','story','profile','like']) delete sub.notifications[kind];
  atomic(path.join(f.dir,'settings.json'),s);
  const migrated=initializeSettings(f.env,5000).users['100'].tiktokTargets.alice;
  assert.equal(migrated.generation,generation);assert.equal(migrated.notifications.video.enabled,false);
  assert.deepEqual(migrated.notifications.story,{enabled:true,since:5000});
  assert.equal(migrated.notifications.like.enabled,false);
});
test('content lane sends ordered photo albums and complete text, with durable acknowledgements', async t => {
  const f=fixture(t),s=f.settings;
  applyUpdate(s,msg(1,100,'/ttadd alice'),1000);
  const files=Array.from({length:12},(_,i)=>`tiktok/alice/posts/123/${i+1}.jpg`);
  for(const file of files){fs.mkdirSync(path.dirname(path.join(f.root,file)),{recursive:true});fs.writeFileSync(path.join(f.root,file),Buffer.alloc(40));}
  const event={username:'alice',kind:'post',at:2000,text:'x'.repeat(5000),files,recipients:[{userId:'100',generation:s.users['100'].tiktokTargets.alice.generation}]};
  atomic(path.join(f.stateDir,'tiktok/events','e'.repeat(64)+'.json'),event);
  const calls=[];const client={call:async(method,body,opts)=>{opts.beforeRequest?.();calls.push([method,body]);return method==='sendMediaGroup'?body.media.map((_,i)=>({message_id:i+1})):{message_id:1};}};
  const delivery=new TikTokDelivery({...f,settings:()=>s});
  assert.equal(await delivery.drain(client,{lane:'content'}),true);
  assert.deepEqual(calls.map(c=>c[0]),['sendMessage','sendMessage','sendMediaGroup','sendMediaGroup']);
  assert.equal(calls[2][1].media.length,10);assert.equal(calls[3][1].media.length,2);
  assert.ok(calls[2][1].media[0].media.endsWith('/1.jpg'));
  const restarted=new TikTokDelivery({...f,settings:()=>s});
  assert.equal(await restarted.drain(client,{lane:'content'}),true);assert.equal(calls.length,4);
});
test('content notification toggle and traversal protection isolate from LIVE delivery', async t => {
  const f=fixture(t),s=f.settings;applyUpdate(s,msg(1,100,'/ttadd alice'),1000);
  const sub=s.users['100'].tiktokTargets.alice,gen=sub.generation.slice(0,8);
  applyUpdate(s,cb(2,100,`tt:set:alice:story:0:${gen}`),2000);
  assert.equal(sub.notifications.story.enabled,false);assert.equal(sub.notifications.video.enabled,true);
  const event={username:'alice',kind:'post',at:3000,text:'test',files:['tiktok/alice/posts/../secret.jpg'],recipients:[{userId:'100',generation:sub.generation}]};
  atomic(path.join(f.stateDir,'tiktok/events','f'.repeat(64)+'.json'),event);
  const client={call:async(_m,_b,opts)=>{opts.beforeRequest?.();return{message_id:1};}};
  assert.equal(await new TikTokDelivery({...f,settings:()=>s}).drain(client,{lane:'content'}),false);
});
test('notice lane is not starved behind more than 100 queued videos', async t => {
  const f=fixture(t),s=f.settings;applyUpdate(s,msg(1,100,'/ttadd alice'),1000);
  const recipients=[{userId:'100',generation:s.users['100'].tiktokTargets.alice.generation}];
  for(let i=0;i<101;i++)atomic(path.join(f.stateDir,'tiktok/events',i.toString(16).padStart(64,'0')+'.json'),{username:'alice',kind:'video',at:2000,text:'video',files:[],recipients});
  atomic(path.join(f.stateDir,'tiktok/events','f'.repeat(64)+'.json'),{username:'alice',kind:'start',at:2000,text:'LIVE',files:[],recipients});
  const calls=[];await new TikTokDelivery({...f,settings:()=>s}).drain({call:async(_m,b,o)=>{o.beforeRequest();calls.push(b.text);return{message_id:1};}},{lane:'notice'});
  assert.deepEqual(calls,['LIVE']);
});
test('oversized or extreme-dimension photos use documents; ordinary PNG uses photo', async t => {
  const {tikTokContentPlan}=await import('../../src/tiktok/tiktok-content-files.mjs');
  const f=fixture(t),files=['tiktok/alice/posts/123/1.png','tiktok/alice/posts/123/2.png','tiktok/alice/posts/123/3.png'];
  for(const [i,file] of files.entries()){
    const p=path.join(f.root,file);fs.mkdirSync(path.dirname(p),{recursive:true});const buf=Buffer.alloc(32);Buffer.from([137,80,78,71,13,10,26,10]).copy(buf);buf.writeUInt32BE(i===1?20000:100,16);buf.writeUInt32BE(100,20);fs.writeFileSync(p,buf);if(i===2)fs.truncateSync(p,10_000_001);
  }
  const actions=tikTokContentPlan({username:'alice',kind:'post',text:'test',files},f.root);
  assert.equal(actions[1].method,'sendPhoto');assert.equal(actions[2].method,'sendMediaGroup');
  assert.ok(actions[2].body.media.every(m=>m.type==='document'));
});
test('Story lane sends while a post video upload is still pending', async t => {
  const f=fixture(t),s=f.settings;applyUpdate(s,msg(1,100,'/ttadd alice'),1000);
  const recipients=[{userId:'100',generation:s.users['100'].tiktokTargets.alice.generation}],file='tiktok/alice/posts/123/01.mp4';
  fs.mkdirSync(path.dirname(path.join(f.root,file)),{recursive:true});fs.writeFileSync(path.join(f.root,file),Buffer.alloc(4096));
  atomic(path.join(f.stateDir,'tiktok/events','a'.repeat(64)+'.json'),{username:'alice',kind:'post',at:2000,text:'post ready',files:[file],recipients});
  atomic(path.join(f.stateDir,'tiktok/events','b'.repeat(64)+'.json'),{username:'alice',kind:'story',at:3000,text:'new Story',files:[],recipients});
  let entered,release;const wait=new Promise(r=>{entered=r;}),hold=new Promise(r=>{release=r;}),seen=[];
  const client={call:async(method,body,opts)=>{opts.beforeRequest();seen.push(body.text||method);if(method==='sendVideo'){entered();await hold;}return{message_id:1};}};
  const delivery=new TikTokDelivery({...f,settings:()=>s}),post=delivery.drain(client,{lane:'content'});
  await wait;await delivery.drain(client,{lane:'story'});assert.ok(seen.includes('new Story'));release();await post;
});
test('manual TikTok downloads enqueue without subscriptions and enforce ten links', t => {
  const { settings: s, ...f } = fixture(t);
  applyUpdate(s, msg(1, 100, 'https://www.tiktok.com/@alice/video/123'));
  assert.equal(s.tiktokRequests['100-1-0'].url, 'https://www.tiktok.com/@alice/video/123');
  const delivery = new TikTokDelivery({ ...f, settings: () => s });
  const event = { requestId: '100-1-0', requestUrl: s.tiktokRequests['100-1-0'].url };
  assert.equal(delivery.eligible(event, { userId: '100' }), true);
  assert.equal(delivery.eligible(event, { userId: '200' }), false);
  applyUpdate(s, msg(2, 100, Array(11).fill('vt.tiktok.com/ABC/').join(' ')));
  assert.equal(Object.keys(s.tiktokRequests).length, 1);
});

test('finished recording removes only its own start, including when cleanup arrives first', async t => {
  const f=fixture(t),s=f.settings;
  applyUpdate(s,msg(1,100,'/ttadd alice'),1000);
  const recipients=[{userId:'100',generation:s.users['100'].tiktokTargets.alice.generation}];
  const delivery=new TikTokDelivery({...f,settings:()=>s});
  const calls=[],client={call:async(method,body,opts)=>{opts?.beforeRequest?.();calls.push([method,body]);return{message_id:calls.length};}};
  const enqueue=(letter,event)=>atomic(path.join(f.stateDir,'tiktok/events',letter.repeat(64)+'.json'),{username:'alice',at:2000,text:'start',files:[],recipients,...event});
  enqueue('a',{kind:'start'}); await delivery.drain(client);
  enqueue('b',{kind:'start',at:3000}); await delivery.drain(client);
  enqueue('c',{kind:'notice',at:4000,text:'',noticeKey:'recording-start:alice:2000',noticeKind:'recovery'}); await delivery.drain(client);
  assert.deepEqual(calls.map(c=>c[0]),['sendMessage','sendMessage','deleteMessage']);
  assert.equal(calls[2][1].message_id,1);
  enqueue('d',{kind:'start'}); await delivery.drain(client);
  assert.equal(calls.length,3);
});

test('LIVE video sends portrait dimensions and matching thumbnail without cover, and logs accepted metadata', async t => {
  const { execFileSync } = await import('node:child_process');
  const { validAttachmentName } = await import('../../src/telegram/telegram-delivery-broker.mjs');
  const f=fixture(t),s=f.settings;
  applyUpdate(s,msg(1,100,'/ttadd alice'),1000);
  const relative='tiktok/alice/live/TK_alice_2026.11.16_11-31-52.mp4';
  const filename=path.join(f.root,relative);fs.mkdirSync(path.dirname(filename),{recursive:true});
  try { execFileSync('ffmpeg',['-v','error','-f','lavfi','-i','testsrc=size=180x320:rate=5','-t','2','-c:v','mpeg4',filename]); }
  catch(error) { if(error.code==='ENOENT'){t.skip('ffmpeg unavailable');return;} throw error; }
  atomic(path.join(f.stateDir,'tiktok/events','e'.repeat(64)+'.json'),{username:'alice',kind:'video',at:2000,text:'complete',files:[relative],recipients:[{userId:'100',generation:s.users['100'].tiktokTargets.alice.generation}]});
  const calls=[],logs=[];
  const client={call:async(method,body,opts)=>{opts.beforeRequest?.();calls.push({method,body,files:opts.files});return{message_id:1,video:{width:180,height:320,duration:2,thumbnail:{width:180,height:320}}};}};
  assert.equal(await new TikTokDelivery({...f,settings:()=>s,log:(event,detail)=>logs.push({event,detail})}).drain(client),true);
  assert.equal(calls.length,1);const {body,files}=calls[0];
  assert.equal(body.width,180);assert.equal(body.height,320);
  assert.equal(body.thumbnail,'attach://thumb0');assert.equal(body.cover,undefined);
  assert.equal(files.length,1);assert.equal(files[0].name,'thumb0');assert.equal(validAttachmentName(files[0].name),true);assert.ok(files[0].blob.size>0);
  const sentLog=logs.find(entry=>entry.event==='TIKTOK_VIDEO_SENT');
  assert.ok(sentLog);
  assert.equal(sentLog.detail.sentWidth,180);assert.equal(sentLog.detail.sentHeight,320);
  assert.equal(sentLog.detail.acceptedWidth,180);assert.equal(sentLog.detail.acceptedHeight,320);
  assert.equal(sentLog.detail.acceptedThumbWidth,180);assert.equal(sentLog.detail.acceptedThumbHeight,320);
});

test('multi-part LIVE videos use broker-valid thumb0/thumb1 names and retry instead of sending naked video on probe timeout', async t => {
  const { validAttachmentName } = await import('../../src/telegram/telegram-delivery-broker.mjs');
  const f = fixture(t), s = f.settings;
  applyUpdate(s, msg(1, 100, '/ttadd alice'), 1000);
  const parts = ['tiktok/alice/live/part1.mp4', 'tiktok/alice/live/part2.mp4'];
  for (const relative of parts) {
    const filename = path.join(f.root, relative);
    fs.mkdirSync(path.dirname(filename), { recursive: true });
    fs.writeFileSync(filename, Buffer.alloc(4096));
  }
  atomic(path.join(f.stateDir, 'tiktok/events', '2'.repeat(64) + '.json'), {
    username: 'alice', kind: 'video', at: 2000, text: 'live parts', files: parts,
    recipients: [{ userId: '100', generation: s.users['100'].tiktokTargets.alice.generation }],
  });
  let probeCalls = 0;
  const calls = [], logs = [];
  const client = { call: async (method, body, opts) => { opts.beforeRequest?.(); calls.push({ method, body, files: opts.files }); return body.media.map((_, i) => ({ message_id: i + 1, video: { width: 640, height: 1280 } })); } };
  const delivery = new TikTokDelivery({
    ...f, settings: () => s, log: (event, detail) => logs.push({ event, detail }),
    probe: async (_filename, opts) => {
      probeCalls++;
      if (probeCalls === 1) { opts?.onError?.({ timedOut: true, reason: 'TIMEOUT', elapsedMs: 30000 }); return null; }
      return { width: 640, height: 1280, duration: 120 };
    },
    preview: async () => Buffer.from([255, 216, 255, 217]),
  });
  assert.equal(await delivery.drain(client, { lane: 'video' }), false);
  assert.equal(calls.length, 0);
  assert.ok(logs.some(entry => entry.event === 'TIKTOK_VIDEO_PROBE_FAILED' && entry.detail.timedOut === true));
  for (const entry of Object.values(delivery.state.receipts)) entry.retryAt = 0;
  assert.equal(await delivery.drain(client, { lane: 'video' }), true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].method, 'sendMediaGroup');
  assert.deepEqual(calls[0].body.media.map(m => m.thumbnail), ['attach://thumb0', 'attach://thumb1']);
  assert.ok(calls[0].body.media.every(m => m.cover === undefined));
  assert.deepEqual(calls[0].files.map(file => file.name), ['thumb0', 'thumb1']);
  assert.ok(calls[0].files.every(file => validAttachmentName(file.name)));
});

test('plain download failure notices remain visible', async t => {
  const f=fixture(t),s=f.settings;
  applyUpdate(s,msg(1,100,'/ttadd alice'),1000);
  atomic(path.join(f.stateDir,'tiktok/events','f'.repeat(64)+'.json'),{username:'alice',kind:'notice',at:2000,text:'download failed',files:[],recipients:[{userId:'100',generation:s.users['100'].tiktokTargets.alice.generation}]});
  const calls=[],client={call:async(method,body,opts)=>{opts.beforeRequest?.();calls.push([method,body.text]);return{message_id:1};}};
  assert.equal(await new TikTokDelivery({...f,settings:()=>s}).drain(client),true);
  assert.deepEqual(calls,[['sendMessage','download failed']]);
});

test('TikTok content video sends probed portrait/landscape dimensions and thumbnail without cover', async t => {
  const f = fixture(t), s = f.settings;
  applyUpdate(s, msg(1, 100, '/ttadd alice'), 1000);
  const recipients = [{ userId: '100', generation: s.users['100'].tiktokTargets.alice.generation }];
  const relative = 'tiktok/alice/reposts/7400000000000000001/01.mp4';
  const filename = path.join(f.root, relative);
  fs.mkdirSync(path.dirname(filename), { recursive: true });
  fs.writeFileSync(filename, Buffer.alloc(4096));
  const text = '@alice\n[TikTok Repost]\n7400000000000000001\nCaptured: 2026-10-16 02:00:00 JST\nAuthor: @bob\nhttps://www.tiktok.com/@bob/video/7400000000000000001';
  atomic(path.join(f.stateDir, 'tiktok/events', '1'.repeat(64) + '.json'), {
    username: 'alice', kind: 'repost', at: 2000, text, mediaCaption: text,
    files: [relative], recipients,
  });
  const calls = [];
  const client = { call: async (method, body, opts) => { opts.beforeRequest?.(); calls.push({ method, body, files: opts.files }); return { message_id: 1 }; } };
  const delivery = new TikTokDelivery({
    ...f, settings: () => s,
    probe: async () => ({ width: 720, height: 1280, duration: 25 }),
    preview: async () => Buffer.from([255, 216, 255, 217]),
  });
  assert.equal(await delivery.drain(client, { lane: 'content' }), true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].method, 'sendVideo');
  assert.equal(calls[0].body.width, 720);
  assert.equal(calls[0].body.height, 1280);
  assert.equal(calls[0].body.duration, 25);
  assert.equal(calls[0].body.thumbnail, 'attach://thumb0');
  assert.equal(calls[0].body.cover, undefined);
  assert.equal(calls[0].files.length, 1);
});

test('TikTok content splits captions over 1024 chars and sends remaining text after media without losing links', async () => {
  const { tikTokContentPlan } = await import('../../src/tiktok/tiktok-content-files.mjs');
  const full = '@alice\n[TikTok Post]\n123\n2026-10-16 01:00:00 JST\n' + '字'.repeat(1300) + '\nhttps://www.tiktok.com/@alice/video/123';
  const actions = tikTokContentPlan({ username: 'alice', kind: 'post', text: full, mediaCaption: full, files: ['tiktok/alice/posts/123/01.mp4'] });
  assert.deepEqual(actions.map(a => a.method), ['sendVideo', 'sendMessage']);
  assert.ok(actions[0].body.caption.length <= 1024);
  assert.equal(actions[0].body.caption + actions[1].body.text, full);
  assert.ok(actions[1].body.text.endsWith('https://www.tiktok.com/@alice/video/123'));
});

test('TikTok delivery handles corrupt backoff, cooldown ok=false, requestIds manualDone, and uncertain wording', async t => {
  const f = fixture(t), s = f.settings;
  applyUpdate(s, msg(1, 100, '/ttadd alice'), 1000);
  const logs = [];
  const delivery = new TikTokDelivery({ ...f, settings: () => s, log: (ev, data) => logs.push({ ev, data }) });
  const eventsDir = path.join(f.stateDir, 'tiktok/events');
  fs.mkdirSync(eventsDir, { recursive: true });

  // Corrupt event file backs off instead of spamming logs on every drain
  const badPath = path.join(eventsDir, '9'.repeat(64) + '.json');
  fs.writeFileSync(badPath, '{not-json');
  assert.equal(await delivery.drain({ call: async () => ({ message_id: 1 }) }), false);
  assert.equal(logs.filter(l => l.ev === 'TIKTOK_DELIVERY_FAILED').length, 1);
  assert.equal(await delivery.drain({ call: async () => ({ message_id: 1 }) }), false);
  assert.equal(logs.filter(l => l.ev === 'TIKTOK_DELIVERY_FAILED').length, 1);
  fs.unlinkSync(badPath);

  // Cooldown recipient returns ok=false
  const sub = s.users['100'].tiktokTargets.alice;
  const cooldownName = '8'.repeat(64) + '.json';
  atomic(path.join(eventsDir, cooldownName), {
    username: 'alice', kind: 'post', at: 2000, text: 'hello', files: [],
    recipients: [{ userId: '100', generation: sub.generation }],
  });
  const crypto = await import('node:crypto');
  const receiptKey = crypto.createHash('sha256').update(`${cooldownName}:100:${sub.generation}`).digest('hex');
  delivery.state.receipts[receiptKey] = { nextText: 0, nextGroup: 0, failures: 1, retryAt: Date.now() + 60000 };
  assert.equal(await delivery.drain({ call: async () => assert.fail('must not send during cooldown') }, { lane: 'content' }), false);
  fs.unlinkSync(path.join(eventsDir, cooldownName));

  // Uncertain notice wording distinguishes video (本機錄影保留) vs content (本機檔案保留)
  const sentTexts = [];
  const recordClient = { call: async (_m, b, o) => { o?.beforeRequest?.(); sentTexts.push(b.text); return { message_id: 1 }; } };
  for (const [hex, kind] of [['7', 'video'], ['6', 'post']]) {
    const name = hex.repeat(64) + '.json';
    const key = crypto.createHash('sha256').update(`${name}:100:${sub.generation}`).digest('hex');
    delivery.state.receipts[key] = { nextText: 0, nextGroup: 0, failures: 1, uncertain: true };
    atomic(path.join(eventsDir, name), {
      username: 'alice', kind, at: 2000, text: 'x', files: [],
      recipients: [{ userId: '100', generation: sub.generation }],
    });
  }
  assert.equal(await delivery.drain(recordClient), true);
  assert.ok(sentTexts.some(text => text.includes('本機錄影保留')));
  assert.ok(sentTexts.some(text => text.includes('本機檔案保留')));

  // recipient.requestIds triggers manualDone persistence
  s.tiktokRequests = { '100-5-0': { id: '100-5-0', userId: '100', url: 'https://www.tiktok.com/@alice/video/1', at: 2000 } };
  atomic(path.join(eventsDir, '5'.repeat(64) + '.json'), {
    username: 'alice', kind: 'post', at: 2000, text: 'manual', files: [],
    recipients: [{ userId: '100', generation: '100-5-0', requestId: '100-5-0', requestUrl: 'https://www.tiktok.com/@alice/video/1', requestIds: ['100-5-0'] }],
  });
  const d2 = new TikTokDelivery({ ...f, settings: () => s });
  assert.equal(await d2.drain({ call: async (_m, _b, o) => { o?.beforeRequest?.(); return { message_id: 1 }; } }, { lane: 'content' }), true);
  const reloaded = new TikTokDelivery({ ...f, settings: () => s });
  assert.equal(reloaded.state.manualDone?.['100-5-0'], true);
});

test('non-owner TikTok like stays disabled after validateSettings and tiktokRequests are validated', async t => {
  const { validateSettings } = await import('../../src/telegram/telegram-settings.mjs');
  const f = fixture(t), s = f.settings;
  applyUpdate(s, msg(1, 200, '/ttadd alice'), 2000);
  assert.equal(s.users['200'].tiktokTargets.alice.notifications.like.enabled, false);
  validateSettings(s);
  assert.equal(s.users['200'].tiktokTargets.alice.notifications.like.enabled, false);
  assert.equal(s.users['200'].tiktokTargets.alice.notifications.post.enabled, true);

  s.tiktokRequests = { '100-1-0': { id: '100-1-0', userId: '100', url: 'https://m.tiktok.com/@alice/video/123', at: 2000 } };
  assert.doesNotThrow(() => validateSettings(s));
  s.tiktokRequests = { '100-1-0': { id: '100-1-0', userId: '100', url: 'https://evil.example.com/@alice/video/123', at: 2000 } };
  assert.throws(() => validateSettings(s), /TIKTOK_SETTINGS_INVALID/);
});

test('TikTok notice delivery logs structured key and messageId without message text', async t => {
  const f = fixture(t), s = f.settings;
  applyUpdate(s, msg(1, 100, '/ttadd alice'), 1000);
  const sub = s.users['100'].tiktokTargets.alice;
  const logs = [];
  const delivery = new TikTokDelivery({ ...f, settings: () => s, log: (ev, data) => logs.push({ ev, data }) });
  const eventsDir = path.join(f.stateDir, 'tiktok/events');
  fs.mkdirSync(eventsDir, { recursive: true });
  atomic(path.join(eventsDir, 'a'.repeat(64) + '.json'), {
    username: 'alice',
    kind: 'notice',
    at: 2000,
    text: 'secret notice body',
    files: [],
    noticeKey: 'recording:alice',
    noticeKind: 'error',
    recipients: [{ userId: '100', generation: sub.generation }],
  });
  const client = { call: async (_m, _b, o) => { o?.beforeRequest?.(); return { message_id: 3112 }; } };
  assert.equal(await delivery.drain(client, { lane: 'notice' }), true);
  const entry = logs.find(item => item.ev === 'TIKTOK_NOTICE_UPDATED');
  assert.ok(entry);
  assert.equal(entry.data.noticeKey, 'recording:alice');
  assert.equal(entry.data.noticeKind, 'error');
  assert.equal(entry.data.messageId, 3112);
  assert.equal(entry.data.resolved, false);
  assert.equal('text' in entry.data, false);
});
