import { action, node } from '../lib/dom.js';
import { observeVideo } from '../lib/media.js';

export function openLightbox(media, { index = 0, title = '封存媒體', signal } = {}) {
  if (!media?.length || signal?.aborted) return null;
  const dialog = node('dialog', 'viewer-lightbox');
  dialog.setAttribute('aria-label', title);
  const stage = node('div', 'lightbox-stage');
  const bar = node('header', 'lightbox-bar');
  const controls = node('footer', 'lightbox-controls');
  const position = node('output');
  position.setAttribute('aria-live', 'polite');
  const close = action('關閉', () => dialog.close());
  const previous = action('上一張', () => step(-1));
  const next = action('下一張', () => step(1));
  const alt = node('details', 'lightbox-alt');
  alt.append(node('summary', '', 'ALT'));
  const altText = node('p');
  alt.append(altText);
  bar.append(node('strong', '', title), close);
  controls.append(previous, position, next, alt);
  dialog.append(bar, stage, controls);

  let current = Math.min(Math.max(index, 0), media.length - 1);
  let stopObserving;
  let mediaElement;
  let touchStart;
  function release() {
    stopObserving?.();
    stopObserving = undefined;
    if (mediaElement?.matches('video,audio')) {
      mediaElement.pause();
      mediaElement.removeAttribute('src');
      mediaElement.load();
    }
  }
  function show() {
    release();
    const item = media[current];
    const type = ['video', 'audio'].includes(item.type) ? item.type : 'img';
    mediaElement = node(type);
    if (type === 'img') mediaElement.alt = item.alt || item.filename || title;
    else {
      mediaElement.controls = true;
      mediaElement.preload = 'metadata';
      mediaElement.playsInline = true;
      if (type === 'video') stopObserving = observeVideo(mediaElement);
    }
    mediaElement.src = item.url;
    stage.replaceChildren(mediaElement);
    position.textContent = `${current + 1} / ${media.length}`;
    altText.textContent = item.alt || '';
    alt.hidden = !item.alt;
    alt.open = false;
    previous.disabled = current === 0;
    next.disabled = current === media.length - 1;
  }
  function step(delta) {
    const target = current + delta;
    if (target < 0 || target >= media.length) return;
    current = target;
    show();
  }
  const abort = () => {
    if (dialog.open) dialog.close();
  };
  dialog.addEventListener('close', () => {
    release();
    signal?.removeEventListener('abort', abort);
    dialog.remove();
  }, { once: true });
  dialog.addEventListener('keydown', (event) => {
    if (event.target.matches('video,audio')) return;
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      event.preventDefault();
      step(event.key === 'ArrowLeft' ? -1 : 1);
    }
  });
  stage.addEventListener('touchstart', (event) => {
    touchStart = event.changedTouches[0];
  }, { passive: true });
  stage.addEventListener('touchend', (event) => {
    if (!touchStart) return;
    const touch = event.changedTouches[0];
    const horizontal = touch.clientX - touchStart.clientX;
    const vertical = touch.clientY - touchStart.clientY;
    touchStart = undefined;
    if (Math.abs(horizontal) > 45 && Math.abs(horizontal) > Math.abs(vertical)) step(horizontal > 0 ? -1 : 1);
  }, { passive: true });
  signal?.addEventListener('abort', abort, { once: true });
  document.body.append(dialog);
  dialog.showModal();
  show();
  close.focus();
  return dialog;
}
