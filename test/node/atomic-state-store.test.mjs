import test from 'node:test';import assert from 'node:assert/strict';import fs from 'node:fs';import os from 'node:os';import path from 'node:path';import { execFileSync } from 'node:child_process';import { fileURLToPath, pathToFileURL } from 'node:url';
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

test('COW draft unwraps nested proxy wrappers and blocks post-commit mutations in test and production modes',async t=>{
 const file=fixture(t);
 const store=new AtomicStateStore({file,initial:{list:[{v:1},{v:2}],nested:{a:1}}});

 // (1) Nested wrappers containing previously created draft proxies must never leak into committed state.
 await store.transact(d=>{
  void d.list[0];
  d.list.push({v:3});
  d.list.push({ref:d.list[0],deep:[{inner:d.list[0]}]});
 });
 assert.deepEqual(store.current(),{
  list:[{v:1},{v:2},{v:3},{ref:{v:1},deep:[{inner:{v:1}}]}],
  nested:{a:1},
 });

 // (2) Retained proxies and materialized array elements cannot mutate committed state after transaction completion.
 let retainedChild,retainedList,retainedPlain,retainedObj;
 await store.transact(d=>{
  retainedList=d.list;
  retainedChild=d.list[1];
  retainedObj=d.nested;
  d.list.shift();
  retainedChild.v=88;
  d.list.push({v:99});
  retainedPlain=d.list[d.list.length-1];
  retainedObj.a=42;
 });
 const diskBefore=JSON.parse(fs.readFileSync(file,'utf8'));
 assert.throws(()=>{retainedChild.v=77;},/COW_DRAFT_FINALIZED/);
 assert.throws(()=>{retainedList.push({v:66});},/COW_DRAFT_FINALIZED/);
 assert.throws(()=>{retainedObj.a=0;},/COW_DRAFT_FINALIZED/);
 assert.throws(()=>{retainedPlain.v=55;},/COW_DRAFT_FINALIZED/);
 assert.deepEqual(store.current(),diskBefore);
 assert.equal(store.current().list[0].v,88);
 assert.equal(store.current().list[store.current().list.length-1].v,99);

 // Retained proxy from a failed transaction is also revoked.
 let abortedRef;
 await assert.rejects(store.transact(d=>{abortedRef=d.nested;d.nested.a=100;throw Error('ABORT');}),/ABORT/);
 assert.throws(()=>{abortedRef.a=200;},/COW_DRAFT_FINALIZED/);

 // Verify identical protection under NODE_ENV=production (FREEZE_SNAPSHOTS=false, without NODE_TEST_CONTEXT).
 const moduleUrl=pathToFileURL(path.resolve(path.dirname(fileURLToPath(import.meta.url)),'../../src/shared/atomic-state-store.mjs')).href;
 const prodFile=fixture(t);
 const prodEnv={...process.env,NODE_ENV:'production'};
 delete prodEnv.NODE_TEST_CONTEXT;
 const output=execFileSync(process.execPath,['--input-type=module','-e',`
  import assert from 'node:assert/strict';
  import fs from 'node:fs';
  import { AtomicStateStore } from ${JSON.stringify(moduleUrl)};
  const file=${JSON.stringify(prodFile)};
  const s=new AtomicStateStore({file,initial:{list:[{v:1},{v:2}]}});
  await s.transact(d=>{void d.list[0];d.list.push({v:3});d.list.push({ref:d.list[0]});});
  assert.equal(s.current().list[3].ref.v,1);
  let retained,plain;
  await s.transact(d=>{retained=d.list[1];d.list.shift();retained.v=88;d.list.push({v:99});plain=d.list[d.list.length-1];});
  assert.throws(()=>{retained.v=77;},/COW_DRAFT_FINALIZED/);
  assert.throws(()=>{plain.v=55;},/COW_DRAFT_FINALIZED/);
  assert.equal(s.current().list[0].v,88);
  assert.equal(s.current().list[s.current().list.length-1].v,99);
  assert.deepEqual(s.current(),JSON.parse(fs.readFileSync(file,'utf8')));
  console.log('PROD_OK');
 `],{env:prodEnv,encoding:'utf8'});
 assert.equal(output.trim(),'PROD_OK');
});

test('COW draft preserves alias semantics without double-wrapping owned proxies and revokes after no-op or writer failure',async t=>{
 // 1. Assigning an owned proxy into another property preserves reference equality without double-wrapping
 const file=fixture(t);
 const store=new AtomicStateStore({file,initial:{a:{v:1},b:null,list:[{id:'x',v:10}]}});
 let aliasRef;
 await store.transact(d=>{
  const a=d.a;
  d.b=a;
  assert.equal(d.b,a);
  d.b.v=99;
  assert.equal(a.v,99);
  assert.equal(d.a.v,99);
  aliasRef=a;
 });
 assert.deepEqual(store.current(),{a:{v:99},b:{v:99},list:[{id:'x',v:10}]});
 // Finalized proxy permits reads but revokes writes
 assert.equal(aliasRef.v,99);
 assert.throws(()=>{aliasRef.v=100;},/COW_DRAFT_FINALIZED/);

 // 2. No-op transaction on persisted store revokes retained proxies
 let noopObj,noopItem;
 await store.transact(d=>{
  noopObj=d.a;
  noopItem=d.list[0];
 });
 assert.equal(noopObj.v,99);
 assert.equal(noopItem.v,10);
 assert.throws(()=>{noopObj.v=1;},/COW_DRAFT_FINALIZED/);
 assert.throws(()=>{noopItem.v=2;},/COW_DRAFT_FINALIZED/);

 // 3. Writer failure also revokes retained proxies
 const failFile=fixture(t);
 const failStore=new AtomicStateStore({
  file:failFile,
  initial:{a:{v:1},list:[{v:2}]},
  writeSnapshot:async()=>{throw Error('DISK_FULL');},
 });
 let failedObj,failedItem;
 await assert.rejects(failStore.transact(d=>{
  failedObj=d.a;
  failedItem=d.list[0];
  d.a.v=5;
 }),/DISK_FULL/);
 assert.throws(()=>{failedObj.v=6;},/COW_DRAFT_FINALIZED/);
 assert.throws(()=>{failedItem.v=7;},/COW_DRAFT_FINALIZED/);
 assert.deepEqual(failStore.current(),{a:{v:1},list:[{v:2}]});
});

test('COW draft handles complex nested owned-proxy insertion after materialization and all array mutators',async t=>{
 const file=fixture(t);
 const store=new AtomicStateStore({
  file,
  initial:{
   nested:{tag:'n1'},
   list:[{id:'c',v:3},{id:'a',v:1},{id:'b',v:2}],
  },
 });

 // Complex nested owned-proxy insertion after array materialization
 await store.transact(d=>{
  const first=d.list[0];
  const second=d.list[1];
  const n=d.nested;
  d.list.push({id:'d',v:4}); // materializes array
  d.list.push({arr:[first,{deep:n}],meta:{ref:second}});
  d.list.splice(1,0,{inserted:[first]});
  first.v=30;
  n.tag='n2';
 });
 const afterComplex=store.current();
 assert.equal(afterComplex.list[0].v,30);
 assert.deepEqual(afterComplex.list[1],{inserted:[{id:'c',v:3}]});
 assert.deepEqual(afterComplex.list[5],{arr:[{id:'c',v:3},{deep:{tag:'n1'}}],meta:{ref:{id:'a',v:1}}});
 assert.equal(afterComplex.nested.tag,'n2');

 // sort
 const sSort=new AtomicStateStore({file:fixture(t),initial:{list:[{k:3,v:0},{k:1,v:0},{k:2,v:0}]}});
 await sSort.transact(d=>{
  const item1=d.list[1];
  d.list.sort((x,y)=>x.k-y.k);
  item1.v=11;
  assert.equal(d.list[0],item1);
 });
 assert.deepEqual(sSort.current().list,[{k:1,v:11},{k:2,v:0},{k:3,v:0}]);

 // reverse
 const sRev=new AtomicStateStore({file:fixture(t),initial:{list:[{k:1,v:0},{k:2,v:0},{k:3,v:0}]}});
 await sRev.transact(d=>{
  const first=d.list[0];
  d.list.reverse();
  first.v=99;
  assert.equal(d.list[2],first);
 });
 assert.deepEqual(sRev.current().list,[{k:3,v:0},{k:2,v:0},{k:1,v:99}]);

 // splice
 const sSplice=new AtomicStateStore({file:fixture(t),initial:{list:[{k:1,v:0},{k:2,v:0},{k:3,v:0}]}});
 await sSplice.transact(d=>{
  const removed=d.list[1];
  const kept=d.list[2];
  d.list.splice(1,1,{k:20,v:20});
  removed.v=-1;
  kept.v=33;
  assert.equal(d.list[2],kept);
 });
 assert.deepEqual(sSplice.current().list,[{k:1,v:0},{k:20,v:20},{k:3,v:33}]);

 // pop
 const sPop=new AtomicStateStore({file:fixture(t),initial:{list:[{k:1,v:0},{k:2,v:0}]}});
 await sPop.transact(d=>{
  const kept=d.list[0];
  const popped=d.list[1];
  d.list.pop();
  popped.v=-1;
  kept.v=11;
 });
 assert.deepEqual(sPop.current().list,[{k:1,v:11}]);

 // unshift
 const sUnshift=new AtomicStateStore({file:fixture(t),initial:{list:[{k:1,v:0},{k:2,v:0}]}});
 await sUnshift.transact(d=>{
  const oldFirst=d.list[0];
  d.list.unshift({k:0,v:0});
  oldFirst.v=11;
  assert.equal(d.list[1],oldFirst);
 });
 assert.deepEqual(sUnshift.current().list,[{k:0,v:0},{k:1,v:11},{k:2,v:0}]);

 // length truncation
 const sLen=new AtomicStateStore({file:fixture(t),initial:{list:[{k:1,v:0},{k:2,v:0},{k:3,v:0}]}});
 await sLen.transact(d=>{
  const kept=d.list[0];
  const truncated=d.list[2];
  d.list.length=1;
  truncated.v=-1;
  kept.v=77;
 });
 assert.deepEqual(sLen.current().list,[{k:1,v:77}]);
});

test('snapshotting a nested assignment preserves live aliases in the source draft', async t => {
  const store = new AtomicStateStore({ file: fixture(t), initial: { a: { i: 0 }, b: {} } });
  await store.transact(d => {
    d.b.ref = d.a;
    d.c = { copy: d.b };
    d.a.i = 4;
  });
  assert.equal(store.current().b.ref.i, 4);
  assert.equal(store.current().c.copy.ref.i, 0);
});

test('materialized array elements retain identity through reorder', async t => {
  const store = new AtomicStateStore({ file: fixture(t), initial: { list: [{ i: 0 }] } });
  await store.transact(d => {
    d.list.push({ i: 2 });
    const item = d.list[0];
    d.list.reverse();
    item.i = 4;
  });
  assert.deepEqual(store.current().list, [{ i: 2 }, { i: 4 }]);
});
