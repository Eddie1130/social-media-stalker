const inflightAccounts = new Map();

function cloneJson(value) {
  if (typeof structuredClone === 'function') return structuredClone(value);
  return JSON.parse(JSON.stringify(value));
}

function isAccountsPath(path) {
  return typeof path === 'string' && (path === '/api/accounts' || path.startsWith('/api/accounts?'));
}

function abortError() {
  return typeof DOMException === 'function'
    ? new DOMException('The operation was aborted.', 'AbortError')
    : Object.assign(new Error('The operation was aborted.'), { name: 'AbortError' });
}

async function requestJson(path, signal) {
  const response = await fetch(path, {
    signal, credentials: 'same-origin', redirect: 'manual', headers: { Accept: 'application/json' },
  });
  if (response.type === 'opaqueredirect' || response.status === 401 || response.status === 403) {
    throw new Error('登入已過期或缺少存取權限，請重新整理頁面後登入。');
  }
  if (!response.ok) throw new Error(`資料讀取失敗（HTTP ${response.status}）。`);
  return response.json();
}

export function fetchJson(path, { signal } = {}) {
  if (!isAccountsPath(path)) {
    return requestJson(path, signal);
  }
  if (signal?.aborted) {
    return Promise.reject(abortError());
  }
  let entry = inflightAccounts.get(path);
  if (!entry) {
    const controller = new AbortController();
    const promise = requestJson(path, controller.signal).finally(() => {
      if (inflightAccounts.get(path) === entry) inflightAccounts.delete(path);
    });
    entry = { controller, promise, waiters: 0 };
    inflightAccounts.set(path, entry);
  }
  entry.waiters += 1;
  return new Promise((resolve, reject) => {
    let settled = false;
    const release = () => {
      if (settled) return;
      settled = true;
      signal?.removeEventListener('abort', onAbort);
      entry.waiters -= 1;
      if (entry.waiters <= 0) {
        if (inflightAccounts.get(path) === entry) inflightAccounts.delete(path);
        entry.controller.abort();
      }
    };
    const onAbort = () => {
      release();
      reject(abortError());
    };
    signal?.addEventListener('abort', onAbort, { once: true });
    entry.promise.then(
      (data) => {
        if (settled) return;
        settled = true;
        signal?.removeEventListener('abort', onAbort);
        resolve(cloneJson(data));
      },
      (error) => {
        if (settled) return;
        settled = true;
        signal?.removeEventListener('abort', onAbort);
        reject(error);
      },
    );
  });
}
