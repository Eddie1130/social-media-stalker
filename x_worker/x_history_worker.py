#!/usr/bin/env python3
"""Metadata-only historical worker used by the native X monitor.

The Node worker owns the durable queue and all media downloads. This process owns
only twscrape calls and the per-account SQLite checkpoints / JSONL exports.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import threading

import x_account_pool


@contextlib.contextmanager
def _graceful_sigterm():
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _on_sigterm(_signum, _frame):
        raise KeyboardInterrupt

    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _has_required_cookies(raw: object) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        parsed = json.loads(raw)
    except ValueError:
        return False
    return isinstance(parsed, dict) and bool(parsed.get("auth_token")) and bool(parsed.get("ct0"))


def pool_status(
    db_path: Path | str,
    *,
    now: datetime | None = None,
    endpoint: str | None = None,
    detail: bool = False,
) -> dict:
    """Read counts without opening sessions, returning identities, or creating DBs."""
    path = Path(db_path).expanduser().absolute()
    counts = {"total": 0, "active": 0, "inactive": 0, "locked": 0, "available": 0}
    if path.is_symlink():
        raise ValueError("X_ACCOUNTS_DB_INVALID")
    if not path.exists():
        result = {"status": "missing", **counts}
        if detail:
            result["slots"] = []
        return result
    if not path.is_file():
        raise ValueError("X_ACCOUNTS_DB_INVALID")
    try:
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            connection.execute("PRAGMA busy_timeout=5000")
            if detail:
                cols = {row[1] for row in connection.execute("PRAGMA table_info(accounts)").fetchall()}
                select = [
                    "active",
                    "locks",
                    "cookies" if "cookies" in cols else "NULL",
                    "proxy" if "proxy" in cols else "NULL",
                    "error_msg" if "error_msg" in cols else "NULL",
                    "last_used" if "last_used" in cols else "NULL",
                ]
                rows = connection.execute(f"SELECT {', '.join(select)} FROM accounts ORDER BY rowid").fetchall()
            else:
                rows = connection.execute("SELECT active, locks FROM accounts").fetchall()
        finally:
            connection.close()
        now = now or datetime.now(timezone.utc)
        ready_times = []
        slots = []
        for idx, row in enumerate(rows, start=1):
            active, locks_json = row[0], row[1]
            counts["total"] += 1
            if not active:
                counts["inactive"] += 1
                if not detail:
                    continue
            invalid_locks = False
            try:
                locks = json.loads(locks_json) if locks_json else {}
                if not isinstance(locks, dict):
                    raise ValueError("X_ACCOUNTS_DB_INVALID")
            except (ValueError, TypeError):
                if active:
                    raise
                locks = {}
                invalid_locks = True
            locked = False
            active_lock_count = 0
            ready_at = now
            values = [locks.get(endpoint)] if endpoint is not None else locks.values()
            for value in values:
                until = x_account_pool._parse_lock_time(value)
                if until is None:
                    continue
                if until > now:
                    locked = True
                    active_lock_count += 1
                    ready_at = max(ready_at, until)
            if active:
                counts["active"] += 1
                counts["locked"] += int(locked)
                ready_times.append(ready_at)
            if detail:
                cookies_raw, proxy_raw, error_raw, last_used_raw = row[2], row[3], row[4], row[5]
                last_used = (
                    last_used_raw.strip()
                    if isinstance(last_used_raw, str) and 0 < len(last_used_raw.strip()) <= 64
                    else None
                )
                slots.append(
                    {
                        "index": idx,
                        "active": bool(active),
                        "locked": bool(locked) if active else False,
                        "activeLocks": active_lock_count,
                        **({"invalidLocks": True} if invalid_locks else {}),
                        "nextUnlockAt": int(ready_at.timestamp() * 1000) if active and locked else None,
                        "hasCookies": _has_required_cookies(cookies_raw),
                        "hasProxy": bool(isinstance(proxy_raw, str) and proxy_raw.strip()),
                        "errorCategory": x_account_pool.classify_error_msg(error_raw),
                        "lastUsed": last_used,
                    }
                )
        counts["available"] = counts["active"] - counts["locked"]
        next_available = int(min(ready_times).timestamp() * 1000) if ready_times and not counts["available"] else None
        result = {"status": "ready" if counts["active"] else "unavailable", **counts, "nextAvailableAt": next_available}
        if detail:
            result["slots"] = slots
        return result
    except (sqlite3.Error, TypeError, ValueError) as error:
        raise ValueError("X_ACCOUNTS_DB_INVALID") from error


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    sync = commands.add_parser("sync-status", help="Sync configured cookie file before reading pool counts")
    sync.add_argument("--accounts-db", required=True)
    status = commands.add_parser("status", help="Print credential-free account pool counts")
    status.add_argument("--accounts-db", required=True)
    status.add_argument("--endpoint", help="Optional twscrape endpoint name to evaluate per-endpoint lock status")
    status.add_argument("--detail", action="store_true", help="Include anonymized per-slot diagnostics without usernames or credentials")
    import_cookie = commands.add_parser(
        "import-cookie",
        aliases=["add-cookie"],
        help="Safely import or refresh account cookies while preserving endpoint cooldown locks",
    )
    import_cookie.add_argument("--accounts-db", required=True)
    import_cookie.add_argument("--account", required=True, help="Local pool account identifier (e.g. archive01)")
    import_cookie.add_argument("--cookie-file", help="Path to Netscape/JSON/header cookie file; reads stdin if omitted")
    import_cookie.add_argument("--proxy", help="Optional per-account proxy URL (http/https/socks5/socks5h) or 'none' to clear")
    import_cookie.add_argument("--user-agent", dest="user_agent", help="Optional fixed User-Agent string for this account")
    history = commands.add_parser("history", help="Resume date-windowed historical metadata scraping")
    history.add_argument("--username", required=True)
    history.add_argument("--accounts-db", required=True)
    history.add_argument("--out", required=True)
    history.add_argument("--progress", required=True)
    history.add_argument("--start")
    history.add_argument("--end", required=True, help="Exclusive UTC end date, fixed by the queue")
    alt_backfill = commands.add_parser(
        "alt-backfill",
        help="Metadata-only image ALT backfill for archived X posts without re-downloading images",
    )
    alt_backfill.add_argument("--username", required=True)
    alt_backfill.add_argument("--root", required=True, help="Archive root directory containing x/<username>/posts/")
    alt_backfill.add_argument("--accounts-db", required=True)
    alt_backfill.add_argument("--state", help="Optional checkpoint JSON file for resumable backfill")
    alt_backfill.add_argument("--post-id", action="append", dest="post_ids", help="Restrict backfill to specific status ID(s)")
    alt_backfill.add_argument("--limit", type=int, default=0, help="Maximum posts to check in this run (0 = unlimited)")
    alt_backfill.add_argument("--force", action="store_true", help="Re-check posts even if ALT or checkpoint already exists (still non-regressive)")
    alt_backfill.add_argument("--dry-run", action="store_true", help="Verify and lookup without writing post manifests")
    return cli


def sync_configured_cookie(db_path):
    cookie_file = os.environ.get("X_COOKIE_FILE")
    if cookie_file:
        x_account_pool.sync_cookie_file(
            db_path,
            cookie_file,
            username=os.environ.get("X_COOKIE_ACCOUNT") or None,
        )


def run_import_cookie(args) -> int:
    try:
        proxy = getattr(args, "proxy", None)
        user_agent = getattr(args, "user_agent", None)
        if args.cookie_file:
            # Explicit CLI import always validates paths, refreshes cookies while preserving locks, and updates the marker.
            result = x_account_pool.sync_cookie_file(
                args.accounts_db,
                args.cookie_file,
                username=args.account,
                force=True,
                proxy=proxy,
                user_agent=user_agent,
            )
        else:
            raw = (
                getpass.getpass("cookies (auth_token=...; ct0=...): ")
                if sys.stdin.isatty()
                else sys.stdin.read()
            )
            result = x_account_pool.upsert_account_cookies(
                args.accounts_db,
                args.account,
                raw,
                reactivate=True,
                proxy=proxy,
                user_agent=user_agent,
            )
        print(json.dumps(result))
        return 0
    except (OSError, ValueError) as error:
        reason = str(error) if isinstance(error, ValueError) and str(error).startswith("X_") else "X_COOKIE_IMPORT_FAILED"
        print(json.dumps({"status": "failed", "reason": reason}))
        return 1


def run_history(args) -> int:
    # Library logging can contain account names and upstream response bodies.
    # The parent receives only the allowlisted progress JSON and this summary.
    os.environ["TWS_LOG_LEVEL"] = "CRITICAL"
    os.environ["TWS_TELEMETRY"] = "0"
    import x_archive

    cli_args = [args.username, "--accounts-db", args.accounts_db, "--out", args.out,
                "--progress", args.progress, "--end", args.end]
    if args.start:
        cli_args.extend(["--start", args.start])
    if os.environ.get("X_HISTORY_MODE"):
        cli_args.extend(["--mode", os.environ["X_HISTORY_MODE"]])
    if os.environ.get("X_HISTORY_JITTER_MIN"):
        cli_args.extend(["--jitter-min", os.environ["X_HISTORY_JITTER_MIN"]])
    if os.environ.get("X_HISTORY_JITTER_MAX"):
        cli_args.extend(["--jitter-max", os.environ["X_HISTORY_JITTER_MAX"]])
    if os.environ.get("X_HISTORY_MAX_CONSECUTIVE_FAILURES"):
        cli_args.extend(["--max-consecutive-failures", os.environ["X_HISTORY_MAX_CONSECUTIVE_FAILURES"]])
    archive_args = x_archive.make_parser().parse_args(cli_args)
    try:
        sync_configured_cookie(args.accounts_db)
        pool = pool_status(args.accounts_db)
        if not pool["active"]:
            raise ValueError("X_NO_ACCOUNT_AVAILABLE")
        with _graceful_sigterm(), open(os.devnull, "w") as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
            summary = asyncio.run(x_archive.async_main(archive_args))
        allowed = ("status", "posts", "window_status_counts", "official_counts", "coverage_breakdown")
        result = {key: summary[key] for key in allowed if key in summary}
        print(json.dumps(result))
        return 2 if summary["status"] == "partial" else 0
    except KeyboardInterrupt:
        reason = "X_HISTORY_INTERRUPTED"
        x_archive.write_progress(args.progress, {"status": "interrupted", "stage": "stopped", "username": args.username, "reason": reason})
        print(json.dumps({"status": "interrupted", "reason": reason}))
        return 130
    except Exception as error:
        reason = x_archive.failure_reason(error)
        status = "needs_start" if reason == "X_START_DATE_REQUIRED" else "failed"
        previous = {}
        try:
            previous = json.loads(Path(args.progress).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        x_archive.write_progress(args.progress, {**previous, "status": status, "stage": "stopped", "username": args.username, "end": args.end, "reason": reason})
        print(json.dumps({"status": status, "reason": reason}))
        return 1


def run_alt_backfill(args) -> int:
    os.environ["TWS_LOG_LEVEL"] = "CRITICAL"
    os.environ["TWS_TELEMETRY"] = "0"
    import x_alt_backfill
    import x_archive

    try:
        sync_configured_cookie(args.accounts_db)
        pool = pool_status(args.accounts_db)
        if not pool["active"]:
            raise ValueError("X_NO_ACCOUNT_AVAILABLE")
        with _graceful_sigterm(), open(os.devnull, "w") as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
            result = asyncio.run(
                x_alt_backfill.backfill_account_alt(
                    root=args.root,
                    username=args.username,
                    accounts_db=args.accounts_db,
                    state_file=args.state,
                    post_ids=args.post_ids,
                    limit=args.limit,
                    force=args.force,
                    dry_run=args.dry_run,
                )
            )
        print(json.dumps(result))
        return 2 if result.get("status") == "partial" else 0
    except KeyboardInterrupt:
        print(json.dumps({"status": "interrupted", "reason": "X_ALT_BACKFILL_INTERRUPTED"}))
        return 130
    except Exception as error:
        reason = x_archive.failure_reason(error)
        print(json.dumps({"status": "failed", "reason": reason}))
        return 1


def main() -> int:
    args = parser().parse_args()
    if args.command == "history":
        return run_history(args)
    if args.command in ("import-cookie", "add-cookie"):
        return run_import_cookie(args)
    if args.command == "alt-backfill":
        return run_alt_backfill(args)
    try:
        if args.command == "sync-status":
            sync_configured_cookie(args.accounts_db)
        endpoint = getattr(args, "endpoint", None)
        detail = bool(getattr(args, "detail", False))
        kwargs = {}
        if endpoint is not None:
            kwargs["endpoint"] = endpoint
        if detail:
            kwargs["detail"] = True
        status = pool_status(args.accounts_db, **kwargs)
        print(json.dumps(status))
        return 0
    except (ValueError, OSError, sqlite3.Error):
        print(json.dumps({"status": "failed", "reason": "X_ACCOUNTS_DB_INVALID"}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
