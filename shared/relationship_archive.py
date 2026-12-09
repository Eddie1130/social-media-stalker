"""Store relationship observations and their changes in one SQLite transaction."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.parse import urlsplit

KINDS = ("followers", "following")
PLATFORMS = ("instagram", "x", "tiktok")
DAY = 86400
SCAN_STATUSES = ("exhausted", "capped", "privacy_restricted", "partial")
PROFILE_STRINGS = {"username": 100, "name": 200, "bio": 2000, "avatar": 2000, "created_at": 64}
PROFILE_COUNTS = ("followers", "following", "posts", "listed")
PROFILE_FLAGS = ("verified", "is_private", "has_avatar", "has_bio")
SCHEMA_VERSION = 2
KNOWN_TABLES = frozenset({
    "snapshots",
    "snapshot_diagnostics",
    "changes",
    "member_profiles",
    "checkpoint_receipts",
    "pending_removals",
})
SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS snapshots (
        id INTEGER PRIMARY KEY, target_id TEXT NOT NULL, username TEXT NOT NULL,
        kind TEXT NOT NULL, observed_at INTEGER NOT NULL, expected INTEGER NOT NULL,
        complete INTEGER NOT NULL, members TEXT NOT NULL,
        completeness TEXT NOT NULL, coverage_ratio REAL)""",
    "CREATE INDEX IF NOT EXISTS snapshot_lookup ON snapshots(target_id, kind, complete, id)",
    "CREATE INDEX IF NOT EXISTS snapshot_latest ON snapshots(target_id, kind, id)",
    "CREATE INDEX IF NOT EXISTS snapshot_target ON snapshots(target_id, id)",
    "CREATE INDEX IF NOT EXISTS snapshot_username ON snapshots(username COLLATE NOCASE, id)",
    """CREATE TABLE IF NOT EXISTS snapshot_diagnostics (
        snapshot_id INTEGER PRIMARY KEY REFERENCES snapshots(id), details TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS changes (
        snapshot_id INTEGER NOT NULL REFERENCES snapshots(id), account_id TEXT NOT NULL,
        action TEXT NOT NULL, username TEXT NOT NULL, previous_username TEXT,
        confidence TEXT NOT NULL DEFAULT 'high',
        PRIMARY KEY(snapshot_id, account_id))""",
    "CREATE TABLE IF NOT EXISTS member_profiles (account_id TEXT PRIMARY KEY, data TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS checkpoint_receipts (
        observation_id TEXT PRIMARY KEY, snapshot_id INTEGER NOT NULL REFERENCES snapshots(id))""",
    """CREATE TABLE IF NOT EXISTS pending_removals (
        target_id TEXT NOT NULL, kind TEXT NOT NULL, account_id TEXT NOT NULL, username TEXT,
        PRIMARY KEY(target_id, kind, account_id))""",
)


def account_id(value):
    value = str(value)
    if not re.fullmatch(r"[1-9][0-9]{0,29}", value):
        raise ValueError("RELATIONSHIP_INVALID_ID")
    return value


class Scan:
    def __init__(self):
        self.target = None
        self.expected = None
        self.rows = {}
        self.seen = set()
        self.cursor = "0"

    def add(self, page):
        target = account_id(page["userId"])
        expected = page["expected"]
        if type(expected) is not int or expected < 0:
            raise ValueError("RELATIONSHIP_COUNT_UNKNOWN")
        if self.target is not None and self.target != target:
            raise ValueError("RELATIONSHIP_TARGET_CHANGED")
        members = {account_id(row["id"]): row["username"] for row in page["items"]}
        self.target, self.expected = target, expected
        self.rows.update(members)
        if page.get("limited"):
            return "partial"
        if page["hasMore"] is False:
            return "complete" if len(self.rows) == expected else "partial"
        cursor = page["cursor"]
        if not page["items"] or not cursor or cursor == self.cursor or cursor in self.seen:
            return "partial"
        self.seen.add(cursor)
        self.cursor = cursor
        return None


def archive_path(root, platform):
    if platform not in PLATFORMS:
        raise ValueError("RELATIONSHIP_INVALID_STREAM")
    return Path(root) / "relationships" / (platform + ".sqlite3")


def open_writer(file):
    file = Path(file)
    if file.parent.is_symlink() or file.is_symlink():
        raise ValueError("RELATIONSHIP_UNSAFE_PATH")
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if file.parent.is_symlink() or not file.parent.is_dir():
        raise ValueError("RELATIONSHIP_UNSAFE_PATH")
    fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    return sqlite3.connect(file, timeout=10)


def columns(db, table):
    if table not in KNOWN_TABLES:
        raise ValueError("RELATIONSHIP_INVALID_TABLE")
    return {column[1] for column in db.execute(f"PRAGMA table_info({table})")}


def begin_archive_write(db):
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("BEGIN IMMEDIATE")
    if db.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
        return
    for statement in SCHEMA_STATEMENTS:
        db.execute(statement)
    snapshot_columns = columns(db, "snapshots")
    if "completeness" not in snapshot_columns:
        db.execute("ALTER TABLE snapshots ADD COLUMN completeness TEXT NOT NULL DEFAULT 'partial'")
        db.execute("UPDATE snapshots SET completeness='exact' WHERE complete=1")
    if "coverage_ratio" not in snapshot_columns:
        db.execute("ALTER TABLE snapshots ADD COLUMN coverage_ratio REAL")
        db.execute("""
            UPDATE snapshots SET coverage_ratio = CASE
              WHEN expected > 0 THEN (SELECT COUNT(*) FROM json_each(members)) * 1.0 / expected
              WHEN NOT EXISTS (SELECT 1 FROM json_each(members)) THEN 1.0
              END
        """)
    if "confidence" not in columns(db, "changes"):
        db.execute("ALTER TABLE changes ADD COLUMN confidence TEXT NOT NULL DEFAULT 'high'")
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def valid_avatar(value):
    if (not isinstance(value, str) or not value or len(value) > PROFILE_STRINGS["avatar"]
            or any(char.isspace() for char in value)):
        return False
    try:
        url = urlsplit(value)
        return url.scheme == "https" and bool(url.hostname) and url.username is None and url.password is None
    except ValueError:
        return False


def normalize_profile(profile):
    if not isinstance(profile, dict):
        return {}
    normalized = {}
    for field, limit in PROFILE_STRINGS.items():
        value = profile.get(field)
        if isinstance(value, str) and value.strip() and len(value) <= limit:
            if field != "avatar" or valid_avatar(value):
                normalized[field] = value
    for field in (*PROFILE_COUNTS, "updated_at"):
        value = profile.get(field)
        if type(value) is int and 0 <= value < 10**15:
            normalized[field] = value
    for field in PROFILE_FLAGS:
        if type(profile.get(field)) is bool:
            normalized[field] = profile[field]
    if normalized.get("has_bio") is False:
        normalized["bio"] = None
    if normalized.get("has_avatar") is False:
        normalized["avatar"] = None
    if profile.get("detail_source") in ("list", "enrich", "viewer"):
        normalized["detail_source"] = profile["detail_source"]
    detail_updated_at = profile.get("detail_updated_at")
    if (type(detail_updated_at) is int and 0 <= detail_updated_at < 10**15
            and any(field in normalized for field in ("bio", "has_bio", *PROFILE_COUNTS))):
        normalized["detail_updated_at"] = detail_updated_at
    return normalized


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def observation_profiles(rows, profiles, observed_at):
    for key, username in rows.items():
        profile = normalize_profile(profiles.get(key))
        if username is not None:
            profile["username"] = username
        if profile:
            profile.setdefault("updated_at", observed_at)
            yield key, json_text(profile)


MERGED_PROFILE_SQL = """json_patch(
    json_patch(
        json_patch(
            member_profiles.data,
            CASE WHEN json_type(member_profiles.data,'$.detail_updated_at') IS NOT NULL
                      AND json_type(excluded.data,'$.detail_updated_at') IS NULL
                 THEN json_remove(excluded.data,'$.detail_source') ELSE excluded.data END
        ),
        CASE WHEN json_type(excluded.data,'$.has_bio')='false' THEN '{"bio":null}' ELSE '{}' END
    ),
    CASE WHEN json_type(excluded.data,'$.has_avatar')='false' THEN '{"avatar":null}' ELSE '{}' END
)"""


def merge_observation_profiles(db, profiles):
    db.executemany(f"""
        INSERT INTO member_profiles(account_id,data) VALUES(?,json_patch('{{}}',?))
        ON CONFLICT(account_id) DO UPDATE SET data={MERGED_PROFILE_SQL}
        WHERE json_remove({MERGED_PROFILE_SQL},'$.updated_at')
           != json_remove(member_profiles.data,'$.updated_at')
    """, profiles)


def update_profiles(root, platform, profiles):
    file = archive_path(root, platform)
    if not file.is_file():
        return {"updated": 0}
    patches = ((json_text(profile), account_id(key)) for key, value in profiles.items()
               if (profile := normalize_profile(value)))
    with closing(open_writer(file)) as db, db:
        begin_archive_write(db)
        cursor = db.executemany(
            "UPDATE member_profiles SET data=json_patch(data,?) WHERE account_id=? AND json_patch(data,?)!=data",
            ((patch, key, patch) for patch, key in patches),
        )
        return {"updated": cursor.rowcount}


def completeness_grade(expected, count, complete, status, had_errors, minimum_ratio, tolerance, near_complete_only):
    ratio = count / expected if expected else (None if count else 1.0)
    if status is None:
        return ("exact" if complete is True and count == expected else "partial"), ratio
    if status not in SCAN_STATUSES:
        raise ValueError("RELATIONSHIP_INVALID_SCAN_STATUS")
    if status != "exhausted":
        return status, ratio
    if had_errors:
        return "partial", ratio
    if count == expected:
        return ("near_complete" if near_complete_only else "exact"), ratio
    if not 0 < minimum_ratio <= 1 or type(tolerance) is not int or tolerance < 0:
        raise ValueError("RELATIONSHIP_INVALID_COVERAGE_POLICY")
    # A fixed shortage allowance only applies when at least 90% was observed.
    if (expected > 0 and count <= expected + tolerance
            and (ratio >= minimum_ratio or (ratio >= 0.9 and expected - count <= tolerance))):
        return "near_complete", ratio
    return "partial", ratio


def record_changes(db, snapshot, target, kind, grade, rows, previous):
    old_grade, old_members = previous
    old = json.loads(old_members)
    provisional = dict(db.execute("""
        SELECT account_id, username FROM pending_removals WHERE target_id=? AND kind=?
    """, (target, kind)))
    retained = provisional | old
    confidence = "high" if grade == old_grade == "exact" else "medium"
    changes = [(key, "added", rows[key] or "", None, confidence) for key in rows.keys() - retained.keys()]
    changes += [(key, "renamed", rows[key], retained[key], confidence)
                for key in rows.keys() & retained.keys()
                if rows[key] and retained[key] and rows[key] != retained[key]]
    # A near-complete scan only confirms absences that survived an earlier qualified scan.
    removals = retained if grade == "exact" else provisional
    changes += [(key, "removed", removals[key] or "", removals[key], confidence)
                for key in removals.keys() - rows.keys()]
    db.executemany("""
        INSERT INTO changes(snapshot_id,account_id,action,username,previous_username,confidence)
        VALUES(?,?,?,?,?,?)
    """, ((snapshot, *change) for change in changes))
    db.execute("DELETE FROM pending_removals WHERE target_id=? AND kind=?", (target, kind))
    if grade == "near_complete":
        db.executemany("INSERT INTO pending_removals VALUES(?,?,?,?)",
                       ((target, kind, key, old[key]) for key in old.keys() - rows.keys()))


def save(root, platform, name, kind, target, expected, rows, complete=False, diagnostics=None,
         *, profiles=None, observation_id=None, scan_status=None, had_errors=False,
         near_complete_ratio=0.98, near_complete_tolerance=10, near_complete_only=False):
    file = archive_path(root, platform)
    if kind not in KINDS:
        raise ValueError("RELATIONSHIP_INVALID_STREAM")
    target = account_id(target)
    if not re.fullmatch(r"[a-zA-Z0-9_.]{1,64}", name):
        raise ValueError("RELATIONSHIP_INVALID_TARGET")
    if type(expected) is not int or expected < 0:
        raise ValueError("RELATIONSHIP_COUNT_UNKNOWN")
    rows = {account_id(key): value for key, value in rows.items()}
    if any(value is not None and (not isinstance(value, str) or not value or len(value) > 100)
           for value in rows.values()):
        raise ValueError("RELATIONSHIP_INVALID_USERNAME")
    if observation_id is not None and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", observation_id):
        raise ValueError("RELATIONSHIP_INVALID_OBSERVATION_ID")
    profiles = {account_id(key): value for key, value in (profiles or {}).items()}
    grade, ratio = completeness_grade(expected, len(rows), complete, scan_status, had_errors,
                                      near_complete_ratio, near_complete_tolerance, near_complete_only)
    complete = grade in ("exact", "near_complete")
    observed_at = int(time.time())
    with closing(open_writer(file)) as db:
        with db:
            begin_archive_write(db)
            if observation_id is not None:
                receipt = db.execute("""
                    SELECT target_id,kind,complete FROM checkpoint_receipts
                    JOIN snapshots ON snapshots.id=checkpoint_receipts.snapshot_id
                    WHERE observation_id=?
                """, (observation_id,)).fetchone()
                if receipt is not None:
                    if receipt[:2] != (target, kind):
                        raise ValueError("RELATIONSHIP_OBSERVATION_CONFLICT")
                    return bool(receipt[2])
            previous = None
            if complete:
                previous = db.execute("""
                    SELECT completeness,members FROM snapshots
                    WHERE target_id=? AND kind=? AND complete=1 ORDER BY id DESC LIMIT 1
                """, (target, kind)).fetchone()
            snapshot = db.execute(
                """INSERT INTO snapshots(target_id,username,kind,observed_at,expected,complete,members,
                                          completeness,coverage_ratio) VALUES(?,?,?,?,?,?,?,?,?)""",
                (target, name, kind, observed_at, expected, complete, json_text(rows), grade, ratio),
            ).lastrowid
            if diagnostics is not None:
                db.execute("INSERT INTO snapshot_diagnostics VALUES(?,?)",
                           (snapshot, json_text(diagnostics)))
            merge_observation_profiles(db, observation_profiles(rows, profiles, observed_at))
            if previous is not None:
                record_changes(db, snapshot, target, kind, grade, rows, previous)
            if observation_id is not None:
                db.execute("INSERT INTO checkpoint_receipts VALUES(?,?)", (observation_id, snapshot))
    return complete


def main(payload):
    operation = payload.pop("operation", "save")
    if operation == "save":
        return {"complete": save(**payload)}
    if operation == "profiles":
        return update_profiles(**payload)
    if operation == "enrichment_candidates":
        if __package__:
            from .relationship_export import enrichment_candidates
        else:
            from relationship_export import enrichment_candidates
        return enrichment_candidates(**payload)
    raise ValueError("RELATIONSHIP_INVALID_OPERATION")


if __name__ == "__main__":
    try:
        print(json_text(main(json.load(sys.stdin))))
    except Exception:
        print("RELATIONSHIP_ARCHIVE_FAILED", file=sys.stderr)
        sys.exit(1)
