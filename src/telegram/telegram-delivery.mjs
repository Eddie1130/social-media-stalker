import { persistDelivery, prepareDelivery } from './delivery-persistence.mjs';
import { updateNotice, validateNotices } from './telegram-notices.mjs';
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { isRelationshipAlertKey, load } from '../shared/error-monitor.mjs';
import { userTarget, subscribed, alertRecipients, alertText, validUsername, mediaEnabled } from './telegram-settings.mjs';
import { mediaRequest, validMediaUrl } from '../instagram/story-media.mjs';
import { validMediaDimensions } from '../shared/video-attributes.mjs';

const protectedTask = task => task?.inflight || task?.uncertain;
const object = v => v && typeof v === 'object' && !Array.isArray(v);
const MAX_EPHEMERAL_CLIENT_FAILURES = 5;
// Validate every album member at the event boundary; never forward arbitrary URLs.
function catalogMedia(method, body) {
  const items=method==='sendMediaGroup'?body?.media:[{type:method==='sendPhoto'?'photo':method==='sendVideo'?'video':'',media:body?.photo||body?.video,...(body?.width!==undefined||body?.height!==undefined?{width:body.width,height:body.height}:{}),...(body?.caption!==undefined?{caption:body.caption}:{})}];
  if(!Array.isArray(items)||items.length<1||items.length>10||(method==='sendMediaGroup'&&items.length<2)||
    items.some(item=>!['photo','video'].includes(item?.type)||!validMediaUrl(item.media)||(item.caption!==undefined&&typeof item.caption!=='string')||((item.width!==undefined||item.height!==undefined)&&!validMediaDimensions(item.width,item.height))))throw Error('TELEGRAM_EVENT_MEDIA_INVALID');
  return items.map(item=>({type:item.type,media:item.media,...(item.type==='video'?{supports_streaming:true,...(validMediaDimensions(item.width,item.height)?{width:item.width,height:item.height}:{})}:{}),...(item.caption!==undefined?{caption:item.caption}:{})}));
}
function mediaBody(items) {
  if(items.length>1)return {method:'sendMediaGroup',body:{media:items}};
  const item=items[0];return {method:item.type==='video'?'sendVideo':'sendPhoto',body:{[item.type]:item.media,...(item.type==='video'?{supports_streaming:true,...(validMediaDimensions(item.width,item.height)?{width:item.width,height:item.height}:{})}:{}),...(item.caption!==undefined?{caption:item.caption}:{})}};
}

async function archivedAlbum(root, folder, media, assets) {
  if (typeof folder !== 'string' || !/^[A-Za-z0-9_.]{1,60}$/.test(folder) || ['.', '..'].includes(folder)) return null;
  try {
    const accountRoot = path.join(await fs.promises.realpath(root), 'instagram', folder);
    return await Promise.all(media.map(async (item, index) => {
      const asset = assets[index];
      const relative = asset?.relativePath;
      if (!asset?.archiveDone || typeof relative !== 'string' || !relative.startsWith('posts/') ||
          relative.split('/').some(part => !part || part === '.' || part === '..') || /[\\\0]/.test(relative)) {
        throw Error('IG_ALBUM_ARCHIVE_UNAVAILABLE');
      }
      const filename = path.join(accountRoot, relative);
      if (await fs.promises.realpath(filename) !== filename) throw Error('IG_ALBUM_ARCHIVE_UNAVAILABLE');
      const stat = await fs.promises.stat(filename);
      if (!stat.isFile() || stat.size < 12 || stat.size !== asset.bytes) throw Error('IG_ALBUM_ARCHIVE_UNAVAILABLE');
      return { ...item, media: pathToFileURL(filename).href };
    }));
  } catch {
    return null;
  }
}

export class PersonalDelivery {
  constructor({ backend = null, scope = 'personal', dir, stateDir, root, settings, log = () => {} }) {
    Object.assign(this, { dir, stateDir, root, settings, log });
    this.file = path.join(dir, 'delivery.json');
    this.backend = backend;
    this.scope = scope;
    const fromJson = () => {
      if (fs.existsSync(this.file + '.required') && !fs.existsSync(this.file)) throw Error('TELEGRAM_DELIVERY_HISTORY_MISSING');
      return load(this.file, { version: 1, pending: {}, seen: {}, firstSeen: {}, initialized: {}, summaries: {}, legacyImported: false });
    };
    this.state = backend ? backend.read(scope, fromJson) : fromJson();
    validateNotices(this.state);
    const s = this.state;
    if (s.version !== 1 || ![s.pending, s.seen, s.firstSeen, s.initialized, s.summaries].every(object) || typeof s.legacyImported !== 'boolean') throw Error('TELEGRAM_DELIVERY_HISTORY_INVALID');
    if (!s.legacyImported) {
      const config = settings(), owner = config.users[config.ownerId];
      const layout = load(path.join(stateDir, 'archive-layout.json'), { accounts: {} });
      for (const [target, name] of Object.entries(layout.accounts || {})) {
        const sub = userTarget(owner, name); if (!sub) continue;
        const old = load(path.join(stateDir, `watch-media-${target}.json`), null);
        for (const [id, at] of Object.entries(old?.sent || {})) s.seen[this.key(config.ownerId, sub, name, 'story', id)] = at;
      }
      s.legacyImported = true;
    }
    for(const task of Object.values(s.pending))if(task.inflight){task.uncertain=true;delete task.inflight;}
    this.dirty = false;
    this.persist();
  }
  hasSeen(key) {
    return Object.hasOwn(this.state.seen, key) || Boolean(this.backend?.hasSeen(key));
  }
  markDirty() {
    this.dirty = true;
  }
  flushDirty() {
    if (this.dirty) this.persist({ barrier: true });
  }
  persist({ barrier = true } = {}) {
    this.markDirty();
    if (!barrier) return;
    if (this.backend) {
      this.backend.save(this.scope, this.state);
      this.dirty = false;
      return;
    }
    const content = JSON.stringify(this.state);
    if (content !== this.persistedContent || !fs.existsSync(this.file) || !fs.existsSync(this.file + '.required')) {
      // A failed directory sync may already have replaced the previous snapshot.
      this.persistedContent = undefined;
      persistDelivery(this.file, this.state);
      this.persistedContent = content;
    }
    this.dirty = false;
  }
  key(id, sub, name, kind, mediaId) { return `${id}:${sub.generation}:${name}:${kind}:${mediaId}`; }
  enqueue(key, task) {
    if (this.hasSeen(key)) return;
    const old = this.state.pending[key];
    if (protectedTask(old)) return;
    this.state.pending[key] = { ...task, at: old?.at ?? task.at ?? Date.now(), eligibilityAt: old?.eligibilityAt ?? task.eligibilityAt, failures: old?.failures || 0, retryAt: old?.retryAt || 0 };
  }
  ingest(event) {
    const s = this.settings();
    if (event?.version !== 1 || !Number.isFinite(event.at)) throw Error('TELEGRAM_EVENT_INVALID');
    if (event.type === 'alert') {
      if (typeof event.text !== 'string' || event.text.length > 3500 || typeof event.id !== 'string') throw Error('TELEGRAM_ALERT_INVALID');
      if (event.kind === 'status' || (event.kind !== 'recovery' && isRelationshipAlertKey(event.issueKey))) return;
      const recipients = new Set(alertRecipients(s, event));
      if (event.kind === 'recovery') for (const id of s.allowedIds) if (this.state.notices?.[JSON.stringify([id, event.issueKey])]) recipients.add(id);
      for (const id of recipients) this.enqueue(`alert:${event.id}:${id}`, { userId: id, type: 'alert', scope: event,
        method: 'sendMessage', body: { chat_id: id, text: alertText(s, id, event), link_preview_options: { is_disabled: true } } });
      this.persist(); return;
    }
    if (!validUsername(event.username) || !/^\d+$/.test(event.target || '')) throw Error('TELEGRAM_EVENT_TARGET_INVALID');
    const names = event.usernames?.length ? event.usernames : [event.username];
    if (!Array.isArray(names) || !names.every(validUsername)) throw Error('TELEGRAM_EVENT_TARGET_INVALID');
    if (event.type === 'stories') {
      if (!Array.isArray(event.stories)) throw Error('TELEGRAM_EVENT_STORIES_INVALID');
      for (const story of event.stories) {
        if (!/^\d+(?:_\d+)?$/.test(story.id) || !validMediaUrl(story.mediaUrl) || ![1, 2].includes(story.mediaType)) throw Error('TELEGRAM_EVENT_MEDIA_INVALID');
        const firstKey = `${event.target}:${story.id}`;
        this.state.firstSeen[firstKey] ??= event.at;
      }
      for (const id of s.allowedIds) for (const name of new Set(names)) {
        const sub = subscribed(s, id, name);
        if (!sub || !mediaEnabled(s.users[id], event.at) || event.at < sub.joinedAt) continue;
        const initKey = `${id}:${sub.generation}:${name}`;
        const initial = !this.state.initialized[initKey];
        const pref = sub.notifications.story;
        for (const story of event.stories) {
          if (!pref.enabled || (story.expiringAt && story.expiringAt * 1000 <= Date.now())) continue;
          const key = this.key(id, sub, name, 'story', story.id);
          if (!initial && !this.state.pending[key] && this.state.firstSeen[`${event.target}:${story.id}`] < pref.since) continue;
          if (event.at < pref.since) continue;
          const request = mediaRequest({ ...story, username: event.username }, id);
          this.enqueue(key, { userId: id, type: 'media', username: name, generation: sub.generation, kind: 'story',
            ...(Number.isFinite(story.expiringAt) ? { expiringAt: story.expiringAt } : {}),
            eligibilityAt: Math.max(this.state.firstSeen[`${event.target}:${story.id}`], initial ? sub.joinedAt : 0), ...request });
        }
        this.state.initialized[initKey] = true;
      }
    } else if (event.type === 'media') {
      if (!['post', 'highlight'].includes(event.kind) || typeof event.id !== 'string' || !['sendPhoto', 'sendVideo', 'sendMediaGroup'].includes(event.method) || !Number.isFinite(event.publishedAt)) throw Error('TELEGRAM_EVENT_MEDIA_INVALID');
      const media=catalogMedia(event.method,event.body),ids=event.ids??[event.id];
      if(!Array.isArray(ids)||ids.length!==media.length||ids.some(id=>typeof id!=='string'||!id)||new Set(ids).size!==ids.length)throw Error('TELEGRAM_EVENT_MEDIA_INVALID');
      const times = event.publishedTimes ?? media.map(() => event.publishedAt);
      if (!Array.isArray(times) || times.length !== media.length || !times.every(Number.isFinite)) throw Error('TELEGRAM_EVENT_MEDIA_INVALID');
      if((event.postId!==undefined||event.postOrder!==undefined)&&(!/^\d+$/.test(event.postId)||!Number.isInteger(event.postOrder)||event.postOrder<1||event.kind!=='post'))throw Error('TELEGRAM_EVENT_MEDIA_INVALID');
      if(event.captionTail!==undefined&&(!Array.isArray(event.captionTail)||event.captionTail.length>50||event.captionTail.some(t=>typeof t!=='string'||!t.length||t.length>4000)))throw Error('TELEGRAM_EVENT_MEDIA_INVALID');
      for (const id of s.allowedIds) for (const name of new Set(names)) {
        const sub = subscribed(s, id, name), pref = sub?.notifications[event.kind];
        if (!sub || !mediaEnabled(s.users[id], event.at) || !pref.enabled || event.at < Math.max(sub.joinedAt, pref.since)) continue;
        const key = this.key(id, sub, name, event.kind, event.id);
        const receiptKeys=ids.map(mediaId=>this.key(id,sub,name,event.kind,mediaId));
        // Replayed albums must not replace a protected single or split an uncertain group.
        if (protectedTask(this.state.pending[key])) continue;
        const indexes=media.map((_,i)=>i).filter(i=>!protectedTask(this.state.pending[receiptKeys[i]])&&times[i]>=sub.joinedAt&&!this.hasSeen(receiptKeys[i])&&!Object.entries(this.state.pending).some(([pendingKey,task])=>pendingKey!==key&&pendingKey!==receiptKeys[i]&&task.receiptKeys?.includes(receiptKeys[i])));
        if(!indexes.length)continue;
        const selected=indexes.map(i=>({...media[i]}));
        // If an older delivery already sent part of this post, do not repeat its caption.
        if(indexes.length<media.length) {
          for(const item of selected)delete item.caption;
          if (event.kind === 'highlight' && media[0].caption) selected[0].caption = media[0].caption;
        }
        const request=mediaBody(selected);
        for(const i of indexes)if(receiptKeys[i]!==key)delete this.state.pending[receiptKeys[i]];
        this.enqueue(key, { userId: id, type: 'media', username: name, generation: sub.generation, kind: event.kind,
          eligibilityAt: event.at, target: event.target,...(event.postId!==undefined?{postId:event.postId,postOrder:event.postOrder}:{}), catalogKeys:indexes.map(i=>ids[i]),receiptKeys:indexes.map(i=>receiptKeys[i]),
          method:request.method, body:{...request.body,chat_id:id} });
        if (selected[0]?.caption && event.captionTail?.length) {
          const baseAt = this.state.pending[key]?.at ?? Date.now();
          event.captionTail.forEach((text, i) => {
            this.enqueue(`${key}:tail:${i}`, { userId: id, type: 'media', username: name, generation: sub.generation, kind: event.kind,
              at: baseAt + 1 + i, eligibilityAt: event.at,
              ...(event.postId !== undefined ? { postId: event.postId, postOrder: 1_000_000 + i } : {}),
              method: 'sendMessage', body: { chat_id: id, text, link_preview_options: { is_disabled: true } } });
          });
        }
      }
    } else throw Error('TELEGRAM_EVENT_TYPE_INVALID');
    this.persist();
  }
  eligible(task) {
    const s = this.settings();
    if (!s.allowedIds.includes(task.userId)) return false;
    if (task.type === 'alert') {
      return task.scope.kind === 'recovery' ||
        (!isRelationshipAlertKey(task.scope.issueKey) && alertRecipients(s, task.scope).includes(task.userId));
    }
    if (task.type === 'summary') return s.users[task.userId]?.daily === true && task.day === localDay(Date.now());
    if (task.kind === 'story' && Number.isFinite(task.expiringAt) && task.expiringAt * 1000 <= Date.now()) return false;
    const sub = subscribed(s, task.userId, task.username);
    return mediaEnabled(s.users[task.userId], task.eligibilityAt) && sub?.generation === task.generation && sub.notifications[task.kind]?.enabled && task.eligibilityAt >= sub.notifications[task.kind].since;
  }
  async drain(client, { limit = 20, stopping = () => false } = {}) {
    let count = 0, ok = true;
    const blockedPosts=new Set();
    const catalogCache = new Map();
    let archiveLayout;
    const postKey=task=>task.postId?JSON.stringify([task.userId,task.generation,task.username,task.target,task.postId]):null;
    const tasks=Object.entries(this.state.pending).sort(([,a],[,b])=>a.at-b.at);
    // Sort within each post without disturbing other recipients' queue positions.
    const postTasks=new Map();
    for(const row of tasks){const id=postKey(row[1]);if(id){if(!postTasks.has(id))postTasks.set(id,[]);postTasks.get(id).push(row);}}
    for(const rows of postTasks.values())rows.sort(([,a],[,b])=>a.postOrder-b.postOrder);
    try {
    for (const row of tasks) {
      const id=postKey(row[1]),[key,task]=id?postTasks.get(id).shift():row;
      if (stopping() || count >= limit) break;
      if (!this.eligible(task)) { delete this.state.pending[key]; this.markDirty(); continue; }
      if (id&&blockedPosts.has(id)) { ok=false;continue; }
      if(task.uncertain){if(id)blockedPosts.add(id);ok=false;if(!task.uncertaintyReported){task.uncertaintyReported=true;this.markDirty();this.log('PERSONAL_DELIVERY_UNCERTAIN',{reason:'TELEGRAM_RESULT_UNCERTAIN'});}continue;}
      if (Date.now() < task.retryAt) { if(id)blockedPosts.add(id);ok = false; continue; }
      if (!['sendMessage', 'sendPhoto', 'sendVideo', 'sendMediaGroup'].includes(task.method) || String(task.body?.chat_id) !== task.userId) throw Error('TELEGRAM_PENDING_INVALID');
      let albumMedia;
      // Refresh a queued catalog URL from the shared archive history, without re-sending
      // already acknowledged media or making another Instagram request.
      if (task.catalogKey || task.catalogKeys) {
        const media=catalogMedia(task.method,task.body),keys=task.catalogKeys??[task.catalogKey];
        if(!/^\d+$/.test(task.target)||!Array.isArray(keys)||keys.length!==media.length||keys.some(key=>typeof key!=='string')||
          (task.receiptKeys!==undefined&&(!Array.isArray(task.receiptKeys)||task.receiptKeys.length!==media.length||task.receiptKeys.some(key=>typeof key!=='string'))))throw Error('TELEGRAM_PENDING_INVALID');
        let catalog;
        if (catalogCache.has(task.target)) {
          catalog = catalogCache.get(task.target);
        } else {
          catalog = load(path.join(this.stateDir, `catalog-${task.target}.json`), null);
          catalogCache.set(task.target, catalog);
        }
        for(let i=0;i<media.length;i++) {
          const url=catalog?.assets?.[keys[i]]?.mediaUrl;
          if(url&&validMediaUrl(url))media[i].media=url;
        }
        task.body={...mediaBody(media).body,chat_id:task.userId};
        if (this.root && client.baseUrl && client.baseUrl !== 'https://api.telegram.org' && task.kind === 'post' && task.method === 'sendMediaGroup') {
          if (!archiveLayout) {
            try { archiveLayout = load(path.join(this.stateDir, 'archive-layout.json'), null) || {}; }
            catch { archiveLayout = {}; }
          }
          albumMedia = await archivedAlbum(this.root, archiveLayout.accounts?.[task.target], media, keys.map(key => catalog?.assets?.[key]));
        }
      }
      // Re-render persisted alerts so pre-upgrade retries cannot expose details.
      if (task.type === 'alert') task.body.text = alertText(this.settings(), task.userId, task.scope);
      count++;
      const guarded={call:(method,body,options={})=>client.call(method,body,{...options,beforeRequest:()=>{
        if(!this.eligible(task))throw Error('TELEGRAM_DELIVERY_CANCELLED');
        return options.beforeRequest?.();
      }})};
      try {
        if (task.type === 'alert' && task.scope.issueKey) {
          await updateNotice(guarded, this.state, JSON.stringify([task.userId, task.scope.issueKey]), {
            at: task.scope.at, userId: task.userId, text: task.body.text, recovery: task.scope.kind === 'recovery',
          }, () => this.persist());
        } else if (task.type !== 'alert' || task.scope.kind !== 'recovery') {
          const body = albumMedia ? { ...task.body, media: albumMedia } : task.body;
          await guarded.call(task.method, body, {
            beforeRequest: () => prepareDelivery(task, () => this.persist()),
          });
        }
      }
      catch (error) {
        if(id)blockedPosts.add(id);
        const wasInflight = Boolean(task.inflight);
        if(error.message==='TELEGRAM_DELIVERY_CANCELLED'){delete this.state.pending[key];if(wasInflight)this.persist({ barrier: true });else this.markDirty();continue;}
        const rejected=/^(TELEGRAM_RETRY_WAIT|TELEGRAM_STOPPING|TELEGRAM_ERROR_(400|401|403|429))$/.test(error.message);
        if(wasInflight&&!rejected){task.uncertain=true;delete task.inflight;this.persist({ barrier: true });ok=false;continue;}
        delete task.inflight;
        const isEphemeralNotice = task.type === 'alert' || task.type === 'summary';
        const clientRejected = /^TELEGRAM_ERROR_(400|403)$/.test(error.message);
        if (isEphemeralNotice && (error.chatUnavailable || (clientRejected && (task.failures || 0) + 1 >= MAX_EPHEMERAL_CLIENT_FAILURES))) {
          this.state.seen[key] = Date.now();
          delete this.state.pending[key];
          if (wasInflight) this.persist({ barrier: true });
          else this.markDirty();
          this.log('PERSONAL_DELIVERY_DROPPED', {
            userId: task.userId,
            kind: task.type,
            reason: error.chatUnavailable ? 'TELEGRAM_CHAT_UNAVAILABLE' : error.message,
          });
          continue;
        }
        task.failures++; task.retryAt = Date.now() + Math.min(300, 15 * 2 ** Math.min(task.failures, 5)) * 1000;
        task.error = /^TELEGRAM_[A-Z0-9_]+$/.test(error.message) ? error.message : 'TELEGRAM_SEND_FAILED';
        // Clearing an already-persisted inflight marker requires a durable barrier so a crash
        // before flushDirty() cannot misclassify a safely rejected task as uncertain on restart.
        if (wasInflight) this.persist({ barrier: true });
        else this.markDirty();
        this.log('PERSONAL_DELIVERY_RETRY', { userId: task.userId, username: task.username, reason: task.error });
        ok = false; continue;
      }
      delete task.inflight;
      this.state.seen[key] = Date.now();
      for(const receiptKey of task.receiptKeys||[])this.state.seen[receiptKey]=Date.now();
      delete this.state.pending[key]; this.persist({ barrier: true });
      this.log('PERSONAL_DELIVERY_SENT', { userId: task.userId, username: task.username, kind: task.kind || task.type });
    }
    } finally {
      this.flushDirty();
    }
    return ok;
  }
  daily(now, describe) {
    const time = new Date(now + 8 * 3600000), day = localDay(now);
    if (time.getUTCHours() < 20) return;
    const s = this.settings();let changed=false;
    for (const id of s.allowedIds) {
      if (!s.users[id]?.daily || this.state.summaries[id] === day) continue;
      this.enqueue(`summary:${day}:${id}`, { userId: id, type: 'summary', day,
        method: 'sendMessage', body: { chat_id: id, text: `每日摘要（香港時間 20:00）\n${describe(id)}`, reply_markup: { inline_keyboard: [[{ text: '🔄 查看最新狀態', callback_data: 'status' }]] } } });
      this.state.summaries[id] = day;changed=true;
    }
    if(changed)this.persist();
  }
}
export const localDay = ms => new Date(ms + 8 * 3600000).toISOString().slice(0, 10);
