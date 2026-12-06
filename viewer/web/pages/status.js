import { fetchJson } from '../lib/api.js';
import { action, link, node } from '../lib/dom.js';
import { formatBytes, formatJst, formatNumber, formatRelative } from '../lib/format.js';
import { accountPath } from '../lib/router.js';

const states = {
  healthy: '正常', degraded: '部分降級', stale: '狀態過舊', error: '異常', disabled: '已停用',
};
const overallLabels = { healthy: '全部正常', degraded: '部分降級', error: '存在異常' };
const completenessLabels = {
  exact: '完整', near_complete: '準完整', capped: '平台名單上限',
  privacy_restricted: '隱私限制', partial: '部分',
};
const completenessTones = {
  exact: 'healthy', near_complete: 'healthy', capped: 'degraded',
  privacy_restricted: 'error', partial: 'degraded',
};
const streamNames = {
  posts: '貼文', reels: 'Reels', highlights: '精選', avatar: '頭像', captions: '文案',
  post: '作品', repost: '轉發', story: '限時動態', profile: '個人資料', like: '讚好',
};
const phases = {
  starting: '啟動中', running: '運行中', watching: '監看中', polling: '監看中', fetching: '擷取中',
  waiting: '等待排程', restarting: '重新啟動中', stopped: '已停止', fatal: '無法執行', manual: '需要手動操作',
  idle: '未開播', offline: '未開播', checking: '檢查直播中', live: '直播中', recording: '錄影中',
  downloading: '下載中', error: '異常', failed: '失敗', retry: '等待重試', ready: '就緒',
  ok: '正常', queued: '排隊中', working: '執行中', importing: '匯入中', rendering: '處理媒體中',
  complete: '已完成', partial: '部分完成', archive: '封存中', finished: '已完成',
  needs_start: '缺少起始日期', cancelled: '已取消', not_configured: '尚未配置',
  search: '搜尋中', resolve: '辨識帳號', timeline_posts: '擷取時間軸貼文',
  timeline_media: '擷取時間軸媒體', export: '匯出回補資料',
};
const flags = {
  telegramOk: ['Telegram 正常', 'Telegram 異常'], archiveOk: ['封存正常', '封存異常'],
  catalogOk: ['索引來源正常', '索引來源異常'], pollOk: ['輪詢正常', '輪詢異常'],
  ready: ['索引就緒', '索引準備中'],
  manualRequired: ['需要手動操作'], storageBlocked: ['封存儲存受阻'], lastRefreshFailed: ['上次索引更新失敗'],
};
const coverageLabels = {
  mainGridPosts: '主網格', reelsOnlyPosts: '僅 Reels', unknownGridPosts: '未分類貼文',
  highlightSets: '精選組數', highlightMedia: '精選媒體', avatarVersions: '頭像版本',
  uniquePosts: '不重複貼文', nonRepostPosts: '非轉發貼文', reposts: '轉發', ownMediaPosts: '自有媒體貼文',
  post: '作品', repost: '轉發', story: '限時動態', profile: '個人資料', like: '讚好',
};
const officialLabels = {
  posts: '貼文／作品', mediaPosts: '媒體貼文', followers: '追蹤者', following: '追蹤中',
  likes: '讚好', hearts: '獲得的讚', listed: '加入名單',
};
const filters = { all: '全部', attention: '異常或過舊', running: '回補／下載中', pending: '待下載' };
const percent = new Intl.NumberFormat('zh-Hant', { style: 'percent', maximumFractionDigits: 1 });

export function statusLabel(status) {
  return states[status] || '未知';
}

export function selectAccounts(platforms, { platform = 'all', status = 'all', query = '' } = {}) {
  const keyword = query.trim().replace(/^@/, '').toLowerCase();
  return Object.entries(platforms).flatMap(([key, group]) => {
    if (platform !== 'all' && key !== platform) return [];
    return group.accounts
      .filter(account => account.username.toLowerCase().includes(keyword)
        && (status !== 'attention' || ['error', 'stale', 'degraded'].includes(account.status))
        && (status !== 'pending' || account.pending > 0)
        && (status !== 'running' || account.backfilling || account.pending > 0))
      .map(account => ({ ...account, platform: key, platformTitle: group.title }));
  });
}

export function coveragePairs(account) {
  const pairs = {
    ig: [['主網格', 'mainGridPosts', 'posts']],
    x: [['貼文', 'uniquePosts', 'posts'], ['自有媒體貼文', 'ownMediaPosts', 'mediaPosts']],
    tt: [['作品', 'post', 'posts']],
  };
  const selected = pairs[account.platform] || [];
  if (account.platform === 'tt' && account.streams.like?.publicLikes === true) {
    selected.push(['讚好', 'like', 'likes']);
  }
  return selected.filter(([, actual, estimate]) => Number.isFinite(account.coverage[actual]) && Number.isFinite(account.officialCounts[estimate]))
    .map(([label, actual, estimate]) => [label, account.coverage[actual], account.officialCounts[estimate]]);
}

function statusBadge(status, label = statusLabel(status)) {
  const tone = Object.hasOwn(states, status) ? status : 'disabled';
  return node('span', `status-badge status-badge--${tone}`, label);
}

function pairList(entries, className = 'status-facts') {
  const dl = node('dl', className);
  for (const [label, value] of entries) {
    if (value == null) continue;
    const group = node('div');
    const dd = node('dd');
    if (value instanceof Node) dd.append(value);
    else dd.textContent = String(value);
    group.append(node('dt', '', label), dd);
    dl.append(group);
  }
  return dl;
}

function jstWithAge(value, now) {
  return value == null ? '—' : `${formatJst(value)} · ${formatRelative(value, now)}`;
}

function stackedTime(value, now) {
  if (value == null) return '—';
  const wrap = node('span', 'status-time-stack');
  wrap.append(
    node('span', 'status-time-age', formatRelative(value, now)),
    node('span', 'status-time-abs', formatJst(value)),
  );
  return wrap;
}

function showPhase(value) {
  return phases[value] || value || '—';
}

function serviceCard(service, now) {
  const { id, index, avatarCache } = service;
  const card = node('article', 'status-service');
  const heading = node('div', 'status-service-heading');
  heading.append(node('h3', '', service.name), statusBadge(service.status));
  const facts = [
    ['目前階段', showPhase(service.phase)],
    ['最後心跳', stackedTime(service.lastHeartbeatAt, now)],
    ['過舊門檻', `${formatNumber(service.staleThresholdMs / 1000)} 秒`],
    ['未解除異常', formatNumber(service.activeIssues)],
    ['工作期限', service.workerDeadline ? formatJst(service.workerDeadline) : null],
    ['最近檢查', service.lastCheckAt ? stackedTime(service.lastCheckAt, now) : null],
    ['最後輪詢', service.lastPollAt ? stackedTime(service.lastPollAt, now) : null],
  ];
  if (index) {
    facts.push(['封存篇數', formatNumber(index.totalPosts)], ['索引帳號', formatNumber(index.totalAccounts)],
      ['略過筆數／帳號', `${formatNumber(index.skippedRecords)} ／ ${formatNumber(index.skippedAccounts)}`],
      ['索引成功', stackedTime(index.lastSuccess, now)]);
  }
  if (avatarCache) {
    facts.push(['頭像快取', `${formatNumber(avatarCache.files)} 檔 · ${formatBytes(avatarCache.bytes)}`],
      ['快取清理', avatarCache.lastPruneAt ? formatJst(avatarCache.lastPruneAt) : null]);
  }
  card.append(heading, node('p', 'status-service-id', id), pairList(facts));
  const markers = node('ul', 'status-markers');
  for (const [key, state] of Object.entries(service.flags)) {
    if (typeof state !== 'boolean' || !Object.hasOwn(flags, key)) continue;
    const label = flags[key][state ? 0 : 1];
    if (!label) continue;
    markers.append(node('li', ['manualRequired', 'storageBlocked', 'lastRefreshFailed'].includes(key) || (!state && key !== 'ready') ? 'status-marker--warn' : '', label));
  }
  if (markers.childElementCount) card.append(markers);
  return card;
}

function configuredFlag(value) {
  return value === true ? '是' : (value === false ? '否' : '—');
}

function igFacts(stream) {
  return [
    ['基線建立', configuredFlag(stream.baseline)], ['歷史完成', configuredFlag(stream.historyCompleted)],
    ['回補', configuredFlag(stream.backfill)], ['待續頁', configuredFlag(stream.cursorPending)],
    ['待掃描', formatNumber(stream.todo)], ['發現媒體／記錄', formatNumber(stream.discovered)],
    ['待寫入', formatNumber(stream.pending)], ['失敗', formatNumber(stream.failures)],
  ];
}

function ttFacts(stream) {
  return [
    ['目前階段', showPhase(stream.phase)], ['基線建立', configuredFlag(stream.baseline)],
    ['回補', configuredFlag(stream.backfill)], ['已就緒', formatNumber(stream.ready)],
    ['待下載', formatNumber(stream.pending)], ['待補查', formatNumber(stream.unresolved)],
    ['最後成功', formatJst(stream.lastSuccess)], ['連續失敗', formatNumber(stream.consecutiveFailures)],
    ['新鮮度', stream.stale ? '狀態過舊' : null], ['異常代碼', stream.reason],
    ['讚好清單', stream.publicLikes === false ? '僅本人可見' : null],
  ];
}

function subsection(title, content) {
  const section = node('section', 'status-detail-section');
  section.append(node('h4', '', title), content);
  return section;
}

function showStreams(account) {
  const list = node('div', 'status-streams');
  for (const [name, stream] of Object.entries(account.streams)) {
    const item = node('div', 'status-stream');
    item.append(node('h5', '', streamNames[name] || name), pairList(account.platform === 'ig' ? igFacts(stream) : ttFacts(stream)));
    list.append(item);
  }
  return subsection('分串流進度', list);
}

function showJobs(jobs) {
  const list = node('ul', 'status-jobs');
  for (const job of jobs) {
    const item = node('li', 'status-job');
    const name = `${job.start || '最早日期'} 至 ${job.end || '最新日期'}`;
    item.append(node('h5', '', name), pairList([
      ['狀態', showPhase(job.status)], ['階段', showPhase(job.phase)], ['匯入貼文', formatNumber(job.importedPosts)],
      ['更新時間', formatJst(job.progressUpdatedAt)],
      ['完成區段／總數', `${formatNumber(job.progress.completedWindows)} ／ ${formatNumber(job.progress.totalWindows)}`],
      ['部分完成區段', formatNumber(job.progress.partialWindows)], ['失敗區段', formatNumber(job.progress.failedWindows)],
      ['封存篇數／總數', job.archive.total != null ? `${formatNumber(job.archive.done)} ／ ${formatNumber(job.archive.total)}` : null],
    ]));
    list.append(item);
  }
  return subsection('歷史回補任務', list.childElementCount ? list : node('p', 'status-muted', '目前沒有回補任務。'));
}

function completenessBadge(value) {
  if (!value) return '—';
  const label = completenessLabels[value] || value;
  const tone = completenessTones[value] || 'disabled';
  return statusBadge(tone, label);
}

function showRelationships(relationships) {
  const list = node('div', 'status-relations');
  for (const [kind, label] of [['followers', '追蹤者'], ['following', '追蹤中']]) {
    const snapshot = relationships[kind];
    const item = node('div', 'status-relation');
    item.append(node('h5', '', label));
    if (!snapshot) {
      item.append(node('p', 'status-muted', '尚無快照。'));
    } else {
      const ratio = snapshot.coverageRatio;
      if (Number.isFinite(ratio)) {
        const progress = node('progress', 'status-coverage');
        progress.max = 1;
        progress.value = Math.min(ratio, 1);
        progress.setAttribute('aria-label', `${label}覆蓋率`);
        item.append(progress);
      }
      item.append(pairList([
        ['已封存／預期', `${formatNumber(snapshot.archived)} ／ ${formatNumber(snapshot.expected)}`],
        ['覆蓋率', Number.isFinite(ratio) ? percent.format(ratio) : '—'],
        ['完整度', completenessBadge(snapshot.completeness)], ['最近觀測', formatJst(snapshot.observedAt)],
      ]));
    }
    list.append(item);
  }
  return subsection('追蹤關係快照', list);
}

function showCounts(account) {
  const counts = node('div', 'status-counts');
  const sides = [
    ['封存統計', account.coverage, coverageLabels],
    ['官方參考', account.officialCounts, officialLabels],
  ];
  for (const [heading, values, labels] of sides) {
    const side = node('div');
    side.append(node('h5', '', heading));
    const entries = Object.entries(labels).filter(([key]) => Number.isFinite(values[key]))
      .map(([key, label]) => [label, `${formatNumber(values[key])}${key === 'followers' && values.approximateFollowers === true ? '（近似值）' : ''}`]);
    if (heading === '官方參考' && values.observedAt) entries.push(['觀測時間', formatJst(values.observedAt)]);
    side.append(entries.length ? pairList(entries) : node('p', 'status-muted', '尚無計數。'));
    counts.append(side);
  }
  return subsection('封存與官方數目', counts);
}

function accountCard(account, open, toggled) {
  const card = node('article', 'status-account');
  const details = node('details');
  const header = node('summary', 'status-account-summary');
  const identity = node('span', 'status-account-identity');
  identity.append(node('strong', '', `@${account.username}`), node('span', '', account.platformTitle));
  const coverage = coveragePairs(account)
    .map(([label, current, expected]) => `${label} ${formatNumber(current)} ／ ${formatNumber(expected)}`).join(' · ');
  header.append(identity, statusBadge(account.status), node('span', 'status-account-progress', account.progressLabel),
    node('span', 'status-account-pending', `待下載 ${formatNumber(account.pending)}`), node('span', 'status-account-coverage', coverage));
  details.append(header);
  details.open = open;
  details.addEventListener('toggle', () => toggled(details.open));
  details.append(pairList([
    ['最後成功', formatJst(account.lastSuccessAt)], ['失敗次數', formatNumber(account.failures)],
    ['異常代碼', account.reason],
    ['初次封存', account.archived ? '已完成' : '等待完成或確認'],
    ['通知', account.muted === true ? '靜音' : null],
    ['監控', account.monitorEnabled === false ? '已停用' : null],
  ], 'status-facts status-account-facts'));
  if (Object.keys(account.streams).length) details.append(showStreams(account));
  details.append(showCounts(account));
  if (account.platform === 'x') details.append(showJobs(account.historyJobs || []));
  if (account.live) {
    const live = account.live;
    details.append(subsection('TikTok LIVE', pairList([
      ['狀態', statusLabel(live.status)], ['階段', showPhase(live.phase)],
      ['最後心跳', formatJst(live.lastHeartbeatAt)],
    ])));
  }
  details.append(showRelationships(account.relationships));
  const links = node('div', 'status-account-links');
  links.append(
    link('瀏覽封存', accountPath(account.platform, account.username), 'status-account-link'),
    link('追蹤關係', accountPath(account.platform, account.username, { relationships: true }), 'status-account-link'),
  );
  card.append(details, links);
  return card;
}

export async function renderPage({ container, signal }) {
  const page = node('div', 'status-dashboard');
  const header = node('header', 'status-dashboard-header');
  const title = node('h1', '', '監控狀態');
  const timestamp = node('p', 'status-muted', '正在讀取監控狀態…');
  const toolbar = node('div', 'status-controls');
  const refresh = action('立即重新整理', () => void reload(), 'status-refresh');
  const polling = node('input');
  polling.type = 'checkbox';
  polling.checked = true;
  const toggle = node('label', 'status-auto', '自動更新（30 秒）');
  toggle.prepend(polling);
  toolbar.append(refresh, toggle);
  header.append(title, timestamp, toolbar);

  const warning = node('div', 'status-warning');
  warning.hidden = true;
  warning.setAttribute('role', 'status');
  const banner = node('section', 'status-banner');
  const services = node('section', 'status-services');
  services.append(node('h2', '', '服務節點'));
  const serviceGrid = node('div', 'status-service-grid');
  services.append(serviceGrid);

  const accounts = node('section', 'status-accounts');
  accounts.append(node('h2', '', '監控帳號'));
  const accountFilters = node('div', 'status-account-filters');
  const tabs = node('div', 'status-tabs status-platform-tabs');
  tabs.setAttribute('role', 'group');
  tabs.setAttribute('aria-label', '平台');
  const search = node('input', 'status-account-search');
  search.type = 'search';
  search.setAttribute('aria-label', '搜尋帳號');
  search.placeholder = '搜尋帳號';
  const pills = node('div', 'status-tabs status-filter-pills');
  pills.setAttribute('role', 'group');
  pills.setAttribute('aria-label', '狀態篩選');
  const accountList = node('div', 'status-account-list');
  accountFilters.append(tabs, search, pills);
  accounts.append(accountFilters, accountList);

  const selection = { platform: 'all', status: 'all', query: '' };
  const expanded = new Set();
  let data;
  let pending = false;
  let timer;
  function renderAccounts() {
    if (!data) return;
    const visible = selectAccounts(data.platforms, selection);
    const cards = visible.map(account => {
      const key = `${account.platform}/${account.username}`;
      return accountCard(account, expanded.has(key), open => {
        if (open) expanded.add(key);
        else expanded.delete(key);
      });
    });
    accountList.replaceChildren(...(cards.length ? cards : [node('p', 'status-muted status-empty', '沒有符合條件的帳號。')]));
  }
  function choices(parent, values, key) {
    for (const [value, label] of Object.entries(values)) {
      const button = action(label, () => {
        selection[key] = value;
        for (const sibling of parent.children) sibling.setAttribute('aria-pressed', String(sibling === button));
        renderAccounts();
      });
      button.setAttribute('aria-pressed', String(selection[key] === value));
      parent.append(button);
    }
  }
  choices(tabs, { all: '全部平台', ig: 'Instagram', x: 'X', tt: 'TikTok' }, 'platform');
  choices(pills, filters, 'status');
  search.addEventListener('input', () => {
    selection.query = search.value;
    renderAccounts();
  });
  function renderData() {
    const { generatedAt, summary } = data;
    timestamp.textContent = `更新於 ${jstWithAge(generatedAt, Date.now())}`;
    warning.hidden = !summary.readErrors.length;
    warning.textContent = warning.hidden ? '' : `部分監控資料無法讀取 · ${summary.readErrors.join('、')}`;
    banner.dataset.status = summary.overallStatus || 'healthy';
    banner.replaceChildren(statusBadge(summary.overallStatus, overallLabels[summary.overallStatus]), pairList([
      ['正常服務', `${formatNumber(summary.healthyServices)} ／ ${formatNumber(summary.totalServices)}`],
      ['受監控帳號', formatNumber(summary.totalAccounts)], ['未解除異常', formatNumber(summary.activeIssues)],
      ['待下載媒體', formatNumber(summary.totalPending)],
    ], 'status-totals'));
    serviceGrid.replaceChildren(...data.services.map(service => serviceCard(service, generatedAt)));
    renderAccounts();
    banner.hidden = services.hidden = accounts.hidden = false;
  }

  function schedule() {
    clearTimeout(timer);
    if (!signal.aborted && polling.checked && !document.hidden) timer = setTimeout(() => void reload(), 30_000);
  }
  async function reload() {
    if (pending || signal.aborted) return;
    clearTimeout(timer);
    pending = refresh.disabled = true;
    refresh.textContent = '正在更新…';
    try {
      const result = await fetchJson('/api/status', { signal });
      if (signal.aborted) return;
      data = result;
      renderData();
    } catch {
      if (signal.aborted) return;
      warning.hidden = false;
      warning.textContent = data ? '更新失敗。畫面保留上一次成功讀取的資料，可使用「立即重新整理」重試。'
        : '無法讀取監控資料，請使用「立即重新整理」重試。';
      if (!data) timestamp.textContent = '尚未取得監控資料';
    } finally {
      pending = refresh.disabled = false;
      refresh.textContent = '立即重新整理';
      schedule();
    }
  }
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && polling.checked) void reload();
    else clearTimeout(timer);
  }, { signal });
  polling.addEventListener('change', () => {
    if (polling.checked && !document.hidden) void reload();
    else clearTimeout(timer);
  });
  signal.addEventListener('abort', () => clearTimeout(timer), { once: true });
  banner.hidden = services.hidden = accounts.hidden = true;
  page.append(header, warning, banner, services, accounts);
  container.replaceChildren(page);
  await reload();
}
