import { videoAttributes, videoPreview } from '../shared/video-attributes.mjs';
import { updateNotice, noticeRecipients } from '../telegram/telegram-notices.mjs';
import { mediaEnabled } from '../telegram/telegram-settings.mjs';
import { tikTokContentKinds } from './tiktok-settings.mjs';
import { tikTokContentPlan, contentBody } from './tiktok-content-files.mjs';
import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { load } from '../shared/error-monitor.mjs';
import { XDelivery } from '../x/x-delivery.mjs';
import { tikTokName } from './tiktok-settings.mjs';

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
    super({ ...options, dir: path.join(options.dir, 'tiktok') });
    this.uploadTimeoutMs = 3600000;
    this.probe = options.probe || videoAttributes;
    this.preview = options.preview || videoPreview;
  }
  async enrichVideo(item, index, files) {
    const media = item.video || item.media;
    if (typeof media !== 'string' || !media.startsWith('file://')) return;
    const filename = fileURLToPath(media);
    const attributes = await this.probe(filename);
    if (!attributes) return;
    Object.assign(item, attributes);
    const preview = await this.preview(filename, attributes);
    if (!preview) return;
    const blob = new Blob([preview], { type: 'image/jpeg' });
    for (const field of ['thumbnail', 'cover']) {
      const name = field === 'thumbnail' && index === 0 ? field : field + index;
      files.push({ name, blob, filename: field + '.jpg' });
      item[field] = 'attach://' + name;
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
  async drain(client, { stopping = () => false, lane = 'all' } = {}) {
    const dir = path.join(this.stateDir, 'tiktok/events');
    fs.mkdirSync(dir, { recursive: true });
    let ok = true;
    let processed = 0;
    for (const name of fs.readdirSync(dir).filter(n => /^[a-f0-9]{64}\.json$/.test(n)).sort()) {
      if (stopping()) break;
      let event;
      try {
      event = load(path.join(dir, name), null);
      if (!event || !tikTokName(event.username) || !['start','video','notice', ...tikTokContentKinds].includes(event.kind) || !Number.isFinite(event.at) || !Array.isArray(event.recipients) || event.recipients.some(r => !/^[1-9]\d{0,19}$/.test(r?.userId) || typeof r.generation !== 'string') || typeof event.text !== 'string' || event.text.length > 100000 || !Array.isArray(event.files) || event.files.some(f => typeof f !== 'string')) throw Error('TIKTOK_EVENT_INVALID');
      if (lane === 'video' && event.kind !== 'video' || lane === 'notice' && !['notice', 'start'].includes(event.kind) || lane === 'content' && (!tikTokContentKinds.includes(event.kind) || event.kind === 'story') || lane === 'story' && event.kind !== 'story') continue;
      if (++processed > 100) break;
      event.recipients = noticeRecipients(this.state, event);
      for (const recipient of event.recipients) {
        const key = createHash('sha256').update(`${name}:${recipient.userId}:${recipient.generation}`).digest('hex');
        const entry = this.state.receipts[key] ||= { nextText: 0, nextGroup: 0, failures: 0 };
        if (entry.done || Date.now() < (entry.retryAt || 0)) continue;
        if (!this.eligible(event, recipient)) { entry.done = true; this.persist(); continue; }
        if ((event.kind === 'notice' && typeof event.noticeKey === 'string') || event.kind === 'start') {
          try {
            await updateNotice(client, this.state, JSON.stringify([recipient.userId, event.kind === 'start' ? `recording-start:${event.username}:${event.at}` : event.noticeKey]), { at: event.at, userId: recipient.userId, text: event.text, recovery: event.noticeKind === 'recovery' }, () => this.persist());
            entry.done = true; delete entry.retryAt; this.persist();
          } catch (error) {
            if (!/^TELEGRAM_/.test(error.message)) throw error;
            entry.failures++; entry.retryAt = Date.now() + 30000; this.persist(); ok = false;
          }
          continue;
        }
        if (entry.uncertain) {
          const result = await this.send(client, entry, 'sendMessage', { chat_id: recipient.userId, text: `TikTok @${event.username} 傳送結果不確定，避免重複上傳；本機錄影保留。` }, [], 1, () => this.eligible(event, recipient));
          if (result === 'sent' || result === 'uncertain') { entry.done = true; this.persist(); }
          else ok = false;
          continue;
        }
        const content = tikTokContentKinds.includes(event.kind);
        const items = content ? tikTokContentPlan(event, this.root) : [null, ...event.files];
        for (let i = entry.nextGroup; i < items.length && !stopping(); i++) {
          if (event.kind === 'video' && !items[i]) { entry.nextGroup = i + 1; this.persist(); continue; }
          let files = [];
          let body = { chat_id: recipient.userId, text: event.text }, method = 'sendMessage';
          if (content) {
            method = items[i].method;
            body = { chat_id: recipient.userId, ...contentBody(this.root, event, items[i]) };
            if (entry.documents === true) {
              const fallback = asDocuments(method, body);
              if (fallback) { method = fallback.method; body = fallback.body; }
            } else if (method === 'sendVideo') {
              await this.enrichVideo(body, 0, files);
            } else if (method === 'sendMediaGroup' && Array.isArray(body.media)) {
              for (const [index, item] of body.media.entries()) {
                if (item.type === 'video') await this.enrichVideo(item, index, files);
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
              const item = {type:'video', media:'file://' + filename, supports_streaming:true};
              if (i === 1 && index === 0) item.caption = (event.text || `🎥 TikTok LIVE recording\n${path.basename(filename)}`).slice(0,1024);
              await this.enrichVideo(item, index, files);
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
          const outcome = await this.send(client, entry, method, body, files, method === 'sendMediaGroup' ? body.media.length : 1, () => this.eligible(event, recipient));
          if (outcome === 'rejected' && content && !entry.documents && asDocuments(method, body)) {
            entry.documents = true; delete entry.retryAt; delete entry.localError; this.persist();
            i--; continue;
          }
          if (outcome !== 'sent') { ok = false; break; }
          entry.nextGroup = i + 1; delete entry.documents; this.persist();
        }
        if (entry.nextGroup === items.length) { entry.done = true; this.persist(); }
      }
      if (event.recipients.every(r => this.state.receipts[createHash('sha256').update(`${name}:${r.userId}:${r.generation}`).digest('hex')]?.done)) {
        if (event.kind !== 'start' && !event.noticeKey) {
          for (const recipient of event.recipients) {
            const ids = recipient.requestIds || [recipient.requestId || event.requestId];
            for (const id of ids) {
              if (id && this.settings().tiktokRequests?.[id]?.userId === recipient.userId) {
                (this.state.manualDone ||= {})[id] = true;
              }
            }
          }
          if (event.requestId || event.recipients.some(r => r.requestId)) this.persist();
        }
        fs.unlinkSync(path.join(dir, name));
      }
      } catch {
        ok = false;
        this.log('TIKTOK_DELIVERY_FAILED', { event: name, reason: 'TIKTOK_EVENT_OR_FILE_UNAVAILABLE' });
      }
    }
    return ok;
  }
}
