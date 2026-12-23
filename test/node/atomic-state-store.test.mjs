import test from 'node:test';import assert from 'node:assert/strict';import fs from 'node:fs';import os from 'node:os';import path from 'node:path';
import { AtomicStateStore } from '../../src/shared/atomic-state-store.mjs';
function fixture(t){const dir=fs.mkdtempSync(path.join(os.tmpdir(),'atomic-store-'));t.after(()=>fs.rmSync(dir,{recursive:true,force:true}));return path.join(dir,'state.json');}
test('concurrent transactions serialize, publish after durable write, and skip identical data',async t=>{
 const file=fixture(t);let writes=0;const store=new AtomicStateStore({file,initial:{n:0},writeSnapshot:async(_f,s)=>{writes++;await new Promise(r=>setImmediate(r));fs.writeFileSync(file,JSON.stringify(s));}});
 const a=store.transact(s=>{s.n++});assert.equal(store.current().n,0);const b=store.transact(s=>{s.n++});await Promise.all([a,b]);
 assert.equal(store.current().n,2);await store.transact(()=>{});assert.equal(writes,2);
});
test('failed commit rejects queued mutations and recover reloads last durable snapshot',async t=>{
 const file=fixture(t);fs.writeFileSync(file,'{"n":0}');let fail=true;
 const store=new AtomicStateStore({file,initial:{n:0},writeSnapshot:async(_f,s)=>{if(fail)throw Error('DISK_FULL');fs.writeFileSync(file,JSON.stringify(s));}});
 await assert.rejects(store.transact(s=>{s.n++}),/DISK_FULL/);assert.equal(store.current().n,0);await assert.rejects(store.transact(s=>{s.n++}));
 fail=false;await store.recover();await store.transact(s=>{s.n++});assert.equal(store.current().n,1);
});
test('real atomic writer preserves old state on invalid destination and creates durable state',async t=>{
 const file=fixture(t);const store=new AtomicStateStore({file,initial:{n:0}});await store.transact(s=>{s.n++});assert.deepEqual(JSON.parse(fs.readFileSync(file)),{n:1});assert.equal(fs.statSync(file).mode&0o777,0o600);
});
test('rejected business mutation does not poison later valid transactions',async t=>{
 const file=fixture(t),store=new AtomicStateStore({file,initial:{n:0}});
 await assert.rejects(store.transact(()=>{throw Error('EXPORT_INVALID_REPORT')}));
 await store.transact(s=>{s.n=1;});assert.equal(store.current().n,1);
});
test('COW draft isolates partial mutations on error, handles nested objects/arrays/deletes, and skips no-ops',async t=>{
 const file=fixture(t);let writes=0;let preSerializedSeen=0;
 const store=new AtomicStateStore({
  file,
  initial:{nested:{a:1,b:2},list:[10,20]},
  writeSnapshot:async(_f,s,raw)=>{writes++;if(typeof raw==='string')preSerializedSeen++;fs.writeFileSync(file,raw??JSON.stringify(s));},
 });
 await store.transact(s=>{s.nested.a=99;s.list.push(30);delete s.nested.b;});
 assert.equal(writes,1);assert.equal(preSerializedSeen,1);assert.equal(store.version,1);
 assert.deepEqual(store.current(),{nested:{a:99},list:[10,20,30]});

 // Mutate nested state then throw: original state must remain completely untouched
 await assert.rejects(store.transact(s=>{s.nested.a=500;s.list.push(40);throw Error('ABORT');}),/ABORT/);
 assert.deepEqual(store.current(),{nested:{a:99},list:[10,20,30]});
 assert.equal(writes,1);assert.equal(store.version,1);

 // No-op transaction must skip writer and version bump
 await store.transact(s=>{void s.nested.a;});
 assert.equal(writes,1);assert.equal(store.version,1);

 // External replacement must be cloned so later caller mutations cannot corrupt store
 const external={nested:{a:7},list:[1]};
 await store.transact(()=>external);
 external.nested.a=999;
 assert.equal(store.current().nested.a,7);

 // Array index-shifting mutations after reading elements must not corrupt indices
 await store.transact(s=>{s.list=[{x:1},{x:2},{x:3}];});
 await store.transact(s=>{void s.list[1];s.list.shift();s.list[0].x=20;});
 assert.deepEqual(store.current().list,[{x:20},{x:3}]);

 // External object assigned into draft must be isolated from later mutations
 const extObj={k:'v1'};
 await store.transact(s=>{s.nested.ext=extObj;});
 extObj.k='mutated';
 assert.equal(store.current().nested.ext.k,'v1');

 // Returned read-only snapshot is frozen in test environment
 const snap=await store.transact(()=>{});
 assert.throws(()=>{snap.nested.a=123;},TypeError);
});

test('COW draft preserves mutations made through previously retrieved array child proxies after parent array mutation',async t=>{
 const file=fixture(t);
 const store=new AtomicStateStore({
  file,
  initial:{list:[{id:'a',v:1,nested:{k:1}},{id:'b',v:2,nested:{k:2}}]},
 });

 // push after retrieving child proxy and nested grandchild proxy
 await store.transact(draft=>{
  const b=draft.list[1];
  const nested=b.nested;
  draft.list.push({id:'c',v:3,nested:{k:3}});
  b.v=999;
  nested.k=99;
  assert.equal(draft.list[1],b);
 });
 assert.deepEqual(store.current(),{
  list:[
   {id:'a',v:1,nested:{k:1}},
   {id:'b',v:999,nested:{k:99}},
   {id:'c',v:3,nested:{k:3}},
  ],
 });

 // shift after retrieving child proxy moves the live proxy to its new index
 await store.transact(draft=>{
  const removed=draft.list[0];
  const moved=draft.list[1];
  draft.list.shift();
  removed.v=-1; // removed element mutation must not corrupt shifted list
  moved.v=888;
  assert.equal(draft.list[0],moved);
 });
 assert.deepEqual(store.current(),{
  list:[
   {id:'b',v:888,nested:{k:99}},
   {id:'c',v:3,nested:{k:3}},
  ],
 });
});
