import test from 'node:test';
import assert from 'node:assert/strict';
import { displayAttributes, videoAttributes, previewSize, videoPreview, parseImageDimensions, photoFitsTelegram, DEFAULT_PROBE_TIMEOUT_MS, DEFAULT_PREVIEW_TIMEOUT_MS } from '../../src/shared/video-attributes.mjs';
import { ManualDelivery } from '../../src/instagram/manual-delivery.mjs';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const metadata = (extra = {}, format) => ({ streams: [{ width: 720, height: 1280, ...extra }], format });
test('display dimensions account for rotation, pixel aspect ratio and duration', () => {
  assert.deepEqual(displayAttributes(metadata({ duration: '63.2' })), { width: 720, height: 1280, duration: 64 });
  assert.deepEqual(displayAttributes(metadata({ sample_aspect_ratio: '2:1', tags: { rotate: '90' } }, { duration: '5.2' })), { width: 1280, height: 1440, duration: 6 });
  for (const rotation of [-90, 270]) assert.deepEqual(displayAttributes(metadata({ tags: { rotate: 0 }, side_data_list: [{ rotation }] })), { width: 1280, height: 720 });
  for (const sample_aspect_ratio of ['N/A', '0:1', '1:1']) assert.deepEqual(displayAttributes(metadata({ sample_aspect_ratio })), { width: 720, height: 1280 });
});
test('invalid dimensions and arbitrary rotation cannot be represented as a Telegram video', async () => {
  for (const data of [null, {}, metadata({ width: 0 }), metadata({ height: -1 }), metadata({ width: 40000 }), metadata({ tags: { rotate: 45 } }), metadata({ sample_aspect_ratio: '1:0' }), metadata({ sample_aspect_ratio: 'bad' })]) assert.equal(displayAttributes(data), null);
  assert.equal(DEFAULT_PROBE_TIMEOUT_MS, 30000);
  assert.equal(DEFAULT_PREVIEW_TIMEOUT_MS, 60000);
  let probeError = null;
  assert.equal(await videoAttributes('/nonexistent/local-video.mp4', { onError: error => { probeError = error; } }), null);
  assert.ok(probeError && typeof probeError.reason === 'string' && typeof probeError.timedOut === 'boolean');
});
function fixture(t, probe, preview = async () => Buffer.from([255, 216, 255, 217])) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'ig-video-display-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  fs.mkdirSync(path.join(root, 'manual'));
  const buffer = Buffer.alloc(32); buffer.write('ftyp', 4); buffer.write('isom', 8);
  fs.writeFileSync(path.join(root, 'manual', 'clip.mp4'), buffer);
  fs.writeFileSync(path.join(root, 'manual', 'photo.jpg'), Buffer.from([255,216,255,...Array(29).fill(0)]));
  const delivery = new ManualDelivery({ root, dir: path.join(root, 'control'), stateDir: root, settings: () => ({}), probe, preview });
  const video = { relativePath: 'manual/clip.mp4', bytes: 32, mediaType: 2, type: 'video', width: 100, height: 100 };
  const photo = { relativePath: 'manual/photo.jpg', bytes: 32, mediaType: 1, type: 'photo' };
  return { delivery, video, photo, result: { username: 'alice', url: 'https://www.instagram.com/p/ABC/', caption: '' } };
}
test('single and album videos use probed final-file dimensions instead of source dimensions', async t => {
  const f = fixture(t, async () => ({ width: 720, height: 1280, duration: 64 }));
  const single = await f.delivery.upload([f.video], f.result, '100', false);
  assert.equal(single.method, 'sendVideo');
  for (const key of ['width', 'height', 'duration']) assert.equal(single.body[key], { width: 720, height: 1280, duration: 64 }[key]);
  const album = await f.delivery.upload([f.photo, f.video], f.result, '100', false);
  assert.equal(album.method, 'sendMediaGroup');
  assert.deepEqual(album.body.media[1], { type: 'video', media: 'attach://media1', supports_streaming: true, width: 720, height: 1280, duration: 64, thumbnail: 'attach://thumb1', cover: 'attach://cover1' });
  assert.equal(single.body.thumbnail, 'attach://thumb0');
  assert.equal(single.body.cover, 'attach://cover0');
  assert.deepEqual(album.files.map(f => f.name), ['media0', 'media1', 'thumb1', 'cover1']);
});
test('unprobed video falls back to documents without changing album boundaries or order', async t => {
  const f = fixture(t, async () => null);
  const single = await f.delivery.upload([f.video], f.result, '100', false);
  assert.equal(single.method, 'sendDocument'); assert.equal(single.body.width, undefined);
  const album = await f.delivery.upload([f.photo, f.video], f.result, '100', false);
  assert.deepEqual(album.body.media.map(m => m.type), ['document', 'document']);
  assert.deepEqual(album.files.map(f => f.filename), ['photo.jpg', 'clip.mp4']);
  assert.ok(album.body.media.every(m => !('supports_streaming' in m) && !('width' in m)));
});
test('preview bounding box preserves portrait, landscape and square display ratios', () => {
  assert.deepEqual(previewSize({ width: 720, height: 1280 }), { width: 180, height: 320 });
  assert.deepEqual(previewSize({ width: 1920, height: 1080 }), { width: 320, height: 180 });
  assert.deepEqual(previewSize({ width: 640, height: 640 }), { width: 320, height: 320 });
  assert.deepEqual(previewSize({ width: 100, height: 200 }), { width: 100, height: 200 });
});
test('failed preview extraction preserves files by sending the original group as documents', async t => {
  const f = fixture(t, async () => ({ width: 720, height: 1280 }), async () => null);
  const upload = await f.delivery.upload([f.photo, f.video], f.result, '100', false);
  assert.deepEqual(upload.body.media.map(m => m.type), ['document', 'document']);
  assert.equal(upload.files.length, 2);
  assert.equal(await videoPreview('/nonexistent/local-video.mp4', { width: 720, height: 1280 }), null);
});

test('image dimension parser handles PNG, JPEG with EXIF orientation and WebP ratios', () => {
  const png = Buffer.alloc(24);
  Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]).copy(png);
  png.writeUInt32BE(1920, 16); png.writeUInt32BE(1080, 20);
  assert.deepEqual(parseImageDimensions(png), { width: 1920, height: 1080 });
  assert.equal(photoFitsTelegram(500_000, parseImageDimensions(png)), true);

  // JPEG with APP1 EXIF Orientation=6 (90 deg rotation) + SOF0 1920x1080 -> display 1080x1920 (9:16)
  const exifPayload = Buffer.alloc(32);
  exifPayload.write('Exif\0\0', 0, 'ascii');
  exifPayload.write('II', 6, 'ascii');
  exifPayload.writeUInt16LE(42, 8);
  exifPayload.writeUInt32LE(8, 10);
  exifPayload.writeUInt16LE(1, 14);
  exifPayload.writeUInt16LE(0x0112, 16);
  exifPayload.writeUInt16LE(3, 18);
  exifPayload.writeUInt32LE(1, 20);
  exifPayload.writeUInt16LE(6, 24);
  const app1 = Buffer.concat([Buffer.from([0xff, 0xe1]), Buffer.from([(exifPayload.length + 2) >> 8, (exifPayload.length + 2) & 0xff]), exifPayload]);
  const sof0 = Buffer.from([0xff, 0xc0, 0x00, 0x0b, 0x08, 0x04, 0x38, 0x07, 0x80, 0x01, 0x01, 0x11, 0x00]); // h=1080, w=1920
  const jpeg = Buffer.concat([Buffer.from([0xff, 0xd8]), app1, sof0]);
  assert.deepEqual(parseImageDimensions(jpeg), { width: 1080, height: 1920 });

  // WebP VP8X 720x1280
  const webp = Buffer.alloc(30);
  webp.write('RIFF', 0, 'ascii'); webp.write('WEBP', 8, 'ascii'); webp.write('VP8X', 12, 'ascii');
  const w = 720 - 1, h = 1280 - 1;
  webp[24] = w & 0xff; webp[25] = (w >> 8) & 0xff; webp[26] = (w >> 16) & 0xff;
  webp[27] = h & 0xff; webp[28] = (h >> 8) & 0xff; webp[29] = (h >> 16) & 0xff;
  assert.deepEqual(parseImageDimensions(webp), { width: 720, height: 1280 });
  assert.equal(photoFitsTelegram(500_000, { width: 100, height: 2500 }), false);
});

test('media tools coalesce hard links, isolate results and invalidate replaced files', async t => {
  const root = fs.mkdtempSync(path.resolve('.media-test-'));
  const previous = process.env.PATH;
  t.after(() => {
    process.env.PATH = previous;
    fs.rmSync(root, { recursive: true, force: true });
  });
  process.env.PATH = root + path.delimiter + previous;
  const file = path.join(root, 'clip.mp4'), alias = path.join(root, 'alias.mp4');
  const calls = tool => fs.readFileSync(path.join(root, tool + '.calls'), 'utf8').trim().split('\n').length;
  const stub = (tool, command) => fs.writeFileSync(path.join(root, tool),
    `#!/bin/sh\necho run >> "$0.calls"\nsleep 0.05\n${command}\n`, { mode: 0o700 });
  stub('ffprobe', `echo '${JSON.stringify(metadata({ duration: '3' }))}'`);
  stub('ffmpeg', "printf '\\377\\330\\377\\331'");
  fs.writeFileSync(file, 'aaaa');
  fs.utimesSync(file, 100, 100);
  fs.linkSync(file, alias);
  const [a, b] = await Promise.all([videoAttributes(file), videoAttributes(alias)]);
  assert.equal(calls('ffprobe'), 1);
  a.width = 1;
  assert.equal(b.width, 720);
  const [first, second] = await Promise.all([videoPreview(file, b), videoPreview(alias, b)]);
  first.fill(0);
  assert.deepEqual(second, Buffer.from([255, 216, 255, 217]));
  assert.deepEqual(await videoPreview(file, b), second);
  assert.equal(calls('ffmpeg'), 1);
  await videoPreview(file, { ...b, duration: 1 });
  assert.equal(calls('ffmpeg'), 2);
  fs.unlinkSync(file);
  fs.writeFileSync(file, 'bbbb');
  fs.utimesSync(file, 100, 100);
  stub('ffprobe', 'exit 1');
  const errors = [];
  const probe = () => videoAttributes(file, { onError: error => errors.push(error.reason) });
  assert.deepEqual(await Promise.all([probe(), probe()]), [null, null]);
  assert.deepEqual(errors, ['EXIT_1', 'EXIT_1']);
  stub('ffprobe', `echo '${JSON.stringify(metadata({ width: 800 }))}'`);
  assert.equal((await probe()).width, 800);
  assert.equal((await videoAttributes(alias)).width, 720);
  assert.equal(calls('ffprobe'), 3);
  fs.utimesSync(file, 101, 101);
  await probe();
  assert.equal(calls('ffprobe'), 4);
});

test('preview retention is bounded and changed media cannot populate the probe cache', async t => {
  const root = fs.mkdtempSync(path.resolve('.media-test-'));
  const previous = process.env.PATH;
  t.after(() => {
    process.env.PATH = previous;
    fs.rmSync(root, { recursive: true, force: true });
  });
  process.env.PATH = root + path.delimiter + previous;
  const file = path.join(root, 'clip.mp4');
  fs.writeFileSync(file, 'clip');
  fs.writeFileSync(path.join(root, 'ffprobe'), `#!/bin/sh
for last do :; done
echo changed >> "$last"
echo '${JSON.stringify(metadata())}'
`, { mode: 0o700 });
  const errors = [];
  assert.equal(await videoAttributes(file, { onError: error => errors.push(error.reason) }), null);
  assert.deepEqual(errors, ['MEDIA_CHANGED']);
  fs.writeFileSync(path.join(root, 'ffmpeg'), "#!/bin/sh\nprintf '\\377\\330\\377\\331'\n", { mode: 0o700 });
  const preview = width => videoPreview(file, { width, height: 32 });
  for (let width = 1; width <= 33; width++) assert.ok(await preview(width));
  fs.writeFileSync(path.join(root, 'ffmpeg'), '#!/bin/sh\nexit 1\n');
  assert.ok(await preview(33));
  assert.equal(await preview(1), null);
});
