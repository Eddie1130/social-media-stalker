import { videoAttributes, videoPreview } from '../shared/video-attributes.mjs';
import { updateNotice, noticeRecipients } from '../telegram/telegram-notices.mjs';
import { mediaEnabled } from '../telegram/telegram-settings.mjs';
import { tikTokContentKinds } from './tiktok-settings.mjs';
import { tikTokContentPlan, contentBody } from './tiktok-content-files.mjs';
import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { load } from '../shared/error-monitor.mjs';
import { XDelivery } from '../x/x-delivery.mjs';
import { tikTokName } from './tiktok-settings.mjs';
import { classifyTikTokLane, validateTikTokEvent } from '../telegram/event-dispatcher.mjs';

function asDocuments(method, body) {
  if (method === 'sendPhoto' || method === 'sendVideo') {
    const media = body.photo || body.video;
    return { method: 'sendDocument', body: { chat_id: body.chat_id, document: media, ...(body.caption !== undefined ? { caption: body.caption } : {}) } };
  }
  if (method === 'sendMediaGroup' && Array.isArray(body.media)) {
    return { method: 'sendMediaGroup', body: { chat_id: body.chat_id, media: body.media.map(item => ({ type: 'document', media: item.media, ...(item.caption !== undefined ? { caption: item.caption } : {}) })) } };
  }
  return null;
}

// Reuse the established durable, per-recipient acknowledgement/uncertainty logic.
export class TikTokDelivery extends XDelivery {
  constructor(options) {
    super({ ...options, scope: 'tiktok', dir: path.join(options.dir, 'tiktok') });
    this.uploadTimeoutMs = 3600000;
    this.probe = options.probe || videoAttributes;
    this.preview = options.preview || videoPreview;
    this.badEvents = new Map();
    this.lastDrainByLane = {};
    this.failedUntil = new Map();
  }
  async enrichVideo(item, index, files, { kind = 'video' } = {}) {
    const media = item.video || item.media;
    if (typeof media !== 'string' || !media.startsWith('file://')) return { ok: true, retryable: false };
    const filename = fileURLToPath(media);
    let probeError = null;
    const attributes = await this.probe(filename, { onError: error => { probeError = error; } });
    if (!attributes) {
      if (probeError) this.log('TIKTOK_VIDEO_PROBE_FAILED', { kind, reason: probeError.reason, timedOut: probeError.timedOut, elapsedMs: probeError.elapsedMs });
      return { ok: false, retryable: Boolean(probeError?.timedOut) };
    }
    Object.assign(item, attributes);
    let previewError = null;
    const preview = await this.preview(filename, attributes, { onError: error => { previewError = error; } });
    if (!preview) {
      if (previewError) this.log('TIKTOK_VIDEO_PREVIEW_FAILED', { kind, reason: previewError.reason, timedOut: previewError.timedOut, elapsedMs: previewError.elapsedMs });
      return { ok: true, hasThumbnail: false, retryable: Boolean(previewError?.timedOut) };
    }
    const blob = new Blob([preview], { type: 'image/jpeg' });
    const name = 'thumb' + index;
    files.push({ name, blob, filename: 'thumbnail.jpg' });
    item.thumbnail = 'attach://' + name;
    return { ok: true, hasThumbnail: true, retryable: false };
  }
  logVideoReceipts(kind, method, body, receipts) {
    const sentItems = method === 'sendVideo' ? [body] : method === 'sendMediaGroup' && Array.isArray(body.media) ? body.media : [];
    for (let idx = 0; idx < sentItems.length; idx++) {
      const sent = sentItems[idx];
      if (method === 'sendMediaGroup' && sent?.type !== 'video') continue;
      const accepted = receipts[idx]?.video;
      const acceptedThumb = accepted?.thumbnail || accepted?.thumb;
      this.log('TIKTOK_VIDEO_SENT', {
        kind,
        method,
        sentWidth: sent.width ?? null,
        sentHeight: sent.height ?? null,
        sentDuration: sent.duration ?? null,
        hasThumbnail: Boolean(sent.thumbnail),
        acceptedWidth: accepted?.width ?? null,
        acceptedHeight: accepted?.height ?? null,
        acceptedDuration: accepted?.duration ?? null,
        acceptedThumbWidth: acceptedThumb?.width ?? null,
        acceptedThumbHeight: acceptedThumb?.height ?? null,
      });
    }
  }
  eligible(event, recipient) {
    const s = this.settings(), user = s.users[recipient.userId];
    if (recipient.requestId) {
      const request = s.tiktokRequests?.[recipient.requestId];
      return s.allowedIds.includes(recipient.userId) && recipient.generation === recipient.requestId &&
        request?.userId === recipient.userId && request.url === recipient.requestUrl;
    }
    if (event.requestId) {
      const r = s.tiktokRequests?.[event.requestId];
      return s.allowedIds.includes(recipient.userId) && r?.userId === recipient.userId && event.requestUrl === r.url;
    }
    if (event.kind === 'notice' && event.noticeKind === 'recovery' && s.allowedIds.includes(recipient.userId) && this.state.notices?.[JSON.stringify([recipient.userId, event.noticeKey])]) return true;
    const sub = Object.hasOwn(user?.tiktokTargets || {}, event.username) ? user.tiktokTargets[event.username] : null;
    if (!s.allowedIds.includes(recipient.userId) || sub?.generation !== recipient.generation) return false;
    if (event.kind === 'notice') return true;
    const preference = sub.notifications[event.kind];
    return mediaEnabled(user, event.at) && preference?.enabled && event.at >= sub.joinedAt && event.at >= preference.since;
  }
  async drain(client, { stopping = () => false, lane = 'all', dispatcher = null } = {}) {
    const dir = path.join(this.stateDir, 'tiktok/events');
    fs.mkdirSync(dir, { recursive: true });
    let ok = true;
    let processed = 0;
    let nextRetryAt = 0;
    const noteRetryAt = ts => {
      if (Number.isFinite(ts) && ts > 0 && (nextRetryAt === 0 || ts < nextRetryAt)) nextRetryAt = ts;
    };
    let entries;
    if (dispatcher) {
      entries = dispatcher.entriesForLane(lane);
      if (dispatcher.hasBackedOffBadEvents) {
        ok = false;
        for (const retryAt of dispatcher.badEvents.values()) noteRetryAt(retryAt);
      }
    } else {
      const names = fs.readdirSync(dir).filter(n => /^[a-f0-9]{64}\.json$/.test(n)).sort();
      const present = new Set(names);
      for (const key of this.badEvents.keys()) if (!present.has(key)) this.badEvents.delete(key);
      entries = names.map(name => ({ name, event: null }));
    }
    const startedAt = Date.now();
    for (const [name, until] of this.failedUntil) {
      if (until <= startedAt) this.failedUntil.delete(name);
    }
    events: for (const itemEntry of entries) {
      const name = itemEntry.name;
      if (stopping()) break;
      const now = Date.now();
      if (!dispatcher && now < (this.badEvents.get(name) || 0)) { ok = false; noteRetryAt(this.badEvents.get(name)); continue; }
      let event;
      let parsedValid = false;
      try {
      if (dispatcher) {
        event = { ...itemEntry.event, recipients: itemEntry.event.recipients.map(r => ({ ...r })) };
        parsedValid = true;
      } else {
        event = load(path.join(dir, name), null);
        if (!event) { this.badEvents.delete(name); continue; }
        validateTikTokEvent(event);
        parsedValid = true;
        this.badEvents.delete(name);
        if (lane !== 'all' && classifyTikTokLane(event.kind) !== lane) continue;
      }
      // Backed-off events must not consume capacity ahead of ready work.
      let counted = false;
      event.recipients = noticeRecipients(this.state, event);
      const content = tikTokContentKinds.includes(event.kind);
      let items;
      for (const recipient of event.recipients) {
        const key = createHash('sha256').update(`${name}:${recipient.userId}:${recipient.generation}`).digest('hex');
        this.state.receipts[key] ||= { nextText: 0, nextGroup: 0, failures: 0 };
        const entry = this.state.receipts[key];
        if (entry.done) continue;
        if (Date.now() < (entry.retryAt || 0)) { ok = false; noteRetryAt(entry.retryAt); continue; }
        const eligible = this.eligible(event, recipient);
        const until = this.failedUntil.get(name);
        if (eligible && until > Date.now()) { ok = false; noteRetryAt(until); continue; }
        if (!counted && ++processed > 100) break events;
        counted = true;
        if (!eligible) { entry.done = true; this.persist(); continue; }
        if ((event.kind === 'notice' && typeof event.noticeKey === 'string') || event.kind === 'start') {
          try {
            const noticeScope = event.kind === 'start' ? `recording-start:${event.username}:${event.at}` : event.noticeKey;
            const stateKey = JSON.stringify([recipient.userId, noticeScope]);
            await updateNotice(client, this.state, stateKey, { at: event.at, userId: recipient.userId, text: event.text, recovery: event.noticeKind === 'recovery' }, () => this.persist());
            const record = this.state.notices?.[stateKey];
            this.log('TIKTOK_NOTICE_UPDATED', {
              kind: event.kind,
              noticeKind: event.noticeKind || null,
              noticeKey: noticeScope,
              resolved: Boolean(record?.resolved),
              messageId: record?.messages?.at(-1) ?? null,
            });
            entry.done = true; delete entry.retryAt; this.persist();
          } catch (error) {
            if (!/^TELEGRAM_/.test(error.message)) throw error;
            entry.failures++; entry.retryAt = Date.now() + 30000; this.persist(); noteRetryAt(entry.retryAt); ok = false;
          }
          continue;
        }
        if (entry.uncertain) {
          const result = await this.send(client, entry, 'sendMessage', { chat_id: recipient.userId, text: `TikTok @${event.username} 傳送結果不確定，避免重複上傳；${event.kind === 'video' ? '本機錄影保留' : '本機檔案保留'}。` }, [], 1, () => this.eligible(event, recipient));
          if (result === 'sent' || result === 'uncertain') { entry.done = true; this.persist(); }
          else { ok = false; noteRetryAt(entry.retryAt); }
          continue;
        }
        items ??= content ? tikTokContentPlan(event, this.root) : [null, ...event.files];
        for (let i = entry.nextGroup; i < items.length && !stopping(); i++) {
          if (event.kind === 'video' && !items[i]) { entry.nextGroup = i + 1; this.persist(); continue; }
          let files = [];
          let retryableEnrichFailure = false;
          let body = { chat_id: recipient.userId, text: event.text }, method = 'sendMessage';
          if (content) {
            method = items[i].method;
            body = { chat_id: recipient.userId, ...contentBody(this.root, event, items[i]) };
            if (entry.documents === true) {
              const fallback = asDocuments(method, body);
              if (fallback) { method = fallback.method; body = fallback.body; }
            } else if (method === 'sendVideo') {
              const enriched = await this.enrichVideo(body, 0, files, { kind: event.kind });
              if (enriched.retryable) retryableEnrichFailure = true;
            } else if (method === 'sendMediaGroup' && Array.isArray(body.media)) {
              for (const [index, item] of body.media.entries()) {
                if (item.type === 'video') {
                  const enriched = await this.enrichVideo(item, index, files, { kind: event.kind });
                  if (enriched.retryable) retryableEnrichFailure = true;
                }
              }
            }
          }
          else if (items[i]) {
            const group = items.slice(i, i + 10);
            const media = [];
            for (const [index, relative] of group.entries()) {
              if (!relative.startsWith(`tiktok/${event.username}/live/`) || relative.split(/[\\/]/).some(p => !p || p === '.' || p === '..') || !relative.endsWith('.mp4')) throw Error('TIKTOK_FILE_INVALID');
              const root = fs.realpathSync(this.root), filename = fs.realpathSync(path.join(root, relative));
              if (!filename.startsWith(root + path.sep) || !fs.statSync(filename).isFile() || fs.statSync(filename).size > 2_000_000_000) throw Error('TIKTOK_FILE_INVALID');
              const item = {type:'video', media: pathToFileURL(filename).href, supports_streaming:true};
              if (i === 1 && index === 0) item.caption = (event.text || `🎥 TikTok LIVE recording\n${path.basename(filename)}`).slice(0,1024);
              const enriched = await this.enrichVideo(item, index, files, { kind: event.kind });
              if (enriched.retryable) retryableEnrichFailure = true;
              media.push(item);
            }
            if (media.length === 1) {
              const {type, media:video, ...attributes} = media[0];
              method = 'sendVideo'; body = {chat_id:recipient.userId, video, ...attributes};
            } else {
              method = 'sendMediaGroup'; body = {chat_id:recipient.userId, media};
            }
            i += group.length - 1;
          }
          if (retryableEnrichFailure && entry.failures < 3) {
            entry.failures++;
            entry.retryAt = Date.now() + 15000;
            this.persist();
            ok = false;
            break;
          }
          const outcome = await this.send(
            client, entry, method, body, files,
            method === 'sendMediaGroup' ? body.media.length : 1,
            () => this.eligible(event, recipient),
            receipts => this.logVideoReceipts(event.kind, method, body, receipts),
          );
          if (outcome === 'rejected' && content && !entry.documents && asDocuments(method, body)) {
            entry.documents = true; delete entry.retryAt; delete entry.localError; this.persist();
            i--; continue;
          }
          if (outcome !== 'sent') { ok = false; break; }
          entry.nextGroup = i + 1; delete entry.documents; this.persist();
        }
        if (entry.nextGroup === items.length) { entry.done = true; this.persist(); }
        if (!entry.done && entry.retryAt) noteRetryAt(entry.retryAt);
      }
      if (event.recipients.every(r => this.state.receipts[createHash('sha256').update(`${name}:${r.userId}:${r.generation}`).digest('hex')]?.done)) {
        const until = this.failedUntil.get(name);
        if (!counted && until > Date.now()) { ok = false; noteRetryAt(until); continue; }
        if (!counted && ++processed > 100) break;
        if (event.kind !== 'start' && !event.noticeKey) {
          let manualUpdated = false;
          for (const recipient of event.recipients) {
            const ids = recipient.requestIds || [recipient.requestId || event.requestId];
            for (const id of ids) {
              if (id && this.settings().tiktokRequests?.[id]?.userId === recipient.userId) {
                (this.state.manualDone ||= {})[id] = true;
                manualUpdated = true;
              }
            }
          }
          if (manualUpdated) this.persist();
        }
        try { fs.unlinkSync(path.join(dir, name)); } catch (err) { if (err?.code !== 'ENOENT') throw err; }
        this.badEvents.delete(name);
        this.failedUntil.delete(name);
        dispatcher?.markRemoved(name);
      }
      } catch {
        ok = false;
        if (parsedValid) {
          // Recheck eligibility even during local file failures so unsubscribing still cancels.
          const retryAt = Date.now() + 15000;
          this.failedUntil.set(name, retryAt);
          noteRetryAt(retryAt);
        } else {
          const retryAt = Date.now() + 60000;
          this.badEvents.set(name, retryAt);
          noteRetryAt(retryAt);
        }
        this.log('TIKTOK_DELIVERY_FAILED', { event: name, reason: 'TIKTOK_EVENT_OR_FILE_UNAVAILABLE' });
      }
    }
    this.lastDrainByLane[lane] = { limited: processed > 100, nextRetryAt };
    return ok;
  }
}
