import readline from 'node:readline';
import { spawn } from 'node:child_process';
import { atomic } from '../shared/error-monitor.mjs';
import { checkpointRequired } from './targets.mjs';
import { runFetchPolicy } from './fetch-policy.mjs';

export function save(file, state) {
  atomic(file, state);
}

export function fetchStories(script, onChild = () => {}, timeoutMs = 120000, env = process.env, signal) {
  return runFetchPolicy({
    kind: 'story', env, signal,
    run: childEnv => {
      signal?.throwIfAborted();
      return fetchStoriesChild(script, onChild, timeoutMs, childEnv);
    },
  });
}

function fetchStoriesChild(script, onChild, timeoutMs, env) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [script], { detached: true, stdio: ['ignore', 'pipe', 'pipe'], env });
    onChild(child);
    let result, event = 'FETCH_FAILED', expired = false;
    const timer = setTimeout(() => {
      expired = true;
      try { process.kill(-child.pid, 'SIGKILL'); } catch {}
    }, timeoutMs);
    const reader = readline.createInterface({ input: child.stdout });
    reader.on('line', line => {
      try {
        const row = JSON.parse(line);
        if (row.event === 'STORY_FETCH_SUCCESS') result = row;
        // RELIABILITY_FETCH_EVENTS_V1
        else if (!event.startsWith('SESSION_INVALID') && /ERROR|INVALID|FATAL|FAILURE|FALLBACK/.test(row.event || '')) {
          event = [row.event, Number.isFinite(row.status) ? 'http=' + row.status : '',
            Number.isFinite(row.errorCode) ? 'code=' + row.errorCode : ''].filter(Boolean).join(':');
        }
      } catch {}
    });
    // The original fetcher writes audit.log. Do not repeat potentially sensitive stderr.
    child.stderr.resume();
    child.on('error', () => { clearTimeout(timer); reject(new Error('FETCH_PROCESS_START_FAILED')); });
    child.on('close', code => {
      clearTimeout(timer);
      onChild(null);
      const failure = new Error(`${event}:exit=${code}`);
      if (checkpointRequired(failure)) reject(failure);
      else if (expired) reject(new Error('FETCH_TIMEOUT'));
      else if (code !== 0 || !result) reject(failure);
      else resolve(result);
    });
  });
}
