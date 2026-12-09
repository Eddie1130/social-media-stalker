"""Collect, classify and archive read-only TikTok relationship observations."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import random
import re
import sqlite3
import sys
import time
from urllib.parse import urlparse
from uuid import uuid4

for _candidate in (Path(__file__).resolve().parent.parent / "shared", Path("/app/shared")):
    if _candidate.is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))
if __package__:
    from .catalog_errors import classify_failure, safe_diagnostic
    from .catalog_provider import ProviderError, media_url, official_counts, profile_stat_count
    from .catalog_relationship_trace import is_relationship_trace
else:
    from catalog_errors import classify_failure, safe_diagnostic
    from catalog_provider import ProviderError, media_url, official_counts, profile_stat_count
    from catalog_relationship_trace import is_relationship_trace
from relationship_archive import DAY, KINDS, account_id, archive_path, open_writer, save


PLATFORM_CAP = 10000
PRIVACY_RECHECK = 7 * DAY
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_PROFILE_BYTES = 16 * 1024 * 1024
TRANSIENT_RETRY = {"empty_response", "timeout", "session_bootstrap_failed", "network_error"}
TRANSIENT_ERROR_CODES = frozenset({
    "TIKTOK_ANON_SESSION_BOOTSTRAP_FAILED",
    "TIKTOK_EMPTY_RESPONSE",
    "TIKTOK_NETWORK_FAILED",
    "TIKTOK_BROWSER_TRANSPORT_FAILED",
    "TIKTOK_BROWSER_QUERY_TIMEOUT",
    "TIKTOK_PROVIDER_TIMEOUT",
})
TRANSIENT_BACKOFF_STEPS = (300, 900, 3600, 10800, 21600, 43200)
LARGE_PARTIAL_MIN_PAGES = 50
LARGE_PARTIAL_MIN_BACKOFF = 900
DEFAULT_MAX_DAILY_SCANS = 4
TIKTOK_NEAR_COMPLETE_RATIO = 0.95
DEFAULT_COOLDOWN_SECONDS = 180
CURSOR = re.compile(r"[0-9]{1,30}\Z")
PRIVATE_LIST = re.compile(
    r"(?:this (?:user|account)(?:'s|’s) )?(?:the |this )?(?P<kind>followers?|following) list "
    r"is (?:private|hidden|not public)(?: due to (?:the |this user's )?privacy settings)?[.!]?"
    r"|this (?:user|account) has (?:set|made) (?:their |the )?"
    r"(?P<owner_kind>followers?|following) list (?:to private|private)[.!]?",
    re.IGNORECASE,
)
LOGIN_REQUIRED = re.compile(
    r"(?:log in to tiktok|log in (?:or sign up )?to (?:continue|view (?:the |this )?(?:followers?|following) list))[.!]?",
    re.IGNORECASE,
)
CAPTCHA_REQUIRED = re.compile(
    r"(?:verify (?:to continue|you are human)|complete the puzzle|drag the slider)[.!]?",
    re.IGNORECASE,
)


def stats_for(data, key):
    for source in (data.get("statsV2"), data.get("stats")):
        if isinstance(source, dict) and (value := profile_stat_count(source.get(key))) is not None and value < 10**15:
            return value
    return None


def profile_fields(row, user):
    profile = {"detail_source": "list"}
    for key, alias, limit in (("name", "nickname", 200), ("bio", "signature", 2000)):
        value = user.get(alias)
        if isinstance(value, str) and value.strip():
            profile[key] = value.strip()[:limit]
    if isinstance(user.get("signature"), str):
        profile["has_bio"] = "bio" in profile
    for key, alias in (("verified", "verified"), ("is_private", "privateAccount")):
        value = user.get(alias)
        if isinstance(value, bool):
            profile[key] = value
    for key, alias in (("followers", "followerCount"), ("following", "followingCount"), ("posts", "videoCount")):
        count = stats_for(row, alias)
        if count is not None:
            profile[key] = count
    for key in ("avatarMedium", "avatarThumb", "avatarLarger"):
        try:
            avatar = media_url(user.get(key))
        except (ProviderError, ValueError):
            continue
        if len(avatar) <= 2000:
            profile.update(avatar=avatar, has_avatar="default_avatar" not in urlparse(avatar).path.lower())
            break
    else:
        if any(user.get(key) == "" for key in ("avatarMedium", "avatarThumb", "avatarLarger")):
            profile["has_avatar"] = False
    return profile


def is_unavailable_member(row):
    if not isinstance(row, dict):
        return False
    user = row.get("user", row)
    if not isinstance(user, dict):
        return False
    raw_id = user.get("id")
    if raw_id is None:
        raw_id = user.get("uid")
    username = user.get("uniqueId") or user.get("unique_id") or ""
    return str(raw_id) == "0" and isinstance(username, str) and not username.strip()


def relationship_member(row):
    if not isinstance(row, dict):
        return None
    user = row.get("user", row)
    if not isinstance(user, dict):
        return None
    try:
        uid = account_id(user.get("id") or user.get("uid"))
    except ValueError:
        return None
    username = user.get("uniqueId") or user.get("unique_id")
    if not isinstance(username, str) or not re.fullmatch(r"[\w.]{1,100}", username):
        return None
    return uid, {**profile_fields(row, user), "username": username}


def response_cursors(data, query=False):
    cursors = []
    for key, alias in (("minCursor", "min_cursor"), ("maxCursor", "max_cursor")):
        value = data.get(key)
        if value is None:
            value = data.get(alias)
        if value is None:
            value = ["0"] if query else "0"
        if query:
            if not isinstance(value, list) or len(value) != 1:
                return None
            value = value[0]
        value = str(value)
        if not query and key == "maxCursor" and value == "-1":
            value = "0"
        if not CURSOR.fullmatch(value):
            return None
        cursors.append(value)
    return tuple(cursors)


class RelationshipScan:
    def __init__(self, kind):
        self.kind = kind
        self.rows = {}
        self.profiles = {}
        self.profile_bytes = 0
        self.pages = self.raw_rows = self.duplicates = 0
        self.rejected_rows = 0
        self.unavailable_rows = 0
        self.status_code = None
        self.http_status = None
        self.response_bytes = None
        self.previous_cursors = ("0", "0")
        self.seen_cursors = set()
        self.seen_requested_cursors = set()
        self.retry_after = 0

    def dialog_reason(self, text, *, allow_privacy=True):
        if not isinstance(text, str):
            return None
        for line in text.splitlines():
            line = " ".join(line.split())
            if CAPTCHA_REQUIRED.fullmatch(line):
                return "captcha_required"
            if LOGIN_REQUIRED.fullmatch(line):
                return "login_required"
            private = PRIVATE_LIST.fullmatch(line) if allow_privacy else None
            if private:
                kind = (private["kind"] or private["owner_kind"]).lower()
                if (kind == "following") == (self.kind == "following"):
                    return "privacy_restricted"
        return None

    def add_response(self, query, response):
        self.pages += 1
        self.http_status = response.status
        self.response_bytes = None
        if response.status == 429:
            value = response.headers.get("retry-after", "60")
            self.retry_after = max(1, min(PRIVACY_RECHECK, profile_stat_count(value) or 60))
            return "rate_limited"
        if response.status == 401:
            return "login_required"
        if response.status not in (200, 403):
            return "http_rejected"
        try:
            body = response.body()
            self.response_bytes = len(body)
            trace = getattr(self, "trace", None)
            if is_relationship_trace(trace):
                trace.set_bytes(self.response_bytes)
            if not body.strip():
                return "empty_response"
            if self.response_bytes > MAX_RESPONSE_BYTES:
                return "response_budget"
            data = json.loads(body)
        except (ValueError, TypeError):
            return "invalid_response"
        if not isinstance(data, dict):
            return "invalid_response"
        status_val = data.get("statusCode")
        if status_val is None:
            status_val = data.get("status_code")
        status = str(status_val)
        if status == "10102":
            return "login_required"
        if status == "10222":
            self.status_code = 10222
            return "privacy_restricted"
        if status != "0" or response.status != 200:
            if re.fullmatch(r"[0-9]{1,6}", status):
                self.status_code = int(status)
            message = data.get("statusMsg") or data.get("status_msg") or data.get("statusMessage")
            return self.dialog_reason(message) or ("response_rejected" if response.status == 200 else "http_rejected")
        requested = response_cursors(query, query=True)
        if requested is None:
            return "cursor_mismatch"
        if requested in self.seen_requested_cursors:
            self.pages -= 1
            return "duplicate_request"
        if self.pages == 1 and requested != ("0", "0"):
            return "cursor_mismatch"
        if self.pages > 1 and not (set(requested) & (set(self.previous_cursors) - {"0"})):
            return "cursor_mismatch"
        self.seen_requested_cursors.add(requested)
        more = data.get("hasMore", data.get("has_more"))
        items = data.get("userList", data.get("user_list"))
        if type(more) not in (bool, int) or more not in (0, 1) or not isinstance(items, list):
            return "invalid_response"
        page = {}
        page_unavailable = 0
        self.raw_rows += len(items)
        for row in items:
            if is_unavailable_member(row):
                self.unavailable_rows += 1
                page_unavailable += 1
                continue
            entry = relationship_member(row)
            if entry is None:
                self.rejected_rows += 1
                continue
            uid, profile = entry
            if uid in self.rows or uid in page:
                self.duplicates += 1
            page[uid] = {**self.profiles.get(uid, {}), **page.get(uid, {}), **profile}
        for uid, profile in page.items():
            old = self.profiles.get(uid)
            size = self.profile_bytes + len(json.dumps((uid, profile)))
            if old is not None:
                size -= len(json.dumps((uid, old)))
            if size > MAX_PROFILE_BYTES:
                return "response_budget"
            self.profile_bytes = size
            self.rows[uid] = profile["username"]
            self.profiles[uid] = profile
        if items and not page and not page_unavailable:
            return "invalid_member"
        if not more:
            return "end_of_list"
        cursors = response_cursors(data)
        if not items or cursors is None or cursors == ("0", "0") or cursors in self.seen_cursors:
            return "cursor_stalled"
        self.seen_cursors.add(cursors)
        self.previous_cursors = cursors
        return None

    def result(self, target, expected, reason):
        if reason == "end_of_list" and self.rejected_rows:
            reason = "invalid_member"
        cap_floor = max(1, PLATFORM_CAP - min(500, PLATFORM_CAP // 20))
        if reason == "end_of_list" and self.raw_rows >= cap_floor and len(self.rows) < expected:
            reason = "platform_cap"
        if reason == "end_of_list" and expected > 0 and not self.rows:
            reason = "empty_list"
        status = {"end_of_list": "exhausted", "platform_cap": "capped",
                  "privacy_restricted": "privacy_restricted"}.get(reason, "partial")
        diagnostics = {"pages": self.pages, "rawRows": self.raw_rows,
                       "duplicates": self.duplicates, "reason": reason}
        if self.rejected_rows:
            diagnostics["rejectedRows"] = self.rejected_rows
        if self.unavailable_rows:
            diagnostics["unavailableRows"] = self.unavailable_rows
        if self.status_code is not None:
            diagnostics["platformStatusCode"] = self.status_code
        if self.http_status is not None:
            diagnostics["httpStatus"] = self.http_status
        if self.response_bytes is not None:
            diagnostics["responseBytes"] = self.response_bytes
        return {"userId": target, "expected": expected, "rows": self.rows, "profiles": self.profiles,
                "scanStatus": status, "observationId": uuid4().hex, "retryAfter": self.retry_after,
                "diagnostics": diagnostics}


def fetch_relationship_scan(transport, profile, user_info, kind):
    if kind not in KINDS:
        raise ValueError("TIKTOK_RELATIONSHIP_INVALID_REQUEST")
    counts = official_counts(user_info) or {}
    expected = counts.get(kind)
    if expected is None:
        raise ValueError("TIKTOK_RELATIONSHIP_COUNT_UNKNOWN")
    target = account_id(profile.get("id"))
    scan = RelationshipScan(kind)
    trace = getattr(transport, "relationship_trace", None)
    if is_relationship_trace(trace):
        scan.trace = trace
    reason = transport.relationship_dialog_scan(kind, profile["secUid"], scan)
    result = scan.result(target, expected, reason)
    if kind == "followers" and counts.get("extra", {}).get("approximateFollowers"):
        result["diagnostics"]["expectedApproximate"] = True
    if is_relationship_trace(trace):
        trace.mark("end")
        result["diagnostics"]["trace"] = trace.summary()
    return result


def restore_stream_state(root, keys, now, wall_now):
    path = archive_path(root, "tiktok")
    if not path.is_file():
        return {}, {}, {}
    due_map = {}
    attempts_map = {}
    recent_map = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15.0)) as db:
        db.execute("PRAGMA busy_timeout=15000")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "tiktok_scan_schedule" in tables:
            for name, kind, deadline, streak, stamps in db.execute(
                "SELECT username, kind, next_due_at, streak, recent FROM tiktok_scan_schedule"
            ):
                key = (name, kind)
                if key in keys:
                    due_map[key] = now + max(0, deadline - wall_now)
                    attempts_map[key] = streak
                    recent_map[key] = [now + stamp - wall_now for stamp in json.loads(stamps)
                                       if stamp > wall_now - DAY]
        if "snapshots" not in tables or keys <= due_map.keys():
            return due_map, attempts_map, recent_map
        rows = db.execute("""
            SELECT s.username, s.kind, s.observed_at, json_extract(d.details, '$.reason')
            FROM snapshots s
            LEFT JOIN snapshot_diagnostics d ON d.snapshot_id = s.id
            WHERE s.observed_at >= ?
            ORDER BY s.observed_at DESC, s.id DESC
        """, (int(wall_now - 2 * PRIVACY_RECHECK),)).fetchall()
    grouped = {}
    for name, kind, observed, reason in rows:
        key = (name, kind)
        if key in keys and key not in due_map:
            grouped.setdefault(key, []).append((int(observed), reason))
    for key, entries in grouped.items():
        latest_obs, latest_reason = entries[0]
        streak = 0
        for _, reason in entries:
            if reason not in TRANSIENT_RETRY:
                break
            streak += 1
        if latest_reason == "privacy_restricted":
            delay = PRIVACY_RECHECK
        elif streak:
            delay = TRANSIENT_BACKOFF_STEPS[min(len(TRANSIENT_BACKOFF_STEPS), streak) - 1]
        else:
            delay = DAY
        due_map[key] = now + max(0, latest_obs + delay - wall_now)
        attempts_map[key] = min(len(TRANSIENT_BACKOFF_STEPS), streak)
        recent_map[key] = [now + obs - wall_now for obs, _ in reversed(entries) if obs > wall_now - DAY]
    return due_map, attempts_map, recent_map


def store_stream_state(root, key, wall_offset, due, streak, recent):
    with closing(open_writer(archive_path(root, "tiktok"))) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS tiktok_scan_schedule (
                username TEXT NOT NULL, kind TEXT NOT NULL, next_due_at REAL NOT NULL,
                streak INTEGER NOT NULL, recent TEXT NOT NULL, PRIMARY KEY (username, kind)
            )
        """)
        db.execute("""
            INSERT INTO tiktok_scan_schedule VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(username, kind) DO UPDATE SET
                next_due_at=excluded.next_due_at, streak=excluded.streak, recent=excluded.recent
        """, (*key, due + wall_offset, streak, json.dumps([stamp + wall_offset for stamp in recent])))


class TikTokRelationships:
    def __init__(self, cooldown_seconds=0, *, max_daily_scans=0, jitter_ratio=0.0, background=False):
        self.streams = {}
        self.transient_attempts = {}
        self.recent_scans = {}
        self.cooldown_seconds = max(0, int(cooldown_seconds))
        self.max_daily_scans = max(0, int(max_daily_scans))
        self.jitter_ratio = max(0.0, min(0.5, float(jitter_ratio)))
        self.background = bool(background)
        self.cooldown_until = 0
        self.restore_retry_at = 0
        self._executor = None
        self._inflight = None

    def close(self, root=None, now=None, log=None):
        inflight = self._inflight
        executor = self._executor
        self._executor = None
        self._inflight = None
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
        if inflight is not None and root is not None:
            key, future, recent, attempt = inflight
            current = time.monotonic() if now is None else now
            wall_offset = time.time() - current
            emit = log or (lambda *_args, **_kwargs: None)
            try:
                result = future.result()
            except Exception as error:
                if str(error) == "TIKTOK_STOPPING":
                    self._handle_fetch_error(key, error, root, current, wall_offset, attempt, recent, emit)
            else:
                pending = self._build_pending(result, current, attempt)
                self._persist_pending(key, pending, root, current, wall_offset, recent, emit)

    def _handle_fetch_error(self, key, error, root, now, wall_offset, attempt, recent, log):
        name, kind = key
        if str(error) == "TIKTOK_STOPPING":
            restored = recent[:-1] if recent else []
            try:
                store_stream_state(root, key, wall_offset, now, attempt, restored)
            except (OSError, sqlite3.Error):
                log("TIKTOK_RELATIONSHIP_BACKOFF_WRITE_FAILED", name, kind)
            self.recent_scans[key] = restored
            if key in self.streams:
                self.streams[key] = (now, None)
            return False
        failure = classify_failure(error)
        diagnostic = getattr(error, "browser_diagnostic", None) or safe_diagnostic(error)
        log("TIKTOK_RELATIONSHIP_FETCH_FAILED", name, kind, reason=failure.safe_code,
            exception=diagnostic.get("exception"), networkError=diagnostic.get("networkError"),
            frames=diagnostic.get("frames", [])[-5:])
        retry_after = getattr(error, "retry_after", 0) or 0
        transient = (
            failure.safe_code in TRANSIENT_ERROR_CODES
            or failure.category in ("empty_response", "network", "transport", "storage_busy")
            or failure.retryable
        )
        if transient:
            delay = TRANSIENT_BACKOFF_STEPS[min(len(TRANSIENT_BACKOFF_STEPS) - 1, attempt)]
            if self.jitter_ratio > 0:
                delay += int(delay * random.uniform(0, self.jitter_ratio))
            streak = min(len(TRANSIENT_BACKOFF_STEPS), attempt + 1)
            next_due = now + max(delay, retry_after)
            self.transient_attempts[key] = streak
            try:
                store_stream_state(root, key, wall_offset, next_due, streak, recent)
            except (OSError, sqlite3.Error):
                log("TIKTOK_RELATIONSHIP_BACKOFF_WRITE_FAILED", name, kind)
        else:
            next_due = now + max(DAY, retry_after)
            if next_due > now + DAY:
                try:
                    store_stream_state(root, key, wall_offset, next_due, attempt, recent)
                except (OSError, sqlite3.Error):
                    log("TIKTOK_RELATIONSHIP_BACKOFF_WRITE_FAILED", name, kind)
        if self.max_daily_scans and len(recent) >= self.max_daily_scans:
            next_due = max(next_due, recent[-self.max_daily_scans] + DAY)
        if key in self.streams:
            self.streams[key] = (next_due, None)
        if self.cooldown_seconds > 0:
            self.cooldown_until = max(self.cooldown_until, now + min(60, self.cooldown_seconds))
        return True

    def _build_pending(self, result, now, attempt):
        delay = PRIVACY_RECHECK if result["scanStatus"] == "privacy_restricted" else DAY
        streak = 0
        diagnostics = result["diagnostics"]
        if diagnostics.get("reason") in TRANSIENT_RETRY:
            delay = TRANSIENT_BACKOFF_STEPS[min(len(TRANSIENT_BACKOFF_STEPS) - 1, attempt)]
            if diagnostics.get("pages", 0) >= LARGE_PARTIAL_MIN_PAGES:
                delay = max(delay, LARGE_PARTIAL_MIN_BACKOFF)
            streak = min(len(TRANSIENT_BACKOFF_STEPS), attempt + 1)
        if self.jitter_ratio > 0:
            delay += int(delay * random.uniform(0, self.jitter_ratio))
        return (result, now + max(delay, result["retryAfter"]), streak)

    def _persist_pending(self, key, pending, root, now, wall_offset, recent, log):
        name, kind = key
        result, next_due, streak = pending
        try:
            store_stream_state(root, key, wall_offset, next_due, streak, recent)
        except (OSError, sqlite3.Error):
            log("TIKTOK_RELATIONSHIP_BACKOFF_WRITE_FAILED", name, kind)
            if key in self.streams:
                self.streams[key] = (now + 60, pending)
            return True
        diagnostics = result["diagnostics"]
        try:
            complete = save(root, "tiktok", name, kind, result["userId"], result["expected"],
                            result["rows"], diagnostics=diagnostics, profiles=result["profiles"],
                            observation_id=result["observationId"], scan_status=result["scanStatus"],
                            near_complete_ratio=TIKTOK_NEAR_COMPLETE_RATIO,
                            near_complete_only=diagnostics.get("expectedApproximate", False))
        except (OSError, ValueError, sqlite3.Error):
            log("TIKTOK_RELATIONSHIP_ARCHIVE_FAILED", name, kind)
            if key in self.streams:
                self.streams[key] = (now + 60, pending)
            return True
        self.transient_attempts[key] = streak
        if self.max_daily_scans and len(recent) >= self.max_daily_scans:
            next_due = max(next_due, recent[-self.max_daily_scans] + DAY)
        if key in self.streams:
            self.streams[key] = (next_due, None)
        if self.cooldown_seconds > 0:
            pages = diagnostics.get("pages", 0)
            heavy = pages > 1 or diagnostics.get("reason") in (*TRANSIENT_RETRY, "rate_limited")
            extra_page_breather = min(300, pages * 3) if pages > 1 else 0
            breather = (
                max(self.cooldown_seconds + extra_page_breather, result["retryAfter"])
                if heavy
                else min(30, self.cooldown_seconds)
            )
            self.cooldown_until = max(self.cooldown_until, now + breather)
        log("TIKTOK_RELATIONSHIP_SNAPSHOT", name, kind, complete=complete,
            count=len(result["rows"]), expected=result["expected"], scanStatus=result["scanStatus"],
            **diagnostics)
        return True

    def tick(self, names, fetcher, root, now, log):
        keys = {(name, kind) for name in names for kind in KINDS}
        self.streams = {key: value for key, value in self.streams.items() if key in keys}
        self.transient_attempts = {key: count for key, count in self.transient_attempts.items() if key in keys}
        self.recent_scans = {key: stamps for key, stamps in self.recent_scans.items() if key in keys}
        new = keys - self.streams.keys()
        wall_offset = time.time() - now
        if new and now >= self.restore_retry_at:
            try:
                backoffs, restored_attempts, restored_recent = restore_stream_state(
                    root, new, now, now + wall_offset
                )
            except (OSError, sqlite3.Error, ValueError):
                log("TIKTOK_RELATIONSHIP_BACKOFF_READ_FAILED", None, None)
                self.restore_retry_at = now + 60
            else:
                for key in new:
                    due = backoffs.get(key, now)
                    recent = restored_recent.get(key, [])
                    if self.max_daily_scans and len(recent) >= self.max_daily_scans:
                        due = max(due, recent[-self.max_daily_scans] + DAY)
                    self.streams[key] = (due, None)
                self.transient_attempts.update(restored_attempts)
                self.recent_scans.update(restored_recent)
        if self._inflight is not None:
            key, future, recent, attempt = self._inflight
            if not future.done():
                return False
            self._inflight = None
            try:
                result = future.result()
            except Exception as error:
                return self._handle_fetch_error(key, error, root, now, wall_offset, attempt, recent, log)
            pending = self._build_pending(result, now, attempt)
            return self._persist_pending(key, pending, root, now, wall_offset, recent, log)
        if not self.streams:
            return False
        key, (due, pending) = min(self.streams.items(), key=lambda item: (item[1][0], item[0]))
        if due > now:
            return False
        if pending is None and now < self.cooldown_until:
            return False
        name, kind = key
        recent = [stamp for stamp in self.recent_scans.get(key, []) if stamp > now - DAY]
        attempt = self.transient_attempts.get(key, 0)
        if pending is None:
            if self.max_daily_scans and len(recent) >= self.max_daily_scans:
                self.streams[key] = (recent[-self.max_daily_scans] + DAY, None)
                return False
            recent.append(now)
            try:
                # Reserve before the request so a crash or failed archive write still counts.
                store_stream_state(root, key, wall_offset, now + DAY, attempt, recent)
            except (OSError, sqlite3.Error):
                log("TIKTOK_RELATIONSHIP_BACKOFF_WRITE_FAILED", name, kind)
                self.streams[key] = (now + 60, None)
                return False
            self.recent_scans[key] = recent
            if self.background:
                if self._executor is None:
                    self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tiktok-rel")
                self._inflight = (key, self._executor.submit(fetcher, name, kind), recent, attempt)
                return True
            try:
                result = fetcher(name, kind)
            except Exception as error:
                return self._handle_fetch_error(key, error, root, now, wall_offset, attempt, recent, log)
            pending = self._build_pending(result, now, attempt)

        return self._persist_pending(key, pending, root, now, wall_offset, recent, log)
