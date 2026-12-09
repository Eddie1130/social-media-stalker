"""Read relationship snapshots and export Excel-compatible CSV files."""

import argparse
from contextlib import closing
import csv
import io
import json
from pathlib import Path
import re
import sqlite3

if __package__:
    from .relationship_archive import KINDS, account_id, archive_path, columns, json_text, valid_avatar
else:
    from relationship_archive import KINDS, account_id, archive_path, columns, json_text, valid_avatar


CSV_FIELDS = (
    ("id", None), ("username", "username"), ("display_name", "name"), ("bio", "bio"),
    ("profile_image_url", "avatar"), ("followers", "followers"), ("following", "following"),
    ("posts_count", "posts"), ("listed_count", "listed"), ("created_at", "created_at"),
    ("verified", "verified"), ("is_private", "is_private"), ("has_avatar", "has_avatar"),
    ("has_bio", "has_bio"), ("relationship", None),
)


def open_database(database):
    db = sqlite3.connect(Path(database).absolute().as_uri() + "?mode=ro", uri=True, timeout=15)
    try:
        db.execute("PRAGMA busy_timeout=15000")
        # Read-only containers have no scratch filesystem for transient query sorts.
        db.execute("PRAGMA temp_store=MEMORY")
        db.row_factory = sqlite3.Row
    except BaseException:
        db.close()
        raise
    return db


def list_targets(database):
    if not Path(database).is_file():
        return []
    with closing(open_database(database)) as db:
        if not columns(db, "snapshots"):
            return []
        return [dict(row) for row in db.execute("""
            SELECT target_id AS id, username FROM snapshots
            WHERE id IN (SELECT MAX(id) FROM snapshots GROUP BY target_id)
            ORDER BY username COLLATE NOCASE, target_id
        """)]


def find_target(db, target):
    target = str(target)
    row = db.execute("""
        SELECT target_id AS id, username FROM snapshots
        WHERE target_id=? ORDER BY id DESC LIMIT 1
    """, (target,)).fetchone()
    if row is None:
        row = db.execute("""
            SELECT target_id AS id, username FROM snapshots WHERE target_id=(
              SELECT target_id FROM snapshots WHERE username=? COLLATE NOCASE ORDER BY id DESC LIMIT 1
            ) ORDER BY id DESC LIMIT 1
        """, (target,)).fetchone()
    return dict(row) if row is not None else None


def snapshot_data(row):
    snapshot = dict(row)
    members = json.loads(snapshot["members"])
    snapshot["members"] = members
    snapshot["archived"] = len(members)
    if snapshot["coverage_ratio"] is None:
        expected = snapshot["expected"]
        snapshot["coverage_ratio"] = len(members) / expected if expected else (None if members else 1.0)
    return snapshot


def read_snapshots(db, target_id):
    snapshot_columns = columns(db, "snapshots")
    if not snapshot_columns:
        return {}
    grade = "completeness" if "completeness" in snapshot_columns else "CASE WHEN complete=1 THEN 'exact' ELSE 'partial' END"
    ratio = "coverage_ratio" if "coverage_ratio" in snapshot_columns else "NULL"
    select = f"SELECT id, observed_at, expected, members, {grade} AS completeness, {ratio} AS coverage_ratio FROM snapshots"
    snapshots = {}
    for kind in KINDS:
        latest = db.execute(f"""
            {select} WHERE target_id=? AND kind=? ORDER BY id DESC LIMIT 1
        """, (target_id, kind)).fetchone()
        if latest is None:
            continue
        selected = snapshot_data(latest)
        if selected["completeness"] == "partial":
            baseline = db.execute(f"""
                {select} WHERE target_id=? AND kind=? AND complete=1 AND id > COALESCE((
                  SELECT MAX(id) FROM snapshots WHERE target_id=? AND kind=? AND {grade}='privacy_restricted'
                ),0) ORDER BY id DESC LIMIT 1
            """, (target_id, kind, target_id, kind)).fetchone()
            if baseline is not None:
                latest_observation = {key: value for key, value in selected.items() if key != "members"}
                selected = snapshot_data(baseline)
                selected["latest_observation"] = latest_observation
        snapshots[kind] = selected
    return snapshots


def read_avatar(database, member_id):
    member_id = account_id(member_id)
    if not Path(database).is_file():
        return None
    with closing(open_database(database)) as db:
        if not columns(db, "member_profiles"):
            return None
        row = db.execute("SELECT json_extract(data,'$.avatar') FROM member_profiles WHERE account_id=?",
                         (member_id,)).fetchone()
        return row[0] if row is not None and valid_avatar(row[0]) else None


def read_profiles(db, ids, include_avatars):
    if not ids or not columns(db, "member_profiles"):
        return {}
    rows = db.execute("""
        SELECT account_id, data FROM json_each(?) AS members
        JOIN member_profiles ON account_id=members.value
    """, (json_text(sorted(ids)),))
    profiles = {}
    for row in rows:
        profile = json.loads(row["data"])
        if not include_avatars or not valid_avatar(profile.get("avatar")):
            profile.pop("avatar", None)
        profiles[row["account_id"]] = profile
    return profiles


def read_changes(db, target_id, limit):
    change_columns = columns(db, "changes")
    if not change_columns or not limit:
        return []
    confidence = "c.confidence" if "confidence" in change_columns else "'high'"
    return [dict(row) for row in db.execute(f"""
        SELECT c.snapshot_id,s.observed_at,s.kind,c.account_id,c.action,c.username,c.previous_username,
               {confidence} AS confidence
        FROM snapshots AS s JOIN changes AS c ON c.snapshot_id=s.id
        WHERE s.target_id=? ORDER BY c.snapshot_id DESC,c.account_id LIMIT ?
    """, (target_id, limit))]


def read_change_summary(db, target_id, kind):
    summary = dict.fromkeys(("added", "removed", "renamed"), 0)
    if columns(db, "changes"):
        summary.update(dict(db.execute("""
            SELECT action,COUNT(*) FROM snapshots JOIN changes ON snapshot_id=id
            WHERE target_id=? AND kind=? GROUP BY action
        """, (target_id, kind))))
    return summary


def read_relationships(database, target, *, include_avatars=False, changes_limit=250):
    if not Path(database).is_file():
        return None
    if type(changes_limit) is not int or not 0 <= changes_limit <= 1000:
        raise ValueError("RELATIONSHIP_INVALID_CHANGES_LIMIT")
    with closing(open_database(database)) as db:
        db.execute("BEGIN")
        if not columns(db, "snapshots"):
            return None
        target = find_target(db, target)
        if target is None:
            return None
        target_id = target["id"]
        snapshots = read_snapshots(db, target_id)
        member_ids = set()
        for kind, snapshot in snapshots.items():
            snapshot["changes_summary"] = read_change_summary(db, target_id, kind)
            member_ids.update(snapshot["members"])
        return {"target": target, "snapshots": snapshots,
                "profiles": read_profiles(db, member_ids, include_avatars),
                "changes": read_changes(db, target_id, changes_limit)}


def enrichment_candidates(root, platform, names, fresh_after, limit, excluded_ids=()):
    if type(limit) is not int or not 0 <= limit <= 1000 or type(fresh_after) is not int:
        raise ValueError("RELATIONSHIP_INVALID_ENRICHMENT_QUERY")
    database = archive_path(root, platform)
    if not Path(database).is_file() or not limit or not names:
        return []
    with closing(open_database(database)) as db:
        db.execute("BEGIN")
        if not columns(db, "member_profiles"):
            return []
        priority = {}
        for name in names:
            target = find_target(db, name)
            if target is None or target["username"].casefold() != name.casefold():
                continue
            snapshots = read_snapshots(db, target["id"])
            followers = snapshots.get("followers", {}).get("members", {}).keys()
            following = snapshots.get("following", {}).get("members", {}).keys()
            for level, group in enumerate((followers & following, following - followers, followers - following)):
                for key in group:
                    priority[key] = min(level, priority.get(key, level))
        for key in excluded_ids:
            priority.pop(account_id(key), None)
        return [{"id": row[0], "username": row[1], "is_private": False} for row in db.execute("""
            SELECT account_id, json_extract(data,'$.username') FROM json_each(?) AS candidates
            JOIN member_profiles ON account_id=candidates.key
            WHERE json_type(data,'$.is_private')='false' AND json_type(data,'$.username')='text'
              AND COALESCE(json_extract(data,'$.detail_updated_at'), -1) < ?
            ORDER BY candidates.value,account_id LIMIT ?
        """, (json_text(priority), fresh_after, limit))]


def csv_cell(value):
    # Keep remote profile text inert when a spreadsheet opens the export.
    if isinstance(value, str) and (value.startswith(("\t", "\n", "\r"))
                                   or value.lstrip()[:1] in {"=", "+", "-", "@"}):
        return "'" + value
    return value


def render_csv(dataset, kind):
    if kind not in KINDS:
        raise ValueError("RELATIONSHIP_INVALID_STREAM")
    snapshots = dataset["snapshots"]
    members = snapshots.get(kind, {}).get("members", {})
    other_kind = "following" if kind == "followers" else "followers"
    other_members = snapshots.get(other_kind, {}).get("members", {})
    file = io.StringIO(newline="")
    writer = csv.writer(file)
    writer.writerow([label for label, _ in CSV_FIELDS])
    for member_id, username in sorted(members.items(), key=lambda member: ((member[1] or "").casefold(), member[0])):
        values = dict(dataset["profiles"].get(member_id, {}))
        if username:
            values["username"] = username
        relationship = "mutual" if member_id in other_members else ("follower" if kind == "followers" else "following")
        writer.writerow([member_id, *(csv_cell(values.get(field)) for _, field in CSV_FIELDS[1:-1]), relationship])
    return file.getvalue().encode("utf-8-sig")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("target", help="target account ID or username")
    parser.add_argument("--output", type=Path, required=True, help="destination directory")
    args = parser.parse_args()
    dataset = read_relationships(args.database, args.target, include_avatars=True, changes_limit=0)
    if dataset is None:
        parser.error("relationship target not found")
    username = dataset["target"]["username"]
    if not re.fullmatch(r"[a-zA-Z0-9_.]{1,64}", username):
        parser.error("relationship target has an invalid username")
    args.output.mkdir(parents=True, exist_ok=True)
    for kind in KINDS:
        (args.output / f"{username}_{kind}.csv").write_bytes(render_csv(dataset, kind))
    summary = {
        kind: {key: value for key, value in snapshot.items() if key != "members"}
        for kind, snapshot in dataset["snapshots"].items()
    }
    (args.output / f"{username}_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                                                           encoding="utf-8")


if __name__ == "__main__":
    main()
