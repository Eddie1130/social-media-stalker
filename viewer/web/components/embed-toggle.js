import { action, link, node } from '../lib/dom.js';

const framePaths = new Map([
  ['www.instagram.com', /^\/(?:p|reel)\/[\w-]+\/embed\/?$/],
  ['platform.twitter.com', /^\/embed\/Tweet\.html$/],
  ['www.tiktok.com', /^\/(?:embed\/v2|player\/v1)\/\d+\/?$/],
]);
const sourceHosts = new Set([
  'instagram.com', 'www.instagram.com', 'x.com', 'www.x.com',
  'twitter.com', 'www.twitter.com', 'tiktok.com', 'www.tiktok.com',
]);

function httpsUrl(value) {
  try {
    const url = new URL(value);
    if (url.protocol === 'https:' && !url.port && !url.username && !url.password) return url;
  } catch {
    return null;
  }
  return null;
}

export function createEmbedToggle({ sourceUrl, embedUrl, renderArchive, onModeChange }) {
  const root = node('section', 'embed-toggle');
  const toolbar = node('div', 'embed-toolbar');
  const content = node('div', 'embed-content');
  const source = httpsUrl(sourceUrl);
  const embed = httpsUrl(embedUrl);
  function showArchive() {
    content.replaceChildren(renderArchive());
    if (embedButton) {
      embedButton.textContent = '載入官方貼文';
      embedButton.setAttribute('aria-pressed', 'false');
    }
  }
  let embedButton;
  if (embed && framePaths.get(embed.hostname)?.test(embed.pathname)) {
    embedButton = action('載入官方貼文', () => {
      if (embedButton.getAttribute('aria-pressed') === 'true') {
        showArchive();
        onModeChange?.('archive');
        return;
      }
      const frame = node('iframe');
      frame.title = '官方貼文';
      frame.referrerPolicy = 'no-referrer';
      frame.setAttribute('sandbox', 'allow-scripts allow-popups allow-same-origin');
      frame.src = embed.href;
      content.replaceChildren(frame);
      embedButton.textContent = '切回封存版本';
      embedButton.setAttribute('aria-pressed', 'true');
      onModeChange?.('official');
    });
    toolbar.append(embedButton);
  }
  if (source && sourceHosts.has(source.hostname)) {
    const original = link('前往原文', source.href);
    original.target = '_blank';
    original.rel = 'noopener noreferrer';
    toolbar.append(original);
  }
  if (toolbar.childElementCount) root.append(toolbar);
  root.append(content);
  showArchive();
  return root;
}
