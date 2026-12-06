"""Read-only views of selected relationship snapshots."""

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from export_service.snapshot import valid_name
from shared.relationship_archive import (
    KINDS, PLATFORMS, PROFILE_COUNTS, PROFILE_FLAGS, account_id, archive_path, columns, json_text,
)
from shared.relationship_export import (
    find_target, open_database, read_avatar, read_profiles, read_relationships, read_snapshots, render_csv,
)
from .avatar_cache import AvatarCache, TYPES
from .avatar_store import AvatarSQLiteArchive, local_archive_enabled
from .profile_lookup import CARD_FIELDS, MAX_BATCH, ProfileLookup, merge_details


TABS = ("all", "followers", "following", "mutual")
ACTIONS = ("added", "removed", "renamed")
SORTS = {"name": "casefold(member_name)",
         "followers": "json_extract(profile, '$.followers')",
         "posts": "json_extract(profile, '$.posts')",
         "created": "julianday(json_extract(profile, '$.created_at'))"}
ROOTS = {"instagram": ("ig", "https://www.instagram.com/"), "x": ("x", "https://x.com/"),
         "tiktok": ("tt", "https://www.tiktok.com/@")}

# Compute the selected union against each direction's independent snapshot.
MEMBER_CTE = """
WITH sides AS (
    SELECT key AS member_id, value AS follower_name, NULL AS following_name, 1 AS is_follower, 0 AS is_following
    FROM json_each(?)
    UNION ALL
    SELECT key, NULL, value, 0, 1 FROM json_each(?)
), combined AS (
    SELECT member_id, max(follower_name) AS follower_name, max(following_name) AS following_name,
           max(is_follower) AS is_follower, max(is_following) AS is_following
    FROM sides GROUP BY member_id
)
"""


def response(body, status=200):
    return status, {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"}, (
        json_text(body).encode("utf-8")
    )


def arg(query, key, default="", *, choices=None, maximum=200):
    values = query.get(key, [default])
    if len(values) != 1 or len(values[0]) > maximum or (choices is not None and values[0] not in choices):
        raise ValueError("RELATIONSHIP_INVALID_QUERY")
    return values[0]


def integer_arg(query, key, default, minimum, maximum):
    value = arg(query, key, str(default), maximum=10)
    if not value.isascii() or not value.isdecimal() or not minimum <= int(value) <= maximum:
        raise ValueError("RELATIONSHIP_INVALID_QUERY")
    return int(value)


def avatar_path(platform, identifier):
    return f"/api/avatar/{platform}/{account_id(identifier)}"


def member_data(platform, identifier, username, profile, relationship=None):
    platform_code, root = ROOTS[platform]
    handle = username or profile.get("username")
    # Explicit projection keeps signed avatar URLs and diagnostic payloads off the wire.
    return {
        "id": identifier,
        "username": handle,
        "display_name": profile.get("name"),
        "bio": profile.get("bio"),
        **{key: profile.get(key) for key in (*PROFILE_COUNTS, *PROFILE_FLAGS, "created_at")},
        "avatarProxyUrl": avatar_path(platform, identifier),
        "profileUrl": root + handle if isinstance(handle, str) and valid_name(platform_code, handle.lower()) else None,
        **({"relationship": relationship} if relationship else {}),
    }


def coverage(db, snapshots):
    result = {}
    has_details = bool(columns(db, "snapshot_diagnostics"))
    for direction, snapshot in snapshots.items():
        summary = {key: value for key, value in snapshot.items() if key not in {"members", "latest_observation"}}
        if observation := snapshot.get("latest_observation"):
            summary["latest_observation"] = dict(observation)
            if has_details:
                row = db.execute("SELECT json_extract(details,'$.reason') FROM snapshot_diagnostics WHERE snapshot_id=?",
                                 (observation["id"],)).fetchone()
                reason = row[0] if row else None
                if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason):
                    summary["latest_observation"]["reason"] = reason
        result[direction] = summary
    return result


class RelationshipsAPI:
    def __init__(self, downloads_root, cache_root, watch_root="/watch", *, env=None):
        self.downloads = Path(downloads_root)
        self.lookup = ProfileLookup(watch_root)
        if local_archive_enabled(env):
            self.avatars = AvatarSQLiteArchive(Path(cache_root) / "avatars.sqlite3", self.downloads, env=env)
        else:
            self.avatars = AvatarCache(Path(cache_root) / "avatars")

    def close(self):
        self.avatars.close()

    def health(self):
        return self.avatars.health()

    def database(self, platform):
        database = archive_path(self.downloads, platform)
        # Use the canonical SQLite path to preserve WAL support. Reject links at every mounted archive component.
        if any(path.is_symlink() for path in (self.downloads, database.parent, database,
                                              database.with_name(database.name + "-wal"),
                                              database.with_name(database.name + "-shm"))):
            raise OSError("RELATIONSHIP_DATABASE_UNAVAILABLE")
        return database

    @contextmanager
    def open(self, platform):
        database = self.database(platform)
        if not database.is_file():
            yield None
            return
        with closing(open_database(database)) as db:
            db.execute("BEGIN")
            yield db if columns(db, "snapshots") else None

    def targets(self, platform):
        targets = []
        with self.open(platform) as db:
            if db is not None:
                rows = db.execute("""
                    SELECT target_id AS id, username FROM snapshots WHERE id IN
                    (SELECT max(id) FROM snapshots GROUP BY target_id) ORDER BY username COLLATE NOCASE, target_id
                """)
                for row in rows:
                    target = dict(row)
                    target["snapshots"] = coverage(db, read_snapshots(db, target["id"]))
                    targets.append(target)
        return response({"targets": targets, "liveProfiles": self.lookup.available(platform)})

    def members(self, platform, db, target, snapshots, query):
        tab = arg(query, "tab", "all", choices=TABS)
        sort = arg(query, "sort", "name", choices=SORTS)
        order = arg(query, "order", "asc", choices=("asc", "desc"))
        keyword = arg(query, "q", "").strip().casefold()
        offset = integer_arg(query, "offset", 0, 0, 2**31 - 1)
        limit = integer_arg(query, "limit", 60, 1, 200)
        members = [snapshots.get(direction, {}).get("members", {}) for direction in KINDS]
        counts = dict(zip(TABS, (len(members[0].keys() | members[1].keys()), len(members[0]),
                                 len(members[1]), len(members[0].keys() & members[1].keys()))))
        db.create_function("casefold", 1, lambda value: str(value).casefold() if value is not None else None,
                           deterministic=True)
        joins = "LEFT JOIN member_profiles ON account_id=member_id" if columns(db, "member_profiles") else ""
        profile = "member_profiles.data" if joins else "NULL"
        by_tab = dict(zip(TABS, ("1", "is_follower", "is_following", "(is_follower AND is_following)")))
        username = "coalesce(nullif(follower_name,''),nullif(following_name,''),json_extract(profile,'$.username'))"
        base = MEMBER_CTE + f"""
        , profiled AS (
            SELECT combined.*, {profile} AS profile FROM combined {joins} WHERE {by_tab[tab]}
        ), named AS (
            SELECT *, {username} AS username,
                   coalesce(nullif(json_extract(profile,'$.name'),''), {username}) AS member_name FROM profiled
        ), matches AS (
            SELECT * FROM named
            WHERE ?='' OR instr(casefold(username), ?) OR instr(casefold(member_name), ?)
                  OR instr(casefold(json_extract(profile,'$.bio')), ?)
        )
        """
        parameters = (*map(json_text, members), keyword, keyword, keyword, keyword)
        total = db.execute(base + " SELECT count(*) FROM matches", parameters).fetchone()[0] if keyword else counts[tab]
        page = db.execute(
            base + f""" SELECT *, {SORTS[sort]} AS sort_key FROM matches
            ORDER BY sort_key IS NULL, sort_key {order}, casefold(member_name), member_id LIMIT ? OFFSET ?""",
            (*parameters, limit, offset),
        )
        items = []
        sort_coverage = 0
        for row in page:
            sort_coverage += row["sort_key"] is not None
            relationship = ("mutual" if row["is_following"] and row["is_follower"]
                            else "follower" if row["is_follower"] else "following")
            items.append(member_data(platform, row["member_id"], row["username"],
                                     json.loads(row["profile"]) if row["profile"] else {}, relationship))
        return response({"target": target, "snapshots": coverage(db, snapshots), "counts": counts,
                         "sortCoverage": {"present": sort_coverage, "total": len(items)},
                         "items": items, "offset": offset, "limit": limit, "total": total,
                         "hasMore": offset + len(items) < total,
                         "liveProfiles": self.lookup.available(platform)})

    def changes(self, db, target, query):
        kind = arg(query, "kind", "all", choices=("all", *KINDS))
        action = arg(query, "action", "all", choices=("all", *ACTIONS))
        limit = integer_arg(query, "limit", 250, 1, 1000)
        change_columns = columns(db, "changes")
        summary = dict.fromkeys(ACTIONS, 0)
        changes = []
        if change_columns:
            confidence = "c.confidence" if "confidence" in change_columns else "'high'"
            selection = """FROM snapshots AS s JOIN changes AS c ON c.snapshot_id=s.id
                           WHERE s.target_id=? AND (?='all' OR s.kind=?)"""
            args = (target["id"], kind, kind)
            summary.update(dict(db.execute("SELECT action,count(*) " + selection + " GROUP BY action", args)))
            changes = [dict(row) for row in db.execute(f"""
                SELECT c.snapshot_id,s.observed_at,s.kind,c.account_id,c.action,c.username,
                       c.previous_username,{confidence} AS confidence
                {selection} AND (?='all' OR c.action=?)
                ORDER BY s.observed_at DESC,s.id DESC,c.account_id LIMIT ?
            """, (*args, action, action, limit))]
        return response({"target": target, "counts": summary, "total": sum(summary.values()), "changes": changes})

    def profiles(self, platform, db, snapshots, query):
        identifiers = list(dict.fromkeys(account_id(identifier) for identifier in (
            arg(query, "ids", maximum=MAX_BATCH * 31).split(",")
        )))
        if len(identifiers) > MAX_BATCH:
            raise ValueError("RELATIONSHIP_INVALID_QUERY")
        fields = frozenset(arg(query, "fields", ",".join(sorted(CARD_FIELDS))).split(","))
        if not fields <= CARD_FIELDS:
            raise ValueError("RELATIONSHIP_INVALID_QUERY")
        members = [snapshots.get(direction, {}).get("members", {}) for direction in KINDS]
        if any(all(identifier not in stream for stream in members) for identifier in identifiers):
            return response({"error": "RELATIONSHIP_MEMBER_NOT_FOUND"}, 404)
        archived = read_profiles(db, identifiers, include_avatars=True)
        accounts = [(identifier, members[0].get(identifier) or members[1].get(identifier),
                     archived.get(identifier, {})) for identifier in identifiers]
        # No socket transaction holds SQLite's read snapshot while waiting for an external service.
        db.rollback()
        profiles = {}
        for identifier, handle, profile in accounts:
            if any(profile.get(field) is None or profile[field] == "" for field in fields):
                profile = merge_details(profile, self.lookup.fetch(platform, identifier, handle))
            profiles[identifier] = member_data(platform, identifier, handle, profile)
        return response({"profiles": profiles})

    def export(self, platform, target, query):
        kind = arg(query, "kind", choices=KINDS)
        dataset = read_relationships(self.database(platform), target, include_avatars=False, changes_limit=0)
        if dataset is None or kind not in dataset["snapshots"]:
            return response({"error": "RELATIONSHIP_SNAPSHOT_NOT_FOUND"}, 404)
        username = dataset["target"]["username"]
        label = username if re.fullmatch(r"[A-Za-z0-9_.]{1,64}", username) else dataset["target"]["id"]
        for identifier, profile in dataset["profiles"].items():
            if profile.get("has_avatar"):
                profile["avatar"] = avatar_path(platform, identifier)
        return 200, {"Content-Type": "text/csv; charset=utf-8", "Cache-Control": "no-store",
                     "Content-Disposition": f'attachment; filename="{label}_{kind}.csv"'}, render_csv(dataset, kind)

    def avatar(self, platform, identifier):
        database = self.database(platform)
        identifier = account_id(identifier)

        def refresh():
            if self.lookup.available(platform):
                with self.open(platform) as db:
                    if db is None:
                        return None
                    handle = read_profiles(db, [identifier], include_avatars=False).get(identifier, {}).get("username")
                return self.lookup.fetch(platform, identifier, handle, refresh=True).get("avatar")
            return None

        hit = self.avatars.get(platform, identifier, lambda: read_avatar(database, identifier), refresh)
        if not hit:
            status, headers, body = response({"error": "AVATAR_UNAVAILABLE"}, 404)
            headers["Cache-Control"] = "private, max-age=30"
            return status, headers, body
        data, suffix = hit
        return 200, {"Content-Type": TYPES[suffix], "Cache-Control": "private, max-age=300",
                     "ETag": '"' + hashlib.sha256(data).hexdigest() + '"'}, data

    def dispatch(self, path, query):
        try:
            if path.startswith("/api/avatar/"):
                parts = path.removeprefix("/api/avatar/").split("/")
                if len(parts) != 2 or parts[0] not in PLATFORMS:
                    raise ValueError("RELATIONSHIP_INVALID_QUERY")
                return self.avatar(*parts)
            if path not in {"/api/relationships/targets", "/api/relationships/members",
                            "/api/relationships/changes", "/api/relationships/export.csv", "/api/profiles"}:
                return None
            platform = arg(query, "platform", choices=PLATFORMS)
            if path.endswith("/targets"):
                return self.targets(platform)
            identifier = arg(query, "target", maximum=100)
            if not identifier:
                raise ValueError("RELATIONSHIP_INVALID_QUERY")
            if path.endswith("/export.csv"):
                return self.export(platform, identifier, query)
            with self.open(platform) as db:
                target = find_target(db, identifier) if db is not None else None
                if target is None:
                    return response({"error": "RELATIONSHIP_TARGET_NOT_FOUND"}, 404)
                if path.endswith("/changes"):
                    return self.changes(db, target, query)
                snapshots = read_snapshots(db, target["id"])
                if path.endswith("/profiles"):
                    return self.profiles(platform, db, snapshots, query)
                return self.members(platform, db, target, snapshots, query)
        except (ValueError, TypeError):
            return response({"error": "RELATIONSHIP_INVALID_QUERY"}, 400)
        except (OSError, sqlite3.Error):
            return response({"error": "RELATIONSHIP_UNAVAILABLE"}, 503)
