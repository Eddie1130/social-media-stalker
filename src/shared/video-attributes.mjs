import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import fs from 'node:fs';
import path from 'node:path';

const run = promisify(execFile);
export const DEFAULT_PROBE_TIMEOUT_MS = 30000;
export const DEFAULT_PREVIEW_TIMEOUT_MS = 60000;
const pending = new Map();
const PROBE_LIMIT = 256;
const PREVIEW_LIMIT = 32; // Each JPEG is below 200 KB.
const probeCache = new Map();
const previewCache = new Map();

function lruGet(cache, key) {
  if (!cache.has(key)) return undefined;
  const value = cache.get(key);
  cache.delete(key);
  cache.set(key, value);
  return value;
}

function lruSet(cache, key, value, limit) {
  cache.delete(key);
  cache.set(key, value);
  if (cache.size > limit) cache.delete(cache.keys().next().value);
}

async function fileIdentity(resolved) {
  await fs.promises.access(resolved, fs.constants.R_OK);
  const stat = await fs.promises.stat(resolved, { bigint: true });
  if (!stat.isFile()) throw Object.assign(new Error(), { code: 'INVALID_MEDIA' });
  return stat.ino ? [stat.dev, stat.ino, stat.size, stat.mtimeNs].join(':') : null;
}

async function produceMedia(resolved, identity, produce, cache, key, limit) {
  const result = await produce();
  if (result.value && key) {
    // Only the producer can validate the path opened by the external tool.
    if (await fileIdentity(resolved) !== identity) {
      return { error: { timedOut: false, reason: 'MEDIA_CHANGED' } };
    }
    lruSet(cache, key, result.value, limit);
  }
  return result;
}

// Share only matching timeout budgets. Failures are reported to each caller and never cached.
async function cachedMedia(resolved, variant, timeoutMs, onError, produce) {
  const started = Date.now();
  let failure;
  try {
    const identity = await fileIdentity(resolved);
    const key = identity && identity + ':' + variant;
    const flight = key && key + ':' + timeoutMs;
    const preview = variant !== 'probe';
    const cache = preview ? previewCache : probeCache;
    const copy = value => preview ? Buffer.from(value) : { ...value };
    const cached = key && lruGet(cache, key);
    if (cached) return copy(cached);

    let task = flight && pending.get(flight);
    const waiting = Boolean(task);
    if (!task) {
      task = produceMedia(resolved, identity, produce, cache, key, preview ? PREVIEW_LIMIT : PROBE_LIMIT);
      if (flight) pending.set(flight, task);
    }
    try {
      const { value, error } = await task;
      if (!value) failure = error;
      else if (waiting && await fileIdentity(resolved) !== identity) {
        failure = { timedOut: false, reason: 'MEDIA_CHANGED' };
      } else return copy(value);
    } finally {
      if (!waiting && flight) pending.delete(flight);
    }
  } catch (error) {
    failure = mediaToolError(error);
  }
  onError?.({ ...failure, elapsedMs: Date.now() - started });
  return null;
}

function mediaToolError(error) {
  const timedOut = Boolean(error?.killed || error?.signal === 'SIGTERM' || error?.code === 'ETIMEDOUT');
  const reason = timedOut ? 'TIMEOUT'
    : typeof error?.code === 'string' && /^[A-Z0-9_]+$/.test(error.code) ? error.code
      : Number.isInteger(error?.code) ? `EXIT_${error.code}` : 'TOOL_FAILED';
  return { timedOut, reason };
}

export function validMediaDimensions(width, height) {
  return Number.isInteger(width) && Number.isInteger(height) && width > 0 && height > 0 && width <= 32768 && height <= 32768;
}

function exifOrientation(bytes, start, length) {
  const end = Math.min(bytes.length, start + length);
  if (end - start < 14 || bytes.toString('ascii', start, start + 6) !== 'Exif\0\0') return 1;
  const tiff = start + 6;
  const little = bytes[tiff] === 0x49 && bytes[tiff + 1] === 0x49;
  const big = bytes[tiff] === 0x4d && bytes[tiff + 1] === 0x4d;
  if (!little && !big) return 1;
  const u16 = offset => little ? bytes.readUInt16LE(offset) : bytes.readUInt16BE(offset);
  const u32 = offset => little ? bytes.readUInt32LE(offset) : bytes.readUInt32BE(offset);
  if (u16(tiff + 2) !== 42) return 1;
  const ifd = tiff + u32(tiff + 4);
  if (ifd + 2 > end) return 1;
  const count = u16(ifd);
  for (let i = 0; i < count; i++) {
    const entry = ifd + 2 + i * 12;
    if (entry + 12 > end) break;
    if (u16(entry) === 0x0112) {
      const value = u16(entry + 8);
      return value >= 1 && value <= 8 ? value : 1;
    }
  }
  return 1;
}

// Parse actual display dimensions for PNG, JPEG (including EXIF orientation) and WebP.
export function parseImageDimensions(bytes) {
  if (!bytes || bytes.length < 12) return null;
  if (bytes.length >= 24 && bytes.subarray(0, 8).equals(Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]))) {
    const width = bytes.readUInt32BE(16), height = bytes.readUInt32BE(20);
    return validMediaDimensions(width, height) ? { width, height } : null;
  }
  if (bytes.length >= 30 && bytes.toString('ascii', 0, 4) === 'RIFF' && bytes.toString('ascii', 8, 12) === 'WEBP') {
    const chunk = bytes.toString('ascii', 12, 16);
    if (chunk === 'VP8X') {
      const width = 1 + (bytes[24] | (bytes[25] << 8) | (bytes[26] << 16));
      const height = 1 + (bytes[27] | (bytes[28] << 8) | (bytes[29] << 16));
      return validMediaDimensions(width, height) ? { width, height } : null;
    }
    if (chunk === 'VP8 ' && bytes[23] === 0x9d && bytes[24] === 0x01 && bytes[25] === 0x2a) {
      const width = bytes.readUInt16LE(26) & 0x3fff, height = bytes.readUInt16LE(28) & 0x3fff;
      return validMediaDimensions(width, height) ? { width, height } : null;
    }
    if (chunk === 'VP8L' && bytes[20] === 0x2f) {
      const bits = bytes.readUInt32LE(21);
      const width = (bits & 0x3fff) + 1, height = ((bits >> 14) & 0x3fff) + 1;
      return validMediaDimensions(width, height) ? { width, height } : null;
    }
    return null;
  }
  if (bytes[0] !== 0xff || bytes[1] !== 0xd8) return null;
  let orientation = 1;
  for (let at = 2; at + 3 < bytes.length;) {
    if (bytes[at] !== 0xff) return null;
    while (at < bytes.length && bytes[at] === 0xff) at++;
    if (at >= bytes.length) return null;
    const marker = bytes[at];
    if (marker === 0xd9 || marker === 0xda) return null;
    if ((marker >= 0xd0 && marker <= 0xd8) || marker === 0x01) { at++; continue; }
    if (at + 2 >= bytes.length) return null;
    const length = bytes.readUInt16BE(at + 1);
    if (length < 2) return null;
    if (marker === 0xe1 && orientation === 1) orientation = exifOrientation(bytes, at + 3, length - 2);
    if ([0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf].includes(marker)) {
      if (at + 7 >= bytes.length) return null;
      let height = bytes.readUInt16BE(at + 4), width = bytes.readUInt16BE(at + 6);
      if (orientation >= 5 && orientation <= 8) [width, height] = [height, width];
      return validMediaDimensions(width, height) ? { width, height } : null;
    }
    at += 1 + length;
  }
  return null;
}

export function imageDimensions(filename) {
  let fd;
  try {
    fd = fs.openSync(filename, 'r');
    const size = fs.fstatSync(fd).size;
    const bytes = Buffer.alloc(Math.min(524288, size));
    const read = fs.readSync(fd, bytes, 0, bytes.length, 0);
    return parseImageDimensions(bytes.subarray(0, read));
  } catch {
    return null;
  } finally {
    if (fd !== undefined) fs.closeSync(fd);
  }
}

export function photoFitsTelegram(bytes, dimensions) {
  if (!Number.isFinite(bytes) || bytes > 10_000_000 || !dimensions) return false;
  const { width, height } = dimensions;
  if (!validMediaDimensions(width, height)) return false;
  return width + height <= 10000 && Math.max(width, height) / Math.min(width, height) <= 20;
}

// Telegram needs display dimensions, including pixel aspect ratio and rotation.
export function displayAttributes(data) {
  const stream = data?.streams?.[0];
  if (!stream || !Number.isInteger(stream.width) || !Number.isInteger(stream.height) || stream.width <= 0 || stream.height <= 0) return null;
  let width = stream.width, height = stream.height;
  const sar = stream.sample_aspect_ratio;
  if (sar && sar !== 'N/A' && sar !== '0:1') {
    if (!/^\d+:\d+$/.test(sar)) return null;
    const [numerator, denominator] = sar.split(':').map(Number);
    if (!numerator || !denominator) return null;
    width = Math.round(width * numerator / denominator);
  }
  const matrix = stream.side_data_list?.find(item => item.rotation !== undefined);
  const rotation = Number(matrix?.rotation ?? stream.tags?.rotate ?? 0);
  const turns = rotation / 90;
  if (!Number.isFinite(turns) || Math.abs(turns - Math.round(turns)) > 0.001) return null;
  if (Math.abs(Math.round(turns) % 2) === 1) [width, height] = [height, width];
  if (![width, height].every(value => Number.isInteger(value) && value > 0 && value <= 32768)) return null;
  const attributes = { width, height };
  const seconds = Number(stream.duration == null || stream.duration === 'N/A' ? data.format?.duration : stream.duration);
  if (Number.isFinite(seconds) && seconds >= 0 && Math.ceil(seconds) < 2 ** 31) attributes.duration = Math.ceil(seconds);
  return attributes;
}

export async function videoAttributes(filename, { timeoutMs = DEFAULT_PROBE_TIMEOUT_MS, onError } = {}) {
  const resolved = path.resolve(filename);
  return cachedMedia(resolved, 'probe', timeoutMs, onError, () => probeVideo(resolved, timeoutMs));
}

async function probeVideo(resolved, timeoutMs) {
  try {
    const { stdout } = await run('ffprobe', [
      '-v', 'error', '-protocol_whitelist', 'file', '-f', 'mov',
      '-select_streams', 'v:0', '-show_entries',
      'stream=width,height,sample_aspect_ratio,duration:stream_tags=rotate:stream_side_data=rotation:format=duration',
      '-of', 'json', resolved,
    ], { timeout: timeoutMs, maxBuffer: 256 * 1024, encoding: 'utf8' });
    const attributes = displayAttributes(JSON.parse(stdout));
    return attributes ? { value: attributes } : { error: { timedOut: false, reason: 'INVALID_ATTRIBUTES' } };
  } catch (error) {
    return { error: mediaToolError(error) };
  }
}

export function previewSize({ width, height }) {
  const factor = Math.min(1, 320 / Math.max(width, height));
  return { width: Math.max(1, Math.round(width * factor)), height: Math.max(1, Math.round(height * factor)) };
}

function validJpegPreview(buffer) {
  return Boolean(buffer && buffer.length >= 4 && buffer.length < 200000 && buffer[0] === 255 && buffer[1] === 216 && buffer.at(-2) === 255 && buffer.at(-1) === 217);
}

// Render an upright JPEG with square pixels; never crop or alter the video.
export async function videoPreview(filename, attributes, { timeoutMs = DEFAULT_PREVIEW_TIMEOUT_MS, onError } = {}) {
  const size = previewSize(attributes);
  const resolved = path.resolve(filename);
  const useOffset = Number.isFinite(attributes?.duration) && attributes.duration >= 2;
  const variant = [size.width, size.height, useOffset].join(':');
  return cachedMedia(resolved, variant, timeoutMs, onError, () => renderPreview(resolved, size, useOffset, timeoutMs));
}

async function renderPreview(resolved, size, useOffset, timeoutMs) {
  const offsets = useOffset ? ['1', null] : [null];
  let lastError = { timedOut: false, reason: 'INVALID_PREVIEW' };
  for (const offset of offsets) {
    try {
      const args = [
        '-v', 'error', '-nostdin', '-threads', '1', '-protocol_whitelist', 'file', '-f', 'mov',
        ...(offset ? ['-ss', offset] : []),
        '-i', resolved, '-map', '0:v:0', '-frames:v', '1', '-an',
        '-vf', `scale=${size.width}:${size.height},setsar=1`,
        '-threads', '1', '-c:v', 'mjpeg', '-q:v', '3', '-f', 'image2pipe', 'pipe:1',
      ];
      const { stdout } = await run('ffmpeg', args, { timeout: timeoutMs, maxBuffer: 256 * 1024, encoding: 'buffer' });
      if (validJpegPreview(stdout)) return { value: stdout };
      lastError = { timedOut: false, reason: 'INVALID_PREVIEW' };
    } catch (error) {
      lastError = mediaToolError(error);
      if (lastError.timedOut) break;
    }
  }
  return { error: lastError };
}
