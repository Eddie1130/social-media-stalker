import fs from 'node:fs/promises';
import path from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { writeSnapshot } from '../shared/atomic-state-store.mjs';
import { archiveLimits } from '../shared/archive-pressure.mjs';
import { fetchCatalog } from './catalog-watch.mjs';
import { PROFILE_ENRICH_MAX_BATCH } from './catalog-api.mjs';
import { boundedInt, relationshipArchive, relationshipMember, relationshipProfileRequest,
  validRelationshipUsername, verifyProfileIdentity } from './ig-relationships.mjs';

export { PROFILE_ENRICH_MAX_BATCH };

const MINUTE_MS = 60000;
const DAY_MS = 24 * 60 * MINUTE_MS;
const REQUEST_TIMEOUT = 12000;
const MAX_DAILY_LIMIT = 50000;
const MIN_IDLE_TIME = 22000;
const MAX_IDLE_TIME = 105000;
const STRUCTURE_FAILURES = 3;

export function estimateInterruptedAttempts(elapsedMs, delayMs, maxAttempts) {
  if (!Number.isFinite(elapsedMs) || elapsedMs <= 0 || !Number.isSafeInteger(maxAttempts) || maxAttempts <= 0) return 0;
  const minStep = Math.max(1000, Math.floor(delayMs * 0.75));
  return Math.min(maxAttempts, 1 + Math.floor(elapsedMs / minStep));
}
const candidateId = value => typeof value === 'string' && /^[1-9]\d{0,29}$/.test(value);
const validCandidate = candidate => candidateId(candidate?.id) && validRelationshipUsername(candidate.username) &&
  candidate.is_private === false;
const isCount = value => Number.isSafeInteger(value) && value >= 0 && value < 1e15;
const breakerReason = reason => ['CATALOG_SESSION_INVALID_CHECKPOINT_REQUIRED', 'CATALOG_HTTP_429',
  'CATALOG_BOOTSTRAP_HTTP_429', 'CATALOG_SESSION_INVALID', 'CATALOG_PROFILE_ENRICH_STRUCTURE_ERRORS'].includes(reason);
const structuralError = reason => ['CATALOG_RELATIONSHIP_PROFILE_INVALID', 'CATALOG_PROFILE_ENRICH_SCHEMA_ERROR',
  'CATALOG_SERVER_OR_GRAPHQL_ERROR', 'CATALOG_NON_JSON_RESPONSE'].includes(reason);

export function validateEnrichmentPlan({ candidates, deadline, delayMs, structureErrors }, now = Date.now(), profileDoc) {
  if (!Array.isArray(candidates) || candidates.length < 1 || candidates.length > PROFILE_ENRICH_MAX_BATCH ||
      !candidates.every(validCandidate) || new Set(candidates.map(candidate => candidate.id)).size !== candidates.length ||
      !Number.isSafeInteger(deadline) || deadline <= now || deadline > now + MAX_IDLE_TIME ||
      !Number.isSafeInteger(delayMs) || delayMs < 1000 || delayMs > MINUTE_MS ||
      !Number.isSafeInteger(structureErrors) || structureErrors < 0 || structureErrors >= STRUCTURE_FAILURES) {
    throw Error('CATALOG_PROFILE_ENRICH_INVALID_PLAN');
  }
  return candidates.map(candidate => relationshipProfileRequest(candidate.id, profileDoc));
}

export function profileEnrichmentDetails(user, candidate, now = Date.now()) {
  verifyProfileIdentity(user, candidate.id, candidate.username);
  if (user.is_private === true) return { is_private: true };
  const { biography, follower_count: followers, following_count: following, media_count: posts } = user;
  if (user.is_private !== false || typeof biography !== 'string' || ![followers, following, posts].every(isCount)) {
    throw Error('CATALOG_PROFILE_ENRICH_SCHEMA_ERROR');
  }
  return { ...relationshipMember(user), bio: biography, has_bio: Boolean(biography.trim()), followers, following, posts,
    detail_source: 'enrich', detail_updated_at: Math.floor(now / 1000) };
}

export async function fetchProfileEnrichmentBatch({ plan, queries, requestProfile, now = Date.now,
  random = Math.random, wait = sleep }) {
  const profiles = {};
  const attempted = [];
  let { structureErrors } = plan;
  let tripReason = null;
  let delayTotal = 0, delayCount = 0;
  for (let i = 0; i < queries.length; i++) {
    const delay = i ? Math.round(plan.delayMs * (0.75 + random() / 2)) : 0;
    if (plan.deadline - now() <= delay + REQUEST_TIMEOUT) break;
    if (delay) {
      const started = now();
      await wait(delay);
      delayTotal += now() - started;
      delayCount++;
    }
    const candidate = plan.candidates[i];
    attempted.push(candidate.id);
    try {
      profiles[candidate.id] = profileEnrichmentDetails(await requestProfile(queries[i], REQUEST_TIMEOUT), candidate, now());
      structureErrors = 0;
    } catch (error) {
      const reason = error?.message;
      if (breakerReason(reason)) tripReason = reason;
      else if (structuralError(reason)) {
        if (++structureErrors >= STRUCTURE_FAILURES) tripReason = 'CATALOG_PROFILE_ENRICH_STRUCTURE_ERRORS';
      } else break;
      if (tripReason) break;
    }
  }
  return { profiles, attempted, structureErrors, tripReason,
    avgDelayMs: delayCount ? Math.round(delayTotal / delayCount) : 0 };
}

const initialState = () => ({ version: 1, day: '', attemptedToday: 0, enrichedToday: 0,
  cooldownUntil: 0, structureErrors: 0, recent: {} });
const validState = state => state?.version === 1 && typeof state.day === 'string' &&
  [state.attemptedToday, state.enrichedToday, state.cooldownUntil, state.structureErrors].every(isCount) &&
  state.structureErrors < STRUCTURE_FAILURES && state.recent && typeof state.recent === 'object' &&
  !Array.isArray(state.recent) && Object.entries(state.recent).every(([id, at]) => candidateId(id) && isCount(at));
const localDay = now => new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Hong_Kong', year: 'numeric',
  month: '2-digit', day: '2-digit' }).format(now);
const SAFE_ERROR_REASON = /^(?:CATALOG|IG_PROFILE_ENRICH|IG_RELATIONSHIP|RELATIONSHIP)_[A-Z0-9_]{1,80}$/;
const SAFE_ERROR_CODE = /^[A-Z][A-Z0-9_]{1,39}$/;
const SAFE_ERROR_TYPES = new Set(['SyntaxError', 'TypeError', 'RangeError', 'AbortError', 'TimeoutError']);
const STAGE_FALLBACK_REASON = {
  state_restore: 'IG_PROFILE_ENRICH_STATE_READ_ERROR',
  archive_read: 'IG_PROFILE_ENRICH_ARCHIVE_READ_ERROR',
  state_save: 'IG_PROFILE_ENRICH_STATE_WRITE_ERROR',
  fetch: 'IG_PROFILE_ENRICH_FETCH_ERROR',
  validate: 'IG_PROFILE_ENRICH_RESPONSE_INVALID',
  archive_write: 'IG_PROFILE_ENRICH_ARCHIVE_WRITE_ERROR',
};

export function classifyEnrichmentFailure(stage, error, meta = {}) {
  const safeStage = Object.hasOwn(STAGE_FALLBACK_REASON, stage) ? stage : 'unknown';
  const rawMessage = typeof error?.message === 'string' ? error.message : '';
  const knownReason = SAFE_ERROR_REASON.test(rawMessage);
  const reason = knownReason ? rawMessage : (STAGE_FALLBACK_REASON[safeStage] || 'IG_PROFILE_ENRICH_UNEXPECTED_ERROR');
  const details = { stage: safeStage, reason };
  if (typeof error?.code === 'string' && SAFE_ERROR_CODE.test(error.code)) details.code = error.code;
  if (!knownReason && typeof error?.name === 'string' && SAFE_ERROR_TYPES.has(error.name)) {
    details.errorType = error.name;
  }
  for (const key of ['candidateCount', 'attemptedInSession', 'profileCount', 'updatedCount']) {
    if (isCount(meta[key])) details[key] = meta[key];
  }
  return details;
}

export class InstagramProfileEnrichment {
  constructor({ root, stateDir, env, control, log, fetcher = fetchCatalog, archive = relationshipArchive,
    now = Date.now, pressure = archiveLimits }) {
    Object.assign(this, { root, env, control, log, fetcher, archive, now, pressure });
    this.file = path.join(stateDir, 'relationships', 'instagram-profile-enrichment.json');
    this.batchSize = boundedInt(env.IG_PROFILE_ENRICH_BATCH_SIZE, 20, 1, PROFILE_ENRICH_MAX_BATCH);
    this.delay = boundedInt(env.IG_PROFILE_ENRICH_DELAY_MS, 8000, 1000, MINUTE_MS);
    this.dailyLimit = boundedInt(env.IG_PROFILE_ENRICH_DAILY_LIMIT, 400, 1, MAX_DAILY_LIMIT);
    this.ttlMs = boundedInt(env.IG_PROFILE_ENRICH_TTL_DAYS, 30, 1, 365) * DAY_MS;
    this.cooldownMs = boundedInt(env.IG_PROFILE_ENRICH_COOLDOWN_MINUTES, 360, 1, 10080) * MINUTE_MS;
    this.next = 0;
  }

  async restore() {
    try {
      const state = JSON.parse(await fs.readFile(this.file, 'utf8'));
      if (!validState(state)) throw Error('IG_PROFILE_ENRICH_STATE_INVALID');
      return state;
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
      return initialState();
    }
  }

  async checkpoint(state) {
    await fs.mkdir(path.dirname(this.file), { recursive: true, mode: 0o700 });
    await writeSnapshot(this.file, state);
  }

  async tick({ names, until, yieldToManual = () => false }) {
    const now = this.now();
    const deadline = Math.floor(Math.min(until - 2000, now + MAX_IDLE_TIME));
    const eligible = () => !this.control.signal.aborted && deadline - this.now() >= MIN_IDLE_TIME &&
      !yieldToManual() && this.pressure({ env: this.env, now: this.now() }).allowHistoricalDiscovery;
    if (now < this.next || !names.length || !eligible()) return;
    this.next = now + MINUTE_MS;
    let stage = 'state_restore';
    const meta = {};
    try {
      const state = await this.restore();
      if (state.cooldownUntil > now) { this.next = state.cooldownUntil; return; }
      const day = localDay(now);
      if (state.day !== day) Object.assign(state, { day, attemptedToday: 0, enrichedToday: 0 });
      const limit = Math.min(this.batchSize, this.dailyLimit - state.attemptedToday);
      if (limit <= 0) { this.next = now + 5 * MINUTE_MS; return; }
      for (const [id, at] of Object.entries(state.recent)) if (now - at >= DAY_MS) delete state.recent[id];
      stage = 'archive_read';
      const rows = await this.archive({ operation: 'enrichment_candidates', root: this.root, platform: 'instagram',
        names, fresh_after: Math.floor((now - this.ttlMs) / 1000), limit, excluded_ids: Object.keys(state.recent) }, this.control.signal);
      if (!Array.isArray(rows)) throw Error('IG_PROFILE_ENRICH_CANDIDATES_INVALID');
      const seen = new Set();
      const candidates = rows.filter(row => {
        if (!validCandidate(row) || seen.has(row.id) || Object.hasOwn(state.recent, row.id)) return false;
        seen.add(row.id);
        return true;
      }).slice(0, limit);
      if (!candidates.length) { this.next = now + 5 * MINUTE_MS; return; }
      meta.candidateCount = candidates.length;
      if (!eligible()) return;

      // Reserve the budget before opening Chromium so an interrupted batch cannot reset the daily cap.
      stage = 'state_save';
      state.attemptedToday += candidates.length;
      await this.checkpoint(state);
      const preference = new AbortController();
      const signal = AbortSignal.any([this.control.signal, preference.signal]);
      const poll = setInterval(() => {
        try {
          if (this.now() < until && !yieldToManual() && this.pressure({ env: this.env, now: this.now() }).allowHistoricalDiscovery) return;
        } catch { /* An unavailable scheduler or pressure signal yields to foreground work. */ }
        preference.abort();
      }, 1000);
      let result;
      let fetchStartedAt = null;
      stage = 'fetch';
      try {
        if (!eligible()) throw Error('IG_PROFILE_ENRICH_YIELDED');
        fetchStartedAt = this.now();
        result = await this.fetcher({ kind: 'profile-enrich', candidates, deadline, delayMs: this.delay,
          structureErrors: state.structureErrors }, { signal, onChild: this.control.onChild, env: this.env });
      } catch (error) {
        if (breakerReason(error?.message)) {
          stage = 'state_save';
          const estimated = fetchStartedAt === null
            ? 0
            : Math.max(1, estimateInterruptedAttempts(this.now() - fetchStartedAt, this.delay, candidates.length));
          state.attemptedToday = Math.max(0, state.attemptedToday - (candidates.length - estimated));
          state.cooldownUntil = this.now() + this.cooldownMs;
          state.structureErrors = 0;
          await this.checkpoint(state);
          this.next = state.cooldownUntil;
          this.log('IG_PROFILE_ENRICHMENT', { enrichedToday: state.enrichedToday, attemptedInSession: 0,
            avgDelayMs: 0, tripReason: error.message });
          return;
        }
        if (signal.aborted || error?.message === 'IG_PROFILE_ENRICH_YIELDED') {
          const estimated = fetchStartedAt === null
            ? 0
            : estimateInterruptedAttempts(this.now() - fetchStartedAt, this.delay, candidates.length);
          const refund = candidates.length - estimated;
          if (refund > 0) {
            state.attemptedToday = Math.max(0, state.attemptedToday - refund);
            if (!this.control.signal.aborted) {
              stage = 'state_save';
              try { await this.checkpoint(state); } catch { /* Best-effort refund after yielding to foreground work. */ }
            }
          }
          return;
        }
        throw error;
      } finally { clearInterval(poll); }

      stage = 'validate';
      validateEnrichmentResult(result, candidates);
      meta.attemptedInSession = result.attempted.length;
      state.attemptedToday -= candidates.length - result.attempted.length;
      for (const id of result.attempted) state.recent[id] = this.now();
      state.structureErrors = result.tripReason ? 0 : result.structureErrors;
      if (result.attempted.length) this.next = Math.max(this.next, this.now() + this.delay);
      if (result.tripReason) {
        state.cooldownUntil = this.now() + this.cooldownMs;
        this.next = state.cooldownUntil;
      }
      // Store the breaker before the profile write so a SQLite error cannot discard the cooldown.
      stage = 'state_save';
      await this.checkpoint(state);
      try {
        const profiles = Object.values(result.profiles);
        if (profiles.length) {
          meta.profileCount = profiles.length;
          stage = 'archive_write';
          const saved = await this.archive({ operation: 'profiles', root: this.root, platform: 'instagram',
            profiles: result.profiles }, this.control.signal);
          if (isCount(saved?.updated)) meta.updatedCount = saved.updated;
          if (saved?.updated !== profiles.length) throw Error('IG_PROFILE_ENRICH_ARCHIVE_INCOMPLETE');
          stage = 'state_save';
          state.enrichedToday += profiles.filter(profile => profile.is_private === false).length;
          await this.checkpoint(state);
        }
      } finally {
        this.log('IG_PROFILE_ENRICHMENT', { enrichedToday: state.enrichedToday,
          attemptedInSession: result.attempted.length, avgDelayMs: result.avgDelayMs, tripReason: result.tripReason });
      }
    } catch (error) {
      if (!this.control.signal.aborted) {
        this.next = Math.max(this.next, now + 5 * MINUTE_MS);
        this.log('IG_PROFILE_ENRICHMENT_FAILED', classifyEnrichmentFailure(stage, error, meta));
      }
    }
  }
}

function validateEnrichmentResult(result, candidates) {
  if (!Array.isArray(result?.attempted) || result.attempted.length > candidates.length ||
      !result.attempted.every((id, i) => id === candidates[i].id) ||
      !result.profiles || typeof result.profiles !== 'object' || Array.isArray(result.profiles) ||
      Object.keys(result.profiles).some(id => !result.attempted.includes(id)) ||
      !isCount(result.avgDelayMs) || !isCount(result.structureErrors) || result.structureErrors > STRUCTURE_FAILURES ||
      !(result.tripReason === null || breakerReason(result.tripReason))) {
    throw Error('IG_PROFILE_ENRICH_RESPONSE_INVALID');
  }
}
