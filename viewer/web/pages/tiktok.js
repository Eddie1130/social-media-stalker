import { formatBytes, formatNumber, formatRecordedAt } from '../lib/format.js';
import {
  archiveEmbed, avatar, button, caption, element, mediaNode, mountPlatform, nextIndex,
  openDialog, postTime, releaseMedia, stat, swipe, thumbnail,
} from './archive-platform.js';

export const tiktokTabs = [
  { value: 'videos', label: '作品', kinds: ['post'] },
  { value: 'reposts', label: '轉發', kinds: ['repost'] },
  { value: 'likes', label: '讚好', kinds: ['like'] },
  { value: 'stories', label: '限時動態', kinds: ['story'] },
  { value: 'live', label: 'LIVE 錄影', kinds: ['live'] },
];
const mediaTypes = [
  { value: 'grid', label: '格線' },
  { value: 'immersive', label: '沉浸播放' },
];

export function isLiveRecording(item) {
  return item.kind === 'live' || item.meta?.isLive === true;
}

export function splitMedia(files = []) {
  const visual = [];
  const audio = [];
  for (const file of files) {
    if (['image', 'video'].includes(file.type)) visual.push(file);
    else if (file.type === 'audio') audio.push(file);
  }
  return { visual, audio, photoMode: visual.length > 0 && visual.every(file => file.type === 'image') };
}

function mediaLabel(item) {
  if (isLiveRecording(item)) return 'LIVE 錄影';
  const { visual, photoMode } = splitMedia(item.media);
  if (photoMode && visual.length > 1) return `圖文 · ${formatNumber(visual.length)} 張`;
  if (photoMode) return '圖片';
  return visual.length ? '影片' : '文字';
}

function recordingTime(item) {
  const time = formatRecordedAt(item.meta?.recordedAtJST);
  return time ? element('span', 'archive-post-time', time) : postTime(item);
}

function bytes(size) {
  if (!Number.isFinite(size)) return null;
  return formatBytes(size);
}

function openClips(items, initialIndex, context, onClose) {
  const { account, playback, routeSignal } = context;
  const parentSignal = onClose ? context.signal : routeSignal;
  const { dialog, close, show, signal } = openDialog('TikTok 封存播放器', parentSignal, 'tt-player');
  const scroll = element('div', 'tt-player-scroll');
  const details = element('aside', 'tt-player-details');
  const controls = element('div', 'tt-player-controls');
  const slides = items.map(() => element('div', 'tt-player-slide'));
  scroll.append(...slides);
  let active = -1;
  let selectedMedia = 0;
  let visual;
  let audio;
  let mediaHost;
  let attachmentHost;
  let slideController;
  let embed = false;
  let allowPlay = false;

  const exit = close;
  const previous = button('↑', () => go(active - 1));
  const next = button('↓', () => go(active + 1));
  previous.setAttribute('aria-label', '上一個作品');
  next.setAttribute('aria-label', '下一個作品');
  const previousImage = button('←', () => stepImage(-1));
  const nextImage = button('→', () => stepImage(1));
  previousImage.setAttribute('aria-label', '上一張圖片');
  nextImage.setAttribute('aria-label', '下一張圖片');
  const imageIndex = element('span', 'tt-image-index');
  imageIndex.setAttribute('aria-live', 'polite');
  const photoControls = element('div', 'tt-photo-controls', previousImage, imageIndex, nextImage);
  const mute = button('', toggleMute);
  function syncMute() {
    mute.textContent = playback.muted ? '開聲' : '靜音';
    mute.setAttribute('aria-label', playback.muted ? '開啟聲音' : '設為靜音');
  }
  syncMute();

  function toggleMute() {
    playback.muted = !playback.muted;
    slides[active].querySelectorAll('video').forEach(video => { video.muted = playback.muted; });
    syncMute();
  }

  function renderMedia() {
    releaseMedia(mediaHost);
    mediaHost.replaceChildren();
    releaseMedia(attachmentHost);
    attachmentHost.replaceChildren();
    if (!allowPlay || embed) return;
    const file = visual[selectedMedia];
    const media = mediaNode(file, { muted: playback.muted, preload: 'metadata', visible: false });
    mediaHost.append(media);
    if (media instanceof HTMLVideoElement) {
      media.addEventListener('volumechange', () => {
        playback.muted = media.muted;
        syncMute();
      });
      if (!isLiveRecording(items[active]) && !document.hidden) media.play().catch(() => {});
    }
    if (file?.type === 'image') {
      const tracks = audio.map((sound, index) => {
        const audioNode = mediaNode(sound);
        audioNode.setAttribute('aria-label', `第 ${index + 1} 段封存音訊`);
        return audioNode;
      });
      attachmentHost.append(...tracks);
    }
  }

  function stepImage(direction) {
    if (!visual?.length || active < 0 || embed) return;
    const index = nextIndex(selectedMedia, direction, visual.length);
    if (index === selectedMedia) return;
    selectedMedia = index;
    // Keep Photo Mode audio playing while moving between images.
    if (visual[index].type === 'image' && mediaHost.firstChild?.tagName === 'IMG') {
      mediaHost.replaceChildren(mediaNode(visual[index]));
    } else {
      renderMedia();
    }
    updatePhotoControls();
  }

  function updatePhotoControls() {
    photoControls.hidden = visual.length <= 1 || embed;
    previousImage.disabled = selectedMedia === 0;
    nextImage.disabled = selectedMedia === visual.length - 1;
    imageIndex.textContent = `${selectedMedia + 1} / ${visual.length}`;
  }

  function activate(index) {
    if (index < 0 || index >= slides.length || index === active) return;
    if (active >= 0) {
      slideController?.abort();
      releaseMedia(slides[active]);
      releaseMedia(details);
      slides[active].replaceChildren();
    }
    slideController = new AbortController();
    active = index;
    const item = items[index];
    const live = isLiveRecording(item);
    const media = splitMedia(item.media);
    visual = media.visual;
    audio = media.audio;
    selectedMedia = 0;
    embed = false;
    dialog.classList.toggle('is-recording', live);
    previous.disabled = index === 0;
    next.disabled = index === items.length - 1;

    mediaHost = element('div', 'tt-player-media');
    attachmentHost = element('div', 'tt-player-audio');
    const mediaStage = element('div', 'tt-player-stage', mediaHost);
    swipe(mediaHost, stepImage);
    slides[index].append(mediaStage);
    updatePhotoControls();

    const title = item.meta?.author?.displayName || item.meta?.author?.username || item.meta?.author || account.displayName || `@${account.username}`;
    const identity = element('header', 'tt-player-author', avatar(account),
      element('div', '', element('strong', '', title), element('p', '', `@${account.username}`)));
    const stats = element('div', 'tt-player-meta', element('span', 'archive-tag', mediaLabel(item)),
      live ? recordingTime(item) : postTime(item), ...visual.map(file => bytes(file.size)).filter(Boolean));
    const text = item.caption || item.title;
    const fullCaption = text && element('div', 'tt-desktop-caption', caption(text));
    const mobileCaption = text && element('details', 'tt-mobile-caption',
      element('summary', '', text.length > 42 ? `${text.slice(0, 42)}…（展開）` : text), caption(text));
    // LIVE has an archive file but no supported official historical player.
    const info = () => element('div', 'tt-player-information', identity, stats, fullCaption, mobileCaption, attachmentHost);
    const embeds = archiveEmbed(live ? { ...item, embedUrl: '' } : item, info, {
      signal: slideController.signal,
      onModeChange: mode => {
        if (active !== index || signal.aborted) return;
        embed = mode === 'official';
        dialog.classList.toggle('is-embedding', embed);
        renderMedia();
        updatePhotoControls();
      },
    });
    dialog.classList.remove('is-embedding');
    details.replaceChildren(embeds);
    renderMedia();
  }

  function go(index) {
    if (index < 0 || index >= slides.length) return;
    scroll.scrollTop = slides[index].offsetTop;
    activate(index);
  }

  let observer;
  if ('IntersectionObserver' in window) {
    observer = new IntersectionObserver(entries => {
      const entry = entries.find(candidate => candidate.intersectionRatio >= 0.7);
      if (entry) activate(slides.indexOf(entry.target));
    }, { root: scroll, threshold: 0.7 });
  } else {
    scroll.addEventListener('scroll', () => {
      if (scroll.clientHeight) activate(Math.round(scroll.scrollTop / scroll.clientHeight));
    }, { passive: true });
  }

  const onVisibility = () => {
    if (!document.hidden) return;
    mediaHost?.querySelectorAll('video, audio').forEach(node => node.pause());
    attachmentHost?.querySelectorAll('video, audio').forEach(node => node.pause());
  };
  document.addEventListener('visibilitychange', onVisibility, { signal });
  controls.append(exit, element('div', 'tt-clip-controls', previous, next, mute));
  signal.addEventListener('abort', () => {
    slideController?.abort();
    observer?.disconnect();
    releaseMedia(dialog);
    if (!routeSignal.aborted) onClose?.();
  }, { once: true });
  dialog.addEventListener('keydown', event => {
    if (event.target.closest('input, textarea, select') || (event.target instanceof HTMLMediaElement && event.key === ' ')) return;
    const handlers = {
      ArrowUp: () => go(active - 1),
      ArrowDown: () => go(active + 1),
      ArrowLeft: () => stepImage(-1),
      ArrowRight: () => stepImage(1),
      m: toggleMute,
      ' ': () => {
        const video = mediaHost?.querySelector('video');
        if (!video || event.target.closest('button, a, summary')) return;
        if (video.paused) video.play().catch(() => {});
        else video.pause();
      },
    };
    if (event.key === ' ' && event.target.closest('button, a, summary')) return;
    const key = event.key === 'M' ? 'm' : event.key;
    if (!Object.hasOwn(handlers, key)) return;
    event.preventDefault();
    handlers[key]();
  });
  dialog.append(element('div', 'tt-player-layout', element('div', 'tt-player-main',
    scroll, controls, photoControls), details));
  show();
  allowPlay = true;
  go(initialIndex);
  for (const slide of slides) observer?.observe(slide);
}

function clipTile(item, open) {
  const label = mediaLabel(item);
  const live = isLiveRecording(item);
  const node = button(element('span', 'tt-tile-inner', thumbnail(item.media, live ? '' : label),
    element('span', 'tt-tile-meta', element('strong', '', label),
      live ? recordingTime(item) : postTime(item))), open, `tt-clip-tile${live ? ' is-live' : ''}`);
  node.setAttribute('aria-label', `${item.title || label} · ${postTime(item).textContent}`);
  return node;
}

function renderItems(body, items, context) {
  const list = context.allItems || items;
  body.append(element('div', 'tt-clip-grid', items.map((item, index) =>
    clipTile(item, () => openClips(list, index, context)))));
  if (context.view === 'immersive') {
    queueMicrotask(() => {
      if (!context.signal.aborted && !context.routeSignal.aborted) {
        openClips(list, 0, context, () => {
          if (!context.signal.aborted) context.selectView('grid');
        });
      }
    });
  }
}

function appendItems(body, added, context) {
  const list = context.allItems || added;
  const startIndex = context.startIndex ?? (list.length - added.length);
  body.querySelector('.tt-clip-grid')?.append(...added.map((item, offset) =>
    clipTile(item, () => openClips(list, startIndex + offset, context))));
}

export async function renderPage(context) {
  const playback = { muted: true };
  await mountPlatform(context, {
    name: 'TikTok',
    tabs: tiktokTabs,
    kinds: tiktokTabs.map(tab => ({ value: tab.kinds[0], label: tab.label })),
    views: mediaTypes,
    stats: account => {
      const official = account.officialCounts?.posts ?? account.officialCounts?.videos;
      return [
        stat('作品', formatNumber(account.countsByKind.post ?? 0), null,
          Number.isFinite(official) ? `官方 ${formatNumber(official)}` : null),
        stat('獲讚', Number.isFinite(account.officialCounts?.likes) ? formatNumber(account.officialCounts.likes) : '—',
          null, account.officialCounts?.source === 'statsV2' ? 'statsV2' : null),
      ];
    },
    renderItems: (body, items, details) => renderItems(body, items, { ...details, playback }),
    appendItems: (body, added, details) => appendItems(body, added, { ...details, playback }),
  });
}
