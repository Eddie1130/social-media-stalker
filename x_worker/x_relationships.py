"""Archive X relationships using the existing twscrape account pool."""

import asyncio
from contextlib import aclosing, closing, redirect_stdout, redirect_stderr
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time

for _candidate in (Path(__file__).resolve().parent.parent / "shared", Path("/app/shared")):
    if _candidate.is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))
from relationship_archive import DAY, KINDS, account_id, save

MAX_EMPTY_TAIL_RESUMES = 3
POOL_EXHAUSTED = object()


def relationship_entries(node, entry_id=""):
    """Extract handles and explicitly unavailable IDs from X timeline rows."""
    if isinstance(node, list):
        for item in node:
            yield from relationship_entries(item, entry_id)
        return
    if not isinstance(node, dict):
        return
    entry_id = node.get("entryId", entry_id)
    if node.get("__typename", node.get("itemType")) != "TimelineUser":
        for item in node.values():
            yield from relationship_entries(item, entry_id)
        return
    result = (node.get("user_results") or {}).get("result") or {}
    uid = result.get("rest_id")
    name = (result.get("core") or {}).get("screen_name") or (result.get("legacy") or {}).get("screen_name")
    if uid and name:
        yield account_id(uid), name
    elif result.get("__typename") == "UserUnavailable" and isinstance(entry_id, str):
        match = re.fullmatch(r"user-([1-9][0-9]{0,29})", entry_id)
        if match:
            yield match[1], None


def bottom_cursor(node):
    if isinstance(node, dict):
        if node.get("cursorType") == "Bottom":
            value = node.get("value")
            if isinstance(value, str) and 0 < len(value) <= 8192:
                return value
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    return next((cursor for child in children if (cursor := bottom_cursor(child))), None)


def has_bottom_end(node):
    if isinstance(node, dict):
        if node.get("type") == "TimelineTerminateTimeline" and node.get("direction") == "Bottom":
            return True
        node = node.values()
    elif not isinstance(node, list):
        return False
    return any(has_bottom_end(child) for child in node)


def observed_api(api_class):
    class ObservedAPI(api_class):
        relationship_wire = None
        relationship_cursor = None

        def _gql_entries(self, response):
            # twscrape filters metadata-only pages before yielding them.
            entries = super()._gql_entries(response)
            wire = self.relationship_wire
            if wire is not None:
                data = response.get("data")
                wire["responses"] += 1
                self.relationship_cursor = self._get_cursor(response)
                wire["lastHasCursor"] = self.relationship_cursor is not None
                wire["lastHasData"] = bool(data)
                wire["lastHasErrors"] = bool(response.get("errors"))
                wire["emptyTail"] = 0 if entries else wire["emptyTail"] + 1
                wire["earlierExplicitEnd"] |= wire["explicitEnd"]
                wire["explicitEnd"] = has_bottom_end(data)
            return entries

        def _is_stalled(self, queue, entries, cursor, seen):
            stalled = super()._is_stalled(queue, entries, cursor, seen)
            if stalled and self.relationship_wire is not None:
                self.relationship_wire["repeatedCursor"] = True
            return stalled

    return ObservedAPI


def write_checkpoint(file, expected, cursor, rows, stats):
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=file.parent, delete=False) as stream:
            tmp = Path(stream.name)
            json.dump({"expected": expected, "cursor": cursor, "rows": rows, "stats": stats}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(file)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def resume_checkpoint(file):
    if file is None or not file.exists():
        return None, {}, {}
    data = json.loads(file.read_text())
    if time.time() - file.stat().st_mtime > 86400:
        file.unlink()
        return None, {}, {}
    return data["cursor"], data["rows"], data.get("stats", {})


def recent_finished_directions(root, uid):
    """A rate-limited direction must not cause a completed direction to run again."""
    file = Path(root) / "relationships" / "x.sqlite3"
    if not file.exists():
        return {}
    with closing(sqlite3.connect(file.absolute().as_uri() + "?mode=ro", uri=True, timeout=8)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='snapshot_diagnostics'").fetchone():
            return {}
        rows = db.execute("""
            SELECT s.kind, s.complete, d.details
            FROM snapshots s JOIN snapshot_diagnostics d ON d.snapshot_id=s.id
            WHERE s.target_id=? AND s.observed_at>?
              AND s.id IN (SELECT max(id) FROM snapshots WHERE target_id=? GROUP BY kind)
        """, (uid, int(time.time()) - DAY, uid)).fetchall()
    return {kind: bool(complete) for kind, complete, details in rows
            if json.loads(details).get("reason") in ("explicit_end", "end_of_list")}


async def collect(api, root, name, timeout=90, state=None):
    target = await asyncio.wait_for(api.user_by_login(name), timeout=60)
    if target is None or target.username.lower() != name.lower():
        raise ValueError("X_RELATIONSHIP_TARGET_UNAVAILABLE")
    uid = account_id(target.id)
    success = True
    deferred = False
    pool_exhausted = False
    finished_today = recent_finished_directions(root, uid) if state else {}
    for kind in KINDS:
        expected = target.followersCount if kind == "followers" else target.friendsCount
        file = Path(state) / "relationships" / f"{uid}-{kind}.json" if state else None
        cursor, rows, prior_stats = resume_checkpoint(file)
        if not cursor and kind in finished_today:
            success = success and finished_today[kind]
            continue
        diagnostics = {"pages": 0, "rawRows": len(rows), "startExpected": expected, **prior_stats}
        end_seen = False
        finished = False
        retry = False
        reason = "fetch_failed"
        wire = None
        try:
            if hasattr(api, "relationship_wire"):
                wire = {"responses": 0, "emptyTail": 0, "explicitEnd": False,
                        "earlierExplicitEnd": False, "repeatedCursor": False}
                api.relationship_wire = wire
            fetch = getattr(api, kind + "_raw")
            starts = {cursor}
            for attempt in range(MAX_EMPTY_TAIL_RESUMES + 1):
                pages = fetch(int(uid), kv={"cursor": cursor}) if cursor else fetch(int(uid))
                async with aclosing(pages):
                    while (page := await asyncio.wait_for(anext(pages, None), timeout=timeout)) is not None:
                        data = page.json().get("data")
                        members = list(relationship_entries(data))
                        diagnostics["pages"] += 1
                        diagnostics["rawRows"] += len(members)
                        for key, username in members:
                            if username is not None or key not in rows:
                                rows[key] = username
                        cursor = bottom_cursor(data)
                        end_seen = has_bottom_end(data)
                if (not wire or wire["emptyTail"] < 3 or wire["repeatedCursor"]
                        or wire["lastHasErrors"] or attempt == MAX_EMPTY_TAIL_RESUMES):
                    break
                next_cursor = api.relationship_cursor
                if not next_cursor or len(next_cursor) > 8192 or next_cursor == cursor or next_cursor in starts:
                    break
                # The library stops after three empty pages even when X advances the cursor.
                starts.add(next_cursor)
                cursor = next_cursor
                wire["emptyTailResumes"] = attempt + 1
            if wire and wire["responses"]:
                # X can emit an end instruction while the cursor still leads to more members.
                end_seen = wire["explicitEnd"] and not wire["lastHasCursor"]
            else:
                end_seen = end_seen and not cursor
            if wire is not None:
                api.relationship_wire = None
            refreshed = await asyncio.wait_for(api.user_by_login(name), timeout=60)
            if refreshed and str(refreshed.id) == uid:
                expected = refreshed.followersCount if kind == "followers" else refreshed.friendsCount
                has_more = bool(cursor or (wire and wire.get("lastHasCursor")))
                finished = end_seen or (diagnostics["pages"] > 0 and not has_more)
                # A real zero count and an empty iterator provide a valid zero observation.
                finished = finished or (expected == 0 and not rows and not has_more)
                reason = "explicit_end" if end_seen else "end_of_list" if finished else "cursor_unconfirmed"
                if reason == "cursor_unconfirmed" and wire and wire["responses"]:
                    if wire["repeatedCursor"]:
                        reason = "cursor_repeated"
                    elif wire["emptyTail"] >= 3 and wire["lastHasCursor"]:
                        reason = "empty_pages_with_cursor"
                    elif wire["emptyTail"] and not wire["lastHasCursor"]:
                        reason = "cursorless_filtered_response"
            else:
                reason = "profile_unconfirmed"
        except Exception as error:
            limited = type(error).__name__ == "NoAccountError"
            pool_exhausted = pool_exhausted or limited
            retry = limited or isinstance(error, TimeoutError)
            reason = "account_pool_unavailable" if limited else "timeout" if retry else "fetch_failed"
        finally:
            if wire is not None:
                api.relationship_wire = None
                api.relationship_cursor = None
        if file and retry and cursor:
            write_checkpoint(file, expected, cursor, rows, diagnostics)
        elif file:
            file.unlink(missing_ok=True)
        if rows or not retry:
            complete = save(root, "x", name, kind, uid, expected, rows, finished, {
                **diagnostics, "reason": reason, "duplicates": diagnostics["rawRows"] - len(rows),
                "unavailable": sum(value is None for value in rows.values()),
                **({"wire": wire} if wire and wire["responses"] else {}),
            })
            success = success and complete
        else:
            success = False
        deferred = deferred or retry
    if deferred and state:
        return POOL_EXHAUSTED if pool_exhausted else None
    return success


def main():
    name, root, accounts, state = sys.argv[1:]
    if not os.path.isfile(accounts):
        return 1
    os.environ.update(TWS_LOG_LEVEL="CRITICAL", TWS_TELEMETRY="0")
    with open(os.devnull, "w") as quiet, redirect_stdout(quiet), redirect_stderr(quiet):
        from twscrape import API
        try:
            api = observed_api(API)(accounts, raise_when_no_account=True, wait_timeout=30, wait_interval=5)
            result = asyncio.run(collect(api, root, name, state=state))
            if result is POOL_EXHAUSTED:
                return 4
            return 3 if result is None else 0 if result else 2
        except Exception as error:
            if type(error).__name__ == "NoAccountError":
                return 4
            return 3 if isinstance(error, TimeoutError) else 1


if __name__ == "__main__":
    sys.exit(main())
