import fs from 'node:fs';
import path from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import { writeSnapshot } from '../src/shared/atomic-state-store.mjs';
import { exportState } from '../src/shared/sqlite-state.mjs';

const [kind, source, output] = process.argv.slice(2);
const files = {
  worker: { worker: 'worker.json' },
  delivery: { personal: 'delivery.json', manual: 'manual-delivery.json', x: 'x-delivery.json', tiktok: 'tiktok/x-delivery.json' },
};

try {
  if (!Object.hasOwn(files, kind) || !source || !output || process.argv.length !== 5) {
    throw Error('USAGE');
  }
  const states = exportState(path.join(source, kind + '.sqlite'), kind);
  if (kind === 'worker') {
    if (states.worker.version !== 2) throw Error('VERSION');
    for (const account of Object.values(states.worker.accounts)) {
      for (const { eventRef } of Object.values(account.pending)) {
        if (!/^[a-f0-9]{64}$/.test(eventRef)) throw Error('REFERENCE');
        const payload = path.join(source, 'pending', eventRef + '.json');
        if (!fs.lstatSync(payload).isFile()) throw Error('PAYLOAD');
        const event = JSON.parse(fs.readFileSync(payload, 'utf8'));
        if (!event || typeof event !== 'object' || Array.isArray(event)) throw Error('PAYLOAD');
      }
    }
  } else if (Object.values(states).some(state => state.version !== 1)) throw Error('VERSION');
  // Refuse existing destinations and publish the complete set in one rename.
  if (fs.existsSync(output)) throw Error('DESTINATION_EXISTS');
  const staging = fs.mkdtempSync(path.join(path.dirname(output), '.state-export-'));
  try {
    for (const [scope, name] of Object.entries(files[kind])) {
      const file = path.join(staging, name);
      fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
      await writeSnapshot(file, states[scope]);
      if (!isDeepStrictEqual(JSON.parse(fs.readFileSync(file, 'utf8')), states[scope])) throw Error('VERIFY');
      fs.writeFileSync(file + '.required', 'required', { flag: 'wx', mode: 0o600, flush: true });
    }
    fs.renameSync(staging, output);
  } finally { fs.rmSync(staging, { recursive: true, force: true }); }
  console.log('STATE_EXPORT_OK');
} catch (error) {
  console.error(error.message === 'USAGE' ? 'node scripts/export-state.mjs worker|delivery SOURCE_DIR NEW_DIR' : 'STATE_EXPORT_FAILED');
  process.exitCode = 1;
}
