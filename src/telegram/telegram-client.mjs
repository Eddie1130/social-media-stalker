import { record } from '../shared/performance-metrics.mjs';
import { telegramApiBase } from './telegram-endpoint.mjs';
import path from 'node:path';
import { atomic, load, log as defaultLog } from '../shared/error-monitor.mjs';

const albumRejectionReasons = [
  'failed to get HTTP URL content',
  'wrong type of the web page content',
  'wrong file identifier/HTTP URL specified',
  'file is too big',
  'PHOTO_INVALID_DIMENSIONS',
  'IMAGE_PROCESS_FAILED',
  'MEDIA_INVALID',
  'VIDEO_CONTENT_TYPE_INVALID',
  'WEBPAGE_CURL_FAILED',
  'WEBPAGE_MEDIA_EMPTY',
  'message caption is too long',
  "can't parse InputMedia",
  "can't parse media JSON object",
  "can't parse entities",
  'chat not found',
];

function albumRejectionDetails(description) {
  const detail = typeof description === 'string' ? description.replace(/^Bad Request: /i, '') : '';
  const member = /^failed to send message #(10|[1-9]) with the error message "/i.exec(detail);
  const reason = (member ? detail.slice(member[0].length) : detail).toLowerCase();
  // Return only known phrases. Telegram can echo request values in the remaining text.
  const safeReason = albumRejectionReasons.find(phrase => {
    const expected = phrase.toLowerCase();
    return reason === expected || reason.startsWith(`${expected}"`) || reason.startsWith(`${expected}:`);
  });
  return { description: safeReason || 'unrecognized', ...(member && { item: Number(member[1]) }) };
}

const defaultSleep = (ms, signal) => new Promise(resolve => {
  if (signal?.aborted) { resolve(); return; }
  const done = () => { clearTimeout(timer); signal?.removeEventListener('abort', done); resolve(); };
  const timer = setTimeout(done, ms);
  signal?.addEventListener('abort', done, { once: true });
});

export class TelegramClient {
  constructor({ token, dir, signal, fetchImpl = fetch, baseUrl = telegramApiBase(), sleep = defaultSleep, log = defaultLog }) {
    if (!/^\d+:[A-Za-z0-9_-]+$/.test(token || '')) throw Error('INVALID_TELEGRAM_CONFIG');
    Object.assign(this, { token, signal, fetchImpl, sleep, baseUrl, log });
    this.file = path.join(dir, 'api-rate.json');
    this.rate = load(this.file, { retryAt: 0 });
    if (!Number.isFinite(this.rate.retryAt) || this.rate.retryAt < 0) throw Error('INVALID_TELEGRAM_RATE_STATE');
    this.chats = new Map(); this.nextAt = 0;
    this.slots = []; this.scheduling = false; this.wakeSlots = null;
    this.signal?.addEventListener('abort', () => this.wakeSlots?.(), { once: true });
  }
  acquireSlot(chat, priority, start) {
    return new Promise((resolve, reject) => {
      this.slots.push({ chat, priority, resolve, reject, start });
      this.wakeSlots?.();
      if (!this.scheduling) void this.scheduleSlots();
    });
  }
  async scheduleSlots() {
    this.scheduling = true;
    let now = Date.now();
    try {
      while (this.slots.length) {
        if (this.signal?.aborted) throw Error('TELEGRAM_STOPPING');
        now = Math.max(now, Date.now());
        const readyAt = slot => Math.max(this.nextAt, this.chats.get(slot.chat) || 0);
        const ready = this.slots.filter(slot => readyAt(slot) <= now);
        const slot = ready.find(item => item.priority) || ready[0];
        if (!slot) {
          const at = Math.min(...this.slots.map(readyAt));
          // New interactive work can interrupt a wait for a media chat. Do not
          // reserve future slots: that lets many media lanes block every chat.
          const wakeController = new AbortController();
          const wake = new Promise(resolve => { this.wakeSlots = () => { wakeController.abort(); resolve(false); }; });
          try {
            const elapsed = await Promise.race([
              Promise.resolve(this.sleep(at - now, wakeController.signal)).then(() => !wakeController.signal.aborted),
              wake,
            ]);
            if (elapsed) now = Math.max(at, Date.now());
          } finally {
            this.wakeSlots = null;
            wakeController.abort();
          }
          continue;
        }
        this.slots.splice(this.slots.indexOf(slot), 1);
        try {
          const result=slot.start?.();
          now=Math.max(now,Date.now());
          this.nextAt=now+40;
          if(slot.chat)this.chats.set(slot.chat,now+1100);
          slot.resolve(result);
        } catch(error) {slot.reject(error);}
      }
    } catch (error) {
      for (const slot of this.slots.splice(0)) slot.reject(error);
    } finally { this.scheduling = false; }
  }
  async call(method, body, { polling = false, priority = false, files = [], timeoutMs, beforeRequest, prepareRequest, beforeSend } = {}) {
    if (this.signal?.aborted) throw Error('TELEGRAM_STOPPING');
    if (Date.now() < this.rate.retryAt) throw Error('TELEGRAM_RETRY_WAIT');
    if (prepareRequest) await prepareRequest();
    let payload = JSON.stringify(body), headers = { 'content-type': 'application/json' };
    if (files.length) {
      payload = new FormData(); headers = {};
      for (const [key, value] of Object.entries(body)) payload.append(key, typeof value === 'object' ? JSON.stringify(value) : String(value));
      for (const file of files) payload.append(file.name, file.blob, file.filename);
    }
    if (this.signal?.aborted) throw Error('TELEGRAM_STOPPING');
    await beforeRequest?.();
    let response,data,httpStarted;
    const slotStarted=performance.now();
    const send=()=>{
      if(this.signal?.aborted)throw Error('TELEGRAM_STOPPING');
      if(Date.now()<this.rate.retryAt)throw Error('TELEGRAM_RETRY_WAIT');
      beforeSend?.();
      record('api_slot',performance.now()-slotStarted,{lane:priority||method==='answerCallbackQuery'?'interactive':'media'});
      httpStarted=performance.now();
      return this.fetchImpl(`${this.baseUrl}/bot${this.token}/${method}`,{
        method:'POST',headers,body:payload,
        signal:AbortSignal.any([...(this.signal?[this.signal]:[]),AbortSignal.timeout(timeoutMs||(polling?25000:(files.length||/file:\/\//.test(JSON.stringify(body)))&&this.baseUrl!=='https://api.telegram.org'?3600000:20000))]),
      });
    };
    try {
      response=await (polling?send():this.acquireSlot(method==='answerCallbackQuery'?'':String(body.chat_id||''),priority||method==='answerCallbackQuery',send));
      data=await response.json();
      if (!data || typeof data !== 'object') throw Error('TELEGRAM_NETWORK_OR_RESPONSE_ERROR');
    }catch(error){if(/^TELEGRAM_[A-Z0-9_]+$/.test(error.message))throw error;throw Error('TELEGRAM_NETWORK_OR_RESPONSE_ERROR');}
    finally {if(httpStarted!==undefined)record('api_http',performance.now()-httpStarted,{outcome:data?.ok===true?'ok':'error'});}
    if (!response.ok || data.ok !== true) {
      // Telegram returns 400 for a successful no-op edit. Treat only this exact case as acknowledged.
      if (method === 'editMessageText' && data.error_code === 400 && /^Bad Request: message is not modified/.test(data.description || '')) return true;
      const retry = Number(data.parameters?.retry_after);
      if (Number.isFinite(retry) && retry > 0) { this.rate.retryAt = Date.now() + retry * 1000; atomic(this.file, this.rate); }
      const errorCode = Number.isInteger(data.error_code) ? data.error_code : response.status;
      if (method === 'sendMediaGroup' && errorCode === 400) {
        this.log('TELEGRAM_ALBUM_REJECTED', albumRejectionDetails(data.description));
      }
      const error = Error(`TELEGRAM_ERROR_${errorCode}`);
      if (data.error_code === 400 && /message to edit not found|message can't be edited/.test(data.description || '')) error.messageUnavailable = true;
      if ((data.error_code === 400 && /chat not found|user is deactivated/i.test(data.description || '')) ||
          (data.error_code === 403 && /bot was blocked by the user|user is deactivated|bot can't initiate conversation/i.test(data.description || ''))) {
        error.chatUnavailable = true;
      }
      if (method === 'deleteMessage' && data.error_code === 400 && /message to delete not found|message can't be deleted/.test(data.description || '')) return true;
      throw error;
    }
    return data.result;
  }
}
