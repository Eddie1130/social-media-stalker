import { openLightbox } from '../components/lightbox.js';
import { formatNumber, formatRelative } from '../lib/format.js';
import {
  archiveEmbed, avatar, button, element, mediaNode, mountPlatform, openDialog, postTime,
  stat, thumbnail,
} from './archive-platform.js';

export const xTabs = [
  { value: 'posts', label: '貼文', kinds: ['post', 'quote'] },
  { value: 'replies', label: '回覆', kinds: ['reply'] },
  { value: 'reposts', label: '轉發', kinds: ['repost'] },
  { value: 'media', label: '媒體', kinds: ['post', 'quote', 'reply', 'repost'] },
  { value: 'avatars', label: '頭像紀錄', kinds: ['avatar'] },
  { value: 'headers', label: '橫幅紀錄', kinds: ['header'] },
  { value: 'all', label: '全部' },
];
const kindLabels = { post: '貼文', quote: '引用', reply: '回覆', repost: '轉發', avatar: '頭像', header: '橫幅' };
const originLabels = { published: '發布時間', recorded: '錄製時間', file: '檔案時間', unknown: '時間來源不明' };

export function gridSize(mediaCount) {
  return Math.min(Math.max(0, mediaCount), 4);
}

export function textTokens(text) {
  return String(text || '').split(/(?<![\p{L}\p{N}_])([#@][\p{L}\p{N}_]+)/u)
    .filter(Boolean).map(part => ({
      text: part,
      highlighted: /^[#@][\p{L}\p{N}_]+$/u.test(part),
    }));
}

export function xArchivedPostCount(counts = {}) {
  return (counts.post || 0) + (counts.quote || 0) + (counts.reply || 0) + (counts.repost || 0);
}

export function xMediaParams(params, tab) {
  if (tab !== 'media') return params;
  const type = params.get('mediaType');
  if (type === 'text') return null;
  if (!type || type === 'all') params.set('mediaType', 'visual');
  return params;
}

function textBody(text) {
  return element('p', 'archive-caption x-post-copy', textTokens(text).map(token =>
    token.highlighted ? element('span', 'x-inline-token', token.text) : token.text));
}

function authorFields(value, account = {}) {
  const details = typeof value === 'string' ? { username: value } : value ?? {};
  return {
    username: String(details.username || details.screenName || details.handle || account.username || '').replace(/^@/, ''),
    displayName: details.displayName || details.name || account.displayName,
    avatarUrl: details.avatarUrl || account.avatarUrl,
  };
}

function authorHeader(author, item) {
  const time = element('time', 'x-relative-time', formatRelative(item.publishedAt));
  time.title = postTime(item).textContent;
  if (item.publishedAt) time.dateTime = item.publishedAt;
  return element('header', 'x-post-author', avatar(author), element('div', 'x-author-name',
    element('strong', '', author.displayName || `@${author.username}`),
    author.displayName && author.username && element('span', '', `@${author.username}`)), time);
}

function postContext(item) {
  const values = [];
  if (item.meta?.repostedBy) {
    const author = authorFields(item.meta.repostedBy);
    if (author.username || author.displayName) {
      values.push(element('p', 'x-post-context', `↻ 由 ${author.username ? `@${author.username}` : author.displayName} 轉發`));
    }
  }
  if (item.meta?.replyTo) {
    const recipient = authorFields(item.meta.replyTo.author || item.meta.replyTo);
    if (recipient.username || recipient.displayName) {
      values.push(element('p', 'x-post-context', `↳ 回覆 ${recipient.username ? `@${recipient.username}` : recipient.displayName}`));
    }
  }
  return values;
}

function quoteCard(quoted) {
  if (!quoted || typeof quoted !== 'object') return null;
  const author = authorFields(quoted.author ?? quoted);
  const copy = quoted.caption || quoted.text;
  if (!(author.username || author.displayName || copy)) return null;
  return element('aside', 'x-quote-card',
    element('p', 'x-post-context', '引用貼文'),
    (author.displayName || author.username) && element('strong', '', author.displayName || `@${author.username}`),
    copy && textBody(copy));
}

function openAlt(description, lifetime) {
  const { dialog, close, show } = openDialog('圖片替代文字', lifetime, 'x-alt-dialog');
  const status = element('p', 'x-alt-status');
  status.setAttribute('role', 'status');
  const copy = button('複製文字', async () => {
    try {
      await navigator.clipboard.writeText(description);
      status.textContent = '已複製圖片說明。';
    } catch {
      const selection = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(body);
      selection.removeAllRanges();
      selection.addRange(range);
      status.textContent = '已選取圖片說明，可使用系統的複製功能。';
    }
  });
  const body = element('p', 'archive-caption', description);
  dialog.append(close, element('h2', '', '圖片替代文字'), body,
    element('div', 'x-alt-actions', copy, status));
  show();
}

function mediaGrid(media, { signal, routeSignal }) {
  const gallery = media.filter(file => file.type === 'image' || file.type === 'video');
  const count = gridSize(gallery.length);
  if (!count) return null;
  const tiles = gallery.slice(0, count).map((file, index) => {
    const node = mediaNode(file, { signal, muted: true });
    const content = file.type === 'image'
      ? button(node, () => openLightbox(gallery, { index, title: '封存媒體', signal: routeSignal }), 'x-media-open')
      : node;
    if (file.type === 'image') content.setAttribute('aria-label', `開啟第 ${index + 1} 張封存圖片`);
    return element('div', 'x-media-tile', content, file.alt && file.type === 'image'
      ? button('ALT', () => openAlt(file.alt, routeSignal), 'x-alt-button') : null);
  });
  return element('div', `x-media-grid has-${count}`, tiles);
}

function postCard(item, context) {
  const { account } = context;
  const author = authorFields(item.meta?.author, account);
  const action = kindLabels[item.kind];
  const hasAlt = item.media?.some(media => media.type === 'image' && media.alt);
  return element('article', 'x-post-card', archiveEmbed(item, signal => element('div', 'x-post-archive',
    postContext(item), authorHeader(author, item),
    item.caption && textBody(item.caption), quoteCard(item.meta?.quotedPost),
    mediaGrid(item.media || [], { ...context, signal }),
    element('footer', 'x-post-footer', postTime(item),
      element('span', '', originLabels[item.dateOrigin] || originLabels.unknown),
      context.tab === 'all' && action && element('span', 'archive-tag', action),
      item.media?.length > 0 && element('span', '', `${formatNumber(item.media.length)} 項媒體`),
      hasAlt && element('span', 'archive-tag', 'ALT'))), { signal: context.signal }));
}

function openPost(item, context) {
  const { dialog, close, show, signal } = openDialog('X 封存貼文', context.routeSignal, 'x-post-dialog');
  dialog.append(close, postCard(item, { ...context, signal }));
  show();
}

function wallTiles(items, context) {
  return items.flatMap(item => (item.media || [])
    .filter(file => ['image', 'video'].includes(file.type))
    .map(file => {
      const desc = file.type === 'video' ? '播放影片' : '檢視貼文';
      const label = file.type === 'video' && file.duration > 0
        ? `影片 · ${Math.floor(file.duration / 60)}:${String(Math.floor(file.duration % 60)).padStart(2, '0')}` : desc;
      const node = button(element('span', '', thumbnail([file], desc),
        element('span', 'x-wall-label', label)), () => openPost(item, context), 'x-wall-tile');
      node.setAttribute('aria-label', `${desc} · ${postTime(item).textContent}`);
      return node;
    }));
}

function mediaWall(body, items, context) {
  body.append(element('div', 'x-media-wall', wallTiles(items, context)));
}

function profileMediaEntries(items, context, { tileClass, title }) {
  return items.map(item => {
    const gallery = (item.media || []).filter(file => file.type === 'image');
    const tile = button(element('span', '', thumbnail(gallery, title)), () => {
      if (gallery.length) openLightbox(gallery, { index: 0, title, signal: context.routeSignal });
    }, tileClass);
    tile.setAttribute('aria-label', `檢視${title} · ${postTime(item).textContent}`);
    return element('li', '', postTime(item), tile);
  });
}

function profileMediaTimeline(body, items, context, { listClass, tileClass, title }) {
  body.append(element('ol', listClass, profileMediaEntries(items, context, { tileClass, title })));
}

function renderItems(body, items, context) {
  if (context.tab === 'media') {
    mediaWall(body, items, context);
  } else if (context.tab === 'avatars') {
    profileMediaTimeline(body, items, context, { listClass: 'x-avatar-timeline', tileClass: 'x-avatar-tile', title: '歷史頭像' });
  } else if (context.tab === 'headers') {
    profileMediaTimeline(body, items, context, { listClass: 'x-header-timeline', tileClass: 'x-header-tile', title: '歷史橫幅' });
  } else {
    body.append(element('div', 'x-timeline', items.map(item => postCard(item, context))));
  }
  const toTop = button('↑', () => window.scrollTo({ top: 0, behavior: 'smooth' }), 'x-top-button');
  toTop.setAttribute('aria-label', '回到帳號頁頂端');
  toTop.title = '回到頂端';
  const syncTopButton = () => { toTop.hidden = window.scrollY < 320; };
  syncTopButton();
  window.addEventListener('scroll', syncTopButton, { passive: true, signal: context.signal });
  body.append(toTop);
}

function appendItems(body, added, context) {
  if (context.tab === 'media') {
    body.querySelector('.x-media-wall')?.append(...wallTiles(added, context));
  } else if (context.tab === 'avatars') {
    body.querySelector('.x-avatar-timeline')?.append(...profileMediaEntries(added, context, { tileClass: 'x-avatar-tile', title: '歷史頭像' }));
  } else if (context.tab === 'headers') {
    body.querySelector('.x-header-timeline')?.append(...profileMediaEntries(added, context, { tileClass: 'x-header-tile', title: '歷史橫幅' }));
  } else {
    body.querySelector('.x-timeline')?.append(...added.map(item => postCard(item, context)));
  }
}

export async function renderPage(context) {
  await mountPlatform(context, {
    name: 'X / Twitter',
    tabs: xTabs,
    avatarTab: 'avatars',
    headerTab: 'headers',
    kinds: Object.entries(kindLabels).map(([value, label]) => ({ value, label })),
    extraControls: [{ value: 'hasAlt', label: '僅含 ALT 說明' }],
    transformParams: xMediaParams,
    stats: account => [
      stat('貼文', formatNumber(xArchivedPostCount(account.countsByKind)), null,
        Number.isFinite(account.officialCounts?.posts) ? `官方 ${formatNumber(account.officialCounts.posts)}` : null),
      stat('自有媒體', Number.isFinite(account.ownMediaPosts) ? formatNumber(account.ownMediaPosts) : '—'),
      stat('轉發', formatNumber(account.countsByKind.repost || 0)),
    ],
    renderItems,
    appendItems,
  });
}
