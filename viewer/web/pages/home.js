import { fetchJson } from '../lib/api.js';
import { link, node } from '../lib/dom.js';
import { formatJst, formatNumber } from '../lib/format.js';
import { icon } from '../lib/icons.js';
import { accountPath, platforms } from '../lib/router.js';
import { emptyView, errorView } from '../components/state-views.js';

const statusLabels = {
  ok: '正常', healthy: '正常', warning: '待留意', degraded: '待留意',
  stale: '逾時', error: '異常', unhealthy: '異常', offline: '離線',
  idle: '閒置', unknown: '狀態未知', disabled: '停用',
};
const kindLabels = {
  post: '貼文', posts: '貼文', story: '限時動態', stories: '限時動態', highlight: '精選動態',
  highlights: '精選動態', reel: 'Reels', reels: 'Reels', tweet: '推文', tweets: '推文',
  reply: '回覆', repost: '轉發', quote: '引用', avatar: '頭像', header: '橫幅', profile: '個人資料', like: '讚好',
  'x-post': '推文', tiktok: '短片', video: '短片', videos: '短片', live: '直播錄影',
  lives: '直播錄影', liveRecordings: '直播錄影', photos: '圖輯',
};
const countLabels = { ig: '筆貼文與動態', x: '則推文', tt: '筆影片與直播' };
const summaryKinds = {
  ig: ['post', 'reel', 'story', 'highlight'],
  x: ['post', 'reply', 'quote', 'repost'],
  tt: ['post', 'repost', 'live'],
};

function statusBadge(value) {
  const state = Object.hasOwn(statusLabels, value) ? value : 'unknown';
  const badge = node('span', 'home-health', statusLabels[state]);
  badge.dataset.state = state;
  return badge;
}

function statLine(label, value, formatted = false) {
  const line = node('span', 'home-stat-line');
  line.append(node('strong', '', formatted ? value : formatNumber(value)), node('span', '', label));
  return line;
}

function pageTitle(title, back) {
  const intro = node('header', 'home-intro');
  if (back) intro.append(link('← 所有平台', '/', 'home-breadcrumb'));
  intro.append(node('h1', '', title));
  return intro;
}

async function renderOverview(container, signal) {
  const intro = pageTitle('封存總覽');
  const grid = node('section', 'home-entry-grid');
  grid.setAttribute('aria-label', '平台與監控入口');
  const tiles = new Map();
  for (const [key, name] of [...Object.entries(platforms), ['status', '監控狀態']]) {
    const tile = link('', `/${key}`, 'home-entry');
    tile.dataset.platform = key;
    const top = node('div', 'home-entry-top');
    const mark = node('span', 'home-entry-mark');
    mark.append(icon(key, 'viewer-icon home-entry-icon'));
    const health = statusBadge('unknown');
    top.append(mark, health);
    const heading = node('div', 'home-entry-heading');
    const arrow = node('span', 'home-entry-arrow');
    arrow.append(icon('arrowUpRight', 'viewer-icon home-entry-arrow-icon'));
    heading.append(node('h2', '', name), arrow);
    const stats = node('div', 'home-entry-stats');
    tile.append(top, heading, stats);
    grid.append(tile);
    tiles.set(key, { tile, health, stats });
  }
  container.replaceChildren(intro, grid);
  const accountsTask = fetchJson('/api/accounts', { signal }).then(({ platforms: counts }) => {
    if (signal.aborted) return;
    for (const [platform, label] of Object.entries(countLabels)) {
      const values = counts?.[platform];
      if (!values) continue;
      const total = values.countsByKind
        ? summaryKinds[platform].reduce((sum, kind) => sum + (values.countsByKind[kind] || 0), 0)
        : values.totalPosts;
      tiles.get(platform).stats.append(statLine('個帳號', values.totalAccounts), statLine(label, total));
    }
  }).catch(() => {
    if (!signal.aborted) intro.append(node('p', 'home-data-note', '封存統計目前無法載入，仍可選擇平台。'));
  });
  const statusTask = fetchJson('/api/status', { signal }).then((data) => {
    if (signal.aborted) return;
    for (const [platform, card] of tiles) {
      const summary = data.summary;
      const badge = statusBadge(platform === 'status' ? summary?.overallStatus : data.platforms?.[platform]?.status);
      card.health.replaceWith(badge);
      if (platform === 'status' && summary) {
        card.stats.append(
          statLine('項服務正常', `${formatNumber(summary.healthyServices)}/${formatNumber(summary.totalServices)}`, true),
          statLine('待下載', summary.totalPending),
          statLine('項問題', summary.activeIssues),
        );
        if (summary.activeIssues > 0) card.tile.classList.add('home-entry-alert');
      }
    }
  }).catch(() => {
    // Platform and status links still work when the summary is unavailable.
  });
  await Promise.all([accountsTask, statusTask]);
}

export function coverageFor(account) {
  const counts = account.countsByKind || {};
  const official = account.officialCounts || {};
  const archivedPosts = account.platform === 'ig'
    ? (counts.post ?? counts.posts ?? 0) + (counts.reel ?? counts.reels ?? 0)
    : account.platform === 'tt'
      ? (counts.video ?? counts.videos ?? counts.post ?? counts.posts ?? 0)
      : (counts.post ?? 0) + (counts.reply ?? 0) + (counts.quote ?? 0) + (counts.repost ?? 0);
  const total = official.posts ?? official.postCount ?? official.tweets ?? official.videos ?? official.statuses;
  return Number.isFinite(total) && total > 0 ? { total, archivedPosts } : null;
}

function accountCard(account) {
  const { platform, username, displayName, countsByKind, totalArchived, latestPostAt } = account;
  const card = node('article', 'home-account');
  const top = node('header', 'home-account-header');
  const avatar = node('span', 'home-avatar', [...(displayName || username)].slice(0, 2).join('').toLocaleUpperCase());
  avatar.setAttribute('aria-hidden', 'true');
  if (/^\/(?:media|api\/avatar)\/[-\w]+(?:\/[-\w]+)*$/.test(account.avatarUrl || '')) {
    const image = node('img');
    image.alt = '';
    image.loading = 'lazy';
    image.src = account.avatarUrl;
    image.addEventListener('error', () => image.remove(), { once: true });
    avatar.append(image);
  }
  const title = node('div', 'home-account-name');
  title.append(node('h2', '', displayName || username), node('p', '', `@${username}`));
  top.append(avatar, title, statusBadge(account.health?.state));
  const stats = node('div', 'home-account-stats');
  const found = Object.entries(countsByKind || {});
  if (found.length) {
    for (const [kind, count] of found) {
      const label = Object.hasOwn(kindLabels, kind) ? kindLabels[kind] : kind;
      stats.append(statLine(label, count));
    }
  } else stats.append(statLine('筆封存', totalArchived));
  const actions = node('div', 'home-account-actions');
  actions.append(link('瀏覽封存內容', accountPath(platform, username), 'viewer-primary'));
  if (account.hasRelationships) actions.append(link('追蹤關係', accountPath(platform, username, { relationships: true }), 'viewer-secondary'));
  card.append(top, stats);
  const coverage = coverageFor(account);
  if (coverage) {
    const { total, archivedPosts } = coverage;
    const pct = Math.min(100, Math.round((archivedPosts / total) * 1000) / 10);
    const label = node('div', 'home-coverage');
    const meta = node('div', 'home-coverage-meta');
    meta.append(
      node('span', '', `貼文覆蓋率 ${formatNumber(archivedPosts)} / ${formatNumber(total)}`),
      node('strong', '', `${pct}%`),
    );
    const progress = node('progress');
    progress.max = total;
    progress.value = Math.min(total, archivedPosts);
    progress.setAttribute('aria-label', `貼文覆蓋率 ${pct}%`);
    label.append(meta, progress);
    card.append(label);
  }
  card.append(node('p', 'home-latest', `最近封存 ${formatJst(latestPostAt)}`), actions);
  return card;
}

async function renderAccounts(container, route, signal) {
  const title = pageTitle(platforms[route.platform], true);
  const toolbar = node('div', 'home-account-toolbar');
  const searchWrap = node('div', 'filter-search-wrap');
  const search = node('input');
  search.type = 'search';
  search.placeholder = '搜尋帳號或名稱';
  search.dataset.viewerSearch = '';
  search.setAttribute('aria-label', '搜尋帳號或名稱');
  searchWrap.append(icon('search', 'viewer-icon filter-search-icon'), search);
  const sorting = node('select');
  sorting.setAttribute('aria-label', '帳號排序');
  const sorts = {
    name: (a, b) => (a.displayName || a.username).localeCompare(b.displayName || b.username, 'zh-Hant'),
    latest: (a, b) => String(b.latestPostAt || '').localeCompare(String(a.latestPostAt || '')),
    count: (a, b) => b.totalArchived - a.totalArchived,
  };
  for (const [value, label] of [['name', '名稱 A–Z'], ['latest', '最新封存'], ['count', '封存總數']]) {
    const option = node('option', '', label);
    option.value = value;
    sorting.append(option);
  }
  toolbar.append(searchWrap, sorting);
  const grid = node('div', 'home-account-grid');
  const total = node('output', 'home-account-total');
  total.setAttribute('aria-live', 'polite');
  container.replaceChildren(title, toolbar, total, grid);
  let entries = [];
  function display() {
    const term = search.value.trim().toLocaleLowerCase().replace(/^@/, '');
    const matches = entries.filter(({ username, displayName }) =>
      username.toLocaleLowerCase().includes(term) || displayName?.toLocaleLowerCase().includes(term));
    matches.sort(sorts[sorting.value]);
    total.textContent = `${formatNumber(matches.length)} 個帳號`;
    grid.replaceChildren(...matches.map(accountCard));
    if (!matches.length) grid.append(emptyView(term ? '沒有符合的帳號' : '目前沒有帳號'));
  }
  search.addEventListener('input', display);
  sorting.addEventListener('change', display);
  async function load() {
    grid.setAttribute('aria-busy', 'true');
    try {
      const { items } = await fetchJson(`/api/accounts?platform=${route.platform}`, { signal });
      if (signal.aborted) return;
      entries = items || [];
      display();
    } catch (error) {
      if (!signal.aborted) grid.replaceChildren(errorView(error.message, load));
    } finally {
      grid.removeAttribute('aria-busy');
    }
  }
  await load();
}

export async function renderPage({ container, route, signal }) {
  if (route.name === 'accounts') await renderAccounts(container, route, signal);
  else await renderOverview(container, signal);
}
