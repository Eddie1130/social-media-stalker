"""Store relationship observations and their changes in one SQLite transaction."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

KINDS = ("followers", "following")
DAY = 86400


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


def save(root, platform, name, kind, target, expected, rows, complete, diagnostics=None):
    if platform not in ("instagram", "x", "tiktok") or kind not in KINDS:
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
    complete = complete is True and expected == len(rows)
    directory = Path(root) / "relationships"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    file = directory / (platform + ".sqlite3")
    fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(file, timeout=10)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY, target_id TEXT NOT NULL, username TEXT NOT NULL,
                kind TEXT NOT NULL, observed_at INTEGER NOT NULL, expected INTEGER NOT NULL,
                complete INTEGER NOT NULL, members TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS snapshot_lookup
                ON snapshots(target_id, kind, complete, id);
            CREATE TABLE IF NOT EXISTS snapshot_diagnostics (
                snapshot_id INTEGER PRIMARY KEY REFERENCES snapshots(id), details TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS changes (
                snapshot_id INTEGER NOT NULL REFERENCES snapshots(id), account_id TEXT NOT NULL,
                action TEXT NOT NULL, username TEXT NOT NULL, previous_username TEXT,
                PRIMARY KEY(snapshot_id, account_id));
        """)
        with db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT members FROM snapshots WHERE target_id=? AND kind=? AND complete=1 ORDER BY id DESC LIMIT 1",
                (target, kind),
            ).fetchone()
            snapshot = db.execute(
                "INSERT INTO snapshots(target_id,username,kind,observed_at,expected,complete,members) VALUES(?,?,?,?,?,?,?)",
                (target, name, kind, int(time.time()), expected, complete,
                 json.dumps(rows, ensure_ascii=False, separators=(",", ":"))),
            ).lastrowid
            if diagnostics is not None:
                db.execute("INSERT INTO snapshot_diagnostics VALUES(?,?)",
                           (snapshot, json.dumps(diagnostics, separators=(",", ":"))))
            if complete and previous:
                old = json.loads(previous[0])
                changes = [(key, "added", rows[key] or "", None) for key in rows.keys() - old.keys()]
                changes += [(key, "removed", old[key] or "", old[key]) for key in old.keys() - rows.keys()]
                changes += [(key, "renamed", rows[key], old[key]) for key in rows.keys() & old.keys()
                            if rows[key] and old[key] and rows[key] != old[key]]
                db.executemany("INSERT INTO changes VALUES(?,?,?,?,?)",
                               ((snapshot, *change) for change in changes))
    return complete


if __name__ == "__main__":
    try:
        print(json.dumps({"complete": save(**json.load(sys.stdin))}))
    except Exception:
        print("RELATIONSHIP_ARCHIVE_FAILED", file=sys.stderr)
        sys.exit(1)
