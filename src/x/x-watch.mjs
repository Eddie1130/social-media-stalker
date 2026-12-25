import { openStateBackend } from '../shared/atomic-state-store.mjs';
import { createHealthWriter } from '../shared/health-writer.mjs';
import { archiveLimits } from '../shared/archive-pressure.mjs';
import { mergeOfficialCounts } from '../shared/official-counts.mjs';
import { simpleXHistory } from './x-status.mjs';
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';
import { spawn } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { pathToFileURL, fileURLToPath } from 'node:url';
import { atomic, load, log, syncDirectory } from '../shared/error-monitor.mjs';
import { readSettings, settingsFile } from '../telegram/telegram-settings.mjs';
import { XArchive } from './x-archive.mjs';
import { XPendingStore } from './x-pending-store.mjs';
import { XPendingIndex, XHistoryKeyIndex, selectPendingLegacy } from './x-pending-index.mjs';
import { WakeCounter, computeNextWakeMs, resolveEventDriven, waitInterruptible, watchSettingsWake, xSettingsFingerprint } from './x-scheduler.mjs';
import { extractFxAvatar, extractFxHeader, fxOfficialCounts, normalizeFxPost, normalizeFxProfileAvatar, normalizeFxProfileHeader, normalizeFxTimeline, normalizeHistory, normalizeVxPost, normalizeVxProfileAvatar, parseXLink, quotedPost, validXAvatarUrl, validXHeaderUrl, validXUsername, xArchiveCategory, xAvatarIdOK, xHeaderIdOK } from './x-model.mjs';

const hash = value => createHash('sha256').update(value).digest('hex');
const dateJST = ms => {
  const d = new Date(Number(ms) + 9 * 3600000);
  if (!Number.isFinite(d.getTime()) || Number(ms) <= 0) throw Error('X_INVALID_TIME');
  return d.toISOString().slice(0, 19).replaceAll('-', '').replace('T', '_').replaceAll(':', '') + '_JST';
};
const sequence = n => String(n).padStart(5, '0');
const emptyProfileMediaState = () => ({ baseline: false, nextAt: 0, lastCheckedAt: 0, failures: 0, nextIndex: 1, currentVersion: null, userId: null, records: {}, history: [], historyDirty: false });
const validProfileMediaState = state => !!state && typeof state === 'object' && !Array.isArray(state) &&
  typeof state.baseline === 'boolean' && Number.isInteger(state.nextIndex) && state.nextIndex >= 1 &&
  Number.isFinite(state.nextAt) && Number.isInteger(state.failures) && state.failures >= 0 &&
  !!state.records && typeof state.records === 'object' && !Array.isArray(state.records) && Array.isArray(state.history);
const eventKey = event => `${event.kind}:${event.statusId}`;
const nextDay = now => new Date(now + 86400000).toISOString().slice(0,10);
const day = now => new Date(now).toISOString().slice(0,10);
const active = status => ['queued','working','importing','retry'].includes(status);
const diskErrorCodes = new Set(['ENOSPC', 'EACCES', 'EROFS']);
const safeReason = error => {
  if (typeof error?.code === 'string' && diskErrorCodes.has(error.code)) return error.code;
  return /^[A-Z][A-Z0-9_]{1,90}$/.test(error?.message || '') ? error.message : 'X_OPERATION_FAILED';
};
const startBefore = (left, right) => {
  if (!left && !right) return false;
  if (!left) return true;
  if (!right) return false;
  return left < right;
};
const circuitBreakerReason = reason => /^(X_ACCOUNT_SUSPECTED_BANNED|X_SEARCH_CIRCUIT_OPEN|X_UPSTREAM_BLOCKED)$/.test(reason || '');
const recoverable = reason => /^(X_HTTP_(404|408|429|5\d\d)|X_NETWORK_ERROR|X_FETCH_FAILED|X_MEDIA_DOWNLOAD_INCOMPLETE|X_HISTORY_PROCESS_FAILED|X_HISTORY_TIMEOUT)$/.test(reason);
const timelineCountFallbackError = reason => /^X_HTTP_(?:404|5\d\d)$/.test(reason || '');
const vxProfileBucketMs = 900000;
const profileMediaRetryMs = 300000;
const goneMediaError = item => item?.reason === 'X_HTTP_404' || item?.reason === 'X_HTTP_410';
const onlyGoneMediaErrors = result => Array.isArray(result?.errors) && result.errors.length > 0 && result.errors.every(goneMediaError);
const poolDeferralRetryMs = 900000;
const poolAlertRank = { ok: 0, low: 1, empty: 2, error: 3 };
const pythonScript = name => fileURLToPath(new URL('../../x_worker/' + name, import.meta.url));
const poolCheckpoint = state => JSON.stringify({
  pool: state.pool && {
    active: state.pool.active,
    locked: state.pool.locked,
    available: state.pool.available,
    total: state.pool.total,
    inactive: state.pool.inactive,
    status: state.pool.status,
    minActive: state.pool.minActive,
    degraded: !!state.pool.degraded,
    nextAvailableAt: state.pool.nextAvailableAt,
    reason: state.pool.reason,
  },
  failures: state.poolFailures || 0,
  emptyChecks: state.poolEmptyChecks || 0,
  warned: !!state.poolWarned,
  alertLevel: state.poolAlertLevel || null,
  lastAlertAt: state.poolLastAlertAt || 0,
});

// Every mutable queue has one writer: this process. Telegram owns settings.json.
export class XWatcher {
  constructor({ stateDir, root, settings, env = process.env, fetchImpl = fetch, archive, historyRunner }) {
    Object.assign(this, { stateDir, root, settings, env, fetchImpl, historyRunner });
    this.dir = path.join(stateDir,'x'); this.file = path.join(this.dir,'worker.json');
    this.archive = archive || new XArchive({root,fetchImpl});
    this.archiveCoverage = new Map();
    this.writtenJobSnapshots = new Map();
    const interval = Number(env.X_CHECK_INTERVAL_SECONDS || 300);
    if (!Number.isInteger(interval) || interval < 60 || interval > 86400) throw Error('X_INVALID_INTERVAL');
    this.interval = interval * 1000;
    this.avatarEnabled = env.X_AVATAR_ENABLED !== '0';
    const avatarInterval = Number(env.X_AVATAR_INTERVAL_SECONDS || 3600);
    if (!Number.isInteger(avatarInterval) || avatarInterval < 300 || avatarInterval > 86400) throw Error('X_INVALID_AVATAR_INTERVAL');
    this.avatarInterval = avatarInterval * 1000;
    this.headerEnabled = env.X_HEADER_ENABLED !== undefined ? env.X_HEADER_ENABLED !== '0' : this.avatarEnabled;
    const headerInterval = Number(env.X_HEADER_INTERVAL_SECONDS || avatarInterval);
    if (!Number.isInteger(headerInterval) || headerInterval < 300 || headerInterval > 86400) throw Error('X_INVALID_HEADER_INTERVAL');
    this.headerInterval = headerInterval * 1000;
    const tick=Number(env.X_WORK_INTERVAL_SECONDS||5);
    if(!Number.isInteger(tick)||tick<1||tick>60)throw Error('X_INVALID_WORK_INTERVAL');
    this.workInterval=tick*1000;
    const schedulerMode = env.X_SCHEDULER || 'legacy';
    if (!['legacy', 'indexed'].includes(schedulerMode)) throw Error('X_INVALID_SCHEDULER');
    this.schedulerMode = schedulerMode;
    this.eventDriven = resolveEventDriven(env);
    this.wakeCounter = new WakeCounter();
    this.stateDirty = false;
    const relInterval = Number(env.X_FOLLOWING_INTERVAL_SECONDS || 86400);
    if (!Number.isInteger(relInterval) || relInterval < 300 || relInterval > 30 * 86400) throw Error('X_INVALID_RELATIONSHIP_INTERVAL');
    this.relationshipInterval = relInterval * 1000;
    const poolMinActive = Number(env.X_POOL_MIN_ACTIVE ?? 1);
    if (!Number.isInteger(poolMinActive) || poolMinActive < 1 || poolMinActive > 100) throw Error('X_INVALID_POOL_MIN_ACTIVE');
    this.poolMinActive = poolMinActive;
    const poolAlertCooldown = Number(env.X_POOL_ALERT_COOLDOWN_SECONDS ?? 3600);
    if (!Number.isInteger(poolAlertCooldown) || poolAlertCooldown < 0 || poolAlertCooldown > 604800) throw Error('X_INVALID_POOL_ALERT_COOLDOWN');
    this.poolAlertCooldownMs = poolAlertCooldown * 1000;
    this.relationshipDue = new Map();
    this.relationshipPoolRetryAt = 0;
    this.relationshipState = null;
    this.backend = openStateBackend(this.dir, 'worker', env.STATE_BACKEND_X);
    try {
      this.initializeState();
    } catch (error) {
      this.backend?.close();
      throw error;
    }
  }
  initializeState() {
    const fromJson = () => {
      if (fs.existsSync(this.file+'.required') && !fs.existsSync(this.file)) throw Error('X_WORKER_HISTORY_MISSING');
      return load(this.file,{version:1,accounts:{},history:{},requests:{},pool:{active:0,locked:0}});
    };
    this.state = this.backend ? this.backend.read('worker', fromJson) : fromJson();
    if (![1,2].includes(this.state?.version) || !this.state.accounts || !this.state.history || !this.state.requests ||
        [this.state.accounts,this.state.history,this.state.requests].some(v=>typeof v!=='object'||Array.isArray(v))) throw Error('X_WORKER_HISTORY_INVALID');
    if (this.state.relationshipDue && typeof this.state.relationshipDue === 'object' && !Array.isArray(this.state.relationshipDue)) {
      for (const [name, dueAt] of Object.entries(this.state.relationshipDue)) {
        if (validXUsername(name) && Number.isFinite(dueAt) && dueAt >= 0) this.relationshipDue.set(name, dueAt);
      }
    }
    for (const [name,a] of Object.entries(this.state.accounts)) {
      if (!validXUsername(name) || !a || typeof a.baseline!=='boolean' || !a.seen || !a.pending || !a.generations ||
          [a.seen,a.pending,a.generations].some(v=>typeof v!=='object'||Array.isArray(v))) throw Error('X_WORKER_HISTORY_INVALID');
      const recovery = a.pendingRecovery;
      if (recovery !== undefined && (!Number.isFinite(recovery?.since) || !Number.isFinite(recovery.at) ||
          typeof recovery.covered !== 'boolean' || !Array.isArray(recovery.userIds) ||
          !recovery.userIds.every(id => typeof id === 'string' && /^[1-9]\d{0,19}$/.test(id)))) throw Error('X_WORKER_HISTORY_INVALID');
      if (a.avatar !== undefined && !validProfileMediaState(a.avatar)) throw Error('X_WORKER_HISTORY_INVALID');
      if (a.header !== undefined && !validProfileMediaState(a.header)) throw Error('X_WORKER_HISTORY_INVALID');
    }
    for (const [id,j] of Object.entries(this.state.history)) {
      if (!/^[a-f0-9-]{36}$/.test(id) || !j || j.id!==id || !validXUsername(j.username) || !Array.isArray(j.requestIds) || !Array.isArray(j.userIds)) throw Error('X_WORKER_HISTORY_INVALID');
      if (['working','importing'].includes(j.status)) j.status='queued';
    }
    this.protectedRefs = this.backend?.originalRefs(this.state) ?? new Set();
    this.pendingStore=new XPendingStore(path.join(this.dir,'pending'));
    for(const [name,a] of Object.entries(this.state.accounts))for(const [key,p] of Object.entries(a.pending)) {
      if(!p||typeof p!=='object'||Array.isArray(p))throw Error('X_WORKER_HISTORY_INVALID');
      if(p.event) {
        p.eventRef=this.pendingStore.put(name,key,p.event);
        delete p.event;
      } else if (this.backend) this.pendingStore.read(p.eventRef);
      else this.pendingStore.file(p.eventRef);
    }
    const startupNow = Date.now();
    for (const a of Object.values(this.state.accounts)) this.clampFailedRetry(a, startupNow);
    this.state.poolNextAt = 0;
    this.state.version=2;
    this.persist();
    this.backend?.finish();
    const active = Object.values(this.state.accounts).flatMap(a => Object.values(a.pending).map(p => p.eventRef));
    this.pendingStore.collect(new Set([...this.protectedRefs, ...active]));
    this.pendingIndex = new XPendingIndex();
    this.historyKeyIndex = new XHistoryKeyIndex();
    if (this.schedulerMode === 'indexed') {
      this.pendingIndex.rebuild(Object.keys(this.state.accounts), name => this.state.accounts[name].pending);
      this.historyKeyIndex.sync(this.state.history);
    }
  }
  addPending(name, key, record) {
    const account = this.account(name);
    this.backend?.attachMap('worker', name, account, 'pending');
    account.pending[key] = record;
    this.markDirty();
    if (this.schedulerMode === 'indexed') this.pendingIndex.add(name, key, account.pending[key]);
  }
  pendingRecord(name,key,event,metadata) {
    return {...metadata,eventRef:this.pendingStore.put(name,key,event)};
  }
  markDirty() {
    this.stateDirty = true;
  }
  flushDirty() {
    if (this.stateDirty) this.persist({ barrier: true });
  }
  persist({ barrier = true } = {}) {
    // Keep failed barriers retryable, including a failed directory sync after rename.
    this.markDirty();
    if (!barrier) return;
    this.pendingStore?.flush();
    if (this.backend) this.backend.save('worker', this.state);
    else {
      atomic(this.file,this.state);
      syncDirectory(this.dir);
      if (!fs.existsSync(this.file+'.required')) fs.writeFileSync(this.file+'.required','required',{flag:'wx',mode:0o600});
    }
    this.persistedPoolCheckpoint=poolCheckpoint(this.state);this.poolDirty=false;
    this.stateDirty = false;
  }
  subscriptions(name) {
    const s=this.settings();
    return s.allowedIds.flatMap(userId=>{
      const sub=Object.hasOwn(s.users[userId]?.xTargets || {},name) ? s.users[userId].xTargets[name] : null;
      return sub ? [{userId,sub}] : [];
    });
  }
  names() {
    const s=this.settings();
    return [...new Set(s.allowedIds.flatMap(id=>Object.keys(s.users[id]?.xTargets || {})))].filter(validXUsername);
  }
  account(name) {
    if(!validXUsername(name))throw Error('X_INVALID_USERNAME');
    if(!Object.hasOwn(this.state.accounts,name))Object.defineProperty(this.state.accounts,name,{value:{baseline:false,seen:{},pending:{},generations:{},failures:0,nextAt:0,lastSuccess:0},enumerable:true,writable:true,configurable:true});
    return this.state.accounts[name];
  }
  avatarState(account) {
    account.avatar ??= emptyProfileMediaState();
    return account.avatar;
  }
  headerState(account) {
    account.header ??= emptyProfileMediaState();
    return account.header;
  }
  clampFailedRetry(account, now) {
    let changed = false;
    if (account.failures > 0 && account.nextAt > now + this.interval) {
      account.nextAt = now + this.interval;
      changed = true;
    }
    if (account.avatar?.failures > 0 && account.avatar.nextAt > now + profileMediaRetryMs) {
      account.avatar.nextAt = now + profileMediaRetryMs;
      changed = true;
    }
    if (account.header?.failures > 0 && account.header.nextAt > now + profileMediaRetryMs) {
      account.header.nextAt = now + profileMediaRetryMs;
      changed = true;
    }
    return changed;
  }
  ingestProfileMedia(kind, name, candidate, now = Date.now()) {
    const a = this.account(name);
    const state = kind === 'header' ? this.headerState(a) : this.avatarState(a);
    const interval = kind === 'header' ? this.headerInterval : this.avatarInterval;
    const emptyFlag = kind === 'header' ? 'isEmpty' : 'isDefault';
    const invalidError = kind === 'header' ? 'X_INVALID_HEADER_RESULT' : 'X_INVALID_AVATAR_RESULT';
    const validId = kind === 'header' ? xHeaderIdOK : xAvatarIdOK;
    const validUrl = kind === 'header' ? validXHeaderUrl : validXAvatarUrl;
    if (!candidate || typeof candidate !== 'object') throw Error(invalidError);
    if (candidate.userId) state.userId = candidate.userId;
    if (candidate[emptyFlag] === true) {
      if (state.currentVersion !== null) {
        state.currentVersion = null;
        if (state.history.length && state.history.at(-1)?.versionId !== null) {
          state.history.push({ versionId: null, [emptyFlag]: true, detectedAt: now });
          state.historyDirty = true;
        }
      }
      state.baseline = true;
      state.failures = 0;
      delete state.reason;
      state.lastCheckedAt = now;
      state.nextAt = now + interval;
      return;
    }
    if (!validId(candidate.versionId) || !validUrl(candidate.mediaUrl)) throw Error(invalidError);
    const versionId = candidate.versionId;
    const existing = state.records[versionId];
    if (existing) {
      existing.lastSeenAt = now;
      if (!existing.archiveDone) {
        existing.mediaUrl = candidate.mediaUrl;
        existing.fallbackUrls = Array.isArray(candidate.fallbackUrls) ? candidate.fallbackUrls : [];
      }
      if (state.history.at(-1)?.versionId !== versionId) {
        state.history.push({
          versionId,
          versionSource: candidate.versionSource,
          pathHash: candidate.pathHash,
          detectedAt: now,
          index: existing.index,
          reverted: true,
        });
        state.historyDirty = true;
      }
    } else {
      const index = state.nextIndex++;
      const base = `x/${name}/${kind}/${sequence(index)}_${dateJST(now)}_${versionId}`;
      state.records[versionId] = {
        index,
        versionId,
        versionSource: candidate.versionSource,
        pathHash: candidate.pathHash,
        base,
        mediaUrl: candidate.mediaUrl,
        fallbackUrls: Array.isArray(candidate.fallbackUrls) ? candidate.fallbackUrls : [],
        detectedAt: now,
        lastSeenAt: now,
        archiveDone: false,
        attempts: 0,
        retryAt: 0,
      };
      state.history.push({
        versionId,
        versionSource: candidate.versionSource,
        pathHash: candidate.pathHash,
        detectedAt: now,
        index,
      });
      state.historyDirty = true;
    }
    state.currentVersion = versionId;
    state.lastCheckedAt = now;
    state.baseline = true;
    state.failures = 0;
    delete state.reason;
    state.nextAt = now + interval;
  }
  ingestAvatar(name, candidate, now = Date.now()) {
    return this.ingestProfileMedia('avatar', name, candidate, now);
  }
  ingestHeader(name, candidate, now = Date.now()) {
    return this.ingestProfileMedia('header', name, candidate, now);
  }
  vxProfileUrl(name, now) {
    // 15-minute bucket bypasses vxTwitter's 24h Cloudflare edge cache without hammering origin on every poll.
    const bucket = Math.floor(Math.max(0, Number(now) || 0) / vxProfileBucketMs);
    return `https://api.vxtwitter.com/${name}?t=${bucket}`;
  }
  vxAvatarFresh(state, fetchedAt) {
    return !state?.baseline || !Number.isFinite(fetchedAt) || fetchedAt >= (state.lastCheckedAt || 0);
  }
  async fallbackProfileCheck(name, a, fetchReason, now) {
    try {
      const vxPayload = await this.json(this.vxProfileUrl(name, now));
      const candidate = normalizeVxProfileAvatar(vxPayload, name, now);
      let avatarUpdated = false;
      if (this.avatarEnabled) {
        const avatar = this.avatarState(a);
        if (this.vxAvatarFresh(avatar, candidate.fetchedAt)) {
          const prevVersion = avatar.currentVersion;
          this.ingestAvatar(name, candidate, now);
          avatarUpdated = avatar.currentVersion !== prevVersion;
        }
      }
      const prevPosts = a.officialCounts?.posts;
      const nextPosts = candidate.officialCounts?.posts;
      const countsFresh = !Number.isFinite(candidate.fetchedAt) || candidate.fetchedAt >= (a.officialCounts?.observedAt || 0);
      let delta = 0;
      if (countsFresh && candidate.officialCounts) {
        if (Number.isSafeInteger(prevPosts) && Number.isSafeInteger(nextPosts) && nextPosts > prevPosts) {
          delta = nextPosts - prevPosts;
        }
        a.officialCounts = mergeOfficialCounts(a.officialCounts, candidate.officialCounts);
      }
      const tweetCountDelta = (a.fallback?.tweetCountDelta || 0) + delta;
      a.fallback = { source: 'vxtwitter_profile', at: now, tweetCountDelta };
      log('X_TIMELINE_FALLBACK_VX', { username: name, reason: fetchReason, tweetCountDelta, avatarUpdated });
      return true;
    } catch (error) {
      if (error.code) throw error;
      delete a.fallback;
      return false;
    }
  }
  async pollAvatar(name, now = Date.now()) {
    if (this.stopping) return;
    const a = this.account(name);
    let clamped = false;
    if (a.avatar?.failures > 0 && a.avatar.nextAt > now + profileMediaRetryMs) {
      a.avatar.nextAt = now + profileMediaRetryMs;
      clamped = true;
    }
    if (a.header?.failures > 0 && a.header.nextAt > now + profileMediaRetryMs) {
      a.header.nextAt = now + profileMediaRetryMs;
      clamped = true;
    }
    if (clamped) this.persist();
    const wantAvatar = this.avatarEnabled && typeof this.archive.downloadAvatar === 'function' && now >= ((a.avatar?.nextAt) || 0);
    const wantHeader = this.headerEnabled && typeof this.archive.downloadHeader === 'function' && now >= ((a.header?.nextAt) || 0);
    if (!wantAvatar && !wantHeader) return;
    let payload;
    try {
      payload = await this.json(`https://api.fxtwitter.com/${name}`);
    } catch (error) {
      if (error.code) throw error;
      const failReason = safeReason(error);
      let avatarRecovered = false;
      if (wantAvatar && recoverable(failReason)) {
        try {
          const vxPayload = await this.json(this.vxProfileUrl(name, now));
          const candidate = normalizeVxProfileAvatar(vxPayload, name, now);
          const avatar = this.avatarState(a);
          const fresh = this.vxAvatarFresh(avatar, candidate.fetchedAt);
          if (fresh) {
            this.ingestAvatar(name, candidate, now);
          } else {
            avatar.failures = 0;
            delete avatar.reason;
            avatar.nextAt = now + this.avatarInterval;
          }
          if (candidate.officialCounts && (!Number.isFinite(candidate.fetchedAt) || candidate.fetchedAt >= (a.officialCounts?.observedAt || 0))) {
            a.officialCounts = mergeOfficialCounts(a.officialCounts, candidate.officialCounts);
          }
          avatarRecovered = true;
          log('X_AVATAR_FALLBACK_VX', { username: name, reason: failReason, staleSkipped: !fresh });
        } catch (vxError) {
          if (vxError.code) throw vxError;
        }
      }
      if (wantAvatar && !avatarRecovered) {
        const avatar = this.avatarState(a);
        avatar.failures++;
        avatar.reason = failReason;
        avatar.nextAt = now + profileMediaRetryMs;
        log('X_AVATAR_CHECK_FAILED', { username: name, reason: failReason });
      }
      if (wantHeader) {
        const header = this.headerState(a);
        header.failures++;
        header.reason = failReason;
        header.nextAt = now + profileMediaRetryMs;
        log('X_HEADER_CHECK_FAILED', { username: name, reason: failReason });
      }
      this.persist();
      return;
    }
    if (wantAvatar) {
      try {
        const candidate = normalizeFxProfileAvatar(payload, name, now);
        this.ingestAvatar(name, candidate, now);
        if (candidate.officialCounts) a.officialCounts = mergeOfficialCounts(a.officialCounts, candidate.officialCounts);
      } catch (error) {
        if (error.code) throw error;
        const avatar = this.avatarState(a);
        avatar.failures++;
        avatar.reason = safeReason(error);
        avatar.nextAt = now + profileMediaRetryMs;
        log('X_AVATAR_CHECK_FAILED', { username: name, reason: avatar.reason });
      }
    }
    if (wantHeader) {
      try {
        const candidate = normalizeFxProfileHeader(payload, name);
        this.ingestHeader(name, candidate, now);
      } catch (error) {
        if (error.code) throw error;
        const header = this.headerState(a);
        header.failures++;
        header.reason = safeReason(error);
        header.nextAt = now + profileMediaRetryMs;
        log('X_HEADER_CHECK_FAILED', { username: name, reason: header.reason });
      }
    }
    this.persist();
  }
  async archiveProfileMedia(kind, now = Date.now()) {
    const enabled = kind === 'header' ? this.headerEnabled : this.avatarEnabled;
    const downloader = kind === 'header' ? this.archive.downloadHeader : this.archive.downloadAvatar;
    const historyWriter = kind === 'header' ? this.archive.writeHeaderHistory : this.archive.writeAvatarHistory;
    const tag = kind === 'header' ? 'HEADER' : 'AVATAR';
    if (!enabled || this.stopping || typeof downloader !== 'function') return;
    let changed = false;
    for (const name of this.names()) {
      if (this.stopping) break;
      const a = this.account(name);
      const state = a[kind];
      if (!state) continue;
      const pending = Object.values(state.records)
        .filter(record => !record.archiveDone && now >= (record.retryAt || 0))
        .sort((left, right) => left.index - right.index);
      for (const record of pending) {
        if (this.stopping) break;
        changed = true;
        try {
          const saved = await downloader.call(this.archive, name, record);
          record.archiveDone = true;
          record.relativePath = saved.relativePath;
          record.bytes = saved.bytes;
          record.retryAt = 0;
          record.attempts = 0;
          delete record.reason;
          state.historyDirty = true;
          log(`X_${tag}_SAVED`, { username: name, versionId: record.versionId, bytes: saved.bytes });
        } catch (error) {
          record.attempts = (record.attempts || 0) + 1;
          record.reason = safeReason(error);
          record.retryAt = now + Math.min(3600000, 60000 * 2 ** Math.min(record.attempts, 6));
          log(`X_${tag}_ARCHIVE_RETRY`, { username: name, versionId: record.versionId, reason: record.reason });
        }
      }
      if (state.historyDirty && !this.stopping && typeof historyWriter === 'function') {
        try {
          const prefix = `x/${name}/`;
          const payload = {
            version: 1,
            platform: 'x',
            kind,
            username: name,
            userId: state.userId || null,
            currentVersion: state.currentVersion || null,
            updatedAt: new Date(now).toISOString(),
            versions: Object.values(state.records).sort((left, right) => left.index - right.index).map(record => ({
              index: record.index,
              versionId: record.versionId,
              versionSource: record.versionSource,
              pathHash: record.pathHash,
              relativePath: record.relativePath ? (record.relativePath.startsWith(prefix) ? record.relativePath.slice(prefix.length) : record.relativePath) : null,
              bytes: record.bytes || null,
              detectedAt: record.detectedAt,
              lastSeenAt: record.lastSeenAt,
            })),
            history: state.history,
          };
          historyWriter.call(this.archive, name, payload);
          state.historyDirty = false;
          changed = true;
          log(`X_${tag}_HISTORY_SAVED`, { username: name, versions: Object.keys(state.records).length });
        } catch (error) {
          log(`X_${tag}_HISTORY_RETRY`, { username: name, reason: safeReason(error) });
        }
      }
    }
    if (changed) this.persist();
  }
  async archiveAvatars(now = Date.now()) {
    return this.archiveProfileMedia('avatar', now);
  }
  async archiveHeaders(now = Date.now()) {
    return this.archiveProfileMedia('header', now);
  }
  coverageState(name) {
    if (!this.archiveCoverage.has(name)) this.archiveCoverage.set(name, {
      entries: new Map(), ready: typeof this.archive.coverageEntries !== 'function',
      counts: { uniquePosts: 0, nonRepostPosts: 0, reposts: 0, ownMediaPosts: 0 },
    });
    return this.archiveCoverage.get(name);
  }
  setArchiveCategory(state, id, category) {
    const previous = state.entries.get(id);
    if (state.entries.has(id) && previous === category) return;
    const adjust = (value, delta) => {
      if (!value) return;
      state.counts.uniquePosts += delta;
      state.counts[value === 'reposts' ? 'reposts' : 'nonRepostPosts'] += delta;
      if (value === 'ownMediaPosts') state.counts.ownMediaPosts += delta;
    };
    adjust(previous, -1);
    adjust(category, 1);
    state.entries.set(id, category);
  }
  async refreshArchiveCoverage(now = Date.now(), { barrier = true } = {}) {
    if (typeof this.archive.coverageEntries !== 'function') return;
    const names = this.names();
    for (const [name, state] of this.archiveCoverage) {
      if (names.includes(name)) continue;
      await state.scan?.return();
      this.archiveCoverage.delete(name);
    }
    const name = names.find(username => {
      const state = this.coverageState(username);
      return !state.ready && now >= (state.retryAt || 0);
    });
    if (!name) return;
    const state = this.coverageState(name);
    state.scan ||= this.archive.coverageEntries(name);
    let finished = false;
    try {
      // Backfill the index gradually to avoid reading an entire NAS archive in one cycle.
      for (let index = 0; index < 128 && !this.stopping; index++) {
        const { done, value } = await state.scan.next();
        if (done) {
          finished = true;
          break;
        }
        const [id, category] = value;
        if (!state.entries.has(id)) this.setArchiveCategory(state, id, category);
      }
    } catch (error) {
      await state.scan?.return();
      state.scan = null;
      state.retryAt = now + 300000;
      log('X_ARCHIVE_COVERAGE_RETRY', { reason: safeReason(error) });
    }
    if (finished) {
      state.ready = true;
      state.scan = null;
      this.account(name).coverage = { ...state.counts };
      this.persist({ barrier });
    }
  }
  emit(event,identity) {
    this.flushDirty();
    const id=hash(identity),dir=path.join(this.dir,'events');
    if (!fs.existsSync(dir)) this.eventsParentDirty = true;
    atomic(path.join(dir,id+'.json'),{version:1,id,...event});
    syncDirectory(dir);
    if (this.eventsParentDirty) {
      syncDirectory(this.dir);
      this.eventsParentDirty = false;
    }
  }
  notice(text,name,identity=randomUUID(),userIds,metadata={}) {
    const ids=userIds || (name ? this.subscriptions(name).map(s=>s.userId) : [this.settings().ownerId]);
    const at=Math.max(Date.now(),(this.state.lastNoticeAt||0)+1);this.state.lastNoticeAt=at;
    this.emit({type:'notice',at,...metadata,...(name?{username:name}:{}),text,recipients:[...new Set(ids)].map(userId=>({userId}))},identity);
  }
  async json(url) {
    let response;
    try { response=await this.fetchImpl(url,{redirect:'error',headers:{Accept:'application/json','User-Agent':'ig-x-monitor/1.0'},signal:AbortSignal.timeout(30000)}); }
    catch { throw Error('X_NETWORK_ERROR'); }
    if (!response.ok) throw Error(`X_HTTP_${response.status}`);
    if (!response.body) throw Error('X_INVALID_RESPONSE');
    const max=20_000_000;
    if (Number(response.headers.get('content-length'))>max) throw Error('X_RESPONSE_TOO_LARGE');
    const chunks=[]; let bytes=0;
    try {
      for await (const chunk of response.body) {
        const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
        bytes += buf.length;
        if (bytes > max) throw Error('X_RESPONSE_TOO_LARGE');
        chunks.push(buf);
      }
    } catch (error) {
      if (error?.message === 'X_RESPONSE_TOO_LARGE') throw error;
      throw Error('X_FETCH_FAILED');
    }
    try { return JSON.parse(Buffer.concat(chunks).toString('utf8')); } catch { throw Error('X_INVALID_RESPONSE'); }
  }
  enqueueHistory({username,start,end,userId,requestId,gap=false,gapSince,gapAnchor},now) {
    // Share a running full-history job; narrower requests already fit its range.
    let job=Object.values(this.state.history).find(j=>j.username===username && active(j.status) && !j.cancelRequested &&
      ((!j.start || (start && j.start<=start)) && j.end >= (end || nextDay(now))));
    const created = !job;
    if (!job) {
      job={id:randomUUID(),username,...(start?{start}:{}),end:end||nextDay(now),at:now,status:'queued',requestIds:[],userIds:[],gap,attempts:0};
      this.state.history[job.id]=job;
    }
    if(requestId&&!job.requestIds.includes(requestId))job.requestIds.push(requestId);
    if(userId&&!job.userIds.includes(userId))job.userIds.push(userId);
    if(gap) {
      job.gap=true;
      if (!['working', 'importing'].includes(job.status) && (created || job.gapSince === undefined || (gapSince !== undefined && gapSince < job.gapSince))) {
        if (gapSince !== undefined) job.gapSince = gapSince;
        if (gapAnchor !== undefined) job.gapAnchor = gapAnchor;
      }
    }
    return job;
  }
  historyReport(job,now=Date.now()) {
    let progress={};
    try { progress=load(path.join(this.dir,'progress',job.id+'.json'),{}) || {}; }
    catch { progress={stage:'progress_unavailable'}; }
    const account=this.account(job.username);
    let archive;
    if(job.archiveKeysReady&&Array.isArray(job.archiveKeys)) {
      const done=job.archiveKeys.filter(key=>account.seen[key]&&!account.pending[key]).length;
      archive={total:job.archiveKeys.length,done,remaining:job.archiveKeys.length-done,
        failed:job.archiveKeys.filter(key=>account.pending[key]?.failed).length,unit:'post'};
    } else if (job.archiveSummary) {
      archive = { ...job.archiveSummary };
    }
    if(archive&&!Number.isFinite(job.archiveStartedAt)){job.archiveStartedAt=now;job.archiveStartedDone=archive.done;}
    const terminal=['needs_start','failed','cancelled'].includes(job.status);
    const phase=terminal?job.status:job.status==='retry'?'waiting':job.status==='queued'?'queued':
      job.status==='importing'?'importing':job.reported?'finished':job.phase==='rendering'?'rendering':
      job.fetchDone?'archive':progress.lastWorkStage||progress.phase||progress.stage;
    return {version:1,id:job.id,username:job.username,status:job.status,at:now,requestedAt:job.at,start:job.start||progress.start,end:job.end,
      gap:!!job.gap&&!job.requestIds.length,reason:job.reason,retryAt:job.retryAt,posts:job.posts || progress.posts || 0,
      phase,archiveStartedAt:job.archiveStartedAt,archiveStartedDone:job.archiveStartedDone,fetchDone:!!job.fetchDone,reported:!!job.reported,importedPosts:job.importedPosts,
      progressUpdatedAt:job.fetchDone?(job.archiveUpdatedAt||progress.at):progress.at,archive,
      progress:{completedWindows:progress.completedWindows??progress.window_status_counts?.done,
        totalWindows:progress.totalWindows,remainingWindows:progress.remainingWindows,
        partialWindows:progress.partialWindows??progress.window_status_counts?.partial,failedWindows:progress.failedWindows??progress.window_status_counts?.failed,
        currentPass:progress.currentPass,windowStart:progress.windowStart,windowEnd:progress.windowEnd,lastWorkStage:progress.lastWorkStage,
        passes:Array.isArray(progress.passes)?progress.passes.filter(item=>item&&typeof item==='object'&&!Array.isArray(item)).map(({name,total,completed,partial,failed})=>({name,total,completed,partial,failed})):undefined}};
  }
  writeJob(job,now=Date.now(),{force=false}={}) {
    const report=this.historyReport(job,now);
    const { at: _ignoredAt, ...stable } = report;
    const snapshot = JSON.stringify(stable);
    for(const id of job.requestIds) {
      const target = path.join(this.dir,'jobs',id+'.json');
      if (force || this.writtenJobSnapshots.get(id) !== snapshot || !fs.existsSync(target)) {
        atomic(target,{...report,requestId:id});
        this.writtenJobSnapshots.set(id, snapshot);
      }
    }
    if((!job.gap||job.requestIds.length) && job.userIds.length && (active(job.status)||job.fetchDone&&!job.reported) && !['queued','failed','cancelled','needs_start'].includes(job.status) && now-(job.lastProgressNoticeAt||0)>=60000) {
      const text = simpleXHistory(report,now);
      if (job.status !== 'retry' || job.reason !== 'X_NO_ACCOUNT_AVAILABLE' || job.lastProgressNoticeText !== text) {
        this.notice(text,job.username,`${job.id}:progress:${now}`,job.userIds,{noticeKey:`history:${job.id}`,noticeKind:'progress'});
        job.lastProgressNoticeAt=now;
        job.lastProgressNoticeText=text;
      }
    }
  }
  syncRequests(now=Date.now()) {
    const s=this.settings();
    let changed=false;
    for(const r of Object.values(s.xRequests || {}).sort((a,b)=>a.at-b.at)) {
      if(this.state.requests[r.id] || !s.allowedIds.includes(r.userId) || !validXUsername(r.username)) continue;
      if(r.type==='history') {
        if(!this.subscriptions(r.username).some(v=>v.userId===r.userId))continue;
        changed=true;
        if((r.end&&r.end>nextDay(now))||(r.start&&r.start>day(now))) {
          this.state.requests[r.id]={status:'failed',reason:'X_INVALID_DATE_RANGE'};
          this.notice('X 歷史回補日期不能超過申請當天。',null,`invalid-date:${r.id}`,[r.userId]);continue;
        }
        const job=this.enqueueHistory({...r,requestId:r.id},now);this.state.requests[r.id]={jobId:job.id};this.writeJob(job,now);
      } else if(r.type==='manual') {this.state.requests[r.id]={status:'queued',attempts:0};changed=true;}
    }
    if(changed)this.persist();
  }
  publishRecovery(name, account) {
    const recovery = account.pendingRecovery;
    if (!recovery) return;
    const recipients = this.subscriptions(name).filter(({ userId }) => recovery.userIds.includes(userId))
      .map(({ userId }) => ({ userId }));
    if (recipients.length) {
      const text = `X @${name} 監控已恢復；${recovery.covered ? '近期清單已涵蓋中斷期間' : '仍可能有缺漏，已排入監控缺口補抓'}，不逐篇補發通知。`;
      this.emit({ type: 'notice', at: recovery.at, username: name, text, recipients,
        noticeKey: `monitor:${name}`, noticeKind: 'recovery' }, `${name}:recovery:${recovery.since}`);
    }
    delete account.pendingRecovery;
    this.markDirty();
  }
  async pollAccount(name,now) {
    const a=this.account(name);
    this.publishRecovery(name, a);
    if(a.failures>0&&a.nextAt>now+this.interval){a.nextAt=now+this.interval;this.markDirty();}
    if(now<a.nextAt)return;
    // A stopped container cannot record fetch errors. Infer a gap from its checkpoint.
    if(a.baseline&&a.lastSuccess&&(!(a.consecutiveTransient||a.consecutive404)||now>a.nextAt+this.interval*2)&&now-a.lastSuccess>this.interval*2)a.gapStart ||= a.lastSuccess;
    const subscribers=this.subscriptions(name);
    try {
      const timeline = count => this.json(`https://api.fxtwitter.com/2/profile/${name}/statuses?count=${count}&with_replies=1`);
      let payload, fallback=false;
      try { payload=await timeline(100); }
      catch (error) {
        if(!timelineCountFallbackError(error.message)) throw error;
        payload=await timeline(20);
        fallback=true;
      }
      const rows=normalizeFxTimeline(payload,name);
      const oldGenerations={...a.generations};
      // Use the unfiltered response size: normalization may remove unrelated rows.
      const rawRows=payload.results.flatMap(row=>row?.type==='thread'?row.statuses:[row]);
      a.officialCounts = mergeOfficialCounts(a.officialCounts, fxOfficialCounts(rawRows, name, now));
      if (this.avatarEnabled) {
        try {
          const avatarCandidate = extractFxAvatar(rawRows, name);
          if (avatarCandidate) this.ingestAvatar(name, avatarCandidate, now);
        } catch (avatarError) {
          const avatar = this.avatarState(a);
          avatar.failures++;
          avatar.reason = safeReason(avatarError);
          log('X_AVATAR_EXTRACT_FAILED', { username: name, reason: avatar.reason });
        }
      }
      if (this.headerEnabled) {
        try {
          const headerCandidate = extractFxHeader(rawRows, name);
          if (headerCandidate) this.ingestHeader(name, headerCandidate, now);
        } catch (headerError) {
          const header = this.headerState(a);
          header.failures++;
          header.reason = safeReason(headerError);
          log('X_HEADER_EXTRACT_FAILED', { username: name, reason: header.reason });
        }
      }
      const shortTimeline=!fallback&&rows.length>0&&rawRows.length<100;
      const hasAnchor=anchor=>!!(anchor&&rows.some(e=>eventKey(e)===anchor));
      const covers=anchor=>shortTimeline||hasAnchor(anchor);
      if(fallback) {
        log('X_TIMELINE_FALLBACK',{username:name,count:rows.length});
        if(a.baseline&&a.lastSuccess&&!covers(a.timelineAnchor))a.gapStart ||= a.lastSuccess;
      }
      // Recheck old automatic jobs on every successful poll, including after upgrades.
      // A new checkpoint must never dismiss an older unresolved gap; explicit anchors must actually appear.
      for(const job of Object.values(this.state.history)) {
        if(job.username!==name||!job.gap||job.requestIds.length||!['queued','retry'].includes(job.status))continue;
        const jobCovered = job.gapAnchor ? hasAnchor(job.gapAnchor) : covers(a.timelineAnchor);
        if(jobCovered) {
          job.status='cancelled';job.reason='X_GAP_COVERED_BY_TIMELINE';job.reported=true;
        }
      }
      // Snapshot the intent before archiving: interrupted downloads must not lose recipients.
      for(const e of rows) {
        const key=eventKey(e);if(a.seen[key])continue;
        const recipients=a.baseline && !a.gapStart ? subscribers.filter(({userId,sub})=>oldGenerations[userId]===sub.generation &&
          sub.notifications[e.kind]?.enabled && sub.notifications[e.kind].since<=now).map(({userId,sub})=>({userId,generation:sub.generation})) : [];
        this.addPending(name, key, this.pendingRecord(name,key,e,{at:now,recipients}));a.seen[key]=now;
      }
      for(const {userId,sub} of subscribers)a.generations[userId]=sub.generation;
      for(const id of Object.keys(a.generations))if(!subscribers.some(s=>s.userId===id))delete a.generations[id];
      if(a.gapStart) {
        const covered=covers(a.timelineAnchor);
        if(!covered) {
          // Only widen work that has not started; never change a running search's range.
          let job=Object.values(this.state.history).find(j=>j.username===name&&j.gap&&!j.requestIds.length&&
            !j.cancelRequested&&['queued','retry'].includes(j.status));
          if(job) {
            if (job.start) job.start = job.start < day(a.gapStart) ? job.start : day(a.gapStart);
            job.end = job.end > nextDay(now) ? job.end : nextDay(now);
          } else {
            job=this.enqueueHistory({username:name,start:day(a.gapStart),end:nextDay(now),gap:true,gapSince:a.gapStart,gapAnchor:a.timelineAnchor},now);
          }
          job.userIds=[...new Set([...job.userIds,...subscribers.map(s=>s.userId)])];
        }
        if (a.failures > 0) {
          const at = Math.max(Date.now(), (this.state.lastNoticeAt || 0) + 1);
          this.state.lastNoticeAt = at;
          a.pendingRecovery = { at, since: a.gapStart, covered, userIds: subscribers.map(s => s.userId) };
        }
        delete a.gapStart;
      }
      const queuedGaps=Object.values(this.state.history).filter(j=>j.username===name&&j.gap&&!j.requestIds.length&&
        !j.cancelRequested&&['queued','retry'].includes(j.status)).sort((left,right)=>left.at-right.at);
      const merged=queuedGaps[0];
      for(const duplicate of queuedGaps.slice(1)) {
        if(startBefore(duplicate.start, merged.start)) {
          if (duplicate.start) merged.start = duplicate.start;
          else delete merged.start;
          merged.gapSince=duplicate.gapSince;merged.gapAnchor=duplicate.gapAnchor;
        } else if(duplicate.start===merged.start&&(!duplicate.gapSince||duplicate.gapSince<(merged.gapSince||Infinity))) {
          merged.gapSince=duplicate.gapSince;merged.gapAnchor=duplicate.gapAnchor;
        }
        if(duplicate.end>merged.end)merged.end=duplicate.end;
        merged.userIds=[...new Set([...merged.userIds,...duplicate.userIds])];
        duplicate.status='cancelled';duplicate.reason='X_GAP_MERGED';duplicate.reported=true;
      }
      // Keep an anchor from the last successful timeline, independent of history imports.
      const latest=rows.filter(e=>e.kind!=='repost'&&Number.isFinite(e.publishedAt))
        .sort((left,right)=>right.publishedAt-left.publishedAt|| (BigInt(left.statusId)>BigInt(right.statusId)?-1:1))[0];
      a.timelineAnchor=latest?eventKey(latest):null;
      a.baseline=true;a.lastSuccess=now;a.nextAt=now+this.interval;a.failures=0;a.consecutive404=0;a.consecutiveTransient=0;delete a.reason;delete a.fallback;
    } catch(error) {
      if(error.code)throw error;
      const fetchReason=safeReason(error);
      // Fall back to the saved 404 streak when upgrading existing worker state.
      a.consecutiveTransient=recoverable(fetchReason)?(a.consecutiveTransient??a.consecutive404??0)+1:0;
      a.consecutive404=fetchReason==='X_HTTP_404'?(a.consecutive404||0)+1:0;
      if(recoverable(fetchReason)&&a.consecutiveTransient<3&&a.failures===0) {
        a.nextAt=now+this.interval;
        this.persist();return;
      }
      a.failures++;a.reason=fetchReason;
      if(a.baseline) a.gapStart ||= a.lastSuccess;
      a.nextAt=now+this.interval;
      if(recoverable(fetchReason)) await this.fallbackProfileCheck(name,a,fetchReason,now);
      else delete a.fallback;
      if(a.failures===1)this.notice(`X @${name} 監控異常：${a.reason}。將定時重試。`,name,`${name}:fetch:${now}`,undefined,{noticeKey:`monitor:${name}`,noticeKind:'error'});
      this.persist();
      return;
    }
    // Commit the complete timeline and replayable recovery intent together.
    this.persist();
    this.publishRecovery(name, a);
  }
  async archivePending(now) {
    // Prioritize live notifications; reserve capacity for quiet backfill.
    // Retry deadlines and oldest-attempt ordering still apply within each queue.
    const indexed = this.schedulerMode === 'indexed';
    let candidates;
    const historyKeysByUser = new Map();
    if (indexed) {
      candidates = this.pendingIndex.select(now, 50, this.names());
      if (candidates.length) this.historyKeyIndex.sync(this.state.history);
    } else {
      candidates = selectPendingLegacy(this.names(), name => this.account(name).pending, now, 50);
      if (candidates.length) {
        const candidateUsers = new Set(candidates.map(item => item.name));
        for (const job of Object.values(this.state.history)) {
          if (job.reported || !candidateUsers.has(job.username) || !Array.isArray(job.archiveKeys) || !job.archiveKeys.length) continue;
          let list = historyKeysByUser.get(job.username);
          if (!list) { list = []; historyKeysByUser.set(job.username, list); }
          list.push({ job, keys: new Set(job.archiveKeys) });
        }
      }
    }
    const completed=[];let changed=false;
    const deadline=performance.now()+15000;let next=0;
    try {
    const work=async()=>{
      while(next<candidates.length&&!this.stopping&&performance.now()<deadline) {
        const {name,key,p}=candidates[next++];
        changed=true;
        const a=this.account(name);p.lastAttempt=now;
        if (indexed) {
          for (const job of this.historyKeyIndex.jobsFor(name, key) || []) {
            job.archiveUpdatedAt = now;
          }
        } else {
          for (const entry of historyKeysByUser.get(name) || []) {
            if (entry.keys.has(key)) entry.job.archiveUpdatedAt = now;
          }
        }
        try {
          const event=p.event||this.pendingStore.read(p.eventRef);
          const result=await this.archive.save(event);
          const goneMedia = (p.attempts || 0) >= 1 && onlyGoneMediaErrors(result);
          const category = xArchiveCategory(event);
          if (category && /^[1-9]\d{0,24}$/.test(event.statusId)) {
            const coverage = this.coverageState(name);
            this.setArchiveCategory(coverage, event.statusId, result.errors?.length ? null : category);
            if (coverage.ready) a.coverage = { ...coverage.counts };
          }
          if(result.errors?.length && !goneMedia) throw Error('X_MEDIA_DOWNLOAD_INCOMPLETE');
          if(goneMedia) log('X_MEDIA_GONE', { username: name, statusId: event.statusId, kind: event.kind, errors: result.errors });
          if(p.recipients.length) {
            const quote = event.kind === 'quote' ? quotedPost(event.raw) : undefined;
            this.emit({type:'post',username:name,kind:event.kind,statusId:event.statusId,publishedAt:event.publishedAt,at:p.at,recipients:p.recipients,result,quote},`${name}:${key}:${p.at}`);
          }
          delete a.pending[key];
          if (indexed) this.pendingIndex.remove(name, key);
          if(p.eventRef)completed.push(p.eventRef);
        } catch(error) {
          p.attempts=(p.attempts||0)+1;p.reason=safeReason(error);
          p.retryAt=now+300000;
          if (indexed) this.pendingIndex.markAttempt(name, key, now, p.retryAt);
          if(p.attempts>=3||['ENOSPC','EACCES','EROFS','X_UNSAFE_PATH'].includes(p.reason)) {
            if(!a.archiveWarned)this.notice(`X @${name} 封存失敗：${p.reason}。內容仍在佇列等待重試。`,name,`${name}:archive:${key}:${now}`,undefined,{noticeKey:`archive:${name}`,noticeKind:'error'});
            a.archiveWarned=true;p.failed=true;
          }
        }
        if(a.archiveWarned&&!Object.values(a.pending).some(item=>item.failed)) {
          this.notice(`X @${name} 封存已恢復。`,name,`${name}:archive-recovery:${now}`,undefined,{noticeKey:`archive:${name}`,noticeKind:'recovery'});a.archiveWarned=false;
        }
      }
    };
    // Drain every in-flight save before committing or reclaiming payloads.
    const results=await Promise.allSettled(Array.from({length:archiveLimits().downloadConcurrency},()=>work()));
    const rejected=results.find(result=>result.status==='rejected');
    if(rejected)throw rejected.reason;
    } finally {
      // A crash before this checkpoint replays at most 50 idempotent saves.
      // Never unlink payloads until the durable queue no longer references them.
      if(changed)this.persist();
      for(const ref of completed)if(!this.protectedRefs.has(ref))this.pendingStore.remove(ref);
    }
  }
  async retainLegacyManualRequests(now) {
    if(typeof this.archive.retainManual!=='function')return;
    const settings=this.settings();
    let changed=false;
    for(const request of Object.values(settings.xRequests || {})) {
      const task=this.state.requests[request.id];
      if(request.type!=='manual'||task?.status!=='complete'||task.manualArchiveVersion===1||now<(task.manualArchiveRetryAt||0))continue;
      try {
        const link=parseXLink(request.url),file=path.join(this.dir,'events',hash(`manual:${request.id}`)+'.json');
        if(!fs.existsSync(file))throw Error('X_MANUAL_MIGRATION_EVENT_MISSING');
        const stat=fs.lstatSync(file);if(stat.isSymbolicLink()||!stat.isFile()||stat.size>4000000)throw Error('X_MANUAL_MIGRATION_EVENT_INVALID');
        const event=load(file,null);
        if(link.kind!=='post'||link.username!==request.username||event?.manual!==true||event.type!=='post'||event.requestId!==request.id||event.userId!==request.userId||event.username!==request.username||event.statusId!==link.statusId||event.result?.username!==request.username||event.result?.contentId!==link.statusId||parseXLink(event.result.url).statusId!==link.statusId)throw Error('X_MANUAL_MIGRATION_EVENT_INVALID');
        await this.archive.retainManual(event.result);
        task.manualArchiveVersion=1;delete task.manualArchiveReason;delete task.manualArchiveRetryAt;
      } catch(error) {
        task.manualArchiveReason=safeReason(error);task.manualArchiveRetryAt=now+300000;
      }
      changed=true;
    }
    if(changed)this.persist();
  }
  async manualRequests(now) {
    await this.retainLegacyManualRequests(now);
    const s=this.settings();
    for(const r of Object.values(s.xRequests || {})) {
      const task=this.state.requests[r.id];
      if(r.type!=='manual'||!task||!['queued','retry'].includes(task.status)||now<(task.retryAt||0)||!s.allowedIds.includes(r.userId))continue;
      try {
        const link=parseXLink(r.url);
        if(link.kind!=='post'||link.username!==r.username)throw Error('X_INVALID_LINK');
        let e;
        try {
          const payload=await this.json(`https://api.fxtwitter.com/${link.username}/status/${link.statusId}`);
          e=normalizeFxPost(payload,link);
        } catch(fxError) {
          if(fxError.code||!recoverable(safeReason(fxError)))throw fxError;
          try {
            const vxPayload=await this.json(`https://api.vxtwitter.com/${link.username}/status/${link.statusId}`);
            e=normalizeVxPost(vxPayload,link);
            log('X_MANUAL_FALLBACK_VX',{username:link.username,statusId:link.statusId,reason:safeReason(fxError)});
          } catch(vxError) {
            if(vxError.code)throw vxError;
            throw fxError;
          }
        }
        const result=await this.archive.save(e,{manual:true});
        if(result.errors?.length)throw Error('X_MEDIA_DOWNLOAD_INCOMPLETE');
        const quote = e.kind === 'quote' ? quotedPost(e.raw) : undefined;
        this.emit({type:'post',username:e.targetUsername,kind:e.kind,statusId:e.statusId,publishedAt:e.publishedAt,at:r.at,manual:true,requestId:r.id,userId:r.userId,recipients:[{userId:r.userId}],result,quote},`manual:${r.id}`);
        task.status='complete';task.manualArchiveVersion=1;
      } catch(error) {
        task.attempts++;task.reason=safeReason(error);task.retryAt=now+30000;
        task.status=task.attempts>=(recoverable(task.reason)?6:3)?'failed':'retry';
        if(task.status==='failed')this.notice(`X 連結下載失敗：${task.reason}\n${r.url}`,null,`manual-failed:${r.id}`,[r.userId]);
      }
      atomic(path.join(this.dir,'jobs',r.id+'.json'),{...task,requestId:r.id,username:r.username,at:now});
      this.persist();break;
    }
  }
  async importHistory(name,records,now=Date.now(),keepGoing=()=>true,job=null) {
    const a=this.account(name);let count=0;
    const keys=new Set(job?.archiveKeys||[]);
    if(job){job.archiveKeys=[...keys];job.archiveKeysReady=false;job.importedPosts=0;}
    for await(const record of records) {
      if(!keepGoing())throw Error('X_HISTORY_CANCELLED');
      const e=normalizeHistory(record,name);if(!e)continue;
      const key=eventKey(e);
      // Existing daily intent wins: historical imports may never erase its recipients.
      if(!a.seen[key]){this.addPending(name, key, this.pendingRecord(name,key,e,{at:now,recipients:[]}));a.seen[key]=now;}
      if(job&&!keys.has(key)){keys.add(key);job.archiveKeys.push(key);}
      count++;if(job)job.importedPosts=count;
      if(count%100===0){this.persist();if(job)this.writeJob(job);}
    }
    if(job){job.archiveKeysReady=true;job.archiveUpdatedAt=Date.now();}
    this.persist();return count;
  }
  async hydrateArchiveProgress() {
    for(const job of Object.values(this.state.history)) {
      if(!job.fetchDone||job.reported||job.archiveKeysReady||job.archiveHydrationAttempted||!['complete','partial'].includes(job.status))continue;
      job.archiveHydrationAttempted=true;
      try {
        const file=path.join(this.historyDirectory(job.username),`${job.username}_posts.jsonl`);
        if(fs.lstatSync(file).isSymbolicLink())throw Error('X_UNSAFE_PATH');
        const keys=new Set();
        for await(const record of this.historyRecords(file))keys.add(eventKey(normalizeHistory(record,job.username)));
        job.archiveKeys=[...keys];job.archiveKeysReady=true;
      } catch(error) {job.progressError=safeReason(error);}
      this.persist();this.writeJob(job);
    }
  }
  async *historyRecords(file) {
    const input=fs.createReadStream(file);const lines=readline.createInterface({input,crlfDelay:Infinity});
    try { for await(const line of lines)if(line.trim())yield JSON.parse(line); }
    finally { lines.close();input.destroy(); }
  }
  historyDirectory(name) {
    if(!validXUsername(name)||!path.isAbsolute(this.root))throw Error('X_UNSAFE_PATH');
    let current=this.root;
    for(const part of ['', 'x',name]) {
      if(part)current=path.join(current,part);
      if(!fs.existsSync(current))fs.mkdirSync(current,{mode:0o700});
      const st=fs.lstatSync(current);if(st.isSymbolicLink()||!st.isDirectory())throw Error('X_UNSAFE_PATH');
    }
    return current;
  }
  async runHistory(job) {
    const out=this.historyDirectory(job.username), progress=path.join(this.dir,'progress',job.id+'.json');
    const args=[pythonScript('x_history_worker.py'),'history','--username',job.username,'--out',out,'--accounts-db',this.env.X_ACCOUNTS_DB||'/app/x-accounts/accounts.db','--progress',progress,'--end',job.end,...(job.start?['--start',job.start]:[])];
    if(this.historyRunner)return this.historyRunner(job,{out,progress,args});
    const configuredTimeout = Number(this.env.X_HISTORY_TIMEOUT_MS);
    const timeoutMs = Number.isFinite(configuredTimeout) && configuredTimeout > 0 ? configuredTimeout : undefined;
    await this.child(args,{allowedCodes:[0,1,2],...(timeoutMs?{timeoutMs}:{})});
    const result=load(progress,null);
    if(!result || !['complete','partial','needs_start','failed'].includes(result.status))throw Error('X_HISTORY_RESULT_MISSING');
    return result;
  }
  child(args,{capture=false,allowedCodes=[0],track=true,timeoutMs}={}) {
    return new Promise((resolve,reject)=>{
      const child=spawn('python3',args,{stdio:['ignore',capture?'pipe':'ignore','ignore']});
      const field=track?'childProcess':'poolProcess';
      this[field]=child;let output='',settled=false,timedOut=false,timer=null;
      const clear=()=>{
        if(timer){clearTimeout(timer);timer=null;}
        if(this[field]===child)this[field]=null;
      };
      const finish=(fn,value)=>{
        if(settled)return;
        settled=true;
        clear();
        fn(value);
      };
      if(Number.isFinite(timeoutMs)&&timeoutMs>0) {
        timer=setTimeout(()=>{
          timedOut=true;
          try{child.kill('SIGTERM');}catch{/* ignore */}
          finish(reject,Error('X_HISTORY_TIMEOUT'));
        },timeoutMs);
        timer.unref?.();
      }
      if(capture)child.stdout.on('data',chunk=>{if(output.length<100000)output+=chunk;else child.kill('SIGTERM');});
      child.on('error',()=>finish(reject,Error('X_PYTHON_UNAVAILABLE')));
      child.on('close',code=>{
        if(timedOut)return;
        if(allowedCodes.includes(code))finish(resolve,output);
        else finish(reject,Error('X_HISTORY_PROCESS_FAILED'));
      });
    });
  }
  historyAllowed(job) {
    const ids=this.subscriptions(job.username).map(s=>s.userId);
    return ids.length>0 && (job.gap || job.userIds.some(id=>ids.includes(id)));
  }
  cancelRevokedHistories() {
    for(const job of Object.values(this.state.history))if(['working','importing'].includes(job.status)&&!this.historyAllowed(job)) {
      job.cancelRequested=true;this.childProcess?.kill('SIGTERM');
    }
  }
  setRelationshipDue(name, dueAt, persist = false) {
    this.relationshipDue.set(name, dueAt);
    this.state.relationshipDue ||= {};
    if (this.state.relationshipDue[name] !== dueAt) {
      this.state.relationshipDue[name] = dueAt;
      this.persist({ barrier: persist });
    }
  }
  poolKnownEmpty() {
    return Number.isFinite(this.state.pool?.checkedAt) && this.state.pool.active === 0;
  }
  poolKnownLocked(now) {
    return this.state.pool.active > 0 && this.state.pool.available === 0 && this.state.pool.nextAvailableAt > now;
  }
  poolAlertText(level, pool) {
    if (level === 'error') {
      return `X 帳號池狀態讀取失敗（${pool.reason || 'X_POOL_INVALID'}），請管理員檢查 accounts.db。`;
    }
    const totalPart = Number.isInteger(pool.total) ? ` / total=${pool.total}` : '';
    const inactivePart = Number.isInteger(pool.inactive) ? `，inactive=${pool.inactive}` : '';
    if (level === 'empty') {
      return `X twscrape 帳號池已無可用帳號（active=0${totalPart}${inactivePart}）。日常 FxTwitter／vxTwitter 監控不受影響；歷史回補、停機缺口補抓與追蹤關係掃描已自動延後，補入有效帳號後將自動恢復。請管理員於主機端檢查並透過 import-cookie／add-cookie 更新 accounts.db。`;
    }
    return `X twscrape 帳號池可用帳號偏低（active=${pool.active} < 門檻 ${this.poolMinActive}${totalPart}${inactivePart}）。歷史回補與追蹤關係仍可運行，請管理員儘早於主機端補充備援帳號。`;
  }
  findEarliestHistory(predicate) {
    let best = null;
    for (const job of Object.values(this.state.history)) {
      if (!predicate(job)) continue;
      if (!best || job.at < best.at) best = job;
    }
    return best;
  }
  topHistoryJobs(limit = 50) {
    if (limit <= 0) return [];
    const rank = j => (active(j.status) || !!(j.fetchDone && !j.reported)) ? 1 : 0;
    const better = (a, b) => rank(a) > rank(b) || (rank(a) === rank(b) && a.at > b.at);
    const top = [];
    for (const job of Object.values(this.state.history)) {
      let idx = -1;
      if (top.length < limit) {
        top.push(job);
        idx = top.length - 1;
      } else if (better(job, top[limit - 1])) {
        top[limit - 1] = job;
        idx = limit - 1;
      }
      for (let i = idx; i > 0 && better(top[i], top[i - 1]); i--) {
        const tmp = top[i - 1]; top[i - 1] = top[i]; top[i] = tmp;
      }
    }
    return top;
  }
  hasRunnableHistory(now) {
    if (this.historyTask) return true;
    if (this.env.X_HISTORY_ENABLED !== '1') return false;
    const job = this.findEarliestHistory(j => ['queued', 'retry'].includes(j.status) && now >= (j.retryAt || 0) && !j.cancelRequested && this.historyAllowed(j));
    if (!job) return false;
    if (this.state.pool.status === 'error' || this.poolKnownEmpty() || this.poolKnownLocked(now)) return false;
    return true;
  }
  startNextHistory(now) {
    if(this.historyTask||this.relationshipProcess||this.stopping||this.env.X_HISTORY_ENABLED!=='1')return;
    const job=this.findEarliestHistory(j=>['queued','retry'].includes(j.status)&&now>=(j.retryAt||0));
    if(!job)return;
    if(job.cancelRequested||!this.historyAllowed(job)) {job.status='cancelled';this.persist();this.writeJob(job);return;}
    if (this.state.pool.status === 'error') return;
    if(this.poolKnownEmpty()) {
      const changed = job.status !== 'retry' || job.reason !== 'X_NO_ACCOUNT_AVAILABLE';
      job.status='retry';job.reason='X_NO_ACCOUNT_AVAILABLE';job.retryAt=now+poolDeferralRetryMs;
      if(changed) log('X_HISTORY_DEFERRED',{username:job.username,jobId:job.id,gap:!!job.gap,reason:'X_NO_ACCOUNT_AVAILABLE',retryAt:job.retryAt});
      this.persist();this.writeJob(job,now);return;
    }
    if(this.poolKnownLocked(now)) {
      job.status='retry';job.reason='X_NO_ACCOUNT_AVAILABLE';job.retryAt=this.state.pool.nextAvailableAt+1000;
      this.persist();this.writeJob(job,now);return;
    }
    job.status='working';job.attempts++;this.persist();this.writeJob(job);
    if((!job.gap||job.requestIds.length)&&!job.startedNotified) {
      this.notice(`X @${job.username} 歷史回補已開始，可從帳號選單查看進度。`,job.username,`${job.id}:started`,job.userIds,{noticeKey:`history:${job.id}`,noticeKind:'progress'});
      job.startedNotified=true;
    }
    this.historyTask=(async()=>{
      try {
        const result=await this.runHistory(job);
        if(job.cancelRequested||!this.historyAllowed(job))throw Error('X_HISTORY_CANCELLED');
        const account = this.account(job.username);
        account.officialCounts = mergeOfficialCounts(account.officialCounts, result.official_counts);
        if(result.status==='needs_start') {
          job.status='needs_start';job.reason='X_START_DATE_REQUIRED';job.fetchDone=true;return;
        }
        if(result.status==='failed')throw Error(/^X_[A-Z0-9_]+$/.test(result.reason||'')?result.reason:'X_HISTORY_FAILED');
        job.status='importing';this.persist();this.writeJob(job);
        const file=path.join(this.historyDirectory(job.username),`${job.username}_posts.jsonl`);
        const st=fs.lstatSync(file);if(st.isSymbolicLink()||!st.isFile())throw Error('X_UNSAFE_PATH');
        job.posts=await this.importHistory(job.username,this.historyRecords(file),Date.now(),()=>!job.cancelRequested&&this.historyAllowed(job),job);
        job.status=['complete','partial','needs_start','failed'].includes(result.status)?result.status:'partial';
        job.start=result.start || job.start;
        job.reason=result.reason;
        job.fetchDone=true;
        // Completion is sent only after the shared media queue has drained.
      } catch(error) {
        if(job.cancelRequested||error.message==='X_HISTORY_CANCELLED') {job.status='cancelled';return;}
        if(this.stopping) {job.status='queued';job.attempts--;job.retryAt=0;return;}
        job.reason=safeReason(error);
        // Rate locks/session refresh are waiting states, not exhausted scraping attempts.
        if(job.reason==='X_NO_ACCOUNT_AVAILABLE') {job.attempts--;job.status='retry';}
        else if(circuitBreakerReason(job.reason)) {job.status='failed';}
        else job.status=job.attempts<(recoverable(job.reason)?6:3)?'retry':'failed';
        job.retryAt=Date.now()+Math.min(3600000,300000*2**Math.max(0,job.attempts-1));
        if(job.status==='failed') {
          const hint = circuitBreakerReason(job.reason) ? '（已觸發防封熔斷，請先檢查 X 帳號狀態再手動重試）' : '';
          this.notice(`X @${job.username} 歷史回補失敗：${job.reason}${hint}`,job.username,`${job.id}:error:${job.attempts}`,job.userIds,{noticeKey:`history:${job.id}`,noticeKind:'progress'});
        }
      } finally {this.persist();this.writeJob(job);this.historyTask=null;}
    })();
  }
  async renderHistory(job) {
    const out=this.historyDirectory(job.username),media={};
    const posts=path.join(out,'posts');
    const byPath=new Map();
    if(fs.existsSync(posts))for(const filename of fs.readdirSync(posts).filter(n=>/^[1-9]\d{0,24}\.json$/.test(n))) {
      const file=path.join(posts,filename);if(fs.lstatSync(file).isSymbolicLink())throw Error('X_UNSAFE_PATH');
      const record=load(file,null);
      for(const item of record?.event?.media || []) {
        const local=record.result?.files?.find(f=>path.basename(f.relativePath).startsWith(`${item.sourceId}_${String(item.index).padStart(2,'0')}.`));
        if(!local)continue;
        const entry={path:path.join(this.root,local.relativePath),kind:item.mediaType===2?'video':'image',error:null};
        media[item.url]=entry;
        try {const u=new URL(item.url);byPath.set(u.hostname+u.pathname,entry);}catch{/* Invalid source URLs never reach downloads. */}
      }
    }
    const jsonl=path.join(out,`${job.username}_posts.jsonl`);
    if(!fs.existsSync(jsonl))return;
    // Existing extractor keys original URLs; name=orig is only a transfer choice.
    const aliases=value=>{
      if(typeof value==='string') {
        try {const u=new URL(value),entry=byPath.get(u.hostname+u.pathname);if(entry)media[value]=entry;}catch{/* Non-URL post text. */}
      } else if(Array.isArray(value))for(const child of value)aliases(child);
      else if(value&&typeof value==='object')for(const child of Object.values(value))aliases(child);
    };
    for await(const record of this.historyRecords(jsonl))aliases(record.media),aliases(record.quoted_tweet),aliases(record.retweeted_tweet);
    atomic(path.join(out,'media_manifest.json'),{media,generated_at:new Date().toISOString()});
    await this.child([pythonScript('extract_x_archive.py'),out,'--render-only'],{timeoutMs:300000});
  }
  async finishHistories() {
    if(this.historyTask)return;
    for(const job of Object.values(this.state.history)) {
      if(!job.fetchDone||job.reported)continue;
      const account=this.account(job.username);
      const pending=job.archiveKeysReady&&Array.isArray(job.archiveKeys)
        ?job.archiveKeys.some(key=>!account.seen[key]||account.pending[key]):Object.keys(account.pending).length>0;
      if(pending)continue;
      if(['complete','partial'].includes(job.status)&&this.env.X_HISTORY_ENABLED==='1') {
        job.phase='rendering';job.archiveUpdatedAt=Date.now();this.writeJob(job);
        try {await this.renderHistory(job);}
        catch(error) {job.reason=safeReason(error);job.status='partial';}
      }
      const labels={complete:'搜尋流程已完成',partial:'部分完成，仍有未完成區段',needs_start:'無法取得帳號建立日期，請稍後重試',failed:'失敗'};
      if(!job.gap||job.requestIds.length||job.status!=='complete')this.notice(`X @${job.username} 歷史回補：${labels[job.status]||job.status}；已匯入 ${job.posts||0} 篇並封存可取得的媒體。搜尋完成不代表歷史完整無缺。`,job.username,`${job.id}:result`,job.userIds,{noticeKey:`history:${job.id}`,noticeKind:'progress'});
      if (job.archiveKeysReady && Array.isArray(job.archiveKeys)) {
        const done = job.archiveKeys.filter(key => account.seen[key] && !account.pending[key]).length;
        const failed = job.archiveKeys.filter(key => account.pending[key]?.failed).length;
        job.archiveSummary = { total: job.archiveKeys.length, done, remaining: job.archiveKeys.length - done, failed, unit: 'post' };
        delete job.archiveKeys;
      }
      job.reported=true;delete job.phase;this.persist();this.writeJob(job);
    }
  }
  health(now=Date.now()) {
    const running=Object.values(this.state.history).find(j=>['working','importing'].includes(j.status));
    for(const job of Object.values(this.state.history)) if(active(job.status)||job.fetchDone&&!job.reported)this.writeJob(job,now);
    const data={at:now,enabled:true,phase:this.stopping?'stopped':'running',pool:this.state.pool,
      scheduler:{mode:this.schedulerMode,eventDriven:this.eventDriven,...this.wakeCounter.snapshot(now)},
      ...(this.relationshipState?{relationships:this.relationshipState}:{}),
      targets:this.names().map(username=>{const a=this.account(username);const mediaSummary=state=>({baseline:!!state.baseline,versions:Object.keys(state.records||{}).length,pending:Object.values(state.records||{}).filter(record=>!record.archiveDone).length,failures:state.failures||0,currentVersion:state.currentVersion||null,lastCheckedAt:state.lastCheckedAt||0});const fallbackWindow=Math.max(this.interval*3,1800000);const fallbackActive=!!(a.fallback?.at&&now-a.fallback.at<=fallbackWindow);return {username,failures:a.failures,reason:a.reason,pending:Object.keys(a.pending).length,saved:a.coverage?.uniquePosts,lastSuccess:a.lastSuccess,officialCounts:a.officialCounts,coverage:a.coverage,...(a.fallback?{fallback:a.fallback,fallbackActive}:{}),...(a.avatar?{avatar:mediaSummary(a.avatar)}:{}),...(a.header?{header:mediaSummary(a.header)}:{})};}),
      history:running?{username:running.username,status:running.status}:null,
      historyJobs:this.topHistoryJobs(50).map(job=>this.historyReport(job,now))};
    this.healthWriter ||= createHealthWriter(path.join(this.dir,'health.json'), {
      select: ({at,scheduler,historyJobs,...value}) => ({...value,scheduler:{mode:scheduler?.mode,eventDriven:scheduler?.eventDriven},historyJobs:historyJobs.map(({at,...job})=>job)}),
    });
    this.healthWriter(data,{now});return data;
  }
  async refreshPool(now) {
    if (this.stopping || (this.env.X_HISTORY_ENABLED !== '1' && this.env.X_RELATIONSHIPS_ENABLED !== '1') ||
        now < (this.state.poolNextAt || 0)) return;
    let rescheduled=false;
    const prevAlertLevel=this.state.poolWarned?(this.state.poolAlertLevel||'empty'):null;
    const shouldAlert = level => {
      if (prevAlertLevel === level) return false;
      const lastLevel = prevAlertLevel || this.state.poolLastAlertLevel || 'ok';
      return !this.state.poolLastAlertAt || now - this.state.poolLastAlertAt >= this.poolAlertCooldownMs ||
        poolAlertRank[level] > poolAlertRank[lastLevel];
    };
    try {
      // Only an idle watcher may update accounts.db. Plain status remains read-only.
      const command = this.env.X_COOKIE_FILE && !this.historyTask && !this.relationshipProcess ? 'sync-status' : 'status';
      const output=await this.child([pythonScript('x_history_worker.py'),command,'--accounts-db',this.env.X_ACCOUNTS_DB||'/app/x-accounts/accounts.db'],{capture:true,track:false,timeoutMs:30000});
      const pool=JSON.parse(output);
      if(!Number.isInteger(pool.active)||!Number.isInteger(pool.locked)||pool.locked<0||pool.locked>pool.active)throw Error('X_POOL_INVALID');
      const total=Number.isInteger(pool.total)&&pool.total>=pool.active?pool.total:undefined;
      const inactive=Number.isInteger(pool.inactive)&&pool.inactive>=0?pool.inactive:(total!==undefined?total-pool.active:undefined);
      const status=['ready','unavailable','missing'].includes(pool.status)?pool.status:(pool.active>0?'ready':'unavailable');
      const nextAvailableAt=Number.isFinite(pool.nextAvailableAt)&&pool.nextAvailableAt>now?pool.nextAvailableAt:null;
      const available=pool.active-pool.locked;
      const level=pool.active===0?'empty':pool.active<this.poolMinActive?'low':'ok';
      this.state.pool={
        status,
        ...(total!==undefined?{total}:{}),
        active:pool.active,
        ...(inactive!==undefined?{inactive}:{}),
        locked:pool.locked,
        available,
        minActive:this.poolMinActive,
        degraded:level!=='ok',
        nextAvailableAt,
        checkedAt:now,
      };
      this.state.poolFailures=0;
      this.state.poolEmptyChecks=level==='ok'?0:Math.min(3,(this.state.poolEmptyChecks||0)+1);
      if(pool.active===0&&this.relationshipPoolWait)this.relationshipPoolWait.waitingForActive=true;
      for(const job of Object.values(this.state.history)) {
        if(job.status!=='retry'||job.reason!=='X_NO_ACCOUNT_AVAILABLE')continue;
        const retryAt=available>0?Math.min(job.retryAt||now,now):nextAvailableAt?nextAvailableAt+1000:job.retryAt;
        if(retryAt!==job.retryAt){job.retryAt=retryAt;rescheduled=true;this.writeJob(job,now);}
      }
      if(level!=='ok'&&this.state.poolEmptyChecks>=3) {
        if (shouldAlert(level)) {
          this.notice(this.poolAlertText(level,this.state.pool),null,`pool-${level}:${now}`,undefined,{noticeKey:'pool',noticeKind:'error'});
          log('X_POOL_DEGRADED',{level,active:pool.active,...(total!==undefined?{total}:{}),...(inactive!==undefined?{inactive}:{}),minActive:this.poolMinActive});
          this.state.poolWarned=true;
          this.state.poolAlertLevel=level;
          this.state.poolLastAlertAt=now;
          this.state.poolLastAlertLevel=level;
        }
      }
      if(level==='ok'&&this.state.poolWarned) {
        this.notice(`X twscrape 帳號池已恢復可用（active=${pool.active}），已延後的歷史回補與追蹤關係掃描將自動繼續。`,null,'pool-recovery:'+now,undefined,{noticeKey:'pool',noticeKind:'recovery'});
        log('X_POOL_RECOVERED',{active:pool.active,...(total!==undefined?{total}:{}),locked:pool.locked,available});
        this.state.poolWarned=false;
        this.state.poolAlertLevel=null;
      }
    } catch(error) {
      if(this.stopping)return;
      const reason=safeReason(error);
      this.state.pool={status:'error',active:null,locked:null,available:null,minActive:this.poolMinActive,degraded:true,reason,checkedAt:now};
      this.state.poolEmptyChecks=0;this.state.poolFailures=Math.min(3,(this.state.poolFailures||0)+1);
      if(this.state.poolFailures>=3) {
        if (shouldAlert('error')) {
          this.notice(this.poolAlertText('error',this.state.pool),null,'pool-failed:'+now,undefined,{noticeKey:'pool',noticeKind:'error'});
          log('X_POOL_DEGRADED',{level:'error',reason});
          this.state.poolWarned=true;
          this.state.poolAlertLevel='error';
          this.state.poolLastAlertAt=now;
          this.state.poolLastAlertLevel='error';
        }
      }
    }
    this.state.poolNextAt=now+30000;
    // Check timestamps are an in-memory cache, also published in health.json.
    // Only meaningful pool changes and retry decisions checkpoint full history.
    if(this.poolDirty||rescheduled||poolCheckpoint(this.state)!==this.persistedPoolCheckpoint){this.poolDirty=true;this.persist();}
  }
  pollRelationships(now) {
    // Strictly mutually exclusive with history scraping: never contend for the same X account pool.
    if (this.env.X_RELATIONSHIPS_ENABLED !== '1' || this.relationshipProcess || this.hasRunnableHistory(now) || this.stopping) return;
    if (this.state.pool.status === 'error') return;
    // A new account cannot replenish the daily page budget.
    if (now < this.relationshipPoolRetryAt && this.relationshipState?.reason === 'daily_budget_reached') return;
    const poolRetryAt = at => {
      const until = this.state.pool?.nextAvailableAt;
      return Number.isFinite(until) && until > at ? until + 1000 : null;
    };
    const nextUtcMidnight = at => {
      const d = new Date(at);
      return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + 1, 0, 1, 0);
    };
    // A lock expiry alone must never cancel a suspected-ban backoff.
    if (now < this.relationshipPoolRetryAt && this.relationshipState?.reason === 'X_ACCOUNT_SUSPECTED_BANNED' &&
        !this.relationshipPoolWait?.waitingForActive) return;
    const due = name => this.relationshipDue.get(name) ?? 0;
    const dueNames = this.names().filter(name => now >= due(name)).sort((a, b) => due(a) - due(b));
    if (this.poolKnownEmpty()) {
      if (dueNames.length > 0 || this.relationshipPoolWait) {
        const firstDeferred = this.relationshipState?.status !== 'deferred' || this.relationshipState?.reason !== 'X_NO_ACCOUNT_AVAILABLE';
        this.relationshipState = {
          status: 'deferred',
          reason: 'X_NO_ACCOUNT_AVAILABLE',
          deferredAt: this.relationshipState?.deferredAt || now,
          pendingTargets: dueNames.length,
        };
        this.relationshipPoolWait = {
          name: this.relationshipPoolWait?.name || dueNames[0] || null,
          checkedAt: this.state.pool.checkedAt,
          knownUnlock: false,
          waitingForActive: true,
        };
        if (firstDeferred) {
          log('X_RELATIONSHIP_SCAN', {
            status: 'deferred',
            reason: 'account_pool_unavailable',
            pendingTargets: dueNames.length,
          });
        }
      }
      return;
    }
    const wait = this.relationshipPoolWait;
    if (wait && this.state.pool?.checkedAt > wait.checkedAt) {
      wait.checkedAt = this.state.pool.checkedAt;
      const unlock = poolRetryAt(now);
      if (unlock) {
        wait.knownUnlock = true;
        this.relationshipPoolRetryAt = unlock;
        if (wait.name) this.relationshipDue.set(wait.name, unlock);
      } else if ((wait.knownUnlock || wait.waitingForActive) && this.state.pool.available > 0) {
        this.relationshipPoolRetryAt = now;
        if (wait.name) this.relationshipDue.set(wait.name, now);
      }
    }
    if (now < this.relationshipPoolRetryAt) return;
    this.relationshipPoolWait = null;
    const name = this.names().filter(n => now >= due(n)).sort((a, b) => due(a) - due(b))[0];
    if (!name) return;
    this.relationshipDue.set(name, now + this.relationshipInterval);
    this.relationshipState = { status: 'running', startedAt: now };
    const child = this.spawnRelationship(name);
    this.relationshipProcess = child;
    child.on('error', () => {
      if (this.relationshipProcess === child) this.relationshipProcess = null;
      this.relationshipState = { status: 'failed', reason: 'X_RELATIONSHIP_PROCESS_FAILED', at: Date.now() };
      log('X_RELATIONSHIP_PROCESS_FAILED', {});
    });
    child.on('close', code => {
      this.relationshipProcess = null;
      if (this.stopping) return;
      const reason = {
        3: 'timeout',
        4: 'account_pool_unavailable',
        5: 'checkpoint_commit_failed',
        6: 'daily_budget_reached',
        7: 'account_suspected_banned',
      }[code];
      let retryAt;
      const finishedAt = Date.now();
      if (reason) {
        if (code === 6) {
          retryAt = Math.max(finishedAt + 3600000, nextUtcMidnight(finishedAt));
          this.relationshipPoolRetryAt = retryAt;
          this.setRelationshipDue(name, retryAt, true);
        } else if (code === 7) {
          retryAt = finishedAt + 6 * 3600000;
          this.relationshipPoolRetryAt = retryAt;
          this.setRelationshipDue(name, retryAt, true);
          this.relationshipPoolWait = { name, checkedAt: this.state.pool?.checkedAt ?? 0, knownUnlock: false, waitingForActive: this.poolKnownEmpty() };
          this.notice(
            'X 追蹤關係掃描偵測到疑似帳號停權或搜尋封鎖（404/AbortReqError），已熔斷暫停 6 小時，請檢查帳號池狀態。',
            null,
            `rel-suspected-ban:${finishedAt}`,
            undefined,
            { noticeKey: 'pool', noticeKind: 'error' },
          );
        } else {
          const unlock = code === 4 ? poolRetryAt(finishedAt) : null;
          retryAt = unlock ?? finishedAt + 900000;
          this.relationshipDue.set(name, retryAt);
          if (code === 4) {
            this.relationshipPoolRetryAt = retryAt;
            this.relationshipPoolWait = { name, checkedAt: this.state.pool?.checkedAt ?? 0, knownUnlock: unlock !== null, waitingForActive: this.poolKnownEmpty() };
            this.state.poolNextAt = 0;
          }
        }
        this.relationshipState = {
          status: 'deferred',
          reason: code === 4 ? 'X_NO_ACCOUNT_AVAILABLE' : code === 7 ? 'X_ACCOUNT_SUSPECTED_BANNED' : reason,
          deferredAt: finishedAt,
          retryAt,
        };
      } else if (code === 0 || code === 2) {
        this.setRelationshipDue(name, finishedAt + this.relationshipInterval, true);
        this.relationshipState = { status: 'idle', lastRunAt: finishedAt, lastStatus: code === 0 ? 'complete' : 'partial' };
      } else {
        this.relationshipState = { status: 'failed', at: finishedAt };
      }
      log('X_RELATIONSHIP_SCAN', {
        status: code === 0 ? 'complete' : code === 2 ? 'partial' : reason ? 'deferred' : 'failed',
        ...(reason ? { reason, retryAt } : {}),
      });
    });
  }
  spawnRelationship(name) {
    return spawn('python3', [pythonScript('x_relationships.py'), name, this.root,
      this.env.X_ACCOUNTS_DB || '/app/x-accounts/accounts.db', this.dir], { stdio: 'ignore' });
  }
  async cycle(now=Date.now()) {
    this.flushDirty();
    try {
      this.cancelRevokedHistories();
      this.syncRequests(now);
      await this.hydrateArchiveProgress();
      await this.manualRequests(now);
      for(const name of this.names())await this.pollAccount(name,now);
      for(const name of this.names())await this.pollAvatar(name,now);
      await this.archiveAvatars(now);
      await this.archiveHeaders(now);
      await this.archivePending(now);
      await this.refreshArchiveCoverage(now, { barrier: false });
      await this.finishHistories();
      await this.refreshPool(now);
      this.startNextHistory(now);
      this.pollRelationships(now);
    } catch (error) {
      try { this.flushDirty(); }
      catch (secondary) { log('X_CHECKPOINT_FAILED', { reason: safeReason(secondary) }); }
      throw error;
    }
    this.flushDirty();
    this.health();
  }
  nextWakeDelayMs(now = Date.now()) {
    const names = this.names();
    let hasReadyPending = false;
    const dueTimestamps = [];
    if (this.schedulerMode === 'indexed') {
      hasReadyPending = this.pendingIndex.hasReady(now, names);
      const retryAt = this.pendingIndex.earliestRetryAt(names);
      if (retryAt) dueTimestamps.push(retryAt);
    } else {
      for (const name of names) {
        const pending = this.account(name).pending;
        for (const p of Object.values(pending)) {
          const retryAt = p.retryAt || 0;
          if (now >= retryAt) { hasReadyPending = true; break; }
          dueTimestamps.push(retryAt);
        }
        if (hasReadyPending) break;
      }
    }
    // Check pending avatar/header archive records and manual requests
    if (!hasReadyPending) {
      const s = this.settings();
      for (const r of Object.values(s.xRequests || {})) {
        const task = this.state.requests[r.id];
        if (r.type === 'manual' && (!task || (['queued', 'retry'].includes(task.status) && now >= (task.retryAt || 0)))) {
          hasReadyPending = true; break;
        }
        if (task?.retryAt && task.retryAt > now) dueTimestamps.push(task.retryAt);
      }
    }
    const relationshipsRunnable = this.env.X_RELATIONSHIPS_ENABLED === '1'
      && !this.relationshipProcess
      && !this.hasRunnableHistory(now)
      && this.state.pool.status !== 'error'
      && !this.poolKnownEmpty()
      && now >= (this.relationshipPoolRetryAt || 0);
    for (const name of names) {
      const a = this.account(name);
      if (a.nextAt) dueTimestamps.push(a.nextAt);
      if (this.avatarEnabled && a.avatar?.nextAt) dueTimestamps.push(a.avatar.nextAt);
      if (this.headerEnabled && a.header?.nextAt) dueTimestamps.push(a.header.nextAt);
      if (this.avatarEnabled && !hasReadyPending && a.avatar?.records && Object.values(a.avatar.records).some(rec => !rec.archiveDone && now >= (rec.retryAt || 0))) {
        hasReadyPending = true;
      }
      if (this.headerEnabled && !hasReadyPending && a.header?.records && Object.values(a.header.records).some(rec => !rec.archiveDone && now >= (rec.retryAt || 0))) {
        hasReadyPending = true;
      }
      const relDue = this.relationshipDue.get(name);
      if (relationshipsRunnable && relDue) dueTimestamps.push(relDue);
    }
    // Account for queued/retry/running history jobs
    if (this.historyTask) {
      dueTimestamps.push(now + 1000);
    } else if (this.env.X_HISTORY_ENABLED === '1') {
      for (const job of Object.values(this.state.history)) {
        if (job.reported || job.cancelRequested) continue;
        if (['queued', 'retry'].includes(job.status)) {
          const retryAt = job.retryAt || 0;
          if (now >= retryAt && !this.poolKnownEmpty() && !this.poolKnownLocked(now) && this.state.pool.status !== 'error') {
            hasReadyPending = true;
          } else if (retryAt > now) {
            dueTimestamps.push(retryAt);
          }
        }
      }
    }
    const poolEnabled = this.env.X_HISTORY_ENABLED === '1' || this.env.X_RELATIONSHIPS_ENABLED === '1';
    if (poolEnabled && this.state.poolNextAt > now) dueTimestamps.push(this.state.poolNextAt);
    if (this.env.X_RELATIONSHIPS_ENABLED === '1' && this.relationshipPoolRetryAt > now) {
      dueTimestamps.push(this.relationshipPoolRetryAt);
    }
    return computeNextWakeMs({ now, hasReadyPending, dueTimestamps });
  }
  async stop() {
    this.stopping=true;this.childProcess?.kill('SIGTERM');this.poolProcess?.kill('SIGTERM');
    this.relationshipProcess?.kill('SIGTERM');
    await Promise.all([...this.archiveCoverage.values()].map(state => state.scan?.return()));
    if(this.historyTask)await this.historyTask;
    this.flushDirty();
    this.health();
  }
}

export async function run({env=process.env,args=process.argv}={}) {
  const stateDir=env.IG_STATE_DIR||'/app/state',root=env.IG_ARCHIVE_DIR||'/downloads';
  if(env.X_ENABLED==='0'||env.IG_TELEGRAM_CONTROL==='0') {
    const health=()=>atomic(path.join(stateDir,'x/health.json'),{at:Date.now(),enabled:false,phase:'disabled',targets:[]});
    health();if(args.includes('--once'))return;
    await new Promise(resolve=>{const tick=setInterval(health,15000);const stop=()=>{clearInterval(tick);for(const s of ['SIGTERM','SIGINT'])process.off(s,stop);resolve();};for(const s of ['SIGTERM','SIGINT'])process.on(s,stop);});
    return;
  }
  const watcher=new XWatcher({stateDir,root,env,settings:()=>readSettings(settingsFile(env))});
  log('X_WATCH_STARTED',{intervalSeconds:watcher.interval/1000,avatarEnabled:watcher.avatarEnabled,avatarIntervalSeconds:watcher.avatarInterval/1000,headerEnabled:watcher.headerEnabled,headerIntervalSeconds:watcher.headerInterval/1000,historyEnabled:env.X_HISTORY_ENABLED==='1',scheduler:watcher.schedulerMode,eventDriven:watcher.eventDriven});
  let stopping=false;
  let sleepController = null;
  let nextWakeReason = 'startup';
  const wake = (reason = 'settings') => { nextWakeReason = reason; sleepController?.abort(); };
  const stop=()=>{stopping=true;watcher.stopping=true;wake('stop');watcher.childProcess?.kill('SIGTERM');watcher.poolProcess?.kill('SIGTERM');watcher.relationshipProcess?.kill('SIGTERM');};
  for(const signal of ['SIGINT','SIGTERM'])process.on(signal,stop);
  const heartbeat=setInterval(()=>{try{watcher.health();}catch{stop();}},15000);
  const settingsWatcher = watcher.eventDriven && !args.includes('--once')
    ? watchSettingsWake({
      file: settingsFile(env),
      readFingerprint: () => xSettingsFingerprint(readSettings(settingsFile(env))),
      onWake: () => wake('settings'),
    })
    : null;
  let failed = false;
  try {
    do {
      watcher.wakeCounter.record(nextWakeReason, Date.now());
      await watcher.cycle();
      settingsWatcher?.sync();
      if(!args.includes('--once')&&!stopping) {
        const delay = watcher.eventDriven ? watcher.nextWakeDelayMs(Date.now()) : watcher.workInterval;
        nextWakeReason = delay <= 0 ? 'immediate' : 'timer';
        sleepController = new AbortController();
        await waitInterruptible(delay, sleepController.signal);
        sleepController = null;
      }
    } while(!stopping&&!args.includes('--once'));
  } catch (error) {
    failed = true;
    throw error;
  } finally {
    settingsWatcher?.close();
    clearInterval(heartbeat);
    try { await watcher.stop(); }
    catch (error) {
      if (!failed) throw error;
      log('X_STOP_FAILED', { reason: safeReason(error) });
    } finally {
      for (const signal of ['SIGINT', 'SIGTERM']) process.off(signal, stop);
    }
  }
}
if(process.argv[1]&&import.meta.url===pathToFileURL(process.argv[1]).href)run().catch(error=>{log('X_WATCH_FATAL',{reason:safeReason(error)});process.exitCode=1;});
