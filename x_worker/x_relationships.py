"""Archive X relationships using the existing twscrape account pool."""

import argparse
import asyncio
from contextlib import aclosing, closing, redirect_stdout, redirect_stderr
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import random
import re
import sqlite3
import sys
import tempfile
import time
from uuid import uuid4

for _candidate in (Path(__file__).resolve().parent.parent / "shared", Path("/app/shared")):
    if _candidate.is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))
from relationship_archive import DAY, KINDS, account_id, normalize_profile, save

MAX_EMPTY_TAIL_RESUMES = 3
CHECKPOINT_TTL = 7 * DAY
CHECKPOINT_INTERVAL = 120
DEFAULT_FOLLOWING_INTERVAL = DAY
DEFAULT_FOLLOWERS_INTERVAL = 7 * DAY
POOL_EXHAUSTED = object()
DAILY_BUDGET_REACHED = object()
ACCOUNT_SUSPECTED_BANNED = object()


def _is_suspected_ban_error(error):
    return type(error).__name__ in ("AbortReqError", "XClIdParseError")


def _utc_day():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def load_daily_budget(directory, limit):
    today = _utc_day()
    if not directory or limit <= 0:
        return {"day": today, "pages": 0, "limit": max(0, int(limit))}
    budget_file = Path(directory) / "daily-budget.json"
    if budget_file.is_symlink():
        raise ValueError("X_UNSAFE_PATH")
    if budget_file.exists():
        try:
            data = json.loads(budget_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("day") == today and isinstance(data.get("pages"), int):
                return {"day": today, "pages": max(0, data["pages"]), "limit": int(limit)}
        except (OSError, ValueError):
            pass
    return {"day": today, "pages": 0, "limit": int(limit)}


def save_daily_budget(directory, budget):
    if not directory or not budget or budget.get("limit", 0) <= 0:
        return
    budget_file = Path(directory) / "daily-budget.json"
    write_checkpoint(budget_file, {"day": budget["day"], "pages": int(budget["pages"])})


def mapping(value):
    return value if isinstance(value, dict) else {}


def profile_created_at(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        try:
            created = datetime.fromisoformat(value)
        except ValueError:
            created = parsedate_to_datetime(value)
        return created.astimezone(timezone.utc).isoformat() if created.tzinfo else None
    except (ValueError, OverflowError):
        return None


def profile_fields(result, username):
    core = mapping(result.get("core"))
    legacy = mapping(result.get("legacy"))
    metrics = mapping(result.get("public_metrics"))
    rel_counts = mapping(result.get("relationship_counts"))
    tweet_counts = mapping(result.get("tweet_counts"))
    bio = mapping(result.get("profile_bio")).get("description")
    if not isinstance(bio, str):
        bio = legacy.get("description")
    avatar = mapping(result.get("avatar")).get("image_url") or legacy.get("profile_image_url_https")
    protected = mapping(result.get("privacy")).get("protected")
    if type(protected) is not bool:
        protected = legacy.get("protected")
    verification = (result.get("is_blue_verified"), mapping(result.get("verification")).get("verified"),
                    legacy.get("verified"))
    fields = {
        "username": username,
        "name": core.get("name") or legacy.get("name"),
        "bio": bio if isinstance(bio, str) and bio.strip() else None,
        "avatar": avatar if isinstance(avatar, str) and avatar.startswith("https://") else None,
        "created_at": profile_created_at(core.get("created_at") or legacy.get("created_at")),
        "verified": any(value is True for value in verification) if any(type(value) is bool for value in verification) else None,
        "is_private": protected if type(protected) is bool else None,
        "has_avatar": bool(avatar and "/default_profile_images/" not in avatar) if isinstance(avatar, str) else None,
        "has_bio": bool(bio.strip()) if isinstance(bio, str) else None,
        "detail_source": "list",
    }
    for field, values in (
        ("followers", (rel_counts.get("followers"), legacy.get("followers_count"), metrics.get("followers_count"))),
        ("following", (rel_counts.get("following"), legacy.get("friends_count"), metrics.get("following_count"))),
        ("posts", (tweet_counts.get("tweets"), legacy.get("statuses_count"), metrics.get("tweet_count"))),
        ("listed", (legacy.get("listed_count"), metrics.get("listed_count"))),
    ):
        fields[field] = next((value for value in values if type(value) is int and 0 <= value < 10**15), None)
    return normalize_profile(fields)


def relationship_entries(node, entry_id="", profiles=None):
    """Extract handles and explicitly unavailable IDs from X timeline rows."""
    if isinstance(node, list):
        for item in node:
            yield from relationship_entries(item, entry_id, profiles)
        return
    if not isinstance(node, dict):
        return
    entry_id = node.get("entryId", entry_id)
    if node.get("__typename", node.get("itemType")) != "TimelineUser":
        for item in node.values():
            yield from relationship_entries(item, entry_id, profiles)
        return
    result = mapping(mapping(node.get("user_results")).get("result"))
    uid = result.get("rest_id")
    name = mapping(result.get("core")).get("screen_name") or mapping(result.get("legacy")).get("screen_name")
    if uid and isinstance(name, str) and name:
        uid = account_id(uid)
        if profiles is not None:
            profiles.setdefault(uid, {}).update(profile_fields(result, name))
        yield uid, name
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


def has_timeline(node):
    if isinstance(node, dict):
        return isinstance(node.get("instructions"), list) or any(has_timeline(child) for child in node.values())
    return isinstance(node, list) and any(has_timeline(child) for child in node)


def observed_api(api_class):
    class ObservedAPI(api_class):
        relationship_wire = None
        relationship_cursor = None
        relationship_seen = None
        relationship_cursors = None

        def _gql_entries(self, response):
            # twscrape filters metadata-only pages before yielding them.
            wire = self.relationship_wire
            if wire is not None:
                wire["lastHasErrors"] = bool(response.get("errors"))
                wire["hadErrors"] |= wire["lastHasErrors"]
            entries = super()._gql_entries(response)
            if wire is not None:
                data = response.get("data")
                members = {key for key, _ in relationship_entries(data)}
                added = members - self.relationship_seen
                self.relationship_seen.update(members)
                wire["responses"] += 1
                previous_cursor = self.relationship_cursor
                cursor = self._get_cursor(response)
                self.relationship_cursor = cursor if cursor and len(cursor) <= 8192 else None
                wire["lastHasCursor"] = bool(cursor)
                wire["emptyTail"] = 0 if added else wire["emptyTail"] + 1
                wire["filteredTail"] = 0 if entries else wire["filteredTail"] + 1
                wire["earlierExplicitEnd"] |= wire["explicitEnd"]
                wire["explicitEnd"] = has_bottom_end(data)
                wire["lastHasTimeline"] = bool(members or cursor or wire["explicitEnd"] or has_timeline(data))
                if self.relationship_cursor and self.relationship_cursors is not None and not explicit_end(wire):
                    if self.relationship_cursor != previous_cursor and self.relationship_cursor in self.relationship_cursors:
                        wire["repeatedCursor"] = True
                    else:
                        self.relationship_cursors.add(self.relationship_cursor)
            return entries

        def _is_end(self, response, queue, entries, cursor, count, limit):
            result, total, active = super()._is_end(response, queue, entries, cursor, count, limit)
            wire = self.relationship_wire
            if wire is not None and (explicit_end(wire) or wire["repeatedCursor"]):
                active = False
            return result, total, active

        def _is_stalled(self, queue, entries, cursor, seen):
            stalled = super()._is_stalled(queue, entries, cursor, seen)
            if stalled and self.relationship_wire is not None:
                self.relationship_wire["repeatedCursor"] = True
            return stalled

    return ObservedAPI


def explicit_end(wire):
    return wire["lastHasTimeline"] and (
        (wire["earlierExplicitEnd"] or wire["explicitEnd"]) and wire["emptyTail"] > 0
        or wire["explicitEnd"] and not wire["lastHasCursor"]
    )


def write_checkpoint(file, checkpoint):
    if file.is_symlink():
        raise ValueError("X_UNSAFE_PATH")
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=file.parent, delete=False) as stream:
            tmp = Path(stream.name)
            json.dump(checkpoint, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(file)
        directory = os.open(file.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def resume_checkpoint(file):
    if file is None:
        return {}
    if file.is_symlink():
        raise ValueError("X_UNSAFE_PATH")
    if not file.exists():
        return {}
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        file.unlink(missing_ok=True)
        return {}
    if not isinstance(data, dict):
        file.unlink(missing_ok=True)
        return {}
    if "observation" not in data and time.time() - data.get("lastProgressAt", file.stat().st_mtime) > CHECKPOINT_TTL:
        file.unlink(missing_ok=True)
        return {}
    return data


def recent_finished_directions(root, uid, intervals=None):
    """A rate-limited direction must not cause a completed direction to run again."""
    file = Path(root) / "relationships" / "x.sqlite3"
    if not file.exists():
        return {}
    limits = intervals or {"following": DEFAULT_FOLLOWING_INTERVAL, "followers": DEFAULT_FOLLOWERS_INTERVAL}
    now = int(time.time())
    with closing(sqlite3.connect(file.absolute().as_uri() + "?mode=ro", uri=True, timeout=8)) as db:
        db.execute("PRAGMA busy_timeout=15000")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='snapshot_diagnostics'").fetchone():
            return {}
        rows = db.execute("""
            SELECT s.kind, s.complete, s.observed_at, d.details
            FROM snapshots s JOIN snapshot_diagnostics d ON d.snapshot_id=s.id
            WHERE s.target_id=?
              AND s.id IN (SELECT max(id) FROM snapshots WHERE target_id=? GROUP BY kind)
        """, (uid, uid)).fetchall()
    result = {}
    for kind, complete, observed_at, details in rows:
        window = limits.get(kind, DAY)
        if window <= 0 or not isinstance(observed_at, (int, float)):
            continue
        reason = None
        if isinstance(details, str) and details:
            try:
                parsed_details = json.loads(details)
                if isinstance(parsed_details, dict):
                    reason = parsed_details.get("reason")
            except ValueError:
                reason = None
        if observed_at > now - window and reason in ("explicit_end", "end_of_list"):
            result[kind] = bool(complete)
    return result


def commit_observation(root, name, kind, uid, checkpoint, *files):
    pending = checkpoint["observation"]
    complete = save(root, "x", name, kind, uid, checkpoint["expected"], checkpoint["rows"],
                    diagnostics=pending["diagnostics"], profiles=checkpoint["profiles"],
                    observation_id=pending["id"], scan_status=pending["scanStatus"],
                    had_errors=checkpoint["hadErrors"])
    for file in files:
        if file:
            file.unlink(missing_ok=True)
    return complete


async def scan_direction(
    api,
    root,
    name,
    kind,
    uid,
    expected,
    file,
    pending_file,
    checkpoint,
    timeout,
    page_size,
    page_delay=(0.0, 0.0),
    daily_budget=None,
):
    cursor = checkpoint.get("cursor")
    rows = checkpoint.get("rows", {})
    profiles = checkpoint.get("profiles", {})
    diagnostics = {"pages": 0, "rawRows": len(rows), "startExpected": expected, **checkpoint.get("stats", {})}
    had_errors = checkpoint.get("hadErrors", False)
    end_seen = checkpoint.get("endSeen", False)
    last_progress = checkpoint.get("lastProgressAt", time.time())
    last_write = time.monotonic()
    observation_id = checkpoint.get("observationId") or uuid4().hex
    wire = {"responses": 0, "emptyTail": 0, "filteredTail": 0, "earlierExplicitEnd": end_seen,
            "explicitEnd": False, "repeatedCursor": False, "hadErrors": had_errors,
            "lastHasErrors": False, "lastHasCursor": False, "lastHasTimeline": False}
    observed = hasattr(api, "relationship_wire")
    delay_min, delay_max = page_delay

    def progress():
        return {"expected": expected, "cursor": cursor, "rows": rows, "profiles": profiles,
                "stats": diagnostics, "observationId": observation_id,
                "endSeen": end_seen or wire["earlierExplicitEnd"] or wire["explicitEnd"],
                "hadErrors": had_errors or wire["hadErrors"], "lastProgressAt": last_progress}

    def budget_exhausted():
        return bool(daily_budget and daily_budget.get("limit", 0) > 0 and daily_budget["pages"] >= daily_budget["limit"])

    retry = None
    finished = False
    if budget_exhausted():
        return None, DAILY_BUDGET_REACHED
    try:
        seen_cursors = {cursor} if cursor else set()
        if observed:
            api.relationship_wire = wire
            api.relationship_seen = set(rows)
            api.relationship_cursors = set(seen_cursors)
        fetch = getattr(api, kind + "_raw")
        starts = {cursor}
        for attempt in range(MAX_EMPTY_TAIL_RESUMES + 1):
            kv = {"count": page_size} if page_size != 20 else {}
            if cursor:
                kv["cursor"] = cursor
            pages = fetch(int(uid), kv=kv) if kv else fetch(int(uid))
            empty_after_end = False
            async with aclosing(pages):
                while (page := await asyncio.wait_for(anext(pages, None), timeout=timeout)) is not None:
                    payload = page.json()
                    data = payload.get("data")
                    had_errors |= bool(payload.get("errors"))
                    wire["hadErrors"] |= had_errors
                    members = list(relationship_entries(data, profiles=profiles))
                    diagnostics["pages"] += 1
                    diagnostics["rawRows"] += len(members)
                    if daily_budget is not None:
                        daily_budget["pages"] += 1
                    old_count = len(rows)
                    for key, username in members:
                        if username is not None or key not in rows:
                            rows[key] = username
                    next_cursor = api.relationship_cursor if wire["responses"] else bottom_cursor(data)
                    end_seen = end_seen or has_bottom_end(data)
                    empty_after_end = end_seen and len(rows) == old_count and bool(members or next_cursor or has_timeline(data))
                    cursor_cycled = bool(next_cursor and next_cursor in seen_cursors and not empty_after_end)
                    if cursor_cycled:
                        wire["repeatedCursor"] = True
                    else:
                        if next_cursor:
                            seen_cursors.add(next_cursor)
                        if len(rows) > old_count or next_cursor and next_cursor != cursor:
                            last_progress = time.time()
                        cursor = next_cursor
                    if file and cursor and time.monotonic() - last_write >= CHECKPOINT_INTERVAL:
                        write_checkpoint(file, progress())
                        last_write = time.monotonic()
                    if cursor_cycled or empty_after_end or end_seen and not cursor:
                        # Handle duplicate pages or cursor loops (e.g. A->B->A) even if the client yields them.
                        break
                    if cursor and budget_exhausted():
                        retry = DAILY_BUDGET_REACHED
                        break
                    if delay_max > 0:
                        await asyncio.sleep(random.uniform(delay_min, delay_max))
            if retry is DAILY_BUDGET_REACHED:
                break
            terminal = (explicit_end(wire) if wire["responses"] else empty_after_end or end_seen and not cursor)
            if terminal or not observed or wire["filteredTail"] < 3 or wire["repeatedCursor"] or wire["lastHasErrors"]:
                break
            next_cursor = api.relationship_cursor
            if attempt == MAX_EMPTY_TAIL_RESUMES or not next_cursor or next_cursor == cursor or next_cursor in starts or next_cursor in seen_cursors:
                break
            # The library stops after three filtered pages even when X advances the cursor.
            starts.add(next_cursor)
            seen_cursors.add(next_cursor)
            cursor = next_cursor
            last_progress = time.time()
            wire["emptyTailResumes"] = attempt + 1
        if observed:
            api.relationship_wire = None
        if retry is DAILY_BUDGET_REACHED:
            reason = "daily_budget_reached"
        else:
            refreshed = await asyncio.wait_for(api.user_by_login(name), timeout=60)
            if refreshed and str(refreshed.id) == uid:
                expected = refreshed.followersCount if kind == "followers" else refreshed.friendsCount
                has_more = wire["lastHasCursor"] if wire["responses"] else bool(cursor)
                valid_tail = not observed or wire["lastHasTimeline"]
                finished = (terminal or (diagnostics["pages"] > 0 and not has_more and valid_tail)) and not wire["repeatedCursor"]
                # An empty response paired with a known zero is meaningful only when its shape is valid.
                finished = finished or (expected == 0 and not rows and not has_more and valid_tail and not wire["repeatedCursor"])
                reason = "explicit_end" if terminal and not wire["repeatedCursor"] else "end_of_list" if finished else "cursor_unconfirmed"
                if not finished:
                    if wire["repeatedCursor"]:
                        reason = "cursor_repeated"
                    elif wire["responses"] and wire["filteredTail"] >= 3 and has_more:
                        reason = "empty_pages_with_cursor"
                    elif wire["responses"] and wire["filteredTail"] and not has_more:
                        reason = "cursorless_filtered_response"
            else:
                reason = "profile_unconfirmed"
    except Exception as error:
        if type(error).__name__ == "NoAccountError":
            retry = POOL_EXHAUSTED
        elif _is_suspected_ban_error(error):
            retry = ACCOUNT_SUSPECTED_BANNED
        elif isinstance(error, TimeoutError) or type(error).__name__ == "DeadlineExceeded":
            retry = "timeout"
        elif isinstance(error, (OSError, sqlite3.Error)):
            raise
        reason = (
            "account_pool_unavailable" if retry is POOL_EXHAUSTED else
            "account_suspected_banned" if retry is ACCOUNT_SUSPECTED_BANNED else
            retry or "fetch_failed"
        )
    finally:
        if observed:
            api.relationship_wire = None
            api.relationship_cursor = None
            api.relationship_seen = None
            api.relationship_cursors = None

    checkpoint = progress()
    if retry and file and cursor:
        write_checkpoint(file, checkpoint)
    if retry and (retry in (DAILY_BUDGET_REACHED, ACCOUNT_SUSPECTED_BANNED) or not rows or file and cursor):
        return None, retry
    checkpoint["observation"] = {
        "id": observation_id,
        "scanStatus": "exhausted" if finished and not checkpoint["hadErrors"] else "partial",
        "diagnostics": {
            **diagnostics, "reason": reason, "duplicates": diagnostics["rawRows"] - len(rows),
            "unavailable": sum(value is None for value in rows.values()),
            **({"wire": wire} if wire["responses"] or checkpoint["hadErrors"] else {}),
        },
    }
    if pending_file:
        write_checkpoint(pending_file, {**checkpoint, "target": uid})
    return commit_observation(root, name, kind, uid, checkpoint, file, pending_file), retry


def replay_pending_observations(root, name, directory):
    pending_files = {}
    replayed = {}
    if directory:
        for kind in KINDS:
            file = directory / f"observation-{name.lower()}-{kind}.json"
            pending_files[kind] = file
            checkpoint = resume_checkpoint(file)
            if checkpoint:
                uid = account_id(checkpoint["target"])
                complete = commit_observation(root, name, kind, uid, checkpoint, directory / f"{uid}-{kind}.json", file)
                replayed[kind] = (uid, complete)
    return pending_files, replayed


async def collect(
    api,
    root,
    name,
    timeout=90,
    state=None,
    page_size=20,
    *,
    kinds=None,
    following_interval=DEFAULT_FOLLOWING_INTERVAL,
    followers_interval=DEFAULT_FOLLOWERS_INTERVAL,
    page_delay=(0.0, 0.0),
    daily_page_budget=0,
):
    if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", name):
        raise ValueError("X_RELATIONSHIP_TARGET_INVALID")
    directory = Path(state) / "relationships" if state else None
    explicit_kinds = tuple(k for k in kinds if k in KINDS) if kinds is not None else None
    if explicit_kinds is not None:
        selected_kinds = explicit_kinds
    else:
        selected_kinds = tuple(
            kind for kind in KINDS
            if (following_interval > 0 if kind == "following" else followers_interval > 0)
        )
    pending_files, replayed = replay_pending_observations(root, name, directory)
    if not selected_kinds:
        return True
    try:
        target = await asyncio.wait_for(api.user_by_login(name), timeout=60)
    except Exception as error:
        if _is_suspected_ban_error(error):
            return ACCOUNT_SUSPECTED_BANNED
        raise
    if target is None or target.username.lower() != name.lower():
        raise ValueError("X_RELATIONSHIP_TARGET_UNAVAILABLE")
    uid = account_id(target.id)
    success = True
    deferred = False
    pool_exhausted = False
    budget_reached = False
    suspected_banned = False
    intervals = {"following": following_interval, "followers": followers_interval}
    finished_recently = recent_finished_directions(root, uid, intervals=intervals) if (state and explicit_kinds is None) else {}
    daily_budget = load_daily_budget(directory, daily_page_budget) if daily_page_budget > 0 else None
    try:
        for kind in selected_kinds:
            if kind in replayed and replayed[kind][0] == uid:
                success = success and replayed[kind][1]
                continue
            expected = target.followersCount if kind == "followers" else target.friendsCount
            file = directory / f"{uid}-{kind}.json" if directory else None
            checkpoint = resume_checkpoint(file)
            if "observation" in checkpoint:
                complete = commit_observation(root, name, kind, uid, checkpoint, file)
                success = success and complete
                continue
            if explicit_kinds is None and not checkpoint.get("cursor") and kind in finished_recently:
                success = success and finished_recently[kind]
                continue
            complete, retry = await scan_direction(
                api, root, name, kind, uid, expected, file,
                pending_files.get(kind), checkpoint, timeout, page_size,
                page_delay=page_delay, daily_budget=daily_budget,
            )
            success = success and bool(complete)
            deferred = deferred or retry is not None
            pool_exhausted = pool_exhausted or retry is POOL_EXHAUSTED
            budget_reached = budget_reached or retry is DAILY_BUDGET_REACHED
            suspected_banned = suspected_banned or retry is ACCOUNT_SUSPECTED_BANNED
            if suspected_banned or budget_reached:
                break
    finally:
        save_daily_budget(directory, daily_budget)
    if suspected_banned:
        return ACCOUNT_SUSPECTED_BANNED
    if budget_reached and state:
        return DAILY_BUDGET_REACHED
    if deferred and state:
        return POOL_EXHAUSTED if pool_exhausted else None
    return success


def _parse_cli(argv):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("name")
    cli.add_argument("root")
    cli.add_argument("accounts")
    cli.add_argument("state")
    cli.add_argument("--kinds", help="Optional comma-separated directions (following,followers); overrides interval skip for manual runs")
    return cli.parse_args(argv)


def main(argv=None):
    args = _parse_cli(sys.argv[1:] if argv is None else argv)
    if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", args.name):
        return 1
    kinds = None
    if args.kinds:
        parts = [part.strip().lower() for part in args.kinds.split(",") if part.strip()]
        if not parts or any(part not in KINDS for part in parts):
            return 1
        kinds = tuple(dict.fromkeys(parts))
    worker_dir = Path(__file__).resolve().parent
    if str(worker_dir) not in sys.path:
        sys.path.insert(0, str(worker_dir))
    import x_history_worker
    try:
        pool = x_history_worker.pool_status(args.accounts)
    except ValueError:
        return 1
    if not pool["active"]:
        try:
            replay_pending_observations(args.root, args.name, Path(args.state) / "relationships" if args.state else None)
        except (sqlite3.Error, OSError):
            return 5
        return 4
    os.environ.update(TWS_LOG_LEVEL="CRITICAL", TWS_TELEMETRY="0")
    with open(os.devnull, "w") as quiet, redirect_stdout(quiet), redirect_stderr(quiet):
        from twscrape import API
        try:
            page_size = int(os.environ.get("X_RELATIONSHIP_PAGE_SIZE", "20"))
            if not 1 <= page_size <= 100:
                return 1
            following_interval = int(os.environ.get("X_FOLLOWING_INTERVAL_SECONDS", str(DEFAULT_FOLLOWING_INTERVAL)))
            followers_interval = int(os.environ.get("X_FOLLOWERS_INTERVAL_SECONDS", str(DEFAULT_FOLLOWERS_INTERVAL)))
            delay_min = float(os.environ.get("X_RELATIONSHIP_PAGE_DELAY_MIN", "3.0"))
            delay_max = float(os.environ.get("X_RELATIONSHIP_PAGE_DELAY_MAX", "7.0"))
            daily_budget = int(os.environ.get("X_RELATIONSHIP_DAILY_PAGE_BUDGET", "300"))
            if following_interval < 0 or followers_interval < 0 or delay_min < 0 or delay_max < delay_min or daily_budget < 0:
                return 1
            api = observed_api(API)(args.accounts, raise_when_no_account=True, wait_timeout=30, wait_interval=5)
            result = asyncio.run(
                collect(
                    api,
                    args.root,
                    args.name,
                    state=args.state,
                    page_size=page_size,
                    kinds=kinds,
                    following_interval=following_interval,
                    followers_interval=followers_interval,
                    page_delay=(delay_min, delay_max),
                    daily_page_budget=daily_budget,
                )
            )
            if result is ACCOUNT_SUSPECTED_BANNED:
                return 7
            if result is DAILY_BUDGET_REACHED:
                return 6
            if result is POOL_EXHAUSTED:
                return 4
            return 3 if result is None else 0 if result else 2
        except Exception as error:
            if type(error).__name__ == "NoAccountError":
                return 4
            if _is_suspected_ban_error(error):
                return 7
            if isinstance(error, TimeoutError) or type(error).__name__ == "DeadlineExceeded":
                return 3
            return 5 if isinstance(error, (sqlite3.Error, OSError)) else 1


if __name__ == "__main__":
    sys.exit(main())
