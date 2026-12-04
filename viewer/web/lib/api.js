export async function fetchJson(path, { signal } = {}) {
  const response = await fetch(path, {
    signal, credentials: 'same-origin', redirect: 'manual', headers: { Accept: 'application/json' },
  });
  if (response.type === 'opaqueredirect' || response.status === 401 || response.status === 403) {
    throw new Error('登入已過期或缺少存取權限，請重新整理頁面後登入。');
  }
  if (!response.ok) throw new Error(`資料讀取失敗（HTTP ${response.status}）。`);
  return response.json();
}
