"""Collect and project read-only worker status for the archive viewer."""
from contextlib import closing, suppress
import copy
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import Lock
import time

from export_service.snapshot import MAPS, safe_open, valid_name
from shared.relationship_archive import columns
from shared.relationship_export import open_database


PLATFORMS = {"ig": ("Instagram", "instagram"), "x": ("X / Twitter", "x"), "tt": ("TikTok", "tiktok")}
SERVICE_NAMES = {
    "ig-watch": "Instagram Watch", "social-media-stalker-watchdog": "Stalker Watchdog",
    "x-watch": "X Watch", "tiktok-watch": "TikTok LIVE", "tiktok-catalog": "TikTok Catalog",
    "stalker-telegram": "Telegram", "archive-export": "Archive Export", "archive-viewer": "Archive Viewer",
}
ACCOUNT_SERVICES = {"ig": "ig-watch", "x": "x-watch", "tt": "tiktok-catalog"}
LEVELS = {"healthy": 0, "disabled": 0, "degraded": 1, "stale": 2, "error": 3}
COUNT_KEYS = ("posts", "mediaPosts", "likes", "followers", "following", "observedAt")
IG_COVERAGE = ("mainGridPosts", "reelsOnlyPosts", "unknownGridPosts", "highlightSets", "highlightMedia", "avatarVersions")
X_COVERAGE = ("uniquePosts", "nonRepostPosts", "reposts", "ownMediaPosts")
TIKTOK_AGES = {"post": 420_000, "repost": 420_000, "story": 180_000, "profile": 2_100_000, "like": 720_000}
JOB_ID = re.compile(r"\d{1,20}-\d{1,16}-\d{1,2}")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
COMPLETENESS = {"exact", "near_complete", "capped", "privacy_restricted", "partial"}
PHASES = frozenset("""
    starting running watching polling fetching waiting restarting stopped fatal manual
    idle offline checking live recording downloading error failed retry ready complete ok
    queued working importing rendering archive finished partial needs_start cancelled
    search searching query scan fetching_windows progress_unavailable resolve timeline_posts timeline_media export
""".split()) | {
    "監看中", "未開播", "錄影中", "檢查直播中", "已停止監控", "分頁封存中",
    "異常／重試中", "檢查／錄影異常，重試中",
}


def mapping(value):
    return value if isinstance(value, dict) else {}


def rows(value):
    return value if isinstance(value, list) else []


def count(value):
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def amount(value):
    return count(value) or 0


def values(row, keys, validator):
    return {key: item for key in keys if (item := validator(mapping(row).get(key))) is not None}


def boolean(value):
    return value if type(value) is bool else None


def phase(value):
    if isinstance(value, str) and (
        value in PHASES or re.fullmatch(r"等待重試（\d{1,3}/3）", value)
        or re.fullmatch(r"(?:監看中|分頁封存中)（\d{1,9} 筆待補查）", value)
    ):
        return value
    return None


def reason(value):
    if not isinstance(value, str) or not value:
        return None
    if re.fullmatch(r"(?:TIKTOK|X)_[A-Z0-9_]{1,54}", value):
        return value
    return "MONITOR_RETRY"


def official_counts(value):
    result = values(value, COUNT_KEYS, count)
    extra = mapping(mapping(value).get("extra"))
    result.update(values(extra, ("hearts", "listed"), count))
    result.update(values(extra, ("approximateFollowers",), boolean))
    result.update(values(value, ("approximateFollowers",), boolean))
    return result


def heartbeat(row, now, threshold):
    at = amount(row.get("at"))
    return bool(at and abs(now - at) < threshold)


def read_state(root, relative, errors, code, *, optional=False):
    try:
        with safe_open(root, relative) as stream:
            value = json.load(stream)
        if not isinstance(value, dict):
            raise ValueError("STATUS_EXPECTED_OBJECT")
        return value
    except FileNotFoundError:
        if optional:
            return {}
    except (OSError, ValueError, RecursionError):
        pass
    errors.add(code)
    return {}


def collect_targets(platform, health):
    targets = health.get("targets")
    accounts = ((mapping(t).get("username"), mapping(t)) for t in targets) if isinstance(targets, list) else mapping(targets).items()
    return {name: mapping(target) for name, target in accounts if valid_name(platform, name)}


def subscriptions(settings, platform):
    output = {}
    users = mapping(settings.get("users"))
    for identity in rows(settings.get("allowedIds")):
        if not isinstance(identity, str):
            continue
        user = mapping(users.get(identity))
        for name, sub in mapping(user.get(MAPS[platform])).items():
            if not valid_name(platform, name):
                continue
            sub = mapping(sub)
            entry = output.setdefault(name, {"muted": True, "monitorOnly": True, "notifications": set(), "historyAt": 0})
            enabled = {key for key, value in mapping(sub.get("notifications")).items() if mapping(value).get("enabled") is True}
            entry["muted"] &= user.get("mediaNotifications") is False or ("notifications" in sub and not enabled)
            entry["monitorOnly"] &= sub.get("monitorOnly") is True
            entry["notifications"].update(enabled)
            entry["historyAt"] = max(entry["historyAt"], amount(sub.get("historyAt")))
    return output


def service(service_id, health, now, threshold=120_000, *, monitor=None):
    flags = values(health, ("telegramOk", "archiveOk", "catalogOk", "pollOk", "manualRequired", "storageBlocked", "ready", "lastRefreshFailed", "selfOk"), boolean)
    at = amount(health.get("at")) or None
    shown_phase = phase(health.get("phase"))
    issues = max(amount(health.get("activeIssues")), amount(mapping(monitor).get("activeIssues")))
    status = "healthy"
    if health.get("enabled") is False or (service_id == "archive-export" and not health):
        status = "disabled"
        shown_phase = shown_phase or ("not_configured" if service_id == "archive-export" else None)
    elif shown_phase in {"fatal", "stopped", "error", "failed"} or flags.get("selfOk") is False or any(flags.get(key) for key in ("manualRequired", "storageBlocked")):
        status = "error"
    elif service_id == "archive-viewer" and flags.get("ready") is not True:
        status = "error" if flags.get("lastRefreshFailed") else "degraded"
    elif not heartbeat(health, now, threshold) or (monitor is not None and not heartbeat(monitor, now, 120_000)):
        status = "stale"
    elif service_id == "ig-watch" and monitor is not None and (
        phase(monitor.get("phase")) in {"stopped", "fatal"}
        or 0 < amount(monitor.get("workerDeadline")) <= now
    ):
        status = "error"
    elif service_id == "stalker-telegram" and (
        flags.get("pollOk") is not True or not heartbeat({"at": health.get("lastPollAt")}, now, 120_000)
    ):
        status = "error"
    elif flags.get("lastRefreshFailed") or issues or any(flags.get(key) is False for key in ("telegramOk", "archiveOk", "catalogOk")):
        status = "degraded"
    elif service_id == "ig-watch" and amount(health.get("failures")):
        status = "error" if amount(health["failures"]) >= 3 else "degraded"
    elif service_id == "x-watch" and (
        any(amount(t.get("failures")) for t in collect_targets("x", health).values())
        or mapping(health.get("pool")).get("degraded") is True
        or (count(mapping(health.get("pool")).get("checkedAt")) is not None and count(mapping(health.get("pool")).get("active")) == 0)
    ):
        status = "degraded"
    elif service_id == "tiktok-catalog" and any(
        amount(mapping(target.get(kind)).get("failures"))
        for target in collect_targets("tt", health).values() for kind in TIKTOK_AGES
    ):
        status = "degraded"
    return {
        "id": service_id, "name": SERVICE_NAMES[service_id], "status": status,
        "phase": phase(mapping(monitor).get("phase")) or shown_phase,
        "lastHeartbeatAt": at, "ageMs": abs(now - at) if at else None,
        "staleThresholdMs": threshold, "activeIssues": issues, "flags": flags,
    }


def base_account(name, target, subscription, worker):
    failures = amount(target.get("failures"))
    if worker["status"] in {"disabled", "stale", "error"}:
        status = worker["status"]
    elif failures:
        status = "error"
    elif not target:
        status = "degraded"
    else:
        status = "healthy"
    return {
        "username": name, "status": status, "archived": False, "progressLabel": "進度待確認",
        "pending": 0, "failures": failures, "lastSuccessAt": count(target.get("lastSuccess")) or None,
        "reason": reason(target.get("reason")),
        "officialCounts": {}, "coverage": {}, "streams": {}, "relationships": {},
        "muted": subscription.get("muted"), "monitorEnabled": worker["status"] != "disabled",
        "backfilling": False,
    }


def progress(account, *, known, searching=False, blocked=False, processing=False, routine=False):
    if account["status"] in {"stale", "disabled"} or not known:
        return
    if blocked or account["failures"]:
        label = "仍在搜尋新貼文／媒體（等待重試或排程）" if searching else "進度待確認（等待重試或補查）"
    elif searching:
        label = "仍在搜尋新貼文／媒體"
    elif account["pending"]:
        label = "搜尋完成，下載媒體中"
    elif processing:
        label = "搜尋完成，媒體處理中"
    elif routine:
        label = "首次搜尋已完成，例行檢查新內容"
    else:
        label = "已完成，持續監控新內容"
    account["progressLabel"] = label


def summarize_ig_catalog(catalog):
    if not catalog:
        return None
    assets = mapping(catalog.get("assets"))
    captions = mapping(catalog.get("captions"))
    by_kind = {key: [0, 0] for key in ("posts", "reels", "highlights", "avatar")}
    pending = 0
    for identity, asset in assets.items():
        missing = mapping(asset).get("archiveDone") is not True
        pending += missing
        kind = {"post": "posts", "highlight": "highlights", "avatar": "avatar"}.get(identity.partition(":")[0])
        if kind == "posts" and mapping(asset).get("isReel") is True:
            kind = "reels"
        if kind:
            by_kind[kind][0] += 1
            by_kind[kind][1] += missing
    streams = {}
    complete = {}
    for kind in by_kind:
        stream = mapping(catalog.get(kind))
        todo = rows(stream.get("todo"))
        failures = max(amount(stream.get("failures")), amount(mapping(stream.get("latestScan")).get("failures")),
                       max((amount(mapping(item).get("failures")) for item in todo), default=0))
        remaining = bool(stream.get("cursor"))
        # Cursor tokens and queued objects are implementation data, never part of the API.
        streams[kind] = {
            **values(stream, ("baseline", "historyCompleted", "backfill"), boolean),
            "cursorPending": remaining, "todo": len(todo), "failures": failures,
            "discovered": by_kind[kind][0], "pending": by_kind[kind][1],
        }
        complete[kind] = stream.get("baseline") is True and not failures and (
            not stream.get("historyDirty") if kind == "avatar" else
            stream.get("historyCompleted") is True and not stream.get("backfill") and not remaining and not todo
        )
    captions_pending = sum(
        not isinstance(row, dict) or not isinstance(row.get("hash"), str) or row.get("savedHash") != row["hash"]
        for row in captions.values()
    )
    return {
        "streams": streams,
        "complete": complete,
        "captionsDiscovered": len(captions),
        "captionsPending": captions_pending,
        "pending": pending,
        "historyAt": amount(catalog.get("historyAt")),
        "hasAvatar": catalog.get("avatar") is not None,
        "officialCounts": official_counts(catalog.get("officialCounts")),
    }


def ig_account(account, target, subscription, catalog, *, summary=None):
    data = summary if summary is not None else summarize_ig_catalog(catalog)
    if data is not None:
        for kind, report in data["streams"].items():
            account["streams"][kind] = dict(report)
        complete = data["complete"]
        captions_pending = data["captionsPending"]
        account["streams"]["captions"] = {"discovered": data["captionsDiscovered"], "pending": captions_pending}
        pending = data["pending"]
    else:
        for kind in ("posts", "reels", "highlights", "avatar"):
            account["streams"][kind] = {
                "cursorPending": False, "todo": 0, "failures": 0, "discovered": 0, "pending": 0,
            }
        complete = {kind: False for kind in ("posts", "reels", "highlights", "avatar")}
        captions_pending = 0
        account["streams"]["captions"] = {"discovered": 0, "pending": 0}
        pending = 0
    account["pending"] = pending
    account["failures"] = max(account["failures"], *(amount(row.get("failures")) for row in account["streams"].values()))
    account["archived"] = bool(
        data is not None and data["historyAt"] >= subscription.get("historyAt", 0)
        and complete["posts"] and complete["reels"] and complete["highlights"]
        and (not data["hasAvatar"] or complete["avatar"]) and not pending and not captions_pending
    )
    target_coverage = mapping(target.get("catalogCoverage"))
    account["coverage"] = values(target_coverage, IG_COVERAGE, count)
    account["officialCounts"] = (dict(data["officialCounts"]) if data is not None and data["officialCounts"]
                                 else official_counts(target_coverage.get("officialCounts")))
    known = all("baseline" in account["streams"][kind] for kind in ("posts", "highlights"))
    searching = any(stream.get("baseline") is False for stream in account["streams"].values())
    account["backfilling"] = searching or any(stream.get("backfill") is True for stream in account["streams"].values())
    routine = any(stream.get("cursorPending") or stream.get("todo") for stream in account["streams"].values())
    if account["status"] == "healthy" and (data is None or account["failures"]):
        account["status"] = "degraded"
    progress(account, known=known, searching=searching, routine=routine, processing=captions_pending > 0)


def job_reports(settings, health, watch_root, names, errors):
    jobs = {name: {} for name in names}
    covered = set()
    for report in rows(health.get("historyJobs")):
        report = mapping(report)
        name = report.get("username")
        identity = report.get("id")
        if isinstance(name, str) and name in jobs:
            key = identity if isinstance(identity, str) and len(identity) <= 128 else ("health", len(jobs[name]))
            jobs[name][key] = report
    for request in mapping(settings.get("xRequests")).values():
        request = mapping(request)
        name, identity = request.get("username"), request.get("id")
        if not isinstance(name, str) or name not in jobs or request.get("type") != "history" or not isinstance(identity, str) or not JOB_ID.fullmatch(identity):
            continue
        report = read_state(watch_root, f"x/jobs/{identity}.json", errors, "X_HISTORY_UNREADABLE", optional=True)
        if report and report.get("username") == name:
            key = report.get("id")
            key = key if isinstance(key, str) and len(key) <= 128 else identity
            if amount(report.get("at")) >= amount(jobs[name].get(key, {}).get("at")):
                jobs[name][key] = report
            if not request.get("start") and not request.get("end") and report.get("status") == "complete" and report.get("reported") is True:
                covered.add(name)
        elif not any(
            all(not request.get(field) or request[field] == known.get(field) for field in ("start", "end"))
            for known in jobs[name].values()
        ):
            jobs[name][identity] = {**values(request, ("start", "end"), valid_date), "status": "queued", "requestedAt": request.get("at")}
    return jobs, covered


def valid_date(value):
    return value if isinstance(value, str) and DATE.fullmatch(value) else None


def sanitize_job(job):
    windows = ("completedWindows", "totalWindows", "remainingWindows", "partialWindows", "failedWindows")
    return {
        "status": phase(job.get("status")) or "unknown",
        "phase": phase(job.get("phase")),
        "progressUpdatedAt": count(job.get("progressUpdatedAt")),
        **values(job, ("start", "end"), valid_date),
        **values(job, ("requestedAt", "posts", "importedPosts", "retryAt"), count),
        **values(job, ("fetchDone", "reported", "gap"), boolean),
        "progress": values(job.get("progress"), windows, count),
        "archive": values(job.get("archive"), ("total", "done", "remaining", "failed"), count),
    }


def x_account(account, target, jobs, covered):
    account["officialCounts"] = official_counts(target.get("officialCounts"))
    account["coverage"] = values(target.get("coverage"), X_COVERAGE, count)
    account["pending"] = amount(target.get("pending"))
    account["archived"] = covered
    reports = [sanitize_job(job) for job in jobs.values()]
    account["historyJobs"] = reports
    active = [j for j in reports if j["status"] in {"queued", "working", "running", "importing", "retry"} or
              j.get("reported") is not True and j["phase"] in {"archive", "rendering"}]
    account["backfilling"] = bool(active)
    blocked = any(j["status"] in {"retry", "queued", "partial", "failed", "needs_start"} or any(
        amount(j["progress"].get(key)) for key in ("partialWindows", "failedWindows")
    ) for j in reports if j["status"] != "cancelled")
    searching = any(not j.get("fetchDone") and j["phase"] not in {"archive", "rendering", "finished"} for j in active)
    processing = any(j["phase"] in {"importing", "archive", "rendering"} or j["status"] == "importing" for j in active)
    if blocked and account["status"] == "healthy":
        account["status"] = "degraded"
    progress(account, known=bool(account["lastSuccessAt"] or active), searching=searching, blocked=blocked, processing=processing)


def tt_account(account, target, subscription, official, live, live_service, now):
    account["officialCounts"] = official_counts(official)
    kinds = ["post", "repost", "story", "profile"]
    enabled = subscription.get("notifications", set())
    if ("like" in enabled) or (not subscription and "like" in target):
        kinds.append("like")
    for kind, threshold in TIKTOK_AGES.items():
        stream = mapping(target.get(kind))
        last = amount(stream.get("lastSuccess"))
        account["streams"][kind] = {
            **values(stream, ("baseline", "backfill", "publicLikes"), boolean),
            **values(stream, ("lastSuccess", "historyAt", "ready", "pending", "unresolved", "failures", "consecutiveFailures"), count),
            "phase": phase(stream.get("phase")), "reason": reason(stream.get("reason")),
            "stale": bool((not subscription or kind in enabled) and last and now - last > threshold),
        }
    streams = account["streams"]
    account["archived"] = all(
        s.get("baseline") is True and s.get("backfill") is False and
        (amount(s.get("historyAt")) > 0 or not subscription.get("monitorOnly")) and
        not amount(s.get("pending")) and not amount(s.get("unresolved"))
        for s in (streams[kind] for kind in kinds)
    )
    account["pending"] = sum(amount(s.get("pending")) for s in streams.values())
    account["failures"] = max(amount(s.get("failures")) for s in streams.values())
    account["lastSuccessAt"] = max(amount(s.get("lastSuccess")) for s in streams.values()) or None
    account["coverage"] = {kind: report["ready"] for kind, report in streams.items() if "ready" in report}
    known = any("baseline" in s for s in streams.values()) and all("baseline" in s or not s.get("pending") for s in streams.values())
    searching = any(s.get("baseline") is False or (s["phase"] or "").startswith("分頁") for s in streams.values())
    account["backfilling"] = searching or any(s.get("backfill") is True for s in streams.values())
    blocked = any(s.get("unresolved") or s.get("failures") or s.get("consecutiveFailures") or s["reason"] for s in streams.values())
    live_phase = phase(mapping(live).get("phase"))
    live_status = live_service["status"]
    if live_status == "healthy":
        if live_phase in {"error", "failed", "檢查／錄影異常，重試中"}:
            live_status = "error"
        elif not live_phase or live_phase in {"retry", "stopped", "已停止監控"} or live_phase.startswith("等待重試"):
            live_status = "degraded"
    account["live"] = {"phase": live_phase, "status": live_status, "lastHeartbeatAt": live_service["lastHeartbeatAt"]}
    if account["status"] not in {"stale", "error", "disabled"}:
        if any(s["reason"] or amount(s.get("failures")) >= 3 or s["phase"] in {"error", "failed", "異常／重試中"} for s in streams.values()) or live_status == "error":
            account["status"] = "error"
        elif blocked or any(s["stale"] for s in streams.values()) or live_status in {"degraded", "stale"}:
            account["status"] = "degraded"
    progress(account, known=known, searching=searching, blocked=blocked)


def _file_sig(stream):
    info = os.fstat(stream.fileno())
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)


def _sqlite_guard_sig(root, relative):
    # Reject symlinks and nonregular files on both the database and WAL/SHM sidecars.
    with safe_open(root, relative) as stream:
        main_sig = _file_sig(stream)
    sidecar_sigs = []
    for suffix in ("-wal", "-shm"):
        try:
            with safe_open(root, relative + suffix) as stream:
                sidecar_sigs.append(_file_sig(stream))
        except FileNotFoundError:
            sidecar_sigs.append(None)
    return (main_sig, sidecar_sigs[0])


def relationship_health(root, platform, names, errors, *, cache=None):
    """Return counts for the latest observation, including partial observations."""
    if not names:
        return {}
    filename = PLATFORMS[platform][1] + ".sqlite3"
    relative = f"relationships/{filename}"
    try:
        db_sig = _sqlite_guard_sig(root, relative)
        if cache is not None:
            cached = cache["by_file"].get(platform)
            if cached is not None and cached[0] == db_sig:
                all_rows, had_error = cached[1], cached[2]
                if had_error:
                    errors.add(f"{platform.upper()}_RELATIONSHIPS_UNREADABLE")
                return {name: {k: dict(v) for k, v in kinds.items()} for name, kinds in all_rows.items() if name in names}
        snapshot_counts = cache["snapshot_counts"] if cache is not None else None
        with closing(open_database(Path(root) / relative)) as db:
            fields = columns(db, "snapshots")
            if not fields:
                return {}
            grade = "s.completeness" if "completeness" in fields else "CASE WHEN s.complete=1 THEN 'exact' ELSE 'partial' END"
            ratio = "s.coverage_ratio" if "coverage_ratio" in fields else "NULL"
            records = db.execute(f"""
                WITH current_targets AS (
                    SELECT target_id, MAX(id) AS id FROM snapshots GROUP BY target_id
                )
                SELECT s.id, current.username, s.kind, s.observed_at, s.expected,
                       {grade} AS grade, {ratio} AS ratio
                FROM (
                    SELECT target_id, MAX(id) AS id FROM snapshots GROUP BY target_id, kind
                ) AS newest JOIN snapshots AS s ON s.id=newest.id
                JOIN current_targets AS latest ON latest.target_id=newest.target_id
                JOIN snapshots AS current ON current.id=latest.id
                WHERE s.kind IN ('followers', 'following')
                ORDER BY s.observed_at, s.id
            """).fetchall()
            all_rows = {}
            had_error = False
            for row in records:
                snap_id, name, kind, observed, expected, grade, ratio = row
                count_key = (platform, db_sig[0][0], db_sig[0][1], snap_id)
                archived = snapshot_counts.get(count_key) if snapshot_counts is not None else None
                if archived is None:
                    archived = db.execute(
                        "SELECT CASE WHEN json_valid(members) THEN (SELECT COUNT(*) FROM json_each(members)) END FROM snapshots WHERE id=?",
                        (snap_id,),
                    ).fetchone()[0]
                    if snapshot_counts is not None and count(archived) is not None:
                        if len(snapshot_counts) > 2048:
                            snapshot_counts.clear()
                        snapshot_counts[count_key] = archived
                if count(archived) is None or count(expected) is None or count(observed) is None:
                    had_error = True
                    continue
                if ratio is None:
                    ratio = archived / expected if expected else (None if archived else 1.0)
                all_rows.setdefault(name, {})[kind] = {
                    "observedAt": observed * 1000, "archived": archived, "expected": expected,
                    "coverageRatio": ratio if type(ratio) in {int, float} and 0 <= ratio < float("inf") else None,
                    "completeness": grade if grade in COMPLETENESS else "partial",
                }
            if cache is not None:
                cache["by_file"][platform] = (db_sig, all_rows, had_error)
            if had_error:
                errors.add(f"{platform.upper()}_RELATIONSHIPS_UNREADABLE")
            return {name: {k: dict(v) for k, v in kinds.items()} for name, kinds in all_rows.items() if name in names}
    except FileNotFoundError:
        if cache is not None:
            cache["by_file"].pop(platform, None)
        return {}
    except (OSError, sqlite3.Error, ValueError):
        if cache is not None:
            cache["by_file"].pop(platform, None)
        errors.add(f"{platform.upper()}_RELATIONSHIPS_UNREADABLE")
        return {}


class StatusCollector:
    def __init__(self, watch_root, control_root, watchdog_root, export_root, download_root, viewer_health,
                 avatar_health=None, *, cache_ttl=5.0):
        self.watch_root = Path(watch_root)
        self.control_root = Path(control_root)
        self.watchdog_root = Path(watchdog_root)
        self.export_root = Path(export_root)
        self.download_root = Path(download_root)
        self.viewer_health = viewer_health
        self.avatar_health = avatar_health
        self.cache_ttl = float(cache_ttl) if cache_ttl else 0.0
        self._lock = Lock()
        self._response_cache = {}
        self._ig_catalog_cache = {}
        self._relationship_cache = {"by_file": {}, "snapshot_counts": {}}

    def _read_ig_catalog_summary(self, identity, errors):
        if not (isinstance(identity, str) and re.fullmatch(r"[0-9]{1,24}", identity)):
            return None
        relative = f"catalog-{identity}.json"
        try:
            with safe_open(self.watch_root, relative) as stream:
                sig = _file_sig(stream)
                with self._lock:
                    cached = self._ig_catalog_cache.get(relative)
                if cached is not None and cached[0] == sig:
                    return cached[1]
                value = json.load(stream)
            if not isinstance(value, dict):
                raise ValueError("STATUS_EXPECTED_OBJECT")
            summary = summarize_ig_catalog(value)
            with self._lock:
                if len(self._ig_catalog_cache) > 256:
                    self._ig_catalog_cache.clear()
                self._ig_catalog_cache[relative] = (sig, summary)
            return summary
        except (OSError, ValueError, RecursionError):
            with self._lock:
                self._ig_catalog_cache.pop(relative, None)
            errors.add("IG_CATALOG_UNREADABLE")
            return None

    def collect(self, platform=None, *, now=None):
        if platform is not None and platform not in PLATFORMS:
            raise ValueError("INVALID_STATUS_PLATFORM")
        use_ttl = now is None and self.cache_ttl > 0
        if use_ttl:
            with self._lock:
                entry = self._response_cache.get(platform)
                if entry is not None and time.monotonic() - entry[0] < self.cache_ttl:
                    return copy.deepcopy(entry[1])
        now = time.time_ns() // 1_000_000 if now is None else now
        errors = set()
        ig = read_state(self.watch_root, "health.json", errors, "IG_HEALTH_UNREADABLE")
        monitor = read_state(self.watch_root, "monitor/health.json", errors, "IG_MONITOR_UNREADABLE")
        watchdog = read_state(self.watchdog_root, "health.json", errors, "WATCHDOG_UNREADABLE")
        x = read_state(self.watch_root, "x/health.json", errors, "X_HEALTH_UNREADABLE")
        tt = read_state(self.watch_root, "tiktok/catalog/health.json", errors, "TIKTOK_CATALOG_UNREADABLE")
        live = read_state(self.watch_root, "tiktok/health.json", errors, "TIKTOK_LIVE_UNREADABLE")
        telegram = read_state(self.control_root, "health.json", errors, "TELEGRAM_HEALTH_UNREADABLE")
        export = read_state(self.export_root, "health.json", errors, "EXPORT_HEALTH_UNREADABLE", optional=True)
        settings = read_state(self.control_root, "settings.json", errors, "SETTINGS_UNREADABLE")
        viewer = mapping(self.viewer_health())
        services = {
            "ig-watch": service("ig-watch", ig, now, 480_000, monitor=monitor),
            "social-media-stalker-watchdog": service("social-media-stalker-watchdog", watchdog, now, 180_000),
            "x-watch": service("x-watch", x, now),
            "tiktok-watch": service("tiktok-watch", live, now),
            "tiktok-catalog": service("tiktok-catalog", tt, now),
            "stalker-telegram": service("stalker-telegram", telegram, now),
            "archive-export": service("archive-export", export, now),
            "archive-viewer": service("archive-viewer", {**viewer, "at": now}, now),
        }
        if "EXPORT_HEALTH_UNREADABLE" in errors:
            services["archive-export"]["status"] = "error"
            services["archive-export"]["phase"] = None
        services["ig-watch"].update(values(monitor, ("workerDeadline", "lastCheckAt"), count))
        services["stalker-telegram"].update(values(telegram, ("lastPollAt",), count))
        x_pool = mapping(x.get("pool"))
        if x_pool:
            services["x-watch"]["pool"] = {
                **values(x_pool, ("total", "active", "inactive", "locked", "available", "minActive", "checkedAt", "nextAvailableAt"), count),
                **values(x_pool, ("degraded",), boolean),
            }
        services["archive-viewer"]["index"] = values(viewer, (
            "lastSuccess", "lastRefreshAt", "skippedRecords", "skippedAccounts", "totalPosts", "totalAccounts",
        ), count)
        if self.avatar_health:
            services["archive-viewer"]["avatarCache"] = values(self.avatar_health(), ("files", "bytes", "lastPruneAt"), count)
        live_targets = collect_targets("tt", live)
        platforms = {}
        for key, health in (("ig", ig), ("x", x), ("tt", tt)):
            if platform is not None and key != platform:
                continue
            worker = services[ACCOUNT_SERVICES[key]]
            targets = collect_targets(key, health)
            configured = subscriptions(settings, key)
            names = set(targets) | set(configured)
            if key == "tt":
                names.update(live_targets)
            jobs, covered = job_reports(settings, x, self.watch_root, names, errors) if key == "x" else ({}, set())
            with self._lock:
                relationships = relationship_health(self.download_root, key, names, errors, cache=self._relationship_cache)
            accounts = []
            for name in sorted(names):
                target, subscription = targets.get(name, {}), configured.get(name, {})
                account = base_account(name, target, subscription, worker)
                if key == "ig":
                    summary = self._read_ig_catalog_summary(target.get("target"), errors)
                    ig_account(account, target, subscription, None, summary=summary)
                elif key == "x":
                    x_account(account, target, jobs[name], name in covered)
                else:
                    tt_account(account, target, subscription, mapping(tt.get("officialCounts")).get(name), live_targets.get(name), services["tiktok-watch"], now)
                account["relationships"] = relationships.get(name, {})
                accounts.append(account)
            statuses = [worker["status"], *(account["status"] for account in accounts)]
            if key == "tt":
                statuses.append(services["tiktok-watch"]["status"])
            platforms[key] = {
                "title": PLATFORMS[key][0], "status": max(statuses, key=LEVELS.get),
                "accountCount": len(accounts), "totalPending": sum(a["pending"] for a in accounts), "accounts": accounts,
            }
        statuses = [item["status"] for item in services.values()] + [value["status"] for value in platforms.values()]
        overall = max(statuses, key=LEVELS.get)
        if overall in {"healthy", "disabled"} and errors:
            overall = "degraded"
        result = {
            "generatedAt": now,
            "summary": {
                "overallStatus": {"stale": "degraded", "disabled": "healthy"}.get(overall, overall),
                "healthyServices": sum(item["status"] == "healthy" for item in services.values()),
                "totalServices": len(services), "totalAccounts": sum(p["accountCount"] for p in platforms.values()),
                # Supervisors can relay an issue already counted by the watchdog.
                "activeIssues": max(services["ig-watch"]["activeIssues"], services["social-media-stalker-watchdog"]["activeIssues"]),
                "totalPending": sum(p["totalPending"] for p in platforms.values()), "readErrors": sorted(errors),
            },
            "services": list(services.values()),
            "platforms": platforms,
        }
        if use_ttl:
            with self._lock:
                self._response_cache[platform] = (time.monotonic(), copy.deepcopy(result))
        return result
