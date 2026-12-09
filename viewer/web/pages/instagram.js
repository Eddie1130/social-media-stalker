import { fetchJson } from '../lib/api.js';
import { formatNumber } from '../lib/format.js';
import {
  archiveEmbed, avatar, button, carousel, element, link, mediaNode, mountPlatform,
  nextIndex, openDialog, postTime, releaseMedia, stat, swipe, thumbnail,
} from './archive-platform.js';

export const instagramTabs = [
  { value: 'posts', label: '貼文', kinds: ['post'] },
  { value: 'reels', label: 'Reels', kinds: ['reel'] },
  { value: 'stories', label: '限時動態', kinds: ['story'] },
  { value: 'highlights', label: '精選', kinds: ['highlight'] },
  { value: 'avatars', label: '頭像紀錄', kinds: ['avatar'] },
];

const views = [
  { value: 'grid', label: '方格' },
  { value: 'portrait', label: '直式' },
  { value: 'feed', label: '動態牆' },
];
const kindLabels = { post: '貼文', reel: 'Reel', story: '限時動態', highlight: '精選', avatar: '頭像' };
const jstDay = new Intl.DateTimeFormat('zh-Hant', {
  timeZone: 'Asia/Tokyo', year: 'numeric', month: '2-digit', day: '2-digit',
});

export function storyGroups(items) {
  const groups = new Map();
  for (const item of items) {
    if (!['story', 'highlight'].includes(item.kind)) continue;
    const highlight = item.kind === 'highlight';
    const key = highlight ? `highlight:${item.meta?.highlightId || item.meta?.parent || item.id}` : 'stories';
    const group = groups.get(key) ?? {
      id: key, label: highlight ? item.meta?.highlightTitle || '精選' : '限時動態', posts: [],
    };
    group.posts.push(item);
    groups.set(key, group);
  }
  return Array.from(groups.values()).sort((left, right) =>
    Number(right.id === 'stories') - Number(left.id === 'stories'));
}

function mediaKind(item) {
  if (item.media?.length > 1) return `${formatNumber(item.media.length)} 項媒體`;
  if (item.kind === 'reel' || item.media?.[0]?.type === 'video') return '影片';
  return item.media?.length ? '圖片' : '文字';
}

function textWithLinks(text) {
  const node = element('p', 'archive-caption');
  for (const part of (text || '').split(/(https?:\/\/[^\s<>]+[^\s.,!?;:<>])/g)) {
    if (!part.startsWith('https://') && !part.startsWith('http://')) {
      node.append(part);
      continue;
    }
    try {
      const destination = new URL(part);
      const anchor = link(part, destination.href);
      anchor.target = '_blank';
      anchor.rel = 'noopener noreferrer';
      node.append(anchor);
    } catch {
      node.append(part);
    }
  }
  return node;
}

function showSeparateTitle(title, captionText) {
  const cleanTitle = (title || '').trim();
  if (!cleanTitle) return false;
  const cleanCaption = (captionText || '').trim();
  if (!cleanCaption) return true;
  return cleanTitle !== cleanCaption && !cleanCaption.startsWith(cleanTitle);
}

function postIdentity(account, item) {
  return element('header', 'ig-post-identity', avatar(account),
    element('div', '', element('strong', '', `@${account.username}`), postTime(item)),
    element('span', 'archive-tag', kindLabels[item.kind] || '貼文'));
}

function postContents(account, item) {
  return element('div', 'ig-post-text', postIdentity(account, item),
    showSeparateTitle(item.title, item.caption) && element('h2', '', item.title),
    item.caption && textWithLinks(item.caption));
}

function openPost(item, { account, routeSignal, playback }) {
  const { dialog, close, signal, show } = openDialog('Instagram 貼文', routeSignal, 'ig-post-dialog');
  const deck = (mediaSignal) => item.media?.length ? carousel(item.media, {
    signal: mediaSignal, muted: playback.muted, rememberMuted: value => { playback.muted = value; },
    autoPlay: item.kind === 'reel',
  }) : element('p', 'archive-media-missing', '文字貼文');
  const embed = archiveEmbed(item, mediaSignal => element('div', 'ig-post-layout', deck(mediaSignal),
    postContents(account, item)), { signal });
  dialog.append(close, embed);
  show();
}

function openStories(groups, firstGroup, firstPost, account, routeSignal) {
  const { dialog, close, signal, show } = openDialog('Instagram 限時動態', routeSignal, 'ig-story-dialog');
  const stage = element('div', 'ig-story-stage');
  stage.tabIndex = 0;
  const progress = element('div', 'ig-story-progress');
  const identity = element('div', 'ig-story-identity');
  const media = element('div', 'ig-story-media');
  const description = element('p', 'ig-story-description');
  let groupIndex = firstGroup;
  let postIndex = firstPost;
  let mediaIndex = 0;
  let current;
  let animation;
  let progressValue = 0;
  let frameTime = 0;
  let paused = false;
  let muted = true;
  const pause = button('暫停', () => togglePause());
  const sound = button('開啟聲音', () => {
    muted = !muted;
    if (current instanceof HTMLMediaElement) current.muted = muted;
    sound.textContent = muted ? '開啟聲音' : '靜音';
  });
  const previous = button('', () => step(-1), 'ig-story-skip ig-story-prev');
  const next = button('', () => step(1), 'ig-story-skip ig-story-next');
  previous.setAttribute('aria-label', '上一則限時動態');
  next.setAttribute('aria-label', '下一則限時動態');

  function togglePause() {
    paused = !paused;
    pause.textContent = paused ? '播放' : '暫停';
    if (!(current instanceof HTMLMediaElement)) return;
    if (paused) current.pause();
    else current.play().catch(() => {
      paused = true;
      pause.textContent = '播放';
    });
  }

  function moveGroup(stepBy) {
    const newIndex = nextIndex(groupIndex, stepBy, groups.length);
    if (newIndex === groupIndex) return;
    groupIndex = newIndex;
    postIndex = 0;
    mediaIndex = 0;
    renderStory();
  }

  function step(direction) {
    const posts = groups[groupIndex].posts;
    const adjusted = mediaIndex + direction;
    if (adjusted >= 0 && adjusted < (posts[postIndex].media?.length || 1)) {
      mediaIndex = adjusted;
    } else {
      postIndex += direction;
      if (postIndex < 0) {
        if (groupIndex === 0) {
          postIndex = 0;
          return;
        }
        groupIndex -= 1;
        postIndex = groups[groupIndex].posts.length - 1;
      }
      if (postIndex >= groups[groupIndex].posts.length) {
        if (groupIndex === groups.length - 1) {
          dialog.close();
          return;
        }
        groupIndex += 1;
        postIndex = 0;
      }
      mediaIndex = direction > 0 ? 0 : Math.max(0, (groups[groupIndex].posts[postIndex].media?.length || 1) - 1);
    }
    renderStory();
  }

  function setBar(bar, ratio) {
    const clamped = Math.max(0, Math.min(1, ratio));
    bar.firstChild.style.width = `${clamped * 100}%`;
    bar.setAttribute('aria-valuenow', String(Math.round(clamped * 100)));
  }

  function renderStory() {
    const group = groups[groupIndex];
    const post = group.posts[postIndex];
    const file = post.media?.[mediaIndex];
    cancelAnimationFrame(animation);
    releaseMedia(media);
    media.replaceChildren();
    current = mediaNode(file, { muted, preload: 'metadata', visible: false });
    media.append(current);
    identity.replaceChildren(avatar(account), element('div', '',
      element('strong', '', `@${account.username}`), element('p', '', group.label, ' · ', postTime(post))));
    description.textContent = post.caption || post.title || '';
    description.hidden = !description.textContent;
    progress.replaceChildren(...group.posts.map((_, index) => {
      const fill = element('span', 'ig-story-bar-fill');
      const segment = element('div', 'ig-story-bar', fill);
      segment.setAttribute('role', 'progressbar');
      segment.setAttribute('aria-valuemin', '0');
      segment.setAttribute('aria-valuemax', '100');
      segment.setAttribute('aria-label', `第 ${index + 1} 則，共 ${group.posts.length} 則`);
      setBar(segment, index < postIndex ? 1 : 0);
      return segment;
    }));
    const segment = progress.children[postIndex];
    if (current instanceof HTMLVideoElement) {
      const video = current;
      video.controls = false;
      video.addEventListener('timeupdate', () => {
        if (Number.isFinite(video.duration) && video.duration > 0) {
          setBar(segment, (mediaIndex + video.currentTime / video.duration) / (post.media?.length || 1));
        }
      });
      video.addEventListener('ended', () => step(1), { once: true });
      if (!paused) video.play().catch(() => {
        if (current !== video) return;
        paused = true;
        pause.textContent = '播放';
      });
      return;
    }
    progressValue = 0;
    frameTime = 0;
    function tick(timestamp) {
      if (!paused && frameTime) progressValue += Math.min(timestamp - frameTime, 100);
      frameTime = timestamp;
      setBar(segment, (mediaIndex + progressValue / 5500) / (post.media?.length || 1));
      if (progressValue >= 5500) step(1);
      else animation = requestAnimationFrame(tick);
    }
    animation = requestAnimationFrame(tick);
  }

  dialog.addEventListener('keydown', (event) => {
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      event.preventDefault();
      step(event.key === 'ArrowRight' ? 1 : -1);
    }
    if (event.code === 'Space' && !event.target.closest('button')) {
      event.preventDefault();
      togglePause();
    }
  });
  swipe(stage, moveGroup, { ignore: '.ig-story-toolbar button, input' });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden && !paused) togglePause();
  }, { signal });
  signal.addEventListener('abort', () => {
    cancelAnimationFrame(animation);
    releaseMedia(media);
  }, { once: true });
  stage.append(media, previous, next, description,
    element('header', 'ig-story-top', progress, element('div', 'ig-story-toolbar', identity, pause, sound, close)));
  dialog.append(stage);
  show();
  stage.focus({ preventScroll: true });
  renderStory();
}

function tile(item, open) {
  const label = mediaKind(item);
  const node = button(element('span', 'ig-tile-inner', thumbnail(item.media, label),
    element('span', 'ig-tile-badge', label), element('span', 'ig-tile-date', postTime(item))), open, 'ig-tile');
  node.setAttribute('aria-label', `${item.title || kindLabels[item.kind] || '貼文'} · ${postTime(item).textContent}`);
  return node;
}

function groupByDate(items) {
  const groups = new Map();
  for (const item of items) {
    const time = Date.parse(item.publishedAt);
    const day = Number.isNaN(time) ? '日期不明' : `${jstDay.format(time)} JST`;
    const posts = groups.get(day) ?? [];
    posts.push(item);
    groups.set(day, posts);
  }
  return groups;
}

function feedCard(item, context) {
  const { account, signal, playback } = context;
  return element('article', 'ig-feed-card',
    archiveEmbed(item, mediaSignal => element('div', '',
      item.media?.length > 0 ? carousel(item.media, {
        signal: mediaSignal, muted: playback.muted, rememberMuted: value => { playback.muted = value; },
      }) : null,
      postContents(account, item)), { signal }));
}

function appendStoryItems(body, items, context, state) {
  const { account, tab, routeSignal } = context;
  for (const item of items) {
    if (!['story', 'highlight'].includes(item.kind)) continue;
    const highlight = item.kind === 'highlight';
    const key = highlight ? `highlight:${item.meta?.highlightId || item.meta?.parent || item.id}` : 'stories';
    let group = state.groupById.get(key);
    if (!group) {
      group = { id: key, label: highlight ? item.meta?.highlightTitle || '精選' : '限時動態', posts: [] };
      state.groupById.set(key, group);
      state.groups.push(group);
    }
    group.posts.push(item);
    const sectionLabel = tab === 'stories'
      ? (Number.isNaN(Date.parse(item.publishedAt)) ? '日期不明' : `${jstDay.format(Date.parse(item.publishedAt))} JST`)
      : group.label;
    const sectionKey = `${group.id}\0${sectionLabel}`;
    let grid = state.grids.get(sectionKey);
    if (!grid) {
      grid = element('div', 'ig-grid is-story');
      state.grids.set(sectionKey, grid);
      body.append(element('section', 'ig-story-collection', element('h2', '', sectionLabel), grid));
    }
    const targetGroup = group;
    grid.append(tile(item, () => openStories(
      state.groups, state.groups.indexOf(targetGroup), targetGroup.posts.indexOf(item), account, routeSignal,
    )));
  }
}

function renderItems(body, items, context, storyState) {
  const { account, tab, view, routeSignal } = context;
  if (tab === 'stories' || tab === 'highlights') {
    const groups = storyGroups(items);
    const state = {
      groups,
      groupById: new Map(groups.map(group => [group.id, group])),
      grids: new Map(),
    };
    storyState.current = state;
    for (const [groupIndex, group] of groups.entries()) {
      const collections = tab === 'stories' ? groupByDate(group.posts) : new Map([[group.label, group.posts]]);
      for (const [label, posts] of collections) {
        const grid = element('div', 'ig-grid is-story', posts.map(item => tile(item,
          () => openStories(state.groups, groupIndex, group.posts.indexOf(item), account, routeSignal))));
        state.grids.set(`${group.id}\0${label}`, grid);
        body.append(element('section', 'ig-story-collection', element('h2', '', label), grid));
      }
    }
    return;
  }
  storyState.current = null;
  if (tab === 'avatars') {
    body.append(element('ol', 'ig-avatar-timeline', items.map(item =>
      element('li', '', postTime(item), tile(item, () => openPost(item, context))))));
    return;
  }
  if (view === 'feed' && tab === 'posts') {
    body.append(element('div', 'ig-feed', items.map(item => feedCard(item, context))));
    return;
  }
  const style = tab === 'reels' ? 'is-reels' : view === 'portrait' ? 'is-portrait' : '';
  body.append(element('div', `ig-grid ${style}`, items.map(item => tile(item, () => openPost(item, context)))));
}

function appendItems(body, added, context, storyState) {
  const { tab, view } = context;
  if (tab === 'stories' || tab === 'highlights') {
    if (storyState.current) {
      appendStoryItems(body, added, context, storyState.current);
      return;
    }
  }
  if (tab === 'avatars') {
    const list = body.querySelector('.ig-avatar-timeline');
    if (list) {
      list.append(...added.map(item => element('li', '', postTime(item), tile(item, () => openPost(item, context)))));
      return;
    }
  }
  if (view === 'feed' && tab === 'posts') {
    const feed = body.querySelector('.ig-feed');
    if (feed) {
      feed.append(...added.map(item => feedCard(item, context)));
      return;
    }
  }
  const grid = body.querySelector('.ig-grid');
  if (grid) {
    grid.append(...added.map(item => tile(item, () => openPost(item, context))));
  }
}

async function renderStoryTray(slot, { route, signal, account }) {
  const query = new URLSearchParams({
    platform: 'ig', account: route.account, kind: 'story,highlight', limit: '100',
  });
  const result = await fetchJson(`/api/posts?${query}`, { signal });
  if (signal.aborted) return;
  const groups = storyGroups(result.items || []);
  if (!groups.length) return;
  const profileAccount = account || { username: route.account };
  const rings = element('div', 'ig-story-rings', groups.map((group, index) => {
    const ring = button(element('span', '', thumbnail(group.posts[0].media, group.label),
      element('span', 'ig-story-ring-label', group.label)), () => openStories(groups, index, 0, profileAccount, signal), 'ig-story-ring');
    return ring;
  }));
  const scroll = (direction) => rings.scrollBy({ left: direction * 220, behavior: 'smooth' });
  slot.append(element('section', 'ig-story-tray', element('h2', '', '限時動態與精選'), element('div', 'ig-story-rail',
    button('←', () => scroll(-1), 'ig-tray-arrow'), rings, button('→', () => scroll(1), 'ig-tray-arrow'))));
  slot.querySelector('.ig-tray-arrow').setAttribute('aria-label', '向左捲動限動列');
  slot.querySelector('.ig-tray-arrow:last-child').setAttribute('aria-label', '向右捲動限動列');
}

export async function renderPage(context) {
  const playback = { muted: true };
  const storyState = { current: null };
  await mountPlatform(context, {
    name: 'Instagram',
    tabs: instagramTabs,
    views,
    avatarTab: 'avatars',
    kinds: Object.entries(kindLabels).map(([value, label]) => ({ value, label })),
    stats: account => {
      const archived = (account.countsByKind.post || 0) + (account.countsByKind.reel || 0);
      const official = account.officialCounts?.posts;
      return [stat('貼文', formatNumber(archived), null,
        Number.isFinite(official) ? `官方 ${formatNumber(official)}` : null)];
    },
    supplement: renderStoryTray,
    renderItems: (body, items, details) => renderItems(body, items, { ...details, playback }, storyState),
    appendItems: (body, added, details) => appendItems(body, added, { ...details, playback }, storyState),
  });
}
