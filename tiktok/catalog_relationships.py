"""Collect one relationship page per scheduled turn using the catalog browser."""

import json
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import urlencode

for _candidate in (Path(__file__).resolve().parent.parent / "shared", Path("/app/shared")):
    if _candidate.is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))
if __package__:
    from .catalog_errors import safe_diagnostic
else:
    from catalog_errors import safe_diagnostic
from relationship_archive import DAY, KINDS, Scan, account_id, save


def fetch_relationship_page(read, profile, stats, kind, cursor):
    if kind not in KINDS or not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 30:
        raise ValueError("TIKTOK_RELATIONSHIP_INVALID_REQUEST")
    expected = stats.get("followerCount" if kind == "followers" else "followingCount")
    if isinstance(expected, str) and expected.isascii() and expected.isdecimal():
        expected = int(expected)
    uid = account_id(profile["id"])
    sec_uid = profile["secUid"]
    query = urlencode({"aid": 1988, "count": 30, "minCursor": cursor, "maxCursor": 0, "secUid": sec_uid,
                       "scene": 67 if kind == "followers" else 21})
    try:
        data = json.loads(read("https://www.tiktok.com/api/user/list/?" + query).text)
    except Exception as error:
        if str(error) != "TIKTOK_EMPTY_RESPONSE":
            raise
        return {"userId": uid, "expected": expected, "items": [], "cursor": "",
                "hasMore": False, "limited": True, "reason": "TIKTOK_EMPTY_RESPONSE"}
    code = data.get("statusCode", data.get("status_code"))
    if str(code) == "10102":
        raise ValueError("TIKTOK_RELATIONSHIP_LOGIN_REQUIRED")
    if code is not None and str(code) != "0":
        clean = str(code) if re.fullmatch(r"[0-9]{1,8}", str(code)) else "UNKNOWN"
        raise ValueError("TIKTOK_RELATIONSHIP_STATUS_" + clean)
    more = data.get("hasMore", data.get("has_more"))
    rows = data.get("userList", data.get("user_list"))
    if not isinstance(rows, list) or (code is None and not rows) or type(more) not in (bool, int) or more not in (0, 1):
        raise ValueError("TIKTOK_RELATIONSHIP_INVALID_RESPONSE")
    items = []
    for row in rows:
        user = row.get("user", row)
        uid_value = user.get("id") or user.get("uid")
        handle = user.get("uniqueId") or user.get("unique_id")
        if not uid_value or not isinstance(handle, str) or not handle:
            raise ValueError("TIKTOK_RELATIONSHIP_INVALID_USER")
        items.append({"id": account_id(uid_value), "username": handle})
    return {"userId": uid, "expected": expected, "items": items,
            "cursor": str(data.get("minCursor") or ""), "hasMore": bool(more)}


class TikTokRelationships:
    def __init__(self):
        self.streams = {}

    def tick(self, names, fetcher, root, now, log):
        keys = {(name, kind) for name in names for kind in KINDS}
        self.streams = {key: value for key, value in self.streams.items() if key in keys}
        for key in keys:
            self.streams.setdefault(key, (0, Scan()))
        if not keys:
            return
        (name, kind), (due, scan) = min(self.streams.items(), key=lambda item: (item[1][0], item[0]))
        if due > now:
            return
        retry = 0
        reason = None
        try:
            page = fetcher(name, kind, scan.cursor)
            status = scan.add(page)
            reason = page.get("reason")
        except Exception as error:
            status = "partial"
            retry = getattr(error, "retry_after", 0) or 0
            reason = str(error) if re.fullmatch(r"TIKTOK_[A-Z0-9_]{1,64}", str(error)) else "TIKTOK_RELATIONSHIP_INVALID_PAGE"
            diagnostic = getattr(error, "browser_diagnostic", None) or safe_diagnostic(error)
            log("TIKTOK_RELATIONSHIP_FETCH_FAILED", name, kind, reason=reason,
                exception=diagnostic.get("exception"), networkError=diagnostic.get("networkError"),
                frames=diagnostic.get("frames", [])[-5:])
        if status is None:
            self.streams[name, kind] = (now + 5, scan)
            return
        self.streams[name, kind] = (now + max(DAY, retry), Scan())
        if scan.target is not None:
            try:
                complete = save(root, "tiktok", name, kind, scan.target, scan.expected,
                                scan.rows, status == "complete")
                log("TIKTOK_RELATIONSHIP_SNAPSHOT", name, kind, complete=complete,
                    count=len(scan.rows), expected=scan.expected,
                    **({"reason": reason} if reason else {}))
            except (OSError, ValueError, sqlite3.Error):
                log("TIKTOK_RELATIONSHIP_ARCHIVE_FAILED", name, kind)
