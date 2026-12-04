let observer;
const targets = new WeakMap();

export function observeVideo(video, { signal, onExit } = {}) {
  if (signal?.aborted) return () => {};
  if ('IntersectionObserver' in globalThis) {
    observer ??= new IntersectionObserver((entries) => {
      for (const { target, isIntersecting } of entries) {
        if (!isIntersecting && targets.has(target)) {
          target.pause();
          targets.get(target)?.();
        }
      }
    });
    targets.set(video, onExit);
    observer.observe(video);
  }
  function dispose() {
    observer?.unobserve(video);
    targets.delete(video);
    video.pause();
    signal?.removeEventListener('abort', dispose);
  }
  signal?.addEventListener('abort', dispose, { once: true });
  return dispose;
}
