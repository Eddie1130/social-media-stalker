import { fetchJson } from '../lib/api.js';
import { action, link, node } from '../lib/dom.js';
import { icon } from '../lib/icons.js';
import { accountPath, platforms } from '../lib/router.js';

const destinations = [
  ['/', '首頁', 'home'],
  ['/ig', 'Instagram', 'ig'],
  ['/x', 'X', 'x'],
  ['/tt', 'TikTok', 'tt'],
  ['/status', '狀態', 'status'],
];
const themeModes = ['system', 'light', 'dark'];
const themeLabels = { system: '跟隨系統', light: '淺色', dark: '深色' };
const themeIcons = { system: 'system', light: 'sun', dark: 'moon' };

function stored(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function store(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // The current page still supports the preference when storage is unavailable.
  }
}

function navLinks(nav) {
  return destinations.map(([path, label, iconName]) => {
    const anchor = link('', path, 'viewer-nav-link');
    const mark = node('span', 'viewer-nav-glyph');
    mark.append(icon(iconName));
    anchor.append(mark, node('span', 'viewer-nav-label', label));
    nav.append(anchor);
    return anchor;
  });
}

function heading(route) {
  if (route.name === 'status') return '監控狀態';
  if (route.name === 'relationships') return route.account ? `@${route.account} · 追蹤關係` : '追蹤關係';
  if (route.account) return `@${route.account}`;
  return platforms[route.platform] || 'Archive Viewer';
}

export function createShell(navigate) {
  const shell = node('div', 'viewer-shell');
  const header = node('header', 'viewer-header');
  const back = link('←', '/', 'viewer-back');
  back.setAttribute('aria-label', '返回上一層');
  const title = node('span', 'viewer-route-title');
  const headerActions = node('div', 'viewer-header-actions');
  const relation = link('追蹤關係', '/relationships', 'viewer-header-relations');
  const filter = action('篩選', () => shell.querySelector('[data-viewer-filter]')?.click(), 'viewer-header-filter');
  headerActions.append(relation, filter);
  header.append(back, title, headerActions);
  const sidebar = node('aside', 'viewer-sidebar');
  const asideHeader = node('div', 'viewer-sidebar-header');
  asideHeader.append(link('Archive Viewer', '/', 'viewer-wordmark'));
  let compact = stored('archive-viewer-sidebar') === 'compact';
  const sidebarToggle = action('', () => {
    compact = !compact;
    updateSidebar();
    store('archive-viewer-sidebar', compact ? 'compact' : 'full');
  }, 'viewer-sidebar-toggle');
  asideHeader.append(sidebarToggle);
  const sidebarNav = node('nav', 'viewer-sidebar-nav');
  sidebarNav.setAttribute('aria-label', '主要導覽');
  const accountNav = node('nav', 'viewer-account-nav');
  accountNav.setAttribute('aria-label', '快速切換帳號');
  const sidebarLinks = navLinks(sidebarNav);
  const relationshipNav = link('', '/relationships', 'viewer-nav-link');
  const relationshipGlyph = node('span', 'viewer-nav-glyph');
  relationshipGlyph.append(icon('relationships'));
  relationshipNav.append(relationshipGlyph, node('span', 'viewer-nav-label', '追蹤關係'));
  sidebarNav.append(relationshipNav);
  const mobileNav = node('nav', 'viewer-bottom-nav');
  mobileNav.setAttribute('aria-label', '行動版主要導覽');
  const mobileLinks = navLinks(mobileNav);
  const content = node('main', 'viewer-main');
  content.id = 'viewer-main';
  content.tabIndex = -1;
  const skip = link('跳至主要內容', '#viewer-main', 'viewer-skip');

  let theme = stored('archive-viewer-theme');
  if (!themeModes.includes(theme)) theme = 'system';
  const themeSelect = node('select', 'viewer-theme-select');
  themeSelect.setAttribute('aria-label', '外觀主題');
  for (const mode of themeModes) {
    const option = node('option', '', themeLabels[mode]);
    option.value = mode;
    themeSelect.append(option);
  }
  themeSelect.value = theme;
  themeSelect.addEventListener('change', () => {
    theme = themeSelect.value;
    document.documentElement.dataset.theme = theme;
    store('archive-viewer-theme', theme);
  });
  function cycleTheme() {
    themeSelect.value = themeModes[(themeModes.indexOf(theme) + 1) % themeModes.length];
    themeSelect.dispatchEvent(new Event('change'));
  }
  const mobileTheme = action('', cycleTheme, 'viewer-mobile-theme');
  const compactTheme = action('', cycleTheme, 'viewer-compact-theme');
  function updateThemeButtons() {
    const label = `切換主題，目前為${themeLabels[theme]}`;
    for (const button of [mobileTheme, compactTheme]) {
      button.replaceChildren(icon(themeIcons[theme]));
      button.setAttribute('aria-label', label);
      button.title = themeLabels[theme];
    }
  }
  themeSelect.addEventListener('change', updateThemeButtons);
  headerActions.append(mobileTheme);
  document.documentElement.dataset.theme = theme;
  updateThemeButtons();

  const sidebarFooter = node('div', 'viewer-sidebar-footer');
  sidebarFooter.append(themeSelect, compactTheme);
  sidebar.append(asideHeader, sidebarNav, accountNav, sidebarFooter);
  shell.append(skip, sidebar, header, content, mobileNav);

  function updateSidebar() {
    shell.classList.toggle('viewer-compact', compact);
    sidebarToggle.replaceChildren(icon(compact ? 'chevronRight' : 'chevronLeft'));
    sidebarToggle.setAttribute('aria-expanded', String(!compact));
    sidebarToggle.setAttribute('aria-label', compact ? '展開側欄' : '收合側欄');
    sidebarToggle.title = compact ? '展開側欄' : '收合側欄';
  }
  updateSidebar();

  let shortcutAt = 0;
  document.addEventListener('keydown', (event) => {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey ||
        event.target.closest?.('input,textarea,select,[contenteditable]') ||
        document.querySelector('dialog[open]')) return;
    if (event.key === '/') {
      const search = content.querySelector('[data-viewer-search], input[type="search"]');
      if (search) {
        event.preventDefault();
        search.focus();
      }
    } else if (event.key === 'g') {
      shortcutAt = Date.now();
    } else if (Date.now() - shortcutAt < 800 && ['h', 's'].includes(event.key)) {
      shortcutAt = 0;
      event.preventDefault();
      navigate(event.key === 'h' ? '/' : '/status');
    }
  });

  function update(route, signal) {
    shell.dataset.platform = route.platform || '';
    title.textContent = heading(route);
    relation.hidden = !route.account;
    relation.href = route.account ? accountPath(route.platform, route.account, { relationships: route.name !== 'relationships' }) : '/relationships';
    relation.textContent = route.name === 'relationships' ? '封存內容' : '追蹤關係';
    filter.hidden = true;
    back.hidden = route.name === 'home';
    back.href = route.name === 'relationships' && route.account
      ? accountPath(route.platform, route.account)
      : route.account ? `/${route.platform}` : '/';
    const sidebarSelected = route.name === 'relationships'
      ? '/relationships'
      : route.platform ? `/${route.platform}` : route.name === 'home' ? '/' : `/${route.name}`;
    const mobileSelected = route.platform ? `/${route.platform}` : route.name === 'home' ? '/' : `/${route.name}`;
    for (const anchor of [...sidebarLinks, relationshipNav]) {
      if (anchor.getAttribute('href') === sidebarSelected) anchor.setAttribute('aria-current', 'page');
      else anchor.removeAttribute('aria-current');
    }
    for (const anchor of mobileLinks) {
      if (anchor.getAttribute('href') === mobileSelected) anchor.setAttribute('aria-current', 'page');
      else anchor.removeAttribute('aria-current');
    }

    accountNav.replaceChildren();
    if (!route.platform) return;
    if (typeof window !== 'undefined' && typeof window.matchMedia === 'function' && !window.matchMedia('(min-width: 768px)').matches) {
      return;
    }
    fetchJson(`/api/accounts?platform=${route.platform}`, { signal }).then(({ items }) => {
      if (signal.aborted || !items?.length) return;
      accountNav.append(node('h2', '', '切換帳號'));
      for (const account of items) {
        const anchor = link(account.displayName || `@${account.username}`, accountPath(route.platform, account.username, { relationships: route.name === 'relationships' }), 'viewer-account-link');
        anchor.title = `@${account.username}`;
        if (route.account === account.username) anchor.setAttribute('aria-current', 'page');
        accountNav.append(anchor);
      }
    }).catch(() => {
      // Account switching is optional. The platform landing page handles retry.
    });
  }

  const filterObserver = new MutationObserver(() => {
    filter.hidden = !content.querySelector('[data-viewer-filter]');
  });
  filterObserver.observe(content, { childList: true, subtree: true });
  return { element: shell, content, update };
}
