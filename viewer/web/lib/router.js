export const platforms = Object.freeze({ ig: 'Instagram', x: 'X / Twitter', tt: 'TikTok' });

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
  return {
    q: query.get('q') || '',
    kind: (query.get('kind') || '').split(',').filter(Boolean),
    mediaType: query.get('mediaType') || 'all',
    from: query.get('from') || '',
    to: query.get('to') || '',
    sort: query.get('sort') || 'published_desc',
    hasAlt: query.get('hasAlt') === '1',
  };
}

export function writeFilters(query, filters) {
  const next = new URLSearchParams(query);
  for (const [name, fallback] of Object.entries(readFilters(new URLSearchParams()))) {
    const value = filters[name];
    if (value === undefined || !value || value === fallback || (Array.isArray(value) && !value.length)) {
      next.delete(name);
    } else {
      next.set(name, value === true ? '1' : String(value));
    }
  }
  return next;
}
