#!/usr/bin/env node
/**
 * Compare two JSON reports produced by `node bench/run-bench.mjs --out=...`.
 */
import fs from 'node:fs';

const [beforePath, afterPath] = process.argv.slice(2);
if (!beforePath || !afterPath) {
  console.error('Usage: node bench/compare.mjs <before.json> <after.json>');
  process.exit(1);
}

const before = JSON.parse(fs.readFileSync(beforePath, 'utf8'));
const after = JSON.parse(fs.readFileSync(afterPath, 'utf8'));
const byKey = new Map(before.results.map(r => [`${r.suite}:${r.mode}:${r.size}`, r]));

console.log('| Suite | Mode | Size | Wall Before → After | Speedup | CPU Before → After | RSS Before → After |');
console.log('| --- | --- | ---: | ---: | ---: | ---: | ---: |');
for (const cur of after.results) {
  const prev = byKey.get(`${cur.suite}:${cur.mode}:${cur.size}`);
  if (!prev) continue;
  const speedup = cur.wallMs > 0 ? `${(prev.wallMs / cur.wallMs).toFixed(2)}×` : '∞';
  console.log(
    `| ${cur.suite} | ${cur.mode} | ${cur.size} | ${prev.wallMs} → ${cur.wallMs} ms | ${speedup} | ${prev.cpuMs} → ${cur.cpuMs} ms | ${prev.peakRssMiB} → ${cur.peakRssMiB} MiB |`,
  );
}
