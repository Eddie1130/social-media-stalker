"""Optional SQLite-backed local avatar archive across Instagram, X, and TikTok."""

from collections import OrderedDict
from contextlib import closing, suppress
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
from threading import BoundedSemaphore, Event, RLock, Thread
import time
from urllib.parse import urlsplit

from shared.relationship_archive import PLATFORMS, account_id, archive_path, columns
from shared.relationship_export import open_database
from .avatar_cache import HOSTS, MAX_BYTES, TYPES, allowed_url, download, image_type


HOUR = 3600
COMMIT_BATCH = 25
MAX_CONSECUTIVE_TRANSIENT_ERRORS = 5
SCHEMA = """
CREATE TABLE IF NOT EXISTS avatars (
    platform TEXT NOT NULL,
    account_id TEXT NOT NULL,
    suffix TEXT NOT NULL,
    data BLOB NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    source_key TEXT NOT NULL,
    fetched_at INTEGER NOT NULL,
    PRIMARY KEY (platform, account_id)
);
CREATE TABLE IF NOT EXISTS avatar_failures (
    platform TEXT NOT NULL,
    account_id TEXT NOT NULL,
    url_hash TEXT NOT NULL,
    failed_at INTEGER NOT NULL,
    permanent INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (platform, account_id)
);
CREATE INDEX IF NOT EXISTS idx_avatars_platform_size ON avatars(platform, size);
CREATE INDEX IF NOT EXISTS idx_avatars_platform_account_source ON avatars(platform, account_id, source_key);
"""


def bounded_int(raw, default, minimum, maximum):
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if minimum <= value <= maximum else default


def local_archive_enabled(env=None):
    source = os.environ if env is None else env
    return str(source.get("AVATAR_LOCAL_ARCHIVE_ENABLED", "0")).strip() == "1"


def url_identity(url):
    """Hash host+path without rotating signed query parameters for avatar change detection."""
    parsed = urlsplit(url)
    canonical = f"{(parsed.hostname or '').lower()}{parsed.path}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def url_digest(url):
    """Hash full URL so refreshed signed CDN links bypass prior expired-URL cooldowns."""
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]


def _check_safe_sqlite_path(db_path):
    parent = db_path.parent
    parent.mkdir(parents=True, exist_ok=True)
    for candidate in (parent, db_path, db_path.with_name(db_path.name + "-wal"), db_path.with_name(db_path.name + "-shm")):
        if candidate.is_symlink():
            raise OSError("AVATAR_ARCHIVE_SYMLINK_REJECTED")
    if not stat.S_ISDIR(parent.lstat().st_mode):
        raise OSError("AVATAR_ARCHIVE_DIRECTORY_INVALID")


def _open_archive_db(db_path):
    _check_safe_sqlite_path(db_path)
    conn = sqlite3.connect(str(db_path), timeout=5.0, check_same_thread=False)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        # Read-only containers have no scratch filesystem for SQLite temp sorts or index builds.
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.executescript(SCHEMA)
        conn.commit()
    except BaseException:
        conn.close()
        raise
    return conn


def _safe_relationship_db(downloads_root, platform):
    database = archive_path(downloads_root, platform)
    if any(path.is_symlink() for path in (downloads_root, database.parent, database,
                                          database.with_name(database.name + "-wal"),
                                          database.with_name(database.name + "-shm"))):
        return None
    return database if database.is_file() else None


def _priority_member_ids(rel_db):
    """Collect high-value member IDs (latest following + recent changes) from a read-only relationship DB."""
    priority = set()
    if columns(rel_db, "snapshots"):
        rows = rel_db.execute("""
            SELECT members FROM snapshots
            WHERE id IN (SELECT max(id) FROM snapshots WHERE kind='following' GROUP BY target_id)
        """)
        for (raw_members,) in rows:
            try:
                parsed = json.loads(raw_members)
            except (TypeError, ValueError):
                continue
            if isinstance(parsed, dict):
                priority.update(str(key) for key in parsed)
    if columns(rel_db, "changes"):
        for (member_id,) in rel_db.execute("SELECT DISTINCT account_id FROM changes ORDER BY snapshot_id DESC LIMIT 2000"):
            if isinstance(member_id, str) and member_id:
                priority.add(member_id)
    return priority


class AvatarSQLiteArchive:
    """Single-writer SQLite blob store for optional local avatar archiving across all three platforms."""

    def __init__(self, db_path, downloads_root, *, env=None, sync_interval=None, delay_ms=None,
                 batch_size=None, retry_hours=None, background=True, downloader=None):
        config = os.environ if env is None else env
        self.db_path = Path(db_path)
        self.downloads_root = Path(downloads_root)
        self.sync_interval = (sync_interval if sync_interval is not None else
                              bounded_int(config.get("AVATAR_LOCAL_ARCHIVE_SYNC_INTERVAL_SECONDS"), 600, 10, 86400))
        self.delay_ms = (delay_ms if delay_ms is not None else
                         bounded_int(config.get("AVATAR_LOCAL_ARCHIVE_DELAY_MS"), 500, 0, 60000))
        self.batch_size = (batch_size if batch_size is not None else
                           bounded_int(config.get("AVATAR_LOCAL_ARCHIVE_BATCH_SIZE"), 200, 1, 5000))
        self.retry_seconds = (retry_hours if retry_hours is not None else
                              bounded_int(config.get("AVATAR_LOCAL_ARCHIVE_RETRY_HOURS"), 24, 1, 720)) * HOUR
        self._download = download if downloader is None else downloader
        self.lock = RLock()
        self.gate = BoundedSemaphore(4)
        self.stop = Event()
        self.inflight = set()
        self.negative = OrderedDict()
        self.conn = _open_archive_db(self.db_path)
        self.summary = {"files": 0, "bytes": 0, "lastPruneAt": None, "mode": "sqlite",
                        "byPlatform": {platform: 0 for platform in PLATFORMS}}
        self._refresh_summary()
        self.thread = Thread(target=self._run, name="avatar-archive-sync", daemon=True) if background else None
        if self.thread:
            self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=2)
        with self.lock:
            if self.conn is not None:
                try:
                    self.conn.close()
                finally:
                    self.conn = None

    def health(self):
        # Read the atomically replaced summary snapshot without blocking /health on background SQLite I/O.
        summary = self.summary
        return {**summary, "byPlatform": dict(summary["byPlatform"])}

    def _refresh_summary(self, synced_at_ms=None):
        with self.lock:
            if self.conn is None:
                return
            by_platform = {platform: 0 for platform in PLATFORMS}
            total_files = 0
            total_bytes = 0
            for platform, count, size in self.conn.execute(
                "SELECT platform, COUNT(*), COALESCE(SUM(size), 0) FROM avatars GROUP BY platform"
            ):
                if platform in by_platform:
                    by_platform[platform] = int(count)
                total_files += int(count)
                total_bytes += int(size)
            last_sync = self.summary.get("lastPruneAt") if synced_at_ms is None else synced_at_ms
            self.summary = {"files": total_files, "bytes": total_bytes, "lastPruneAt": last_sync,
                            "mode": "sqlite", "byPlatform": by_platform}

    def _read_existing(self, platform, identifier):
        if self.conn is None:
            return None
        row = self.conn.execute(
            "SELECT data, suffix FROM avatars WHERE platform=? AND account_id=?",
            (platform, identifier),
        ).fetchone()
        if not row:
            return None
        data, suffix = bytes(row[0]), row[1]
        if suffix in TYPES and len(data) <= MAX_BYTES and image_type(data) == suffix:
            return data, suffix
        return None

    def _upsert_avatar(self, platform, identifier, data, suffix, source_url, now_s, *, commit=True):
        if self.conn is None:
            return
        digest = hashlib.sha256(data).hexdigest()
        source_key = url_identity(source_url) if isinstance(source_url, str) and source_url else ""
        self.conn.execute("""
            INSERT INTO avatars (platform, account_id, suffix, data, size, sha256, source_key, fetched_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform, account_id) DO UPDATE SET
                suffix=excluded.suffix, data=excluded.data, size=excluded.size,
                sha256=excluded.sha256, source_key=excluded.source_key, fetched_at=excluded.fetched_at
        """, (platform, identifier, suffix, sqlite3.Binary(data), len(data), digest, source_key, int(now_s)))
        self.conn.execute("DELETE FROM avatar_failures WHERE platform=? AND account_id=?", (platform, identifier))
        if commit:
            self.conn.commit()
            self._refresh_summary()

    def _record_failure(self, platform, identifier, source_url, permanent, now_s, *, commit=True):
        if self.conn is None or not isinstance(source_url, str) or not source_url:
            return
        self.conn.execute("""
            INSERT INTO avatar_failures (platform, account_id, url_hash, failed_at, permanent)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(platform, account_id) DO UPDATE SET
                url_hash=excluded.url_hash, failed_at=excluded.failed_at, permanent=excluded.permanent
        """, (platform, identifier, url_digest(source_url), int(now_s), 1 if permanent else 0))
        if commit:
            self.conn.commit()

    def _rollback(self):
        if self.conn is not None and self.conn.in_transaction:
            with suppress(sqlite3.Error):
                self.conn.rollback()

    def _flush_batch(self, batch):
        if not batch:
            return 0, 0, True
        flushed_saved = 0
        flushed_failed = 0
        with self.lock:
            if self.conn is None:
                return 0, 0, False
            try:
                for entry in batch:
                    if entry[0] == "ok":
                        _, platform, member_id, data, suffix, url, stamp = entry
                        self._upsert_avatar(platform, member_id, data, suffix, url, stamp, commit=False)
                        flushed_saved += 1
                    else:
                        _, platform, member_id, url, expired, stamp = entry
                        self._record_failure(platform, member_id, url, expired, stamp, commit=False)
                        flushed_failed += 1
                self.conn.commit()
                return flushed_saved, flushed_failed, True
            except sqlite3.Error:
                self._rollback()
                return 0, 0, False

    def get(self, platform, identifier, source, refresh):
        if platform not in HOSTS:
            raise ValueError("AVATAR_PLATFORM_INVALID")
        identifier = account_id(identifier)
        key = (platform, identifier)
        with self.lock:
            hit = self._read_existing(platform, identifier)
            if hit:
                return hit
            expiry = self.negative.get(key, 0)
            if expiry > time.monotonic() or key in self.inflight or not self.gate.acquire(blocking=False):
                return None
            self.negative.pop(key, None)
            self.inflight.add(key)
        try:
            url = source()
            result, expired = self._download(platform, url)
            used_url = url
            if expired:
                refreshed = refresh()
                if refreshed:
                    result, expired = self._download(platform, refreshed)
                    used_url = refreshed
            now_s = int(time.time())
            with self.lock:
                if result:
                    try:
                        self._upsert_avatar(platform, identifier, result[0], result[1], used_url, now_s)
                    except sqlite3.Error:
                        self._rollback()
                else:
                    try:
                        self._record_failure(platform, identifier, used_url, expired, now_s)
                    except sqlite3.Error:
                        self._rollback()
                    self.negative[key] = time.monotonic() + 60
                    if len(self.negative) > 4096:
                        self.negative.popitem(last=False)
            return result
        finally:
            with self.lock:
                self.inflight.discard(key)
                self.gate.release()

    def _collect_candidates(self, platform, limit, now_s):
        db_file = _safe_relationship_db(self.downloads_root, platform)
        if db_file is None or limit <= 0:
            return []
        with self.lock:
            if self.conn is None:
                return []
            stored = dict(self.conn.execute(
                "SELECT account_id, source_key FROM avatars WHERE platform=?",
                (platform,),
            ).fetchall())
            cutoff = int(now_s) - self.retry_seconds
            failed = dict(self.conn.execute(
                "SELECT account_id, url_hash FROM avatar_failures WHERE platform=? AND failed_at > ?",
                (platform, cutoff),
            ).fetchall())
        high = []
        normal = []
        try:
            with closing(open_database(db_file)) as rel_db:
                rel_db.execute("BEGIN")
                if not columns(rel_db, "member_profiles"):
                    return []
                priority = _priority_member_ids(rel_db)
                cursor = rel_db.execute("""
                    SELECT account_id, json_extract(data, '$.avatar')
                    FROM member_profiles
                    WHERE json_extract(data, '$.has_avatar') = 1
                      AND json_extract(data, '$.avatar') IS NOT NULL
                """)
                for raw_id, url in cursor:
                    if not isinstance(url, str) or not allowed_url(platform, url):
                        continue
                    try:
                        member_id = account_id(raw_id)
                    except ValueError:
                        continue
                    if stored.get(member_id) == url_identity(url):
                        continue
                    if failed.get(member_id) == url_digest(url):
                        continue
                    if member_id in priority:
                        if len(high) < limit:
                            high.append((member_id, url))
                            if len(high) >= limit:
                                break
                    elif len(normal) < limit:
                        normal.append((member_id, url))
        except (OSError, sqlite3.Error):
            return []
        return (high + normal)[:limit]

    def sync_once(self, now=None):
        """Incrementally archive missing/updated avatars across all three platforms."""
        now_s = time.time() if now is None else now
        per_platform = max(1, (self.batch_size + len(PLATFORMS) - 1) // len(PLATFORMS))
        remaining = self.batch_size
        saved = 0
        failed = 0
        for index, platform in enumerate(PLATFORMS):
            if self.stop.is_set() or remaining <= 0:
                break
            platforms_left = len(PLATFORMS) - index
            budget = min(remaining, max(per_platform, (remaining + platforms_left - 1) // platforms_left))
            candidates = self._collect_candidates(platform, budget, now_s)
            transient_streak = 0
            pending_batch = []
            for member_id, url in candidates:
                if self.stop.is_set() or remaining <= 0:
                    break
                remaining -= 1
                result, expired = self._download(platform, url)
                stamp = int(time.time() if now is None else now_s)
                if result:
                    pending_batch.append(("ok", platform, member_id, result[0], result[1], url, stamp))
                    transient_streak = 0
                else:
                    pending_batch.append(("fail", platform, member_id, url, expired, stamp))
                    transient_streak = 0 if expired else transient_streak + 1
                if len(pending_batch) >= COMMIT_BATCH:
                    batch_saved, batch_failed, ok = self._flush_batch(pending_batch)
                    pending_batch.clear()
                    saved += batch_saved
                    failed += batch_failed
                    if not ok:
                        break
                if transient_streak >= MAX_CONSECUTIVE_TRANSIENT_ERRORS:
                    break
                if self.delay_ms > 0 and not self.stop.is_set() and remaining > 0:
                    self.stop.wait(self.delay_ms / 1000.0)
            if pending_batch:
                batch_saved, batch_failed, _ = self._flush_batch(pending_batch)
                pending_batch.clear()
                saved += batch_saved
                failed += batch_failed
        self._refresh_summary(int((time.time() if now is None else now_s) * 1000))
        return {"saved": saved, "failed": failed}

    def _run(self):
        # Short initial delay so HTTP server healthcheck becomes ready immediately.
        if self.stop.wait(5):
            return
        while not self.stop.is_set():
            try:
                self.sync_once()
            except (OSError, sqlite3.Error):
                pass
            if not self.stop.is_set():
                self.stop.wait(self.sync_interval)
