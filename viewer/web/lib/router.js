export const platforms = Object.freeze({ ig: 'Instagram', x: 'X / Twitter', tt: 'TikTok' });
export const postSorts = Object.freeze([
  ['published_desc', '發布時間：最新'],
  ['published_asc', '發布時間：最舊'],
  ['file_desc', '檔案時間：最新'],
  ['file_asc', '檔案時間：最舊'],
  ['size_desc', '檔案大小：大到小'],
  ['size_asc', '檔案大小：小到大'],
  ['media_desc', '媒體數量：多到少'],
  ['media_asc', '媒體數量：少到多'],
]);
const validPostSorts = new Set(postSorts.map(([value]) => value));

export function toggleSortDirection(sort) {
  const value = validPostSorts.has(sort) ? sort : 'published_desc';
  if (value.endsWith('_desc')) return `${value.slice(0, -5)}_asc`;
  if (value.endsWith('_asc')) return `${value.slice(0, -4)}_desc`;
  return 'published_desc';
}

export function accountPath(platform, account, { relationships = false } = {}) {
  return `/${platform}/${encodeURIComponent(account)}${relationships ? '/relationships' : ''}`;
}

export function parseRoute(value) {
  const url = new URL(value, 'http://localhost');
  const route = { name: 'missing', platform: null, account: null, query: url.searchParams };
  const parts = url.pathname.replace(/^\/|\/$/g, '').split('/');
  const [first, rawAccount, last] = parts;
  if (parts.length === 1 && ['', 'status', 'relationships'].includes(first)) {
    return { ...route, name: first || 'home' };
  }
  if (!Object.hasOwn(platforms, first)) return route;
  if (parts.length === 1) return { ...route, name: 'accounts', platform: first };
  if (!rawAccount || (parts.length !== 2 && (parts.length !== 3 || last !== 'relationships'))) return route;
  try {
    const account = decodeURIComponent(rawAccount);
    if (/[/?#\\\u0000-\u001f]/u.test(account)) return route;
    return { ...route, name: last || 'archive', platform: first, account };
  } catch {
    return route;
  }
}

export function readFilters(query) {
  const sort = query.get('sort') || 'published_desc';
  return {
    q: query.get('q') || '',
    kind: (query.get('kind') || '').split(',').filter(Boolean),
    mediaType: query.get('mediaType') || 'all',
    from: query.get('from') || '',
    to: query.get('to') || '',
    sort: validPostSorts.has(sort) ? sort : 'published_desc',
    hasAlt: query.get('hasAlt') === '1',
  };
}

export function writeFilters(query, filters) {
  const next = new URLSearchParams(query);
  for (const [name, fallback] of Object.entries(readFilters(new URLSearchParams()))) {
    const raw = filters[name];
    const value = name === 'sort' && raw && !validPostSorts.has(raw) ? fallback : raw;
    if (value === undefined || !value || value === fallback || (Array.isArray(value) && !value.length)) {
      next.delete(name);
    } else {
      next.set(name, value === true ? '1' : String(value));
    }
  }
  return next;
}
