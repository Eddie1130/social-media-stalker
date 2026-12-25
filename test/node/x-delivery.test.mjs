import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { XDelivery } from '../../src/x/x-delivery.mjs';
import { textChunks } from '../../src/telegram/telegram-text.mjs';

function fixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'x-delivery-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const dir = path.join(root, 'control'), stateDir = path.join(root, 'state');
  fs.mkdirSync(path.join(stateDir, 'x/events'), { recursive: true });
  const sub = () => ({ generation: 'generation-1', joinedAt: 100, notifications: Object.fromEntries(['post','repost','reply','quote'].map(k => [k, { enabled: true, since: 100 }])) });
  const settings = { allowedIds: ['1','2'], users: { '1': { xTargets: { alice: sub() } }, '2': { xTargets: { alice: sub() } } }, xRequests: {} };
  const event = { version: 1, id: 'alice:post:123', type: 'post', at: 200, username: 'alice', kind: 'post', statusId: '123', recipients: [{ userId: '1', generation: 'generation-1' }, { userId: '2', generation: 'generation-1' }], result: { username: 'alice', kind: 'post', contentId: '123', url: 'https://x.com/alice/status/123', caption: 'hello', files: [], errors: [] } };
  const publish = (value = event) => fs.writeFileSync(path.join(stateDir, 'x/events', createHash('sha256').update(value.id).digest('hex') + '.json'), JSON.stringify(value));
  const calls = [];
  const client = { rate: {}, async call(method, body, options = {}) { options.beforeRequest?.(); calls.push({method,body,options}); return method === 'sendMediaGroup' ? body.media.map((_,i) => ({ message_id: i+1 })) : { message_id: calls.length }; } };
  const delivery = () => new XDelivery({ root, dir, stateDir, settings: () => settings });
  return { root, dir, stateDir, settings, event, publish, calls, client, delivery };
}

test('X text-only notifications have independent durable receipts and keep full text', async t => {
  const f = fixture(t); f.event.result.caption = '字'.repeat(9000); f.publish();
  assert.equal(await f.delivery().drain(f.client), true);
  assert.equal(f.calls.length, 6);
  for (const id of ['1','2']) {
    const messages = f.calls.filter(c => c.body.chat_id === id);
    assert.ok(messages.every(c => c.method === 'sendMessage' && c.body.text.length <= 4000));
    assert.equal(messages.map(c => c.body.text).join('').match(/字/g).length, 9000);
  }
  f.calls.length = 0; await f.delivery().drain(f.client);
  assert.equal(f.calls.length, 0);
});

test('X delivery rechecks whitelist, generation, joinedAt, and notification switches', async t => {
  const f = fixture(t); f.publish();
  f.settings.allowedIds = ['1']; f.settings.users['1'].xTargets.alice.notifications.post.enabled = false;
  await f.delivery().drain(f.client); assert.equal(f.calls.length, 0);
  f.settings.users['1'].xTargets.alice.notifications.post.enabled = true;
  f.settings.users['1'].xTargets.alice.generation = 'new-generation';
  await f.delivery().drain(f.client); assert.equal(f.calls.length, 0);
});

test('X notices only reach currently authorized subscribers', async t => {
  const f = fixture(t); f.settings.users['2'].xTargets = {};
  f.publish({ ...f.event, type: 'notice', text: '歷史回補完成' });
  await f.delivery().drain(f.client);
  assert.deepEqual(f.calls.map(c => c.body.chat_id), ['1']);
});

test('X manual downloads bypass preferences but require a matching user request', async t => {
  const f = fixture(t); f.settings.users['1'].xTargets = {}; f.settings.users['2'].xTargets = {};
  f.event.manual = true; f.event.userId = '1'; f.event.requestId = '1-10-0';
  f.settings.xRequests['1-10-0'] = { id: '1-10-0', type: 'manual', userId: '1', username: 'alice', url: f.event.result.url };
  f.publish(); await f.delivery().drain(f.client);
  assert.deepEqual(f.calls.map(c => c.body.chat_id), ['1']);
});
test('manual links keep delivering after an author changes their handle', async t => {
  const f=fixture(t);f.event.manual=true;f.event.userId='1';f.event.requestId='1-10-0';
  f.settings.xRequests['1-10-0']={id:'1-10-0',type:'manual',userId:'1',username:'alice',url:'https://x.com/alice/status/123'};
  f.event.result.url='https://x.com/renamed/status/123';f.publish();
  await f.delivery().drain(f.client);assert.equal(f.calls.length,1);
  assert.ok(f.calls[0].body.text.includes('renamed/status/123'));
});

test('X rate-limit rejection retries confirmed unsent text after cooldown', async t => {
  const f = fixture(t); f.event.recipients = f.event.recipients.slice(0,1); f.publish();
  let attempts = 0;
  f.client.call = async (method, body, options) => { options.beforeRequest?.(); if (++attempts === 1) throw Error('TELEGRAM_ERROR_429'); f.calls.push({method,body}); return {message_id:1}; };
  const delivery = f.delivery(); assert.equal(await delivery.drain(f.client), false);
  const receipt = Object.values(delivery.state.receipts)[0]; receipt.retryAt = 0;
  assert.equal(await delivery.drain(f.client), true); assert.equal(f.calls.length, 1);
});

test('X unknown send response becomes uncertain and never blindly resends original content', async t => {
  const f = fixture(t); f.event.recipients = f.event.recipients.slice(0,1); f.publish();
  let attempts = 0;
  f.client.call = async (method, body, options) => { options.beforeRequest?.(); f.calls.push({method,body}); if (++attempts === 1) throw Error('TELEGRAM_NETWORK_OR_RESPONSE_ERROR'); return {message_id:2}; };
  await f.delivery().drain(f.client); await f.delivery().drain(f.client);
  assert.equal(f.calls.filter(c => c.body.text.includes('hello')).length, 1);
  assert.ok(f.calls.some(c => c.body.text.includes('結果不明')));
});

test('X upload groups use shared uploader and preserve group acknowledgements', async t => {
  const f = fixture(t); f.event.recipients = f.event.recipients.slice(0,1);
  f.event.result.files = Array.from({length:11}, (_,i) => ({relativePath:`x/alice/media/${i}.jpg`,bytes:16,mediaType:1}));
  f.publish(); const delivery = f.delivery();
  delivery.upload = async (group, _result, userId) => ({method: group.length > 1 ? 'sendMediaGroup' : 'sendPhoto', body: {chat_id:userId,media:group}, files:[]});
  await delivery.drain(f.client);
  assert.deepEqual(f.calls.map(c => c.method), ['sendMediaGroup','sendPhoto']);
  await delivery.drain(f.client); assert.equal(f.calls.length, 2);
});

test('X invalid event is isolated without delivery and damaged delivery history fails closed', async t => {
  const f = fixture(t); f.publish({...f.event, username:'../escape'});
  const logs = [];
  const delivery = new XDelivery({ root: f.root, dir: f.dir, stateDir: f.stateDir, settings: () => f.settings, log: (e, d) => logs.push({ e, d }) });
  assert.equal(await delivery.drain(f.client), false);
  assert.equal(f.calls.length, 0);
  assert.ok(logs.some(entry => entry.e === 'X_EVENT_INVALID'));
  fs.mkdirSync(f.dir,{recursive:true}); fs.writeFileSync(path.join(f.dir,'x-delivery.json'), '{}');
  assert.throws(() => f.delivery(), /X_DELIVERY_HISTORY_INVALID/);
});

test('X restart with inflight receipt marks it uncertain without original replay', async t => {
  const f = fixture(t); f.event.recipients = f.event.recipients.slice(0,1); f.publish();
  const delivery = f.delivery();
  f.client.call = async (_method,_body,options) => { options.beforeRequest?.(); throw Error('TELEGRAM_STOPPING'); };
  await delivery.drain(f.client);
  const receipt = Object.values(delivery.state.receipts)[0]; receipt.inflight = {at: Date.now()}; receipt.retryAt = 0; delivery.persist();
  const restarted = f.delivery();
  f.client.call = async (method,body,options) => {options.beforeRequest?.(); f.calls.push({method,body}); return {message_id:1};};
  await restarted.drain(f.client);
  assert.ok(f.calls.every(c => !c.body.text.includes('hello')));
});

test('X preference timestamps suppress events older than subscription or re-enable time', async t => {
  const f = fixture(t); f.settings.users['1'].xTargets.alice.joinedAt = 201;
  f.settings.users['2'].xTargets.alice.notifications.post.since = 201;
  f.publish(); await f.delivery().drain(f.client); assert.equal(f.calls.length, 0);
});

test('X manual request cannot leak into another user chat or proceed after removal', async t => {
  const f = fixture(t); f.event.manual = true; f.event.userId = '1'; f.event.requestId = '1-10-0';
  f.settings.xRequests['1-10-0'] = { id:'1-10-0',type:'manual',userId:'2',username:'alice',url:f.event.result.url };
  f.publish(); await f.delivery().drain(f.client); assert.equal(f.calls.length, 0);
});

test('X delivery reports oversized and unavailable media without upload', async t => {
  const f = fixture(t); f.event.recipients = f.event.recipients.slice(0,1);
  f.event.result.files = [{relativePath:'x/alice/media/123.jpg',bytes:50_000_001,mediaType:1}];
  f.event.result.errors = [{reason:'X_MEDIA_UNAVAILABLE'}];
  f.publish(); await f.delivery().drain(f.client);
  assert.deepEqual(f.calls.map(c => c.method), ['sendMessage','sendMessage']);
  assert.ok(f.calls[1].body.text.includes('檔案過大')); assert.ok(f.calls[1].body.text.includes('未能下載'));
});

test('X media upload local failure reports archive retention', async t => {
  const f = fixture(t); f.event.recipients = f.event.recipients.slice(0,1);
  f.event.result.files = [{relativePath:'x/alice/media/123.jpg',bytes:16,mediaType:1}]; f.publish();
  const delivery = f.delivery(); delivery.upload = async () => {throw Error('X_FILE_INCOMPLETE');};
  await delivery.drain(f.client);
  assert.equal(f.calls.length, 2); assert.ok(f.calls[1].body.text.includes('X_FILE_INCOMPLETE'));
});

test('X rejected photo retries as document without changing receipt boundary', async t => {
  const f = fixture(t); f.event.recipients = f.event.recipients.slice(0,1);
  f.event.result.files = [{relativePath:'x/alice/media/123.jpg',bytes:16,mediaType:1}]; f.publish();
  const delivery = f.delivery(), types=[];
  delivery.upload = async (_group,_result,userId,documents) => {types.push(documents);return {method:documents?'sendDocument':'sendPhoto',body:{chat_id:userId},files:[]};};
  f.client.call = async (method,body,options) => {options.beforeRequest?.();f.calls.push({method,body});if(method==='sendPhoto')throw Error('TELEGRAM_ERROR_400');return {message_id:1};};
  assert.equal(await delivery.drain(f.client), true);
  assert.deepEqual(types,[false,true]); assert.deepEqual(f.calls.map(c=>c.method),['sendPhoto','sendDocument']);
});

test('X actual local JPEG upload uses validated X paths', async t => {
  const f = fixture(t); f.event.recipients = f.event.recipients.slice(0,1);
  const image = Buffer.alloc(16);image[0]=255;image[1]=216;image[2]=255;
  fs.mkdirSync(path.join(f.root,'x/alice/media'),{recursive:true});fs.writeFileSync(path.join(f.root,'x/alice/media/123_01.jpg'),image);
  f.event.result.files = [{relativePath:'x/alice/media/123_01.jpg',bytes:16,mediaType:1}];f.publish();
  await f.delivery().drain(f.client);
  assert.deepEqual(f.calls.map(c=>c.method),['sendPhoto']);
  assert.equal(f.calls[0].options.files[0].blob.size,16);
  assert.match(f.calls[0].body.caption, /hello/);
  await f.delivery().drain(f.client);
  assert.equal(f.calls.length, 1);
});

test('X retries a temporarily invisible archive file before sending any Telegram message', async t => {
  const f = fixture(t);
  f.event.recipients = f.event.recipients.slice(0, 1);
  const relativePath = 'x/alice/media/123_01.jpg';
  const filename = path.join(f.root, relativePath);
  const image = Buffer.alloc(16);
  image.set([255, 216, 255]);
  fs.mkdirSync(path.dirname(filename), { recursive: true });
  f.event.result.files = [{ relativePath, bytes: image.length, mediaType: 1 }];
  f.publish();

  const delivery = f.delivery();
  const upload = delivery.upload.bind(delivery);
  let failures = 0;
  delivery.upload = async (...args) => {
    try { return await upload(...args); }
    catch (error) {
      assert.equal(error.code, 'ENOENT');
      failures++;
      fs.writeFileSync(filename, image);
      throw error;
    }
  };

  assert.equal(await delivery.drain(f.client), true);
  assert.equal(failures, 1);
  assert.deepEqual(f.calls.map(call => call.method), ['sendPhoto']);
  assert.equal(f.calls[0].options.files[0].blob.size, image.length);
  await f.delivery().drain(f.client);
  assert.equal(f.calls.length, 1);
});

test('manual X link sends a photo with the post text once in its caption', async t => {
  const f=fixture(t);f.event.manual=true;f.event.userId='1';f.event.requestId='1-10-0';f.event.recipients=f.event.recipients.slice(0,1);
  f.settings.xRequests['1-10-0']={id:'1-10-0',type:'manual',userId:'1',username:'alice',url:f.event.result.url};
  const image=Buffer.alloc(16);image[0]=255;image[1]=216;image[2]=255;
  fs.mkdirSync(path.join(f.root,'x/alice/media'),{recursive:true});fs.writeFileSync(path.join(f.root,'x/alice/media/123_01.jpg'),image);
  f.event.result.files=[{relativePath:'x/alice/media/123_01.jpg',bytes:16,mediaType:1}];f.publish();
  await f.delivery().drain(f.client);
  assert.deepEqual(f.calls.map(c=>c.method),['sendPhoto']);
  assert.match(f.calls[0].body.caption,/hello/);assert.match(f.calls[0].body.caption,/https:\/\/x.com\/alice\/status\/123/);
});

test('manual albums carry one caption and keep long text without duplication', async t => {
  const f=fixture(t);f.event.manual=true;f.event.userId='1';f.event.requestId='1-10-0';f.event.recipients=f.event.recipients.slice(0,1);
  f.settings.xRequests['1-10-0']={id:'1-10-0',type:'manual',userId:'1',username:'alice',url:f.event.result.url};
  f.event.result.caption='字'.repeat(1500)+'😀';
  f.event.result.files=Array.from({length:11},(_,i)=>({relativePath:`x/alice/media/${i}.jpg`,bytes:16,mediaType:1}));f.publish();
  const delivery=f.delivery();delivery.upload=async(group,_result,userId)=>({method:group.length>1?'sendMediaGroup':'sendPhoto',body:group.length>1?{chat_id:userId,media:group.map(()=>({type:'photo',media:'attach://x',caption:'old'}))}:{chat_id:userId,caption:'old'},files:[]});
  await delivery.drain(f.client);
  assert.deepEqual(f.calls.map(c=>c.method),['sendMediaGroup','sendPhoto','sendMessage']);
  const caption=f.calls[0].body.media[0].caption,tail=f.calls[2].body.text;
  assert.ok(caption.length<=1024);assert.equal((caption+tail).match(/字/g).length,1500);
  assert.ok(caption.startsWith('@alice\n[X/twitter Post]\n123\n'));
  assert.ok(tail.endsWith(`😀\n${f.event.result.url}`));
  assert.ok(!f.calls[1].body.caption);assert.ok(!f.calls[0].body.media[1].caption);
  await delivery.drain(f.client);assert.equal(f.calls.length,3);
});

test('manual long caption resumes its remaining text after a confirmed rate limit without resending media', async t => {
  const f=fixture(t);f.event.manual=true;f.event.userId='1';f.event.requestId='1-10-0';f.event.recipients=f.event.recipients.slice(0,1);
  f.settings.xRequests['1-10-0']={id:'1-10-0',type:'manual',userId:'1',username:'alice',url:f.event.result.url};
  f.event.result.caption='字'.repeat(1500);f.event.result.files=[{relativePath:'x/alice/media/123_01.jpg',bytes:16,mediaType:1}];f.publish();
  let rejected=false;const send=async(method,body,options)=>{options.beforeRequest?.();if(method==='sendMessage'&&!rejected){rejected=true;throw Error('TELEGRAM_ERROR_429');}f.calls.push({method,body});return {message_id:f.calls.length};};
  f.client.call=send;const delivery=f.delivery();delivery.upload=async(_group,_result,id)=>({method:'sendPhoto',body:{chat_id:id},files:[]});
  assert.equal(await delivery.drain(f.client),false);
  const entry=Object.values(delivery.state.receipts)[0];assert.equal(entry.nextGroup,1);assert.equal(entry.captionMode,true);entry.retryAt=0;delivery.persist();
  const restarted=f.delivery();restarted.upload=async()=>assert.fail('already acknowledged media must not be resent');
  await restarted.drain(f.client);
  assert.deepEqual(f.calls.map(c=>c.method),['sendPhoto','sendMessage']);
  assert.equal((f.calls[0].body.caption+f.calls[1].body.text).match(/字/g).length,1500);
});

test('an old partially delivered manual job keeps its existing receipt order', async t => {
  const f=fixture(t);f.event.manual=true;f.event.userId='1';f.event.requestId='1-10-0';f.event.recipients=f.event.recipients.slice(0,1);
  f.settings.xRequests['1-10-0']={id:'1-10-0',type:'manual',userId:'1',username:'alice',url:f.event.result.url};
  f.event.result.files=[{relativePath:'x/alice/media/123_01.jpg',bytes:16,mediaType:1}];f.publish();
  const delivery=f.delivery(),key=createHash('sha256').update(`${f.event.id}:1`).digest('hex');
  delivery.state.receipts[key]={nextText:1,nextGroup:0,failures:0};delivery.persist();
  delivery.upload=async(_group,_result,id)=>({method:'sendPhoto',body:{chat_id:id,caption:'previous caption'},files:[]});
  await delivery.drain(f.client);
  assert.deepEqual(f.calls.map(c=>c.method),['sendPhoto']);assert.equal(delivery.state.receipts[key].captionMode,undefined);
});

test('manual link sends the full text when the local media cannot be uploaded', async t => {
  const f=fixture(t);f.event.manual=true;f.event.userId='1';f.event.requestId='1-10-0';f.event.recipients=f.event.recipients.slice(0,1);
  f.settings.xRequests['1-10-0']={id:'1-10-0',type:'manual',userId:'1',username:'alice',url:f.event.result.url};
  f.event.result.files=[{relativePath:'x/alice/media/123_01.jpg',bytes:16,mediaType:1}];f.publish();
  const delivery=f.delivery();delivery.upload=async()=>{throw Error('X_FILE_INCOMPLETE');};
  await delivery.drain(f.client);
  assert.deepEqual(f.calls.map(c=>c.method),['sendMessage','sendMessage']);assert.match(f.calls[0].body.text,/hello/);assert.match(f.calls[1].body.text,/X_FILE_INCOMPLETE/);
});

test('X delivery refuses missing required receipt history and isolates symlink events without delivery', async t => {
  const f = fixture(t);f.delivery();fs.unlinkSync(path.join(f.dir,'x-delivery.json'));
  assert.throws(()=>f.delivery(),/X_DELIVERY_HISTORY_MISSING/);
  fs.rmSync(path.join(f.dir,'x-delivery.json.required'));
  f.publish();const eventFile=path.join(f.stateDir,'x/events',fs.readdirSync(path.join(f.stateDir,'x/events'))[0]);
  const outside=path.join(f.root,'outside.json');fs.renameSync(eventFile,outside);fs.symlinkSync(outside,eventFile);
  assert.equal(await f.delivery().drain(f.client), false);
  assert.equal(f.calls.length, 0);
});

test('X text chunks preserve emoji surrogate pairs',()=>{
  const text='a'.repeat(3999)+'😀'+'b'.repeat(10);const chunks=textChunks(text);
  assert.equal(chunks.join(''),text);assert.ok(chunks.every(c=>c.length<=4000));assert.equal(chunks[1].startsWith('😀'),true);
});

test('X authorization is rechecked after Telegram rate waiting before the actual request',async t=>{
  const f=fixture(t);f.event.recipients=f.event.recipients.slice(0,1);f.publish();
  f.client.call=async(method,body,options)=>{f.settings.allowedIds=[];options.beforeRequest?.();f.calls.push({method,body});return{message_id:1};};
  await f.delivery().drain(f.client);assert.equal(f.calls.length,0);
});

test('manual X events upload from the new manual directory with existing receipts intact', async t => {
  const f=fixture(t);f.event.manual=true;f.event.userId='1';f.event.requestId='1-10-0';f.event.recipients=f.event.recipients.slice(0,1);
  f.settings.xRequests['1-10-0']={id:'1-10-0',type:'manual',userId:'1',username:'alice',url:f.event.result.url};
  const image=Buffer.from([255,216,255,...Array(13).fill(0)]);
  fs.mkdirSync(path.join(f.root,'x/manual/alice/media'),{recursive:true});fs.writeFileSync(path.join(f.root,'x/manual/alice/media/123_01.jpg'),image);
  f.event.result.files=[{relativePath:'x/manual/alice/media/123_01.jpg',bytes:16,mediaType:1}];f.publish();
  await f.delivery().drain(f.client);await f.delivery().drain(f.client);
  assert.deepEqual(f.calls.map(c=>c.method),['sendPhoto']);assert.match(f.calls[0].body.caption,/hello/);
});

test('automatic X events cannot read a manual directory or another account directory', async t => {
  for (const relativePath of ['x/manual/alice/media/123_01.jpg','x/manual/bob/media/123_01.jpg','x/bob/media/123_01.jpg']) {
    const f=fixture(t);f.event.result.files=[{relativePath,bytes:16,mediaType:1}];f.publish();
    assert.equal(await f.delivery().drain(f.client), false);
    assert.equal(f.calls.length, 0);
  }
});

test('oversized manual results report the manual archive location', async t => {
  const f=fixture(t);f.event.manual=true;f.event.userId='1';f.event.requestId='1-10-0';f.event.recipients=f.event.recipients.slice(0,1);
  f.settings.xRequests['1-10-0']={id:'1-10-0',type:'manual',userId:'1',username:'alice',url:f.event.result.url};
  f.event.result.files=[{relativePath:'x/manual/alice/media/123_01.jpg',bytes:50_000_001,mediaType:1}];f.publish();
  await f.delivery().drain(f.client);assert.ok(f.calls.some(c=>c.body.text?.includes('downloads/x/manual/alice/')));
});

test('monitored X albums include the post text only in the first media caption', async t => {
  const f=fixture(t);f.event.recipients=f.event.recipients.slice(0,1);
  f.event.result.files=Array.from({length:2},(_,i)=>({relativePath:`x/alice/media/${i}.jpg`,bytes:16,mediaType:1}));f.publish();
  const delivery=f.delivery();
  delivery.upload=async(group,_result,id)=>({method:'sendMediaGroup',body:{chat_id:id,media:group.map(()=>({type:'photo',media:'attach://x',caption:'old'}))},files:[]});
  await delivery.drain(f.client);
  assert.deepEqual(f.calls.map(c=>c.method),['sendMediaGroup']);
  assert.match(f.calls[0].body.media[0].caption,/hello/);
  assert.equal(f.calls[0].body.media[1].caption,undefined);
  await delivery.drain(f.client);assert.equal(f.calls.length,1);
});

for (const [kind, expected, publishedAt = 1792080000000] of [
  ['post', ['[X/twitter Post]', '123', '2026-10-16 01:00:00 JST', 'hello']],
  ['reply', ['[X/twitter Reply]', '123', '2026-10-16 01:00:00 JST', 'hello']],
  ['repost', ['[X/twitter Repost]', '123', 'Captured: 2026-10-16 02:00:00 JST', 'Original: 2026-10-16 01:00:00 JST', 'Author: @bob', 'hello']],
  ['repost', ['[X/twitter Repost]', '123', 'Captured: 2026-10-16 02:00:00 JST', 'Author: @bob', 'hello'], null],
]) {
  test(`X ${kind} notification formats its header and content (publishedAt=${publishedAt})`, async t => {
    const f = fixture(t);
    Object.assign(f.event, { kind, at: 1792083600000, publishedAt, quote: { author: 'bob', text: 'original' } });
    f.event.result.url = kind === 'repost' ? 'https://x.com/bob/status/123' : 'https://x.com/alice/status/123';
    f.publish();
    assert.equal(await f.delivery().drain(f.client), true);
    assert.deepEqual(f.calls[0].body.text.split('\n'), ['@alice', ...expected, f.event.result.url]);
  });
}

test('X quote notification distinguishes the quote from the original post', async t => {
  const f = fixture(t);
  Object.assign(f.event, {
    kind: 'quote', publishedAt: 1792080000000,
    quote: { author: 'bob', statusId: '456', publishedAt: 1792076400000, text: 'original' },
  });
  f.event.result.url = 'https://x.com/alice/status/123';
  f.publish();
  assert.equal(await f.delivery().drain(f.client), true);
  assert.deepEqual(f.calls[0].body.text.split('\n'), [
    '@alice', '[X/twitter Quote]', '123', '2026-10-16 01:00:00 JST', 'hello', f.event.result.url,
    '────────────', 'Quote', '@bob', '[X/twitter Post]', '456', '2026-10-16 00:00:00 JST',
    'original', 'https://x.com/bob/status/456',
  ]);
});

test('manual X quote uses the standard quote format', async t => {
  const f = fixture(t);
  Object.assign(f.event, {
    manual: true, userId: '1', requestId: '1-10-0', recipients: f.event.recipients.slice(0, 1),
    kind: 'quote', publishedAt: 1792080000000,
    quote: { author: 'bob', statusId: '456', publishedAt: 1792076400000, text: 'original' },
  });
  f.settings.xRequests['1-10-0'] = { id: '1-10-0', type: 'manual', userId: '1', username: 'alice', url: f.event.result.url };
  f.publish();
  assert.equal(await f.delivery().drain(f.client), true);
  assert.deepEqual(f.calls[0].body.text.split('\n'), [
    '@alice', '[X/twitter Quote]', '123', '2026-10-16 01:00:00 JST', 'hello', f.event.result.url,
    '────────────', 'Quote', '@bob', '[X/twitter Post]', '456', '2026-10-16 00:00:00 JST',
    'original', 'https://x.com/bob/status/456',
  ]);
});

test('X quote notifications preserve original text in older queued events', async t => {
  const f = fixture(t);
  Object.assign(f.event, { kind: 'quote', quote: { author: 'bob', text: 'original' } });
  f.publish();
  assert.equal(await f.delivery().drain(f.client), true);
  assert.match(f.calls[0].body.text, /Quote\n@bob\n\[X\/twitter Post\]\noriginal$/);
});

test('X drain isolates corrupt event files while delivering healthy posts', async t => {
  const f = fixture(t);
  f.event.recipients = f.event.recipients.slice(0, 1);
  // Corrupt JSON file + invalid event schema alongside one valid post
  fs.writeFileSync(path.join(f.stateDir, 'x/events', 'a'.repeat(64) + '.json'), '{corrupt');
  f.publish({ ...f.event, id: 'bad-event', username: '../escape' });
  f.publish({ ...f.event, id: 'good-event' });
  const logs = [];
  const delivery = new XDelivery({ root: f.root, dir: f.dir, stateDir: f.stateDir, settings: () => f.settings, log: (e, d) => logs.push({ e, d }) });
  assert.equal(await delivery.drain(f.client), false);
  assert.equal(f.calls.length, 1);
  assert.match(f.calls[0].body.text, /hello/);
  assert.equal(logs.filter(l => l.e === 'X_EVENT_INVALID').length, 2);
});

test('X backed-off items do not consume drain limit quota and starve newer posts', async t => {
  const f = fixture(t);
  f.event.recipients = f.event.recipients.slice(0, 1);
  const delivery = f.delivery();
  // Create 5 older backed-off events and 2 ready newer events, drain with limit=2
  for (let i = 1; i <= 5; i++) {
    const id = `backed-off-${i}`;
    f.publish({ ...f.event, id, at: 100 + i, statusId: String(100 + i), result: { ...f.event.result, contentId: String(100 + i), url: `https://x.com/alice/status/${100 + i}`, caption: `old-${i}` } });
    const key = createHash('sha256').update(`${id}:1`).digest('hex');
    delivery.state.receipts[key] = { nextText: 0, nextGroup: 0, failures: 1, retryAt: Date.now() + 60000 };
  }
  delivery.persist();
  for (let i = 1; i <= 2; i++) {
    const id = `ready-${i}`;
    f.publish({ ...f.event, id, at: 500 + i, statusId: String(500 + i), result: { ...f.event.result, contentId: String(500 + i), url: `https://x.com/alice/status/${500 + i}`, caption: `ready-${i}` } });
  }
  assert.equal(await delivery.drain(f.client, { limit: 2 }), false);
  assert.equal(f.calls.length, 2);
  assert.ok(f.calls.some(c => c.body.text.includes('ready-1')));
  assert.ok(f.calls.some(c => c.body.text.includes('ready-2')));
});

test('X upload does not leak Instagram manualCaption when captionMode is false', async t => {
  const f = fixture(t);
  f.event.recipients = f.event.recipients.slice(0, 1);
  const image = Buffer.alloc(16);
  image.set([255, 216, 255]);
  fs.mkdirSync(path.join(f.root, 'x/alice/media'), { recursive: true });
  fs.writeFileSync(path.join(f.root, 'x/alice/media/123_01.jpg'), image);
  f.event.result.files = [{ relativePath: 'x/alice/media/123_01.jpg', bytes: 16, mediaType: 1 }];
  f.publish();
  const delivery = f.delivery();
  const key = createHash('sha256').update(`${f.event.id}:1`).digest('hex');
  delivery.state.receipts[key] = { nextText: 1, nextGroup: 0, failures: 0, captionMode: false };
  delivery.persist();
  await delivery.drain(f.client);
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0].method, 'sendPhoto');
  assert.equal(f.calls[0].body.caption, undefined);
});

test('X retries broker preparation failure after receipt rename without uncertain quarantine', async t => {
  const f = fixture(t);
  f.event.recipients.length = 1;
  f.publish();
  const d = f.delivery(), sync = fs.fsyncSync;
  let injected = false;
  t.mock.method(fs, 'fsyncSync', fd => {
    if (!injected && fs.fstatSync(fd).isDirectory() &&
        Object.values(JSON.parse(fs.readFileSync(d.file)).receipts)[0]?.inflight) {
      injected = true;
      throw Error('SYNC_FAILED');
    }
    sync(fd);
  });
  await d.drain({ async call(method, body, opts) {
    try { opts.beforeRequest(); }
    catch { throw Error('TELEGRAM_BROKER_REQUEST_INVALID'); }
    return f.client.call(method, body);
  } });
  assert.ok(injected);
  assert.equal(f.calls.length, 0);
  const resumed = f.delivery(), [entry] = Object.values(resumed.state.receipts);
  assert.ok(!entry.uncertain && entry.retryAt > 0);
  entry.retryAt = 0;
  await resumed.drain(f.client);
  assert.equal(f.calls.length, 1);
});
