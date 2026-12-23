// Shared Chromium launch flags for short-lived Instagram workers.
// Disables background networking, component updates, UMA metrics, and GPU shader disk cache
// so ephemeral runs avoid unnecessary HDD writes and cold-start CPU spikes.
export const INSTAGRAM_CHROMIUM_ARGS = Object.freeze([
  '--no-sandbox',
  '--disable-dev-shm-usage',
  '--no-first-run',
  '--no-default-browser-check',
  '--disable-extensions',
  '--disable-sync',
  '--disable-background-networking',
  '--disable-component-update',
  '--disable-breakpad',
  '--disable-client-side-phishing-detection',
  '--safebrowsing-disable-auto-update',
  '--disable-domain-reliability',
  '--no-pings',
  '--metrics-recording-only',
  '--disable-gpu-shader-disk-cache',
  '--disk-cache-size=16777216',
  '--media-cache-size=1',
  '--disable-features=BackForwardCache,OptimizationHints,MediaRouter,Translate',
]);
