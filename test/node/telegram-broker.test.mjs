import test from 'node:test';import assert from 'node:assert/strict';
import {validateBrokerRequest,eligibilityFingerprint} from '../../src/telegram/telegram-delivery-broker.mjs';
test('broker rejects polling, unknown recipients, and oversized IPC bodies',()=>{
 const s={ownerId:'100',allowedIds:['100'],users:{100:{targets:{}}}};
 assert.throws(()=>validateBrokerRequest({method:'getUpdates',body:{}},s));
 assert.throws(()=>validateBrokerRequest({method:'sendMessage',body:{chat_id:'200'}},s));
 assert.throws(()=>validateBrokerRequest({method:'sendMessage',body:{chat_id:'100',text:'x'.repeat(3e6)}},s));
 assert.doesNotThrow(()=>validateBrokerRequest({method:'sendMessage',body:{chat_id:'100',text:'hi'}},s));
 const first=eligibilityFingerprint(s,'100');s.users['200']={};assert.equal(eligibilityFingerprint(s,'100'),first);
 s.users['100'].targets.alice={generation:'new'};assert.notEqual(eligibilityFingerprint(s,'100'),first);
});

import {EventEmitter} from 'node:events';import {DeliveryBroker} from '../../src/telegram/telegram-delivery-broker.mjs';
class FakeChild extends EventEmitter {
 constructor(){super();this.connected=true;this.exitCode=0;this.sent=[];}
 send(m,cb){this.sent.push(m);if(m.type==='prepare')setImmediate(()=>this.emit('message',{type:'prepared',requestId:m.requestId,fingerprint:m.fingerprint}));cb?.();}
}
test('broker checkpoints preparation before HTTP and rejects a revoked recipient',async()=>{
 const child=new FakeChild();let sent=0;
 const settings={ownerId:'100',allowedIds:['100'],users:{100:{}}};
 const client={rate:{retryAt:0},call:async(_m,_b,o)=>{await o.prepareRequest();o.beforeSend();sent++;return {message_id:1};}};
 const broker=new DeliveryBroker({client,settings:()=>settings,child});
 await broker.message({type:'request',requestId:'11111111-1111-1111-1111-111111111111',method:'sendMessage',body:{chat_id:'100',text:'test'}});
 assert.equal(sent,1);assert.ok(child.sent.some(x=>x.type==='result'&&x.result?.message_id===1));
 client.call=async(_m,_b,o)=>{await o.prepareRequest();settings.allowedIds=[];o.beforeSend();sent++;};
 await broker.message({type:'request',requestId:'22222222-2222-2222-2222-222222222222',method:'sendMessage',body:{chat_id:'100',text:'test'}});
 assert.equal(sent,1);assert.ok(child.sent.some(x=>x.type==='result'&&x.error));await broker.stop();
});

import fs from 'node:fs';import os from 'node:os';import path from 'node:path';import {pathToFileURL} from 'node:url';
import {validateBrokerFiles} from '../../src/telegram/telegram-delivery-broker.mjs';
test('broker cannot ask the Local API to read files outside approved media roots',async t=>{
 const root=fs.mkdtempSync(path.join(os.tmpdir(),'broker-files-'));t.after(()=>fs.rmSync(root,{recursive:true,force:true}));fs.writeFileSync(path.join(root,'clip.mp4'),'media');
 await validateBrokerFiles({video:pathToFileURL(path.join(root,'clip.mp4')).href},[root]);
 await assert.rejects(validateBrokerFiles({video:'file:///etc/passwd'},[root]));
 fs.symlinkSync('/etc/passwd',path.join(root,'escape.mp4'));await assert.rejects(validateBrokerFiles({video:pathToFileURL(path.join(root,'escape.mp4')).href},[root]));
});

import {deliveryWorkerEnv,validAttachmentName} from '../../src/telegram/telegram-delivery-broker.mjs';
import {spawnSync} from 'node:child_process';
test('real child inherits Local API 2GB limit without receiving the bot token',()=>{
 const script=`import {albumPlan} from ${JSON.stringify(new URL('../../src/instagram/manual-delivery.mjs',import.meta.url).href)}; console.log(JSON.stringify({oversized:albumPlan([{bytes:100000000,mediaType:2}]).oversized.length,token:!!process.env.TELEGRAM_BOT_TOKEN}));`;
 const result=spawnSync(process.execPath,['--input-type=module','-e',script],{env:deliveryWorkerEnv({PATH:process.env.PATH,TELEGRAM_BOT_TOKEN:'secret'},'http://local:8081'),encoding:'utf8'});
 assert.equal(result.status,0,result.stderr);assert.deepEqual(JSON.parse(result.stdout),{oversized:0,token:false});
 for(const name of ['media0','media9','thumb0','cover9','thumbnail'])assert.equal(validAttachmentName(name),true);
 for(const name of ['media10','../secret','token'])assert.equal(validAttachmentName(name),false);
});

import { ingestPersonalEvents, createHealthReporter } from '../../src/telegram/telegram-delivery-worker.mjs';

test('broker allows TELEGRAM_DELIVERY_CANCELLED, checks case-insensitive file: and cover, and cleans stale uploads', async t => {
 const root = fs.mkdtempSync(path.join(os.tmpdir(), 'broker-cleanup-'));
 t.after(() => fs.rmSync(root, { recursive: true, force: true }));
 const control = path.join(root, 'control');
 const staleDir = path.join(control, '.broker-upload', '11111111-1111-1111-1111-111111111111');
 fs.mkdirSync(staleDir, { recursive: true });
 fs.writeFileSync(path.join(staleDir, '0'), 'stale');
 fs.writeFileSync(path.join(root, 'cover.jpg'), 'img');

 await validateBrokerFiles({ cover: 'FILE://' + fs.realpathSync(path.join(root, 'cover.jpg')) }, [root]);
 await assert.rejects(validateBrokerFiles({ cover: 'FILE:///etc/passwd' }, [root]));

 const child = new FakeChild();
 const settings = { ownerId: '100', allowedIds: ['100'], users: { 100: {} } };
 const client = {
  rate: { retryAt: 0 },
  call: async () => { throw Error('TELEGRAM_DELIVERY_CANCELLED'); },
 };
 const broker = new DeliveryBroker({ client, settings: () => settings, env: { IG_CONTROL_DIR: control, IG_ARCHIVE_DIR: root }, child });
 assert.equal(fs.existsSync(staleDir), false, 'stale upload directory should be removed on startup');
 await broker.message({ type: 'request', requestId: '33333333-3333-3333-3333-333333333333', method: 'sendMessage', body: { chat_id: '100', text: 'hi' } });
 const result = child.sent.find(m => m.type === 'result' && m.requestId === '33333333-3333-3333-3333-333333333333');
 assert.equal(result?.error, 'TELEGRAM_DELIVERY_CANCELLED');
 await broker.stop();
});

test('worker personal event ingest isolates corrupt files and throttles unchanged health IPC', t => {
 const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'worker-ingest-'));
 t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
 const badFile = path.join(dir, 'a'.repeat(64) + '.json');
 const goodFile = path.join(dir, 'b'.repeat(64) + '.json');
 fs.writeFileSync(badFile, '{broken-json');
 fs.writeFileSync(goodFile, JSON.stringify({ version: 1, at: 1000, type: 'alert', id: 'ok' }));
 const ingested = [], logs = [], badEvents = new Map();
 const personal = { ingest: event => ingested.push(event.id) };

 ingestPersonalEvents(dir, personal, { badEvents, logFn: (ev, data) => logs.push({ ev, data }), now: 1000 });
 assert.deepEqual(ingested, ['ok']);
 assert.equal(fs.existsSync(badFile), true, 'corrupt file must be kept on disk');
 assert.equal(fs.existsSync(goodFile), false, 'valid event should be unlinked after ingest');
 assert.equal(logs.length, 1);
 assert.equal(logs[0].ev, 'TELEGRAM_EVENT_INGEST_FAILED');
 assert.match(logs[0].data.reason, /^[A-Z0-9_]+$/);

 // Backoff suppresses repeated log spam for the same corrupt file
 ingestPersonalEvents(dir, personal, { badEvents, logFn: (ev, data) => logs.push({ ev, data }), now: 2000 });
 assert.equal(logs.length, 1);

 // Health reporter throttles unchanged state and emits immediately on change or interval
 const sent = [];
 let now = 10000;
 const report = createHealthReporter(msg => sent.push(msg), { intervalMs: 4000, snapshotFn: () => ({ series: [] }), now: () => now });
 assert.equal(report(true, 0), true);
 now += 1000;
 assert.equal(report(true, 0), false);
 now += 1000;
 assert.equal(report(false, 0), true);
 now += 1000;
 assert.equal(report(false, 2), true);
 now += 4000;
 assert.equal(report(false, 2), true);
 assert.equal(sent.length, 4);
});
