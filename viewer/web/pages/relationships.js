import { fetchJson } from '../lib/api.js';
import { action, link, node } from '../lib/dom.js';
import { formatJst, formatNumber } from '../lib/format.js';
import { accountPath, platforms } from '../lib/router.js';

const PLATFORMS = { ig: 'instagram', x: 'x', tt: 'tiktok' };
const TABS = { all: '全部', followers: '追蹤者', following: '追蹤中', mutual: '互追', changes: '歷史變動' };
const GRADES = { exact: '完整', near_complete: '準完整', capped: '平台名單上限', privacy_restricted: '隱私限制', partial: '部分' };
const RELATIONS = { mutual: '互追', follower: '追蹤者', following: '追蹤中' };
const ACTIONS = { added: '新增', removed: '移除', renamed: '改名' };
const SORTS = {
  'followers:desc': '追蹤者最多', 'followers:asc': '追蹤者最少', 'posts:desc': '貼文最多',
  'name:asc': '名稱 A–Z', 'created:desc': '最新建立', 'created:asc': '最早建立',
};
const LIVE_FIELDS = { followers: 'followers', following: 'following', posts: 'posts',
  created_at: 'created_at', display_name: 'name', bio: 'bio', verified: 'verified', is_private: 'is_private' };
const ID = /^[1-9][0-9]{0,29}$/u;
const officialHosts = { ig: 'www.instagram.com', x: 'x.com', tt: 'www.tiktok.com' };

export function viewedKey(platform, target) {
  return `viewer.relationships.viewed.${platform}.${target}`;
}

export function readViewed(storage, platform, target) {
  try {
    const saved = JSON.parse(storage.getItem(viewedKey(platform, target)) || '[]');
    return new Set(Array.isArray(saved) ? saved.filter((id) => typeof id === 'string' && ID.test(id)) : []);
  } catch {
    return new Set();
  }
}

export function showMember(id, filter, viewed) {
  return filter === 'all' || viewed.has(id) === (filter === 'viewed');
}

export function anySignal(signals) {
  const active = signals.filter(Boolean);
  if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.any === 'function') {
    return AbortSignal.any(active);
  }
  const controller = new AbortController();
  const onAbort = (event) => {
    for (const item of active) item.removeEventListener('abort', onAbort);
    controller.abort(event?.target?.reason);
  };
  for (const item of active) {
    if (item.aborted) {
      controller.abort(item.reason);
      return controller.signal;
    }
    item.addEventListener('abort', onAbort, { once: true });
  }
  return controller.signal;
}

export function changeFilters(query) {
  const kind = query.get('direction');
  const actionType = query.get('action');
  return {
    kind: ['followers', 'following'].includes(kind) ? kind : 'all',
    action: Object.hasOwn(ACTIONS, actionType) ? actionType : 'all',
  };
}

function select(label, options, value, callback) {
  const wrapper = node('label', 'relationship-field');
  const input = node('select');
  input.setAttribute('aria-label', label);
  wrapper.append(node('span', '', label), input);
  for (const [key, text] of Object.entries(options)) {
    const option = node('option', '', text);
    option.value = key;
    input.append(option);
  }
  input.value = value;
  input.addEventListener('change', () => callback(input.value));
  return wrapper;
}

function badge(label, variant = '') {
  return node('span', `relationship-badge${variant ? ` relationship-badge-${variant}` : ''}`, label);
}

function coverageCard(direction, snapshot) {
  const card = node('article', 'relationship-coverage-card');
  card.append(node('h2', '', TABS[direction]));
  if (!snapshot) {
    card.append(node('p', 'relationship-muted', '尚無快照'));
    return card;
  }
  const percent = snapshot.coverage_ratio == null ? '—' : `${(snapshot.coverage_ratio * 100).toFixed(1)}%`;
  const grade = Object.hasOwn(GRADES, snapshot.completeness) ? snapshot.completeness : 'partial';
  card.append(node('p', 'relationship-coverage-count', `${formatNumber(snapshot.archived)} / ${formatNumber(snapshot.expected)}`),
    badge(`${percent} · ${GRADES[grade]}`, grade), node('p', 'relationship-muted', formatJst(snapshot.observed_at)));
  if (snapshot.latest_observation) {
    const { observed_at, reason } = snapshot.latest_observation;
    card.append(node('p', 'relationship-observation',
      `目前顯示上一次合格基準快照。最近未完成的觀測為 ${formatJst(observed_at)}${reason ? `（${reason}）` : ''}。`));
  }
  return card;
}

function safeProfileUrl(platform, value) {
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && url.host === officialHosts[platform] &&
      !url.username && !url.password && !url.search && !url.hash ? url.href : null;
  } catch {
    return null;
  }
}

function memberCard(item, platform, viewed, toggle, announce) {
  const card = node('article', 'relationship-member');
  card.dataset.viewed = String(viewed);
  const name = item.display_name || item.username || '未知帳號';
  const identity = node('header', 'relationship-identity');
  const letters = Array.from(name).slice(0, 2).join('').toUpperCase();
  const avatar = node('span', 'relationship-avatar', letters);
  avatar.setAttribute('aria-hidden', 'true');
  avatar.dataset.color = String(Number(item.id.slice(-1)) % 4);
  if (item.avatarProxyUrl === `/api/avatar/${PLATFORMS[platform]}/${item.id}` && item.has_avatar !== false) {
    const img = node('img');
    img.alt = '';
    img.loading = 'lazy';
    img.decoding = 'async';
    img.addEventListener('error', () => img.remove(), { once: true });
    img.src = item.avatarProxyUrl;
    avatar.append(img);
  }
  const labels = node('div', 'relationship-identity-labels');
  labels.append(node('h3', '', name));
  if (item.username) labels.append(node('span', 'relationship-muted', `@${item.username}`));
  const tags = node('div', 'relationship-tags');
  if (RELATIONS[item.relationship]) tags.append(badge(RELATIONS[item.relationship], item.relationship));
  if (item.verified === true) tags.append(badge('已驗證'));
  if (item.is_private === true) tags.append(badge('私人帳號'));
  tags.hidden = !tags.childElementCount;
  labels.append(tags);
  identity.append(avatar, labels);
  card.append(identity);

  if (item.bio) {
    const chars = Array.from(item.bio);
    const bio = node('p', 'relationship-bio', chars.length > 120 ? `${chars.slice(0, 120).join('')}…` : item.bio);
    card.append(bio);
    if (chars.length > 120) {
      const expand = action('顯示更多簡介', () => {
        const open = expand.getAttribute('aria-expanded') === 'false';
        expand.setAttribute('aria-expanded', String(open));
        expand.textContent = open ? '收合簡介' : '顯示更多簡介';
        bio.textContent = open ? item.bio : `${chars.slice(0, 120).join('')}…`;
      }, 'relationship-text-action');
      expand.setAttribute('aria-expanded', 'false');
      card.append(expand);
    }
  }

  const metrics = node('dl', 'relationship-metrics');
  for (const [key, label] of [['followers', '追蹤者'], ['following', '追蹤中'], ['posts', '貼文']]) {
    const metric = node('div');
    metric.append(node('dt', '', label), node('dd', '', formatNumber(item[key])));
    metrics.append(metric);
  }
  card.append(metrics);

  const footer = node('footer', 'relationship-member-footer');
  const created = formatJst(item.created_at);
  if (created !== '—') footer.append(node('span', 'relationship-muted', `建立於 ${created}`));
  const copy = action(`ID ${item.id}`, async () => {
    try {
      await navigator.clipboard.writeText(item.id);
      announce('已複製帳號 ID。');
    } catch {
      announce('無法複製帳號 ID。');
    }
  }, 'relationship-text-action relationship-copy');
  copy.title = '複製帳號 ID';
  const mark = action(viewed ? '已檢視' : '標為已檢視', () => toggle(item.id, mark, card), 'relationship-viewed');
  mark.setAttribute('aria-pressed', String(viewed));
  footer.append(copy, mark);
  const profile = safeProfileUrl(platform, item.profileUrl);
  if (profile) {
    const external = link('官方個人頁 ↗', profile, 'relationship-text-action');
    external.target = '_blank';
    external.rel = 'noopener noreferrer';
    footer.append(external);
  }
  card.append(footer);
  return card;
}

function changeList(data, actionType) {
  if (!data.changes.length) return node('p', 'relationship-empty', '目前篩選條件下沒有歷史變動。');
  const list = node('ol', 'relationship-changes');
  for (const event of data.changes) {
    const entry = node('li');
    const handle = event.username ? `@${event.username}` : event.account_id;
    const identity = event.action === 'renamed' && event.previous_username
      ? `@${event.previous_username} → ${handle}` : handle;
    entry.append(badge(ACTIONS[event.action] || '變動', ACTIONS[event.action] ? event.action : ''), node('strong', '', identity),
      node('span', 'relationship-muted', `${TABS[event.kind] || '—'} · ${formatJst(event.observed_at)}`),
      badge(event.confidence === 'high' ? '高信心' : '中等信心'));
    list.append(entry);
  }
  const total = actionType === 'all' ? data.total : data.counts[actionType];
  if (total > data.changes.length) {
    const note = node('p', 'relationship-muted', `顯示最近 ${formatNumber(data.changes.length)} 筆，共 ${formatNumber(total)} 筆。`);
    const wrapper = node('div');
    wrapper.append(note, list);
    return wrapper;
  }
  return list;
}

export async function renderPage({ container, route, signal, navigate, updateQuery }) {
  const query = new URLSearchParams(route.query);
  const platform = route.platform || (Object.hasOwn(PLATFORMS, query.get('platform')) ? query.get('platform') : 'ig');
  const archivePlatform = PLATFORMS[platform];
  const targetRequest = new URLSearchParams({ platform: archivePlatform });
  const section = node('section', 'relationships-page');
  const pageHeading = node('h1', '', '追蹤關係');
  const top = node('div', 'relationship-top');
  const feedback = node('p', 'relationship-feedback');
  feedback.setAttribute('role', 'status');
  const announce = (message) => { feedback.textContent = message; };
  top.append(pageHeading);
  section.append(top, feedback);
  container.replaceChildren(section);

  const selectionPath = (nextPlatform, account) => {
    const next = new URLSearchParams(query);
    next.delete('platform');
    if (account) {
      const suffix = next.size ? `?${next}` : '';
      return accountPath(nextPlatform, account, { relationships: true }) + suffix;
    }
    next.set('platform', nextPlatform);
    return `/relationships?${next}`;
  };
  const headerControls = node('div', 'relationship-controls');
  headerControls.append(select('平台', platforms, platform, (next) => navigate(selectionPath(next))));
  top.append(headerControls);
  announce('正在讀取快照。');
  const { targets, liveProfiles } = await fetchJson(`/api/relationships/targets?${targetRequest}`, { signal });
  if (signal.aborted) return;
  const requested = route.account?.toLowerCase();
  const selected = requested
    ? targets.find((target) => target.id === requested || target.username.toLowerCase() === requested)
    : targets[0];
  const targetOptions = { '': '選擇帳號' };
  for (const target of targets) targetOptions[target.id] = `@${target.username}`;
  headerControls.append(select('目標帳號', targetOptions, selected?.id || '', (next) => {
    const account = targets.find((target) => target.id === next)?.username;
    navigate(selectionPath(platform, account));
  }));
  if (!selected) {
    announce(requested ? '沒有此帳號的追蹤關係快照。' : '這個平台尚無追蹤關係快照。');
    return;
  }
  const targetId = selected.id;
  headerControls.append(link('返回封存內容', accountPath(platform, selected.username), 'relationship-download relationship-back-btn'));
  const urlFor = (endpoint, parameters = {}) => `/api/${endpoint}?${new URLSearchParams({
    platform: archivePlatform, target: targetId, ...parameters,
  })}`;

  const overview = node('div', 'relationship-coverage');
  overview.append(...['followers', 'following'].map((direction) => coverageCard(direction, selected.snapshots?.[direction])));
  const exportActions = node('div', 'relationship-actions');
  for (const direction of ['followers', 'following']) {
    if (selected.snapshots?.[direction]) {
      const download = link(`匯出${TABS[direction]} CSV`, urlFor('relationships/export.csv', { kind: direction }),
        'relationship-download');
      download.download = '';
      exportActions.append(download);
    }
  }
  section.append(overview, exportActions);
  fetchJson(`/api/accounts?platform=${platform}`, { signal }).then(({ items }) => {
    if (signal.aborted) return;
    const account = items.find((item) => item.targetId === selected.id || item.username === selected.username);
    const counts = account?.officialCounts;
    const officialPosts = counts?.posts ?? counts?.postCount ?? counts?.tweets ?? counts?.videos ?? counts?.statuses;
    if (Number.isFinite(officialPosts)) {
      exportActions.prepend(node('span', 'relationship-muted', `官方貼文數 ${formatNumber(officialPosts)}`));
    }
  }).catch(() => {
    // 關係快照可在貼文索引重建期間獨立瀏覽。
  });
  const tabBar = node('nav', 'relationship-tabs');
  tabBar.setAttribute('aria-label', '追蹤關係分類');
  const toolbar = node('div', 'relationship-toolbar');
  const progress = node('div', 'relationship-progress');
  const grid = node('div', 'relationship-grid');
  const results = node('div', 'relationship-results');
  const footer = node('div', 'relationship-results-footer');
  results.append(grid, footer);
  section.append(tabBar, toolbar, progress, results);

  let storage;
  try { storage = window.localStorage; } catch { /* 使用目前頁面的檢視紀錄。 */ }
  const viewed = readViewed(storage, platform, targetId);
  let state = {
    tab: Object.hasOwn(TABS, query.get('tab')) ? query.get('tab') : 'all',
    q: (query.get('q') || '').slice(0, 200),
    sort: Object.hasOwn(SORTS, query.get('sort')) ? query.get('sort') : 'name:asc',
    viewed: ['unviewed', 'viewed'].includes(query.get('viewed')) ? query.get('viewed') : 'all',
    ...changeFilters(query),
  };
  let counts = Object.fromEntries(Object.keys(TABS).map((tab) => [tab, null]));
  let entries = new Map();
  let sortCoverage = { present: 0, total: 0 };
  let next = 0;
  let hasMore = false;
  let activeRequest = null;
  let searchTimer;
  let profileTimer;
  let profileRunning = false;
  const tabButtons = new Map();
  const attemptedProfiles = new Set();
  const profileQueue = new Map();
  const observing = new Map();
  const observer = liveProfiles && typeof IntersectionObserver === 'function' ? new IntersectionObserver((observations) => {
    for (const record of observations) {
      const id = observing.get(record.target);
      if (id && record.isIntersecting && !attemptedProfiles.has(id)) profileQueue.set(id, record.target);
      if (id && !record.isIntersecting) profileQueue.delete(id);
    }
    queueProfileLookup();
  }) : null;

  function queueProfileLookup() {
    if (signal.aborted || profileTimer || profileRunning || !profileQueue.size) return;
    profileTimer = setTimeout(async () => {
      profileTimer = null;
      const [id, card] = profileQueue.entries().next().value || [];
      if (!id) return;
      profileQueue.delete(id);
      if (!card.isConnected || signal.aborted) {
        queueProfileLookup();
        return;
      }
      const item = entries.get(id);
      const keys = Object.keys(LIVE_FIELDS).filter((key) => item && (item[key] == null || item[key] === ''));
      if (!item || !keys.length) {
        queueProfileLookup();
        return;
      }
      attemptedProfiles.add(id);
      profileRunning = true;
      try {
        const { profiles } = await fetchJson(urlFor('profiles', { ids: id, fields: keys.map((key) => LIVE_FIELDS[key]).join(',') }), { signal });
        if (signal.aborted || entries.get(id) !== item) return;
        let changed = false;
        for (const key of keys) {
          const value = profiles?.[id]?.[key];
          if (value != null && value !== '') {
            item[key] = value;
            changed = true;
          }
        }
        if (changed && card.isConnected && !card.contains(document.activeElement)) {
          observer.unobserve(card);
          observing.delete(card);
          card.replaceWith(renderCard(item));
        }
      } catch {
        // 已封存的欄位仍可瀏覽。
      } finally {
        profileRunning = false;
        queueProfileLookup();
      }
    }, 1200);
  }

  function saveViewed() {
    try {
      storage?.setItem(viewedKey(platform, targetId), JSON.stringify([...viewed]));
    } catch {
      announce('瀏覽器未能儲存檢視紀錄，本頁仍可使用。');
    }
  }

  function renderTabs() {
    for (const [tab, label] of Object.entries(TABS)) {
      const text = counts[tab] == null ? label : `${label} ${formatNumber(counts[tab])}`;
      if (!tabButtons.has(tab)) {
        const button = action(text, () => {
          if (state.tab !== tab) change({ tab });
        });
        tabButtons.set(tab, button);
        tabBar.append(button);
      }
      const button = tabButtons.get(tab);
      button.textContent = text;
      if (state.tab === tab) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    }
  }

  function updateProgress() {
    progress.replaceChildren(
      node('span', '', `已檢視 ${formatNumber(viewed.size)} / ${formatNumber(counts.all)}`),
      ...(state.tab === 'changes' ? [] : [node('span', '', `已載入排序欄位 ${formatNumber(sortCoverage.present)} / ${formatNumber(sortCoverage.total)}`)]),
      ...(!liveProfiles && state.tab !== 'changes' ? [node('span', '', '使用已封存的個人資料')] : []),
    );
    if (state.tab === 'mutual') {
      progress.append(node('span', '', '互追取兩份所選快照的成員 ID 交集。'));
    }
  }

  function renderCard(item) {
    const card = memberCard(item, platform, viewed.has(item.id), (id, mark, cardNode) => {
      if (viewed.has(id)) viewed.delete(id);
      else viewed.add(id);
      saveViewed();
      const isViewed = viewed.has(id);
      mark.textContent = isViewed ? '已檢視' : '標為已檢視';
      mark.setAttribute('aria-pressed', String(isViewed));
      cardNode.dataset.viewed = String(isViewed);
      if (state.viewed !== 'all') renderMembers();
      updateProgress();
    }, announce);
    if (observer && !attemptedProfiles.has(item.id)) {
      observing.set(card, item.id);
      observer.observe(card);
    }
    return card;
  }

  function resetGrid() {
    observer?.disconnect();
    observing.clear();
    profileQueue.clear();
    grid.replaceChildren();
  }

  function renderMembers(items = null) {
    if (items === null) resetGrid();
    grid.querySelector('.relationship-empty')?.remove();
    const cards = [...(items || entries.values())]
      .filter((item) => showMember(item.id, state.viewed, viewed)).map(renderCard);
    if (cards.length) grid.append(...cards);
    if (!grid.childElementCount) {
      grid.append(node('p', 'relationship-empty', '已載入的成員中沒有符合條件的結果。'));
    }
  }

  function parameters(current, offset, limit = 60) {
    const [sort, order] = current.sort.split(':');
    return { tab: current.tab, q: current.q, sort, order, offset, limit };
  }

  async function markFiltered() {
    if (!window.confirm('將目前篩選結果標為已檢視？')) return;
    const snapshot = { ...state };
    const ids = new Set();
    const observationKey = (payload) => ['followers', 'following'].map((kind) => payload.snapshots?.[kind]?.id).join('/');
    let offset = 0;
    let baseline;
    try {
      announce('正在讀取符合條件的成員。');
      while (!signal.aborted) {
        const payload = await fetchJson(urlFor('relationships/members', parameters(snapshot, offset, 200)), { signal });
        baseline ??= observationKey(payload);
        if (baseline !== observationKey(payload)) {
          announce('快照已更新，請重新套用檢視標記。');
          return;
        }
        for (const item of payload.items) {
          if (showMember(item.id, snapshot.viewed, viewed)) ids.add(item.id);
        }
        if (!payload.hasMore || !payload.items.length) break;
        offset += payload.items.length;
      }
      if (signal.aborted) return;
      for (const id of ids) viewed.add(id);
      saveViewed();
      if (state.tab !== 'changes') renderMembers();
      updateProgress();
      announce(`已標記 ${formatNumber(ids.size)} 位成員。`);
    } catch (error) {
      if (!signal.aborted) announce(error.message);
    }
  }

  function renderToolbar() {
    toolbar.replaceChildren();
    if (state.tab === 'changes') {
      toolbar.append(select('變動方向', { all: '全部', followers: '追蹤者', following: '追蹤中' }, state.kind,
        (kind) => change({ kind }, false)),
      select('變動動作', { all: '全部', ...ACTIONS }, state.action, (actionType) => change({ action: actionType }, false)));
      return;
    }
    const search = node('label', 'relationship-field relationship-search');
    const input = node('input');
    input.type = 'search';
    input.maxLength = 200;
    input.value = state.q;
    input.placeholder = '名稱、帳號或簡介';
    input.addEventListener('input', () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => change({ q: input.value.trim() }, false), 250);
    });
    search.append(node('span', '', '搜尋成員'), input);
    const details = node('details', 'relationship-filter');
    details.open = window.matchMedia('(min-width: 52rem)').matches;
    details.append(node('summary', '', '排序與檢視'));
    const options = node('div', 'relationship-filter-options');
    options.append(select('排序', SORTS, state.sort, (sort) => change({ sort }, false)),
      select('檢視狀態', { all: '全部', unviewed: '僅未檢視', viewed: '僅已檢視' }, state.viewed,
        (filter) => change({ viewed: filter }, false)));
    details.append(options);
    const batch = node('div', 'relationship-actions relationship-batch');
    batch.append(action('標記篩選結果', async (event) => {
      event.currentTarget.disabled = true;
      const button = event.currentTarget;
      try { await markFiltered(); } finally { button.disabled = false; }
    }), action('重設檢視紀錄', () => {
      if (!window.confirm('清除這個帳號的檢視紀錄？')) return;
      viewed.clear();
      saveViewed();
      renderMembers();
      updateProgress();
      announce('已清除檢視紀錄。');
    }, 'relationship-reset-action'));
    toolbar.append(search, details, batch);
  }

  function change(part, refreshToolbar = true) {
    if (Object.hasOwn(part, 'tab')) clearTimeout(searchTimer);
    state = { ...state, ...part };
    for (const [key, value, fallback] of [
      ['tab', state.tab, 'all'], ['q', state.q, ''], ['sort', state.sort, 'name:asc'],
      ['viewed', state.viewed, 'all'], ['direction', state.kind, 'all'], ['action', state.action, 'all'],
    ]) {
      if (value === fallback) query.delete(key);
      else query.set(key, value);
    }
    updateQuery(query);
    if (refreshToolbar) renderToolbar();
    renderTabs();
    load(false);
  }

  async function load(append) {
    activeRequest?.abort();
    const controller = new AbortController();
    activeRequest = controller;
    const requestSignal = anySignal([signal, controller.signal]);
    const current = { ...state };
    if (!append) {
      entries = new Map();
      next = 0;
      sortCoverage = { present: 0, total: 0 };
      resetGrid();
    }
    footer.replaceChildren();
    announce('正在讀取關係資料。');
    results.setAttribute('aria-busy', 'true');
    try {
      if (current.tab === 'changes') {
        const result = await fetchJson(urlFor('relationships/changes', { kind: current.kind, action: current.action }), { signal: requestSignal });
        if (requestSignal.aborted) return;
        counts.changes = result.total;
        grid.append(changeList(result, current.action));
      } else {
        let found = false;
        let pages = 0;
        const added = [];
        do {
          const result = await fetchJson(urlFor('relationships/members', parameters(current, next)), { signal: requestSignal });
          if (requestSignal.aborted) return;
          counts = { ...counts, ...result.counts };
          overview.replaceChildren(...['followers', 'following'].map((direction) => coverageCard(direction, result.snapshots[direction])));
          for (const item of result.items) {
            if (!entries.has(item.id)) added.push(item);
            entries.set(item.id, item);
            found ||= showMember(item.id, current.viewed, viewed);
          }
          next += result.items.length;
          sortCoverage.present += result.sortCoverage.present;
          sortCoverage.total += result.sortCoverage.total;
          hasMore = result.hasMore && !!result.items.length;
          pages += 1;
        } while (hasMore && !found && current.viewed !== 'all' && pages < 5);
        renderMembers(added);
        if (hasMore) footer.append(action('載入更多成員', () => load(true)));
      }
      renderTabs();
      updateProgress();
      announce('');
    } catch (error) {
      if (!requestSignal.aborted) {
        announce(error.message);
        footer.append(action('重試', () => load(append)));
      }
    } finally {
      if (activeRequest === controller) results.setAttribute('aria-busy', 'false');
    }
  }

  signal.addEventListener('abort', () => {
    clearTimeout(searchTimer);
    clearTimeout(profileTimer);
    observer?.disconnect();
  }, { once: true });
  renderTabs();
  renderToolbar();
  if (state.tab === 'changes') {
    fetchJson(urlFor('relationships/members', { limit: 1 }), { signal }).then((result) => {
      if (signal.aborted) return;
      counts = { ...counts, ...result.counts };
      renderTabs();
      updateProgress();
    }).catch(() => {});
  } else {
    fetchJson(urlFor('relationships/changes', { limit: 1 }), { signal }).then((result) => {
      if (signal.aborted || counts.changes != null) return;
      counts.changes = result.total;
      renderTabs();
    }).catch(() => {});
  }
  await load(false);
}
