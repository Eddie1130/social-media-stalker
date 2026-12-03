import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { simpleXHistory } from '../../src/x/x-status.mjs';
import { describeUser } from '../../src/telegram/telegram-control.mjs';
import { atomic } from '../../src/shared/error-monitor.mjs';

const now = Date.parse('2026-11-13T10:00:00Z');
const archiveJob = () => ({ username: 'alice', status: 'complete', phase: 'archive',
  archiveStartedAt: now - 600000, archiveStartedDone: 0, progressUpdatedAt: now,
  archive: { unit: 'post', done: 50, total: 100, failed: 0 } });

const job = extra => ({ username: 'alice', status: 'working', phase: 'search', posts: 120, start: '2020-01-01', end: '2026-11-14',
  progressUpdatedAt: now, progress: { completedWindows: 4, totalWindows: 10, remainingWindows: 6, partialWindows: 0, failedWindows: 0,
    currentPass: 'search_replies', windowStart: '2023-01-01', windowEnd: '2023-01-08' }, ...extra });

test('archive ETA stays fixed between progress updates and changes with new progress', () => {
  const record = archiveJob();
  assert.match(simpleXHistory(record, now), /2026\/11\/13\s18:10:00/);
  assert.equal(simpleXHistory(record, now + 60000), simpleXHistory(record, now));
  const advanced = { ...record, progressUpdatedAt: now + 60000, archive: { ...record.archive, done: 75 } };
  assert.match(simpleXHistory(advanced, now + 60000), /2026\/11\/13\s18:04:40/);
});

test('archive ETA becomes unavailable for stale progress or an elapsed prediction', () => {
  const record = archiveJob();
  assert.match(simpleXHistory(record, now + 300001), /狀態未更新/);
  assert.match(simpleXHistory(record, now + 300001), /預計完成：暫時無法估算/);
  const nearlyDone = { ...record, archive: { ...record.archive, done: 99 } };
  assert.match(simpleXHistory(nearlyDone, now), /預計完成：約/);
  assert.match(simpleXHistory(nearlyDone, now + 10000), /預計完成：暫時無法估算/);
});

test('phase descriptions cover resolve, timelines, exports, indexes and required start dates', () => {
  const phases = { resolve: '解析帳號', timeline_posts: '近期貼文與回覆', timeline_media: '近期媒體', export: '匯出貼文資料',
    importing: '匯入共用封存', archive: '下載／檢查', rendering: '產生 Markdown', finished: '流程已結束', queued: '等待前方', needs_start: '無法取得帳號建立日期' };
  for (const [phase, label] of Object.entries(phases)) {
    assert.ok(simpleXHistory(job({ phase, status: phase === 'needs_start' ? 'needs_start' : 'working' }), now).includes(label), phase);
  }
});

test('formatter exposes only allowlisted presentation fields and handles corrupt input safely', () => {
  const text = simpleXHistory(job({ username: '../BOB_SECRET', reason: 'https://token.invalid/SECRET', phase: 'COOKIE_SECRET',
    password: 'PASSWORD_SECRET', progress: { completedWindows: 1, totalWindows: 1, currentPass: 'PASS_SECRET' } }), now);
  assert.doesNotMatch(text, /BOB_SECRET|SECRET|PASSWORD|COOKIE|PASS_SECRET/);
  assert.match(text, /處理中：@unknown/);

  const corrupt = [null, {}, [], { toString: null }, { toString: [] }, ['constructor']];
  for (const value of corrupt) for (const key of ['status', 'phase', 'reason', 'username', 'id']) {
    const record = job({ status: 'retry', [key]: value });
    assert.doesNotThrow(() => simpleXHistory(record, now), key);
  }
  for (const value of [null, [], {}, 'bad']) assert.doesNotThrow(() => simpleXHistory(value, now));
  for (const name of ['constructor', '__proto__', 'toString', 'hasOwnProperty']) {
    const out = simpleXHistory(job({ status: name, phase: name }), now);
    assert.match(out, /工作進度待更新/);
    assert.doesNotMatch(out, /function|native code|\[object Object\]/);
  }
});

test('actual running and archival jobs appear before retries and the queue', t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'x-status-order-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const names = ['alice', 'bob', 'carol', 'dave', 'erin'];
  const settings = { users: { '100': { daily: false, targets: {}, xTargets: Object.fromEntries(names.map(name => [name, {}])) } } };
  atomic(path.join(dir, 'x/health.json'), { at: Date.now(), historyJobs: [
    job({ id: 'running', username: 'alice', status: 'working', phase: 'resolve', requestedAt: now - 100000 }),
    job({ id: 'retry1', username: 'bob', status: 'retry', requestedAt: now + 2000 }),
    job({ id: 'retry2', username: 'carol', status: 'retry', requestedAt: now + 1000 }),
    job({ id: 'archival', username: 'dave', status: 'complete', phase: 'archive', fetchDone: true, requestedAt: now - 200000 }),
    job({ id: 'queued', username: 'erin', status: 'queued', phase: 'queued', requestedAt: now + 3000 }),
  ] });
  const text = describeUser(settings, '100', dir);
  assert.match(text, /進度：解析帳號與建立日期/);
  assert.match(text, /進度：下載／檢查本機媒體/);
  assert.ok(text.indexOf('處理中：@alice') < text.indexOf('處理中：@bob'));
  assert.ok(text.indexOf('處理中：@dave') < text.indexOf('處理中：@bob'));
  assert.ok(text.indexOf('處理中：@bob') < text.indexOf('排隊：@erin'));
});

test('corrupt report identity and ordering values cannot break the status command', t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'x-status-corrupt-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const settings = { users: { '100': { daily: false, targets: {}, xTargets: { alice: {} } } } };
  const invalid = { toString: null, valueOf: null };
  atomic(path.join(dir, 'x/health.json'), { at: Date.now(), historyJobs: [
    { username: 'alice', id: invalid, start: invalid, end: invalid, status: invalid, phase: invalid, reason: invalid, at: now, requestedAt: invalid },
    { username: 'alice', id: 'second', status: 'working', requestedAt: invalid, at: now },
  ] });
  assert.doesNotThrow(() => describeUser(settings, '100', dir));
});

test('shared active jobs are visible only for subscribed targets and detailed reports prioritize current work', t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'x-status-test-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const settings = { users: { '100': { daily: false, targets: {}, xTargets: { alice: {} } }, '200': { daily: false, targets: {}, xTargets: { bob: {} } } },
    xRequests: { '100-1-0': { id: '100-1-0', type: 'history', username: 'alice', userId: '100', at: now - 10000 },
      '200-2-0': { id: '200-2-0', type: 'history', username: 'bob', userId: '200', at: now } } };
  atomic(path.join(dir, 'x/jobs/100-1-0.json'), job({ id: 'same-job', username: 'alice', at: now - 10000, posts: 1, phase: 'resolve' }));
  atomic(path.join(dir, 'x/health.json'), { at: Date.now(), targets: [{ username: 'alice', saved: 2 }], pool: { active: 1, locked: 0 },
    historyJobs: [job({ id: 'same-job', username: 'alice', at: now }), job({ username: 'bob', reason: 'BOB_PRIVATE_ERROR' })] });
  const text = describeUser(settings, '100', dir);
  assert.match(text, /處理中：@alice/);
  assert.match(text, /進度：回覆補抓/);
  assert.doesNotMatch(text, /貼文資料|分輪|完成視窗/);
  assert.equal(text.match(/處理中：@alice/g).length, 1);
  assert.doesNotMatch(text, /bob|BOB_PRIVATE_ERROR/);
  assert.ok(text.length <= 3400);
});

test('platform sections hide completed backfills and their pool, but keep active archival work',t=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'status-sections-'));t.after(()=>fs.rmSync(dir,{recursive:true,force:true}));
  const settings={users:{100:{daily:true,targets:{},xTargets:{alice:{}}}}};
  const health={at:Date.now(),pool:{active:3,locked:1},historyJobs:[job({username:'alice',status:'complete',phase:'finished',reported:true})]};
  atomic(path.join(dir,'x/health.json'),health);
  let text=describeUser(settings,'100',dir);
  assert.match(text,/Instagram/);assert.match(text,/𝕏 X/);assert.match(text,/查詢時間/);
  assert.doesNotMatch(text,/歷史回補 @|回補帳號池/);
  health.historyJobs.push(job({username:'alice',id:'active',status:'retry',phase:'waiting'}));
  atomic(path.join(dir,'x/health.json'),health);text=describeUser(settings,'100',dir);
  assert.doesNotMatch(text,/回補帳號池/);
  assert.equal(text.match(/處理中：@alice/g).length,1);
  health.historyJobs=[job({username:'alice',status:'partial',phase:'archive',reported:false})];
  atomic(path.join(dir,'x/health.json'),health);
  assert.match(describeUser(settings,'100',dir),/處理中：@alice/);
});
