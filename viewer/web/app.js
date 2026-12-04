import { createShell } from './components/shell.js';
import { emptyView, errorView, loadingView } from './components/state-views.js';
import { node } from './lib/dom.js';
import { parseRoute, platforms } from './lib/router.js';

const modules = {
  home: () => import('./pages/home.js'),
  accounts: () => import('./pages/home.js'),
  status: () => import('./pages/status.js'),
  relationships: () => import('./pages/relationships.js'),
  ig: () => import('./pages/instagram.js'),
  x: () => import('./pages/x.js'),
  tt: () => import('./pages/tiktok.js'),
};
const shell = createShell(navigate);
document.querySelector('#viewer').append(shell.element);

let active;
async function render({ focus = false } = {}) {
  active?.abort();
  active = new AbortController();
  const { signal } = active;
  const route = parseRoute(location.href);
  const container = node('div', 'viewer-page');
  const title = route.account ? `@${route.account}` : platforms[route.platform];
  document.title = `${title ? `${title} · ` : ''}Archive Viewer`;
  shell.content.replaceChildren(container);
  shell.update(route, signal);
  if (focus) shell.content.focus({ preventScroll: true });
  const load = modules[route.name === 'archive' ? route.platform : route.name];
  if (!load) {
    container.append(emptyView('找不到頁面'));
    return;
  }
  container.append(loadingView());
  function updateQuery(query) {
    if (signal.aborted) return;
    const url = new URL(location.href);
    url.search = new URLSearchParams(query).toString();
    history.replaceState(history.state, '', url);
  }
  try {
    const { renderPage } = await load();
    if (!signal.aborted) {
      container.replaceChildren();
      await renderPage({ container, route, signal, navigate, updateQuery });
    }
  } catch (error) {
    if (!signal.aborted) container.replaceChildren(errorView(error.message, () => render()));
  }
}

function navigate(value) {
  const url = new URL(value, location.href);
  if (url.origin !== location.origin || url.href === location.href) return;
  history.pushState(null, '', url);
  window.scrollTo(0, 0);
  void render({ focus: true });
}

document.addEventListener('click', (event) => {
  if (event.defaultPrevented || event.button !== 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  const anchor = event.target.closest?.('a[href]');
  if (!anchor || anchor.target || anchor.hasAttribute('download')) return;
  const url = new URL(anchor.href);
  if (url.origin !== location.origin || url.hash || parseRoute(url.href).name === 'missing') return;
  event.preventDefault();
  navigate(url.href);
});
window.addEventListener('popstate', () => void render());
void render();
