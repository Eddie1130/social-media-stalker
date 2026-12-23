#!/usr/bin/env node
/**
 * Reproducible offline benchmark harness for Epic #24 (Ticket T01 / #28).
 * Spawns isolated child processes per run and reports the median of N runs.
 */
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { monitorEventLoopDelay, performance } from 'node:perf_hooks';
import { AtomicStateStore } from '../src/shared/atomic-state-store.mjs';
import { atomic } from '../src/shared/error-monitor.mjs';
import { XPendingIndex, selectPendingLegacy } from '../src/x/x-pending-index.mjs';
import { syncDirectory } from '../src/x/x-pending-store.mjs';
import { PersonalDelivery } from '../src/telegram/telegram-delivery.mjs';
import { ingestPersonalEvents } from '../src/telegram/telegram-delivery-worker.mjs';

const __filename = fileURLToPath(import.meta.url);
const ACCOUNTS = ['alice', 'bob', 'carol', 'dave', 'erin', 'frank', 'grace', 'heidi', 'ivan', 'judy'];

function parseArgs(argv) {
  const opts = {
    suite: 'all',
    runs: 3,
    sizes: [100, 1000, 10000, 50000],
    rounds: 200,
    out: '',
    json: false,
    worker: '',
    size: 0,
    mode: '',
  };
  for (const arg of argv) {
    if (arg === '--json') opts.json = true;
    else if (arg.startsWith('--suite=')) opts.suite = arg.slice(8);
    else if (arg.startsWith('--runs=')) opts.runs = Math.max(1, Number(arg.slice(7)) || 3);
    else if (arg.startsWith('--sizes=')) opts.sizes = arg.slice(8).split(',').map(Number).filter(n => n > 0);
    else if (arg.startsWith('--rounds=')) opts.rounds = Math.max(1, Number(arg.slice(9)) || 200);
    else if (arg.startsWith('--out=')) opts.out = arg.slice(6);
    else if (arg.startsWith('--worker=')) opts.worker = arg.slice(9);
    else if (arg.startsWith('--size=')) opts.size = Number(arg.slice(7)) || 0;
    else if (arg.startsWith('--mode=')) opts.mode = arg.slice(7);
  }
  return opts;
}

function makeRng(seed = 20261222) {
  let x = seed >>> 0;
  return () => {
    x ^= x << 13;
    x ^= x >>> 17;
    x ^= x << 5;
    return (x >>> 0) / 0x100000000;
  };
}

function buildSyntheticXState(totalJobs) {
  const rng = makeRng(totalJobs ^ 0x5bf03635);
  const baseNow = 1_700_000_000_000;
  const accounts = Object.fromEntries(ACCOUNTS.map(name => [name, { pending: {} }]));
  for (let i = 0; i < totalJobs; i++) {
    const name = ACCOUNTS[i % ACCOUNTS.length];
    const key = `post:${100000000000 + i}`;
    const r = rng();
    const isLive = r < 0.05;
    const isRetry = r >= 0.95;
    const at = baseNow - Math.floor(rng() * 86_400_000);
    const lastAttempt = rng() < 0.3 ? baseNow - Math.floor(rng() * 3_600_000) : 0;
    const retryAt = isRetry ? baseNow + Math.floor(rng() * 600_000) + 1 : 0;
    accounts[name].pending[key] = {
      at,
      lastAttempt,
      retryAt,
      recipients: isLive ? [{ userId: '100', generation: 'g1' }] : [],
    };
  }
  return { accounts, baseNow };
}

function runXPendingWorker(totalJobs, rounds, mode) {
  const { accounts, baseNow } = buildSyntheticXState(totalJobs);
  const el = monitorEventLoopDelay({ resolution: 10 });
  el.enable();
  const cpuStart = process.cpuUsage();
  const t0 = performance.now();

  let index = null;
  if (mode === 'indexed') {
    index = new XPendingIndex();
    index.rebuild(ACCOUNTS, name => accounts[name].pending);
  }

  let selectedTotal = 0;
  let checksum = 0;
  for (let round = 0; round < rounds; round++) {
    const now = baseNow + round * 5000;
    const picked = mode === 'indexed'
      ? index.select(now, 50, ACCOUNTS)
      : selectPendingLegacy(ACCOUNTS, name => accounts[name].pending, now, 50);
    selectedTotal += picked.length;
    for (let i = 0; i < picked.length; i++) {
      const item = picked[i];
      checksum = (checksum * 31 + item.key.length + (item.p.recipients.length ? 7 : 3)) >>> 0;
      item.p.lastAttempt = now;
      if ((round + i) % 10 === 0) {
        item.p.retryAt = now + 300_000;
        if (index) index.update(item.name, item.key, item.p);
      } else {
        delete accounts[item.name].pending[item.key];
        if (index) index.remove(item.name, item.key);
      }
    }
  }

  const wallMs = performance.now() - t0;
  const cpu = process.cpuUsage(cpuStart);
  el.disable();
  return {
    suite: 'x-pending',
    mode,
    size: totalJobs,
    rounds,
    selectedTotal,
    checksum,
    wallMs: Number(wallMs.toFixed(2)),
    cpuMs: Number(((cpu.user + cpu.system) / 1000).toFixed(2)),
    peakRssMiB: Number((process.memoryUsage().rss / (1024 * 1024)).toFixed(2)),
    eventLoopP95Ms: Number((el.percentile(95) / 1e6).toFixed(2)),
  };
}

async function runStateStoreWorker(approxKiB, rounds) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'bench-state-'));
  const file = path.join(dir, 'state.json');
  const entries = Math.max(10, Math.floor((approxKiB * 1024) / 80));
  const initial = { counter: 0, records: {} };
  for (let i = 0; i < entries; i++) {
    initial.records[`k_${i}`] = { id: i, at: 1700000000000 + i, flag: false, tag: 'placeholder_value' };
  }

  let writes = 0;
  let bytesWritten = 0;
  const store = new AtomicStateStore({
    file,
    initial,
    writeSnapshot: async (_file, value, preSerialized) => {
      const raw = preSerialized !== undefined ? preSerialized : JSON.stringify(value);
      writes++;
      bytesWritten += Buffer.byteLength(raw);
      await fs.promises.writeFile(file, raw);
    },
  });
  await store.transact(s => { s.counter = 1; });

  const el = monitorEventLoopDelay({ resolution: 10 });
  el.enable();
  const cpuStart = process.cpuUsage();
  const t0 = performance.now();

  for (let i = 0; i < rounds; i++) {
    if (i % 2 === 0) {
      await store.transact(() => {}); // no-op transaction
    } else {
      await store.transact(s => { s.counter++; });
    }
  }

  const wallMs = performance.now() - t0;
  const cpu = process.cpuUsage(cpuStart);
  el.disable();
  fs.rmSync(dir, { recursive: true, force: true });

  return {
    suite: 'state-store',
    mode: 'current',
    size: approxKiB,
    rounds,
    writes,
    bytesWrittenKiB: Number((bytesWritten / 1024).toFixed(2)),
    wallMs: Number(wallMs.toFixed(2)),
    cpuMs: Number(((cpu.user + cpu.system) / 1000).toFixed(2)),
    peakRssMiB: Number((process.memoryUsage().rss / (1024 * 1024)).toFixed(2)),
    eventLoopP95Ms: Number((el.percentile(95) / 1e6).toFixed(2)),
  };
}

function runTikTokScanWorker(eventCount, mode) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'bench-tt-'));
  const kinds = ['notice', 'video', 'post', 'story'];
  for (let i = 0; i < eventCount; i++) {
    const hex = i.toString(16).padStart(64, '0');
    const payload = {
      username: ACCOUNTS[i % ACCOUNTS.length],
      kind: kinds[i % kinds.length],
      at: 1700000000000 + i,
      recipients: [{ userId: '100', generation: 'g1' }],
      text: 'sample event payload text',
      files: [],
    };
    fs.writeFileSync(path.join(dir, `${hex}.json`), JSON.stringify(payload));
  }

  const cpuStart = process.cpuUsage();
  const t0 = performance.now();
  let reads = 0;
  let matched = 0;

  if (mode === 'four-lanes') {
    for (const lane of ['notice', 'video', 'content', 'story']) {
      const names = fs.readdirSync(dir).filter(n => /^[a-f0-9]{64}\.json$/.test(n)).sort();
      for (const n of names) {
        const event = JSON.parse(fs.readFileSync(path.join(dir, n), 'utf8'));
        reads++;
        if (
          (lane === 'video' && event.kind === 'video') ||
          (lane === 'notice' && event.kind === 'notice') ||
          (lane === 'content' && event.kind === 'post') ||
          (lane === 'story' && event.kind === 'story')
        ) matched++;
      }
    }
  } else {
    const queues = { notice: [], video: [], content: [], story: [] };
    const names = fs.readdirSync(dir).filter(n => /^[a-f0-9]{64}\.json$/.test(n)).sort();
    for (const n of names) {
      const event = JSON.parse(fs.readFileSync(path.join(dir, n), 'utf8'));
      reads++;
      const lane = event.kind === 'post' ? 'content' : event.kind;
      queues[lane].push(event);
      matched++;
    }
  }

  const wallMs = performance.now() - t0;
  const cpu = process.cpuUsage(cpuStart);
  fs.rmSync(dir, { recursive: true, force: true });

  return {
    suite: 'tiktok-scan',
    mode,
    size: eventCount,
    reads,
    matched,
    wallMs: Number(wallMs.toFixed(2)),
    cpuMs: Number(((cpu.user + cpu.system) / 1000).toFixed(2)),
    peakRssMiB: Number((process.memoryUsage().rss / (1024 * 1024)).toFixed(2)),
  };
}

function runXPersistWorker(totalJobs, rounds) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'bench-x-persist-'));
  const file = path.join(dir, 'worker.json');
  const { accounts } = buildSyntheticXState(totalJobs);
  const state = { version: 2, accounts, history: {}, requests: {}, pool: { active: 1, locked: 0 } };
  const iterations = Math.min(rounds, 20);

  const el = monitorEventLoopDelay({ resolution: 10 });
  el.enable();
  const cpuStart = process.cpuUsage();
  const t0 = performance.now();
  let bytesWritten = 0;

  for (let i = 0; i < iterations; i++) {
    state.pool.checkedAt = 1_700_000_000_000 + i;
    atomic(file, state);
    syncDirectory(dir);
    bytesWritten += fs.statSync(file).size;
  }

  const wallMs = performance.now() - t0;
  const cpu = process.cpuUsage(cpuStart);
  el.disable();
  fs.rmSync(dir, { recursive: true, force: true });

  return {
    suite: 'x-persist',
    mode: 'atomic+syncDir',
    size: totalJobs,
    rounds: iterations,
    writes: iterations,
    bytesWrittenKiB: Number((bytesWritten / 1024).toFixed(2)),
    wallMs: Number(wallMs.toFixed(2)),
    cpuMs: Number(((cpu.user + cpu.system) / 1000).toFixed(2)),
    peakRssMiB: Number((process.memoryUsage().rss / (1024 * 1024)).toFixed(2)),
    eventLoopP95Ms: Number((el.percentile(95) / 1e6).toFixed(2)),
  };
}

function runIngestPersonalWorker(eventCount) {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'bench-ingest-'));
  const dir = path.join(base, 'control');
  const stateDir = path.join(base, 'state');
  const eventsDir = path.join(stateDir, 'telegram-events');
  fs.mkdirSync(dir, { recursive: true });
  fs.mkdirSync(eventsDir, { recursive: true });

  const settings = { ownerId: '100', allowedIds: ['100'], users: { 100: { targets: {} } } };
  const personal = new PersonalDelivery({ dir, stateDir, root: base, settings: () => settings, log: () => {} });

  for (let i = 0; i < eventCount; i++) {
    const hex = i.toString(16).padStart(64, '0');
    const event = {
      version: 1,
      type: 'alert',
      kind: 'error',
      id: `evt-${i}`,
      at: 1_700_000_000_000 + i,
      text: `synthetic alert payload ${i}`,
    };
    fs.writeFileSync(path.join(eventsDir, `${hex}.json`), JSON.stringify(event));
  }

  const el = monitorEventLoopDelay({ resolution: 10 });
  el.enable();
  const cpuStart = process.cpuUsage();
  const t0 = performance.now();
  const badEvents = new Map();
  let batches = 0;

  while (fs.readdirSync(eventsDir).length > 0 && batches < 50) {
    ingestPersonalEvents(eventsDir, personal, { badEvents, logFn: () => {} });
    batches++;
  }

  const wallMs = performance.now() - t0;
  const cpu = process.cpuUsage(cpuStart);
  el.disable();
  fs.rmSync(base, { recursive: true, force: true });

  return {
    suite: 'ingest-personal',
    mode: 'batch-100',
    size: eventCount,
    batches,
    ingested: Object.keys(personal.state.pending).length,
    wallMs: Number(wallMs.toFixed(2)),
    cpuMs: Number(((cpu.user + cpu.system) / 1000).toFixed(2)),
    peakRssMiB: Number((process.memoryUsage().rss / (1024 * 1024)).toFixed(2)),
    eventLoopP95Ms: Number((el.percentile(95) / 1e6).toFixed(2)),
  };
}

function median(values) {
  const sorted = [...values].sort((a, b) => a - b);
  return sorted[Math.floor(sorted.length / 2)];
}

function runIsolated(worker, size, mode, rounds, runs) {
  const samples = [];
  for (let i = 0; i < runs; i++) {
    const raw = execFileSync(
      process.execPath,
      [__filename, `--worker=${worker}`, `--size=${size}`, `--mode=${mode}`, `--rounds=${rounds}`],
      { encoding: 'utf8' },
    ).trim();
    samples.push(JSON.parse(raw));
  }
  const base = { ...samples[0] };
  for (const key of ['wallMs', 'cpuMs', 'peakRssMiB', 'eventLoopP95Ms']) {
    if (key in base) base[key] = median(samples.map(s => s[key]));
  }
  base.runs = runs;
  return base;
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  if (opts.worker === 'x-pending') {
    console.log(JSON.stringify(runXPendingWorker(opts.size, opts.rounds, opts.mode)));
    return;
  }
  if (opts.worker === 'state-store') {
    console.log(JSON.stringify(await runStateStoreWorker(opts.size, opts.rounds)));
    return;
  }
  if (opts.worker === 'tiktok-scan') {
    console.log(JSON.stringify(runTikTokScanWorker(opts.size, opts.mode)));
    return;
  }
  if (opts.worker === 'x-persist') {
    console.log(JSON.stringify(runXPersistWorker(opts.size, opts.rounds)));
    return;
  }
  if (opts.worker === 'ingest-personal') {
    console.log(JSON.stringify(runIngestPersonalWorker(opts.size)));
    return;
  }

  const results = [];
  if (opts.suite === 'all' || opts.suite === 'x-pending') {
    for (const size of opts.sizes) {
      results.push(runIsolated('x-pending', size, 'legacy', opts.rounds, opts.runs));
      results.push(runIsolated('x-pending', size, 'indexed', opts.rounds, opts.runs));
    }
  }
  if (opts.suite === 'all' || opts.suite === 'state-store') {
    for (const kib of [64, 512, 2048]) {
      results.push(runIsolated('state-store', kib, 'current', opts.rounds, opts.runs));
    }
  }
  if (opts.suite === 'all' || opts.suite === 'tiktok-scan') {
    for (const count of [100, 1000]) {
      results.push(runIsolated('tiktok-scan', count, 'four-lanes', 1, opts.runs));
      results.push(runIsolated('tiktok-scan', count, 'unified', 1, opts.runs));
    }
  }
  if (opts.suite === 'all' || opts.suite === 'x-persist') {
    for (const size of [1000, 10000]) {
      results.push(runIsolated('x-persist', size, 'atomic+syncDir', 20, opts.runs));
    }
  }
  if (opts.suite === 'all' || opts.suite === 'ingest-personal') {
    for (const count of [100, 500]) {
      results.push(runIsolated('ingest-personal', count, 'batch-100', 1, opts.runs));
    }
  }

  const report = {
    generatedAt: new Date().toISOString(),
    nodeVersion: process.version,
    platform: `${os.platform()}-${os.arch()}`,
    cpuModel: os.cpus()[0]?.model || 'unknown',
    runs: opts.runs,
    results,
  };

  if (opts.out) {
    fs.mkdirSync(path.dirname(opts.out), { recursive: true });
    fs.writeFileSync(opts.out, JSON.stringify(report, null, 2) + '\n');
  }

  if (opts.json) {
    console.log(JSON.stringify(report, null, 2));
    return;
  }

  console.log(`Benchmark (${report.nodeVersion}, ${report.platform}, median of ${opts.runs} runs)\n`);
  console.log('| Suite | Mode | Size | Wall (ms) | CPU (ms) | Peak RSS (MiB) | Notes |');
  console.log('| --- | --- | ---: | ---: | ---: | ---: | --- |');
  for (const r of results) {
    const note = r.checksum !== undefined
      ? `checksum=${r.checksum}`
      : r.writes !== undefined
        ? `writes=${r.writes}, ${r.bytesWrittenKiB} KiB`
        : r.ingested !== undefined
          ? `ingested=${r.ingested}, batches=${r.batches}`
          : `reads=${r.reads}`;
    console.log(`| ${r.suite} | ${r.mode} | ${r.size} | ${r.wallMs} | ${r.cpuMs} | ${r.peakRssMiB} | ${note} |`);
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
