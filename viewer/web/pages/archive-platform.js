import { fetchJson } from '../lib/api.js';
import { formatJst, formatNumber } from '../lib/format.js';
import { icon } from '../lib/icons.js';
import { observeVideo } from '../lib/media.js';
import { readFilters, writeFilters } from '../lib/router.js';
import { createEmbedToggle } from '../components/embed-toggle.js';
import { createFilterBar } from '../components/filter-bar.js';
import { openLightbox } from '../components/lightbox.js';

export function element(tag, className, ...children) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  for (const child of children.flat()) {
    if (child != null && typeof child !== 'boolean') node.append(child);
  }
  return node;
}

export function button(label, onClick, className = 'archive-button') {
  const node = element('button', className, label);
  node.type = 'button';
  node.addEventListener('click', onClick);
  return node;
}

export function link(label, href, className) {
  const node = element('a', className, label);
  node.href = href;
  return node;
}

export function localMediaUrl(value) {
  if (typeof value !== 'string') return '';
  return /^\/media\/[a-f0-9]{64}$/i.test(value) || /^\/api\/avatar\/(?:ig|x|tt|instagram|tiktok)\/(?!\.{1,2}$)[a-z\d._~-]+$/i.test(value)
    ? value : '';
}

export function avatar(account, className = 'archive-avatar') {
  const label = account.displayName || account.username;
  const wrapper = element('span', className, (label || '?').slice(0, 2).toUpperCase());
  const url = localMediaUrl(account.avatarUrl);
  if (url) {
    const image = element('img');
    image.src = url;
    image.alt = '';
    image.decoding = 'async';
    image.addEventListener('error', () => image.remove(), { once: true });
    wrapper.append(image);
  }
  wrapper.setAttribute('aria-hidden', 'true');
  return wrapper;
}

export function stat(label, value, destination, note) {
  const contents = element('span', 'archive-stat', element('strong', '', value),
    element('span', '', label), note && element('small', '', note));
  return destination ? link(contents, destination, 'archive-stat-link') : contents;
}

export function relationshipUrl(route, tab = '') {
  return `/${route.platform}/${encodeURIComponent(route.account)}/relationships${tab ? `?tab=${tab}` : ''}`;
}

function officialCount(account, field) {
  return account.officialCounts?.[field] ?? account.officialCounts?.statsV2?.[field];
}

function healthBadge(health) {
  if (!health) return null;
  const failed = health.failures > 0 || ['warning', 'error', 'failed', 'degraded'].includes(health.state);
  const active = health.state === 'ok' || Boolean(health.lastSuccess);
  const className = failed ? 'is-warning' : active ? 'is-ok' : 'is-unknown';
  const label = failed ? '監控異常' : active ? '監控正常' : '等待監控';
  return element('span', `archive-health ${className}`, label);
}

export function profile(context, accounts, { stats, openAvatar, openHeader } = {}) {
  const { account, route, name } = context;
  const selector = element('select', 'archive-profile-select');
  selector.setAttribute('aria-label', '切換封存帳號');
  const options = accounts.some(item => item.username === account.username)
    ? accounts : [account, ...accounts];
  for (const option of options) {
    const item = element('option', '', `@${option.username}`);
    item.value = option.username;
    item.selected = option.username === account.username;
    selector.append(item);
  }
  selector.addEventListener('change', () => context.navigate(`/${route.platform}/${encodeURIComponent(selector.value)}`));
  const picture = avatar(account);
  const pictureControl = openAvatar
    ? button(picture, openAvatar, 'archive-avatar-button') : picture;
  if (openAvatar) pictureControl.setAttribute('aria-label', '檢視歷史頭像');
  const counts = element('div', 'archive-profile-stats', stats?.(account) ?? [],
    stat('追蹤者', formatNumber(officialCount(account, 'followers')), relationshipUrl(route, 'followers'),
      account.officialCounts?.extra?.approximateFollowers ? '近似值' : account.officialCounts?.source === 'statsV2' ? 'statsV2' : null),
    stat('追蹤中', formatNumber(officialCount(account, 'following')), relationshipUrl(route, 'following'),
      account.officialCounts?.source === 'statsV2' ? 'statsV2' : null));
  const headerUrl = localMediaUrl(account.headerUrl);
  const card = element('header', `archive-profile${headerUrl ? ' has-banner' : ''}`);
  if (headerUrl) {
    const image = element('img');
    image.src = headerUrl;
    image.alt = '';
    image.decoding = 'async';
    const banner = openHeader
      ? button(image, openHeader, 'archive-profile-banner')
      : element('div', 'archive-profile-banner', image);
    if (openHeader) banner.setAttribute('aria-label', '檢視歷史橫幅');
    image.addEventListener('error', () => {
      banner.remove();
      card.classList.remove('has-banner');
    }, { once: true });
    card.append(banner);
  }
  card.append(
    element('div', 'archive-profile-picture', pictureControl),
    element('div', 'archive-profile-identity',
      element('p', 'archive-profile-label', `${name} 封存`),
      element('h1', '', account.displayName || `@${account.username}`),
      element('div', 'archive-profile-controls', selector, healthBadge(account.health),
        account.liveNow && element('span', 'archive-health is-warning', 'LIVE 直播中'),
        link('追蹤關係', relationshipUrl(route), 'archive-button archive-profile-relations'))),
    counts,
  );
  return card;
}

export function thumbnail(media, label = '封存媒體') {
  const wrapper = element('span', 'archive-thumbnail');
  const image = media?.find(file => file.type === 'image');
  const url = localMediaUrl(image?.url);
  if (url) {
    const node = element('img');
    node.src = url;
    node.alt = '';
    node.loading = 'lazy';
    node.decoding = 'async';
    node.addEventListener('error', () => wrapper.replaceChildren(element('span', 'archive-thumbnail-label', label)), { once: true });
    wrapper.append(node);
  } else if (label) {
    wrapper.append(element('span', 'archive-thumbnail-label', label));
  }
  return wrapper;
}

export function mediaNode(file, { signal, preload = 'none', muted = false, visible = true } = {}) {
  const url = localMediaUrl(file?.url);
  if (!url) return element('p', 'archive-media-missing', '沒有可播放的封存媒體');
  let node;
  if (file.type === 'image') {
    node = element('img');
    node.alt = file.alt || '';
    node.decoding = 'async';
    node.loading = 'lazy';
  } else {
    node = element(file.type === 'audio' ? 'audio' : 'video');
    node.controls = true;
    node.preload = preload;
    if (file.type === 'video') {
      node.muted = muted;
      node.playsInline = true;
      if (visible) observeVideo(node, { signal });
    }
    if (signal) signal.addEventListener('abort', () => unloadMedia(node), { once: true });
  }
  node.src = url;
  return node;
}

export function unloadMedia(node) {
  node.pause();
  node.removeAttribute('src');
  node.load();
}

export function releaseMedia(root) {
  for (const node of root.querySelectorAll('video, audio')) unloadMedia(node);
}

export function swipe(node, handle, { ignore = 'button, input, video[controls]' } = {}) {
  let start;
  function suppressClick(event) {
    event.preventDefault();
    event.stopImmediatePropagation();
  }
  node.addEventListener('pointerdown', event => {
    start = event.pointerType === 'touch' && !event.target.closest(ignore)
      ? [event.clientX, event.clientY] : null;
  });
  node.addEventListener('pointerup', event => {
    if (!start) return;
    const travel = event.clientX - start[0];
    if (Math.abs(travel) >= 45 && Math.abs(travel) > Math.abs(event.clientY - start[1]) * 1.3) {
      node.addEventListener('click', suppressClick, { once: true, capture: true });
      window.setTimeout(() => node.removeEventListener('click', suppressClick, true), 300);
      handle(travel < 0 ? 1 : -1);
    }
    start = null;
  });
  node.addEventListener('pointercancel', () => { start = null; });
}

export function nextIndex(current, step, length) {
  return Math.max(0, Math.min(current + step, length - 1));
}

export function carousel(media, { signal, muted = false, rememberMuted, autoPlay = false } = {}) {
  const deck = element('div', 'archive-carousel');
  const stageWrap = element('div', 'archive-carousel-frame');
  const stage = element('div', 'archive-carousel-stage');
  const status = element('span', 'archive-carousel-index');
  status.setAttribute('aria-live', 'polite');
  let index = 0;
  let mediaController;
  const previous = button(icon('chevronLeft'), () => setIndex(index - 1), 'archive-carousel-nav is-prev');
  previous.setAttribute('aria-label', '上一張');
  const next = button(icon('chevronRight'), () => setIndex(index + 1), 'archive-carousel-nav is-next');
  next.setAttribute('aria-label', '下一張');
  const dots = media.length > 1 && media.length <= 12
    ? element('div', 'archive-carousel-dots', media.map((_, dotIndex) => {
      const dot = button('', () => setIndex(dotIndex), 'archive-carousel-dot');
      dot.setAttribute('aria-label', `第 ${dotIndex + 1} 張`);
      return dot;
    }))
    : null;
  const cancelMedia = () => mediaController?.abort();
  signal?.addEventListener('abort', cancelMedia, { once: true });
  function setIndex(target) {
    index = nextIndex(target, 0, media.length);
    cancelMedia();
    mediaController = new AbortController();
    const file = media[index];
    const node = mediaNode(file, { signal: mediaController.signal, muted });
    if (node instanceof HTMLVideoElement && autoPlay) node.autoplay = true;
    if (file?.type === 'image') {
      const zoom = button(node, () => openLightbox(media, { index, signal }), 'archive-carousel-zoom');
      zoom.setAttribute('aria-label', '放大封存圖片');
      stage.replaceChildren(zoom);
    } else {
      node.addEventListener('volumechange', () => {
        muted = node.muted;
        rememberMuted?.(muted);
      });
      stage.replaceChildren(node);
    }
    previous.disabled = index === 0;
    next.disabled = index >= media.length - 1;
    status.textContent = `${index + 1} / ${media.length}`;
    if (dots) {
      [...dots.children].forEach((dot, dotIndex) => {
        dot.setAttribute('aria-current', dotIndex === index ? 'true' : 'false');
      });
    }
  }
  stage.addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight'].includes(event.key) || event.target instanceof HTMLMediaElement) return;
    event.preventDefault();
    setIndex(index + (event.key === 'ArrowRight' ? 1 : -1));
  });
  swipe(stage, step => setIndex(index + step), { ignore: 'button:not(.archive-carousel-zoom), input, video[controls]' });
  stageWrap.append(stage);
  if (media.length > 1) stageWrap.append(previous, next);
  deck.append(stageWrap);
  if (media.length > 1) deck.append(element('div', 'archive-carousel-controls', dots, status));
  setIndex(0);
  return deck;
}

export function archiveEmbed(item, renderArchive, { signal, onModeChange } = {}) {
  let lifetime;
  signal?.addEventListener('abort', () => lifetime?.abort(), { once: true });
  return createEmbedToggle({
    sourceUrl: item.sourceUrl,
    embedUrl: item.embedUrl,
    renderArchive: () => {
      lifetime?.abort();
      lifetime = new AbortController();
      return renderArchive(lifetime.signal);
    },
    onModeChange: mode => {
      if (mode === 'official') lifetime?.abort();
      onModeChange?.(mode);
    },
  });
}

export function caption(text) {
  return element('p', 'archive-caption', text || '');
}

export function postTime(item) {
  const time = element('time', 'archive-post-time', formatJst(item.publishedAt));
  if (item.publishedAt) time.dateTime = item.publishedAt;
  return time;
}

export function openDialog(title, signal, className) {
  const controller = new AbortController();
  const dialog = element('dialog', `archive-dialog ${className}`);
  dialog.setAttribute('aria-label', title);
  const close = button(icon('close'), () => dialog.close(), 'archive-dialog-close');
  close.setAttribute('aria-label', '關閉');
  close.title = '關閉';
  const abort = () => dialog.close();
  dialog.addEventListener('click', (event) => {
    if (event.target === dialog) dialog.close();
  });
  dialog.addEventListener('close', () => {
    controller.abort();
    signal?.removeEventListener('abort', abort);
    dialog.remove();
  }, { once: true });
  signal?.addEventListener('abort', abort, { once: true });
  document.body.append(dialog);
  return { dialog, close, signal: controller.signal, show: () => dialog.showModal() };
}

function selected(values, value) {
  return values.find(item => item.value === value) ?? values[0];
}

export function filterPostsParams(query, filters, tabKinds, account, platform, offset) {
  const params = writeFilters(query, filters);
  params.delete('view');
  params.delete('tab');
  params.set('platform', platform);
  params.set('account', account);
  params.set('offset', String(offset));
  params.set('limit', '30');
  if (tabKinds?.length) {
    const chosen = params.get('kind')?.split(',').filter(Boolean) || [];
    const applicable = chosen.length ? tabKinds.filter(kind => chosen.includes(kind)) : tabKinds;
    if (!applicable.length) return null;
    params.set('kind', applicable.join(','));
  }
  return params;
}

export async function mountPlatform(context, config) {
  const { container, route, signal, updateQuery } = context;
  const root = element('div', `archive-platform ${route.platform}-archive`);
  const profileSlot = element('div', 'archive-profile-slot');
  const supplement = element('div', 'archive-supplement');
  const body = element('div', 'archive-posts');
  const announce = element('p', 'archive-items-status');
  announce.setAttribute('role', 'status');
  const more = button('載入更多', () => load(items.length), 'archive-button archive-more');
  more.hidden = true;
  let query = new URLSearchParams(route.query);
  let tab = selected(config.tabs, query.get('tab'));
  let view = config.views?.length ? selected(config.views, query.get('view')) : null;
  let filters = readFilters(query);
  let request;
  let contentController;
  let items = [];
  let account = { username: route.account, countsByKind: {} };
  const renderDetails = (extra = {}) => ({
    tab: tab.value,
    view: view?.value,
    account,
    signal: contentController.signal,
    routeSignal: signal,
    selectView,
    allItems: items,
    ...extra,
  });
  const rerenderItems = () => {
    contentController?.abort();
    contentController = new AbortController();
    body.replaceChildren();
    if (items.length) {
      config.renderItems(body, items, renderDetails());
    }
  };
  signal.addEventListener('abort', () => {
    request?.abort();
    contentController?.abort();
  }, { once: true });

  function persist() {
    query = writeFilters(query, filters);
    for (const [key, value, defaultValue] of [
      ['tab', tab.value, config.tabs[0].value],
      ['view', view?.value, config.views?.[0].value],
    ]) {
      if (value && value !== defaultValue) query.set(key, value);
      else query.delete(key);
    }
    updateQuery(query);
  }

  const filter = createFilterBar({
    platform: route.platform,
    kinds: config.kinds,
    extraControls: config.extraControls,
    initialState: filters,
    signal,
    onChange: (state) => {
      filters = state;
      persist();
      load();
    },
  });

  const tabs = element('div', 'archive-content-tabs');
  tabs.setAttribute('role', 'group');
  tabs.setAttribute('aria-label', '內容分頁');
  const views = element('div', 'archive-view-modes');
  views.setAttribute('role', 'group');
  views.setAttribute('aria-label', '檢視模式');
  function updateControls() {
    tabs.replaceChildren(...config.tabs.map(option => {
      const node = button(option.label, () => changeTab(option.value), 'archive-tab');
      node.setAttribute('aria-pressed', String(tab === option));
      return node;
    }));
    views.replaceChildren(...(config.views || []).map(option => {
      const node = button(option.label, () => selectView(option.value));
      node.setAttribute('aria-pressed', String(view === option));
      return node;
    }));
  }
  function selectView(value) {
    const chosen = selected(config.views, value);
    if (view === chosen) return;
    view = chosen;
    for (const [index, control] of [...views.children].entries()) {
      control.setAttribute('aria-pressed', String(config.views[index] === view));
    }
    persist();
    rerenderItems();
  }
  function changeTab(value) {
    tab = selected(config.tabs, value);
    for (const [index, control] of [...tabs.children].entries()) {
      control.setAttribute('aria-pressed', String(config.tabs[index] === tab));
    }
    persist();
    load();
  }
  updateControls();

  async function load(offset = 0) {
    request?.abort();
    request = new AbortController();
    const { signal: requestSignal } = request;
    const prepared = filterPostsParams(query, filters, tab.kinds, route.account, route.platform, offset);
    const params = prepared && config.transformParams ? config.transformParams(prepared, tab.value) : prepared;
    if (!offset) {
      items = [];
      rerenderItems();
    }
    announce.textContent = '正在載入封存內容…';
    more.hidden = true;
    body.setAttribute('aria-busy', 'true');
    try {
      const result = params
        ? await fetchJson(`/api/posts?${params}`, { signal: requestSignal })
        : { items: [], total: 0, facets: {}, hasMore: false };
      await profileReady;
      if (requestSignal.aborted) return;
      const added = result.items || [];
      if (!offset) {
        items = [...added];
        filter.setResults(result);
        rerenderItems();
      } else {
        const startIndex = items.length;
        items.push(...added);
        filter.setResults(result);
        if (added.length) {
          if (config.appendItems && contentController && !contentController.signal.aborted && body.childElementCount > 0) {
            config.appendItems(body, added, renderDetails({ startIndex }));
          } else {
            rerenderItems();
          }
        }
      }
      announce.textContent = items.length ? '' : '此分頁沒有符合條件的封存內容。';
      more.textContent = '載入更多';
      more.hidden = !result.hasMore;
    } catch {
      if (requestSignal.aborted) return;
      announce.textContent = '封存內容暫時無法讀取。';
      more.textContent = '重試';
      more.hidden = false;
    } finally {
      if (!requestSignal.aborted) body.setAttribute('aria-busy', 'false');
    }
  }

  function showProfile(accounts) {
    profileSlot.replaceChildren(profile({ ...context, account, name: config.name }, accounts, {
      stats: config.stats,
      openAvatar: config.avatarTab ? () => changeTab(config.avatarTab) : null,
      openHeader: config.headerTab ? () => changeTab(config.headerTab) : null,
    }));
  }
  showProfile([]);
  root.append(profileSlot, supplement, filter, element('div', 'archive-post-nav', tabs, views),
    body, announce, more);
  container.append(root);
  const loadProfile = async () => {
    try {
      const result = await fetchJson(`/api/accounts?platform=${route.platform}`, { signal });
      if (signal.aborted) return;
      const accounts = result.items || [];
      account = accounts.find(candidate => candidate.username.toLowerCase() === route.account.toLowerCase()) ?? account;
      showProfile(accounts);
    } catch {
      if (!signal.aborted) profileSlot.append(element('p', 'archive-items-status', '帳號統計暫時無法讀取。'));
    }
  };
  const loadSupplement = async () => {
    if (!config.supplement) return;
    try {
      await profileReady;
      if (signal.aborted) return;
      await config.supplement(supplement, { ...context, account });
    } catch {
      if (!signal.aborted) supplement.replaceChildren(element('p', 'archive-items-status', '其他封存內容暫時無法讀取。'));
    }
  };
  const profileReady = loadProfile();
  await Promise.all([load(), profileReady, loadSupplement()]);
}
