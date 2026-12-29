"""Independent durable catalog scheduler; never shares LIVE recording threads."""

from concurrent.futures import ThreadPoolExecutor, Future, wait, FIRST_COMPLETED
from contextlib import nullcontext, suppress
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
import re
import random
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import traceback

from catalog_relationships import DEFAULT_COOLDOWN_SECONDS, DEFAULT_MAX_DAILY_SCANS, TikTokRelationships
from catalog_relationship_trace import RelationshipTrace
from catalog_errors import classify_failure, safe_diagnostic, sqlite_busy
from catalog_fetch_policy import CHALLENGES, FetchPolicy
from catalog_metrics import record, snapshot as metrics_snapshot
from catalog_provider import POST_REQUEST_GAP_MS, checked_cursor, identifier, media_url
from catalog_media import delivery_parts
from catalog_layout import migrate_media_layout, account_media, find_media_file
from archive_links import ensure_archive_link
from worker import atomic, cookies, subscriptions, needs_attention

KINDS = ("story", "post", "repost", "profile", "like")
PERIOD = {"post": 300, "repost": 300, "story": 120, "profile": 1800, "like": 600}
POST_POLL_TEST_INTERVAL = int(os.getenv("TIKTOK_CATALOG_POST_POLL_TEST_SECONDS", "0"))
STOP = threading.Event()
SAFE_REASON_RE = re.compile(r"TIKTOK_[A-Z0-9_]{1,64}")


def atomic_text(file, text):
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_name(file.name + "." + str(threading.get_ident()) + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(file)
    finally:
        tmp.unlink(missing_ok=True)


def now_ms():
    return int(time.time() * 1000)


def format_jst(ms):
    if not isinstance(ms, (int, float)) or ms <= 0:
        return ""
    return datetime.fromtimestamp(ms / 1000, timezone(timedelta(hours=9))).strftime(
        "%Y-%m-%d %H:%M:%S JST"
    )


def format_content_message(username, kind, item, observed_at, url=None):
    iid = item.get("id") or ""
    media_type = f"[TikTok {kind.title()}]"
    published = format_jst(item.get("publishedAt") or 0)
    captured = format_jst(observed_at)
    caption = item.get("caption") or ""
    author = item.get("author") or ""
    if kind == "profile":
        lines = [
            f"@{username}",
            media_type,
            f"Captured: {captured}" if captured else "Captured: Unknown",
            caption,
            url or f"https://www.tiktok.com/@{username}",
        ]
        return "\n".join(line for line in lines if line)
    if kind in ("repost", "like"):
        lines = [
            f"@{username}",
            media_type,
            iid,
            f"Captured: {captured}" if captured else "Captured: Unknown",
            f"Original: {published}" if published else "",
            f"Author: @{author}" if author else "",
            caption,
            url or (f"https://www.tiktok.com/@{author or '_'}/video/{iid}" if iid else ""),
        ]
        return "\n".join(line for line in lines if line)
    lines = [
        f"@{username}",
        media_type,
        iid,
        published or "Published: Unknown",
        caption,
        url or (f"https://www.tiktok.com/@{author or '_'}/video/{iid}" if iid else ""),
    ]
    return "\n".join(line for line in lines if line)


def invoke_provider(request, timeout):
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).with_name("catalog_provider.py"))],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    try:
        output, _ = proc.communicate(json.dumps(request), timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        return {"error": "TIKTOK_PROVIDER_TIMEOUT"}
    try:
        value = json.loads(output)
    except ValueError:
        return {"error": "TIKTOK_PROVIDER_RESPONSE_INVALID"}
    if not isinstance(value, dict) or proc.returncode and not value.get("error"):
        return {"error": "TIKTOK_PROVIDER_FAILED"}
    return value


def _anonymous_post(kind):
    return kind == "post" and os.getenv("TIKTOK_CATALOG_ANONYMOUS_POSTS", "1") == "1"


def provider(name, kind, cursor="0", item_id=None):
    anonymous = _anonymous_post(kind)
    request = {
        "username": name, "kind": kind, "cursor": cursor,
        "cookies": {} if anonymous else cookies(),
    }
    if item_id:
        request["itemId"] = item_id
    # The subprocess browser always opens the persistent login profile.
    browser_enabled = not anonymous and os.getenv("TIKTOK_CATALOG_BROWSER", "1") == "1"
    prefer_browser = browser_enabled and (
        Path(os.getenv("TIKTOK_CATALOG_PROFILE", "/data/catalog-profile"))
        / ".cookie-version"
    ).exists()
    request["browser"] = prefer_browser
    value = invoke_provider(request, 120 if prefer_browser else 90)
    if value.get("error") and browser_enabled:
        request["browser"] = not prefer_browser
        value = invoke_provider(request, 90 if prefer_browser else 120)
    if value.get("error"):
        reason = value["error"]
        raise RuntimeError(
            reason
            if isinstance(reason, str)
            and reason.startswith("TIKTOK_")
            and reason.replace("_", "").isalnum()
            else "TIKTOK_PROVIDER_FAILED"
        )
    return value


def _browser_closed(error):
    message = str(error).lower()
    return type(error).__name__ == "TargetClosedError" or any(
        marker in message for marker in (
            "connection closed", "target crashed", "page crashed", "browser has been closed",
        )
    )


class SessionProvider:
    """Reuse one browser across types/targets rather than creating a new identity per page."""

    def __init__(self):
        from catalog_regular_browser import nav_snapshot

        # One SessionProvider owns the worker process. Measure constructor
        # completion separately from Chromium spawning before a failed startup.
        self._nav_start = nav_snapshot()
        self._launches = self._launch_failures = self._close_failures = 0
        self._closes = {}
        self._queries = {}
        self.policy = FetchPolicy.from_env()
        self.browser = None
        self.name = None
        self.manual_required = False
        self.anonymous_manual_required = False
        self.opened_at = None
        self.last_activity_at = None
        self.auth_restore_pending = False
        self.max_age = int(os.getenv("TIKTOK_CATALOG_BROWSER_MAX_AGE_SECONDS", "3600"))
        if self.max_age != 0 and not 300 <= self.max_age <= 86400:
            raise ValueError("TIKTOK_INVALID_BROWSER_MAX_AGE")
        self.idle_release_seconds = int(os.getenv("CHROMIUM_IDLE_RELEASE_SECONDS", "180"))
        if self.idle_release_seconds != 0 and not 30 <= self.idle_release_seconds <= 86400:
            raise ValueError("TIKTOK_INVALID_IDLE_RELEASE_SECONDS")
        self.page_idle_seconds = int(os.getenv("TIKTOK_CATALOG_PAGE_IDLE_SECONDS", "30"))
        if not 0 <= self.page_idle_seconds <= 600:
            raise ValueError("TIKTOK_INVALID_PAGE_IDLE_SECONDS")
        self.max_rss_mb = int(os.getenv("TIKTOK_CATALOG_BROWSER_MAX_RSS_MB", "768"))
        if self.max_rss_mb != 0 and not 256 <= self.max_rss_mb <= 4096:
            raise ValueError("TIKTOK_INVALID_BROWSER_MAX_RSS_MB")
        staged = os.getenv("TIKTOK_CATALOG_STAGED_RECLAIM", "0")
        if staged not in ("0", "1"):
            raise ValueError("TIKTOK_INVALID_STAGED_RECLAIM")
        self.staged_reclaim = staged == "1"
        verify = os.getenv("TIKTOK_CATALOG_VERIFY_REUSE", "0")
        if verify not in ("0", "1"):
            raise ValueError("TIKTOK_INVALID_VERIFY_REUSE")
        self.verify_reuse = verify == "1"
        self._reclaim = {"triggers": 0, "parks": 0, "failures": 0}
        self._reclaim_pending = False

    def lifecycle_snapshot(self):
        """Bounded worker-lifetime counters. CPU excludes Chromium and the driver."""
        from catalog_regular_browser import nav_snapshot

        return {
            "launches": self._launches,
            "launchFailures": self._launch_failures,
            "closeFailures": self._close_failures,
            "closes": self._closes.copy(),
            "reclaim": self._reclaim.copy(),
            "navigation": {
                key: value - self._nav_start[key] for key, value in nav_snapshot().items()
            },
            "queries": {
                kind: {
                    "count": counts["count"],
                    "errors": counts["errors"],
                    "elapsedMs": counts["elapsedNs"] // 1_000_000,
                    "pythonCpuMs": counts["cpuNs"] // 1_000_000,
                    "pageReuses": counts["pageReuses"],
                }
                for kind, counts in self._queries.items()
            },
        }

    def _confirmed_pss_mb(self):
        if not self.browser or not self.max_rss_mb:
            return None
        probe = getattr(self.browser, "memory_rss_mb", None)
        if not callable(probe):
            return None
        rss_mb = probe()
        if not isinstance(rss_mb, (int, float)) or rss_mb < self.max_rss_mb:
            return None
        # RSS counts shared pages once per process. Confirm before recycling.
        confirm = getattr(self.browser, "memory_pss_mb", None)
        pss_mb = confirm() if callable(confirm) else None
        return pss_mb if isinstance(pss_mb, (int, float)) else None

    def _pss_cooling_down(self, now):
        cooling_down = getattr(self.browser, "pss_cooling_down", None)
        return callable(cooling_down) and cooling_down(now) is True

    def _soft_pressure(self, pss_mb):
        return pss_mb is not None and pss_mb >= 0.9 * self.max_rss_mb

    def __call__(self, name, kind, cursor="0", item_id=None):
        if kind not in KINDS and kind not in ("followers", "following"):
            raise ValueError("TIKTOK_QUERY_INVALID")
        counts = self._queries.setdefault(kind, {
            "count": 0, "errors": 0, "elapsedNs": 0, "cpuNs": 0, "pageReuses": 0,
        })
        started = time.perf_counter_ns()
        cpu_started = time.process_time_ns()
        scheduled_post = kind == "post" and item_id is None
        single_attempt = scheduled_post and (POST_POLL_TEST_INTERVAL > 0 or POST_REQUEST_GAP_MS > 0)
        try:
            if self.manual_required or (self.anonymous_manual_required and _anonymous_post(kind)):
                raise RuntimeError("TIKTOK_CAPTCHA_REQUIRED")
            if self.policy.mode_for(kind, name) != "browser":
                return self._candidate(name, kind, cursor, item_id)
            for attempt in range(2):
                try:
                    return self._query(name, kind, cursor, item_id)
                except Exception as error:
                    failure = classify_failure(error)
                    if failure.category == "transport":
                        self.recover(failure)
                        raise
                    if scheduled_post and failure.category == "empty_response":
                        # The owner schedules the next attempt using the persisted backoff.
                        raise
                    if single_attempt or attempt or not failure.retryable or STOP.is_set():
                        raise
                    if failure.category == "empty_response":
                        time.sleep(random.uniform(1, 3))
        except Exception:
            counts["errors"] += 1
            raise
        finally:
            # Account once per scheduler job, including any internal retries.
            elapsed = time.perf_counter_ns() - started
            counts["count"] += 1
            counts["elapsedNs"] += elapsed
            counts["cpuNs"] += time.process_time_ns() - cpu_started
            record("browser_query", elapsed / 1_000_000, {"platform": "tt", "kind": kind})

    def _candidate(self, name, kind, cursor, item_id):
        from catalog_provider import fetch_page

        anonymous_identity = _anonymous_post(kind)

        def http(attempt):
            anonymous = _anonymous_post(kind)
            attempt.check_identity(anonymous)
            request = {
                "username": name, "kind": kind, "cursor": cursor,
                "cookies": {} if anonymous else cookies(),
            }
            if item_id is not None:
                request["itemId"] = item_id
            return fetch_page(request, attempt=attempt)

        def browser(attempt):
            attempt.check_identity(_anonymous_post(kind))
            if os.getenv("TIKTOK_CATALOG_BROWSER", "1") != "1":
                raise RuntimeError("TIKTOK_BROWSER_DISABLED")
            return self._query(name, kind, cursor, item_id, attempt=attempt)

        try:
            return self.policy.run(
                kind, name=name, anonymous=anonymous_identity, http=http, browser=browser,
                cursor=cursor, item_id=item_id,
            )
        except Exception as error:
            failure = classify_failure(error)
            if str(error) in CHALLENGES or failure.category in ("captcha", "auth"):
                if anonymous_identity:
                    self.anonymous_manual_required = True
                else:
                    self.manual_required = True
                if self.browser and self.browser.anonymous is anonymous_identity:
                    with suppress(Exception):
                        self.close("challenge")
            elif failure.category == "transport":
                self.recover(failure)
            raise

    def recover(self, failure=None):
        try:
            self.close("transport" if failure else "park")
        except Exception:
            # The browser subprocess owner will reap the entire process group.
            pass
        finally:
            self.browser = self.name = self.opened_at = None
        record("browser_restart", 1, {"platform": "tt", "reason": "transport" if failure else "park"})

    def _query(self, name, kind, cursor="0", item_id=None, *, attempt=None):
        reclaim = self._reclaim_pending
        self._reclaim_pending = False
        if os.getenv("TIKTOK_CATALOG_BROWSER", "1") != "1":
            return provider(name, kind, cursor, item_id)
        if self.manual_required:
            raise RuntimeError("TIKTOK_CAPTCHA_REQUIRED")
        from catalog_regular_browser import RegularBrowserTransport
        from catalog_provider import fetch_page

        anonymous = _anonymous_post(kind)
        if attempt is not None:
            attempt.check_identity(anonymous)
        relationship = kind in ("followers", "following")
        allow_post_list = kind == "post" and item_id is None
        session_cookies = {} if anonymous else cookies()
        trace_enabled = relationship and os.getenv("TIKTOK_RELATIONSHIP_TRACE", "1") == "1"
        fresh_mode = relationship and os.getenv("TIKTOK_RELATIONSHIP_FRESH_BROWSER", "0") == "1"
        try:
            if fresh_mode and self.browser is not None:
                self.close("fresh")
            if self.browser is not None:
                now_mono = time.monotonic()
                if self.max_age and self.opened_at is not None and now_mono - self.opened_at >= self.max_age:
                    self.close("age")
                else:
                    cooling = reclaim and self._pss_cooling_down(now_mono)
                    pss_mb = self._confirmed_pss_mb()
                    if pss_mb is not None and pss_mb >= self.max_rss_mb:
                        self.close("memory")
                        record("browser_restart", 1, {"platform": "tt", "reason": "memory"})
                    elif reclaim and (not cooling or pss_mb is not None):
                        reclaim = self._soft_pressure(pss_mb)
            if self.browser is None:
                extra = {"allow_relationship_assets": True} if relationship else {}
                if trace_enabled:
                    extra["relationship_trace"] = RelationshipTrace(
                        fresh_browser=True, browser_age_s=0, scan_index=1
                    )
                try:
                    self.browser = RegularBrowserTransport(
                        name, session_cookies, anonymous=anonymous, allow_post_list=allow_post_list,
                        **extra,
                    )
                except Exception:
                    self._launch_failures += 1
                    raise
                self._launches += 1
                if attempt is not None:
                    attempt.check_identity(self.browser.anonymous)
                if relationship:
                    self.browser.relationship_scans = 1
                self.name = name
                self.opened_at = time.monotonic()
                self.auth_restore_pending = anonymous
            else:
                self.browser.allow_post_list = allow_post_list
                self.browser.allow_relationship_assets = relationship
                if trace_enabled:
                    opened_mono = getattr(self.browser, "opened_monotonic", None)
                    if not isinstance(opened_mono, (int, float)):
                        opened_mono = self.opened_at if isinstance(self.opened_at, (int, float)) else time.monotonic()
                    age_s = max(0, int(time.monotonic() - opened_mono))
                    prev_scans = getattr(self.browser, "relationship_scans", 0)
                    scan_index = (prev_scans if isinstance(prev_scans, int) else 0) + 1
                    self.browser.relationship_scans = scan_index
                    self.browser.relationship_trace = RelationshipTrace(
                        fresh_browser=False, browser_age_s=age_s, scan_index=scan_index
                    )
                self.browser.resume()
                try:
                    switched = self.browser.select_anonymous(anonymous)
                    if attempt is not None:
                        attempt.check_identity(self.browser.anonymous)
                except Exception as error:
                    # Discard even a live, partially guarded page. Cleanup must
                    # not mask the original failure before __call__ accounts for it.
                    with suppress(Exception):
                        self.close("transport" if _browser_closed(error) else "identity")
                    if _browser_closed(error) and classify_failure(error).category in ("transport", "parse_contract"):
                        raise RuntimeError("TIKTOK_BROWSER_TRANSPORT_FAILED") from None
                    raise
                # Idle park can already have switched back to a blank login page.
                if switched:
                    self.name = None
                    self.auth_restore_pending = True
                if not anonymous and self.auth_restore_pending:
                    self.browser.restore_cookies(
                        Path(os.getenv("TIKTOK_CATALOG_PROFILE", "/data/catalog-profile")),
                        session_cookies,
                    )
                    self.auth_restore_pending = False
                if relationship and self.name is not None:
                    self.browser.park()
                    self.name = None
                if self.name != name or kind == "profile" or relationship:
                    # Never turn a reusable query into another platform request.
                    # An anonymous park can switch identity, so only replace
                    # authenticated pages already due for navigation.
                    if (reclaim and self.name is not None and not relationship
                            and not anonymous and self.browser.anonymous is False):
                        try:
                            self.browser.park()
                        except Exception:
                            self._reclaim["failures"] += 1
                            with suppress(Exception):
                                self.close("park")
                            raise RuntimeError("TIKTOK_BROWSER_TRANSPORT_FAILED") from None
                        self._reclaim["parks"] += 1
                    self.name = None
                    self.browser.navigate(name)
                    self.name = name
                else:
                    if self.verify_reuse:
                        self.browser.verify_reuse(name, anonymous, item_id=item_id)
                    if kind in self._queries:
                        self._queries[kind]["pageReuses"] += 1
            request = {
                "username": name,
                "kind": kind,
                "cursor": cursor,
                "cookies": session_cookies,
            }
            if item_id:
                request["itemId"] = item_id
            if kind == "profile" and attempt is not None:
                result = fetch_page(request, self.browser, profile_trial=True)
            elif kind in ("post", "story", "repost") and attempt is not None and not item_id:
                result = fetch_page(request, self.browser, list_trial=True)
            else:
                result = fetch_page(request, self.browser)
            if relationship and result["diagnostics"]["reason"] == "captcha_required":
                self.manual_required = True
            return result
        except Exception as error:
            if str(error) == "TIKTOK_FETCH_IDENTITY_INVALID":
                with suppress(Exception):
                    self.close("identity")
            elif attempt is not None and str(error) in CHALLENGES:
                with suppress(Exception):
                    self.close("challenge")
            elif str(error) == "TIKTOK_CAPTCHA_REQUIRED":
                self.manual_required = True
            elif self.browser:
                broken = _browser_closed(error)
                try:
                    broken = broken or self.browser.page.is_closed()
                except Exception:
                    broken = True
                if broken:
                    try:
                        self.close("transport")
                    finally:
                        self.browser = self.name = None
                    raise RuntimeError("TIKTOK_BROWSER_TRANSPORT_FAILED") from None
            raise
        finally:
            if self.browser:
                if self.manual_required:
                    self.close("challenge")
                else:
                    try:
                        self.browser.allow_relationship_assets = False
                        self.browser.relationship_trace = None
                        if relationship:
                            self.browser.park()
                            self.name = None
                        else:
                            self.browser.pause()
                        self.last_activity_at = time.monotonic()
                    except Exception:
                        self.close("transport")
                        raise RuntimeError("TIKTOK_BROWSER_TRANSPORT_FAILED") from None

    def idle(self):
        if not self.browser:
            return
        now = time.monotonic()
        if (
            self.idle_release_seconds
            and self.last_activity_at is not None
            and now - self.last_activity_at >= self.idle_release_seconds
        ):
            self.close("idle")
            return
        if self.max_age and self.opened_at is not None and now - self.opened_at >= self.max_age:
            self.close("age")
            return
        # An idle RSS scan cannot trigger recycling until PSS is available.
        skip_rss = self._pss_cooling_down(now)
        pss_mb = None if skip_rss else self._confirmed_pss_mb()
        if pss_mb is not None and pss_mb >= self.max_rss_mb:
            self.close("memory")
            record("browser_restart", 1, {"platform": "tt", "reason": "memory"})
            return
        if self.name is None:
            return
        # Reuse the hard guard's sample. A separate soft probe would consume
        # the PSS cooldown and could delay a hard recycle on the next query.
        if self.last_activity_at is not None and now - self.last_activity_at < self.page_idle_seconds:
            if self.staged_reclaim and not skip_rss:
                pending = self.browser.anonymous is False and self._soft_pressure(pss_mb)
                if pending and not self._reclaim_pending:
                    self._reclaim["triggers"] += 1
                self._reclaim_pending = pending
            return
        self._reclaim_pending = False
        self.name = None
        try:
            self.browser.park()
        except Exception:
            self.recover()

    def close(self, reason="shutdown"):
        try:
            if self.browser:
                if reason not in ("idle", "age", "memory", "transport", "challenge",
                                  "fresh", "shutdown", "identity", "park"):
                    reason = "other"
                self._closes[reason] = self._closes.get(reason, 0) + 1
                self.browser.close()
        except Exception:
            self._close_failures += 1
            raise
        finally:
            self.browser = None
            self.name = self.opened_at = self.last_activity_at = None
            self.auth_restore_pending = False
            self._reclaim_pending = False


def safe_file(root, relative):
    file = (root / relative).resolve()
    if not file.is_relative_to(root.resolve()) or file.is_symlink():
        raise RuntimeError("TIKTOK_ARCHIVE_PATH_INVALID")
    return file


def download(url, file, kind, session=None, headers=None):
    if session is None:
        import requests

        session_ctx = requests.Session()
    else:
        session_ctx = nullcontext(session)
    url = media_url(url)
    with session_ctx as client:
        # Every redirect is validated before making the next request. Never attach TikTok cookies.
        for _ in range(6):
            response = client.get(
                url,
                stream=True,
                timeout=(15, 30),
                allow_redirects=False,
                headers={
                    "Referer": "https://www.tiktok.com/",
                    "User-Agent": "Mozilla/5.0",
                    **{
                        k: v
                        for k, v in (headers or {}).items()
                        if k in ("User-Agent", "Referer")
                    },
                },
            )
            if response.status_code in (301, 302, 303, 307, 308):
                from urllib.parse import urljoin

                following = response.headers.get("Location", "")
                response.close()
                url = media_url(urljoin(url, following))
                continue
            break
        else:
            raise RuntimeError("TIKTOK_MEDIA_REDIRECT_LIMIT")
        try:
            response.raise_for_status()
        except Exception:
            response.close()
            raise
        file.parent.mkdir(parents=True, exist_ok=True)
        part = file.with_suffix(".part")
        count = 0
        started = time.monotonic()
        try:
            with part.open("wb") as out:
                for chunk in response.iter_content(256 * 1024):
                    if STOP.is_set() or time.monotonic() - started > 180:
                        raise RuntimeError("TIKTOK_DOWNLOAD_INTERRUPTED")
                    count += len(chunk)
                    if count > 20_000_000_000:
                        raise RuntimeError("TIKTOK_MEDIA_TOO_LARGE")
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            with part.open("rb") as inp:
                magic = inp.read(32)
            if count < 12:
                raise RuntimeError("TIKTOK_MEDIA_INCOMPLETE")
            if kind == "video":
                ext = "mp4" if b"ftyp" in magic[:20] else None
            else:
                ext = (
                    "jpg"
                    if magic.startswith(b"\xff\xd8\xff")
                    else (
                        "png"
                        if magic.startswith(b"\x89PNG\r\n\x1a\n")
                        else (
                            "webp"
                            if magic.startswith(b"RIFF") and magic[8:12] == b"WEBP"
                            else None
                        )
                    )
                )
            if not ext:
                raise RuntimeError("TIKTOK_MEDIA_SIGNATURE_INVALID")
            destination = file.with_suffix("." + ext)
            part.replace(destination)
            record("media_download",(time.monotonic()-started)*1000,{"platform":"tt","outcome":"ok"})
            record("media_bytes",count,{"platform":"tt"})
            return destination
        finally:
            response.close()
            part.unlink(missing_ok=True)


class Catalog:
    def __init__(
        self,
        root,
        state_dir,
        control,
        fetcher=provider,
        downloader=download,
        clock=now_ms,
        sqlite_timeout=5,
    ):
        self.root, self.state_dir, self.control = (
            Path(root).resolve(),
            Path(state_dir),
            Path(control),
        )
        self.fetcher, self.downloader, self.clock = fetcher, downloader, clock
        self.relationship_fetcher = None
        self._next_post_poll_at = 0
        self.active_names = None
        self.health_snapshot = {"targets": {}, "pending": 0, "phase": "running"}
        self._health_lock = threading.Lock()
        self._health_stopped = False
        self.folder = self.state_dir / "tiktok/catalog"
        self.folder.mkdir(parents=True, exist_ok=True)
        os.chmod(self.folder, 0o700)
        file = self.folder / "catalog.sqlite"
        marker = file.with_suffix(".required")
        if marker.exists() and not file.exists():
            raise RuntimeError("TIKTOK_CATALOG_HISTORY_MISSING")
        self.db = sqlite3.connect(file, timeout=sqlite_timeout)
        self.db.execute(f"PRAGMA busy_timeout={int(sqlite_timeout * 1000)}")
        # Keep TRUNCATE instead of WAL so read-only (:ro) viewer/export containers can query without -shm write access.
        self.db.execute("PRAGMA journal_mode=TRUNCATE")
        self.db.execute("PRAGMA synchronous=NORMAL")
        os.chmod(file, 0o600)
        self.db.executescript(
            """
          CREATE TABLE IF NOT EXISTS targets(id TEXT PRIMARY KEY, folder TEXT UNIQUE NOT NULL);
          CREATE TABLE IF NOT EXISTS official_counts(target TEXT PRIMARY KEY REFERENCES targets(id), name TEXT NOT NULL, data TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS streams(name TEXT, kind TEXT, data TEXT NOT NULL, PRIMARY KEY(name,kind));
          CREATE TABLE IF NOT EXISTS items(target TEXT, kind TEXT, id TEXT, data TEXT NOT NULL, PRIMARY KEY(target,kind,id));
          CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY, data TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS manual_jobs(id TEXT PRIMARY KEY, attempts INTEGER, done INTEGER);
          CREATE INDEX IF NOT EXISTS items_work ON items(
            json_extract(data,'$.status'), coalesce(json_extract(data,'$.retryAt'),0));
          CREATE INDEX IF NOT EXISTS items_work_kind ON items(
            json_extract(data,'$.status'), kind, coalesce(json_extract(data,'$.retryAt'),0));
          CREATE INDEX IF NOT EXISTS items_counts ON items(
            json_extract(data,'$.status'), json_extract(data,'$.username'), kind);
        """
        )
        atomic(marker, {"required": True})
        migrate_media_layout(self.root, self.db, self.folder)

    def read_settings(self):
        file=self.control / "settings.json"
        stat=file.stat();key=(stat.st_ino,stat.st_mtime_ns,stat.st_size)
        if getattr(self,"_settings_key",None)==key:return self._settings_cache
        value = json.loads(file.read_text())
        if value.get("version") != 1:
            raise RuntimeError("TIKTOK_SETTINGS_INVALID")
        self._settings_key=key;self._settings_cache=value
        return value

    def target_recipients(self, settings, name, kind=None):
        result = []
        for uid in settings["allowedIds"]:
            sub = settings["users"].get(uid, {}).get("tiktokTargets", {}).get(name)
            if not sub:
                continue
            pref = sub.get("notifications", {}).get(kind, {})
            if kind == "like" and not pref.get("enabled", False):
                continue
            result.append(
                {
                    "userId": uid,
                    "generation": sub["generation"],
                    "joinedAt": sub["joinedAt"],
                    "monitorOnly": sub.get("monitorOnly", False),
                    "historyAt": sub.get("historyAt", 0),
                    "enabled": pref.get("enabled", True),
                    "since": pref.get("since", sub["joinedAt"]),
                }
            )
        return result

    def stream(self, name, kind):
        row = self.db.execute(
            "SELECT data FROM streams WHERE name=? AND kind=?", (name, kind)
        ).fetchone()
        return (
            json.loads(row[0])
            if row
            else {
                "baseline": False,
                "cursor": "0",
                "failures": 0,
                "nextAt": 0,
                "generations": {},
            }
        )

    def save_stream(self, name, kind, value):
        self.db.execute(
            "INSERT OR REPLACE INTO streams VALUES(?,?,?)",
            (name, kind, json.dumps(value)),
        )

    def folder_for(self, uid, name):
        row = self.db.execute(
            "SELECT folder FROM targets WHERE id=?", (uid,)
        ).fetchone()
        if row:
            return row[0]
        folder = name
        if self.db.execute(
            "SELECT 1 FROM targets WHERE folder=?", (folder,)
        ).fetchone():
            folder += "_" + uid
        self.db.execute("INSERT INTO targets VALUES(?,?)", (uid, folder))
        return folder

    def save_official_counts(self, uid, name, observation):
        if not isinstance(observation, dict) or observation.get("source") != "profile_query":
            return

        def valid(value):
            return type(value) is int and 0 <= value <= 2**53 - 1

        at = observation.get("observedAt")
        if not valid(at):
            return
        values = {key: observation[key] for key in ("posts", "likes", "followers", "following")
                  if valid(observation.get(key))}
        extra = observation.get("extra")
        extra = extra if isinstance(extra, dict) else {}
        hearts = extra.get("hearts")
        if not values and not valid(hearts):
            return
        row = self.db.execute("SELECT data FROM official_counts WHERE target=?", (uid,)).fetchone()
        counts = json.loads(row[0]) if row else {}
        field_times = counts.setdefault("fieldObservedAt", {})
        for key, value in values.items():
            if at >= field_times.get(key, 0):
                counts[key] = value
                field_times[key] = at
                if key == "followers":
                    counts.setdefault("extra", {})["approximateFollowers"] = extra.get("approximateFollowers") is True
        if valid(hearts) and at >= field_times.get("extra.hearts", 0):
            counts.setdefault("extra", {})["hearts"] = hearts
            field_times["extra.hearts"] = at
        if at >= counts.get("observedAt", 0):
            counts.update(observedAt=at, source="profile_query")
        self.db.execute(
            """INSERT INTO official_counts(target,name,data) VALUES(?,?,?)
               ON CONFLICT(target) DO UPDATE SET name=excluded.name,data=excluded.data""",
            (uid, name, json.dumps(counts)),
        )

    def notice(self, name, text, recipients, identity, notice_key=None, notice_kind=None):
        event = {
            "username": name,
            "kind": "notice",
            "at": self.clock(),
            "text": text,
            "files": [],
            "recipients": [
                {"userId": r["userId"], "generation": r["generation"]}
                for r in recipients
            ],
        }
        if notice_key:
            event.update(noticeKey=notice_key, noticeKind=notice_kind)
        key = hashlib.sha256(identity.encode()).hexdigest()
        self.db.execute(
            "INSERT OR IGNORE INTO outbox VALUES(?,?)", (key, json.dumps(event))
        )

    def post_poll_allowed(self, now):
        return now >= self._next_post_poll_at

    def poll(self, name, kind, settings):
        state, now = self.stream(name, kind), self.clock()
        paced_post = kind == "post" and POST_REQUEST_GAP_MS > 0
        if paced_post and not self.post_poll_allowed(now):
            return
        recipients = self.target_recipients(settings, name, kind)
        test_interval_ms = max(0, POST_POLL_TEST_INTERVAL) * 1000 if kind == "post" else 0
        requested = max((r["historyAt"] for r in recipients), default=0)
        if requested > state.get("historyAt", 0):
            state.update(historyAt=requested, backfill=True, cursor="0")
            if not test_interval_ms:
                state["nextAt"] = 0
        if now < state["nextAt"] or not recipients:
            return
        original_state = copy.deepcopy(state)
        try:
            try:
                result = self.fetcher(name, kind, state.get("cursor", "0"))
            finally:
                if paced_post:
                    self._next_post_poll_at = self.clock() + POST_REQUEST_GAP_MS
            uid = identifier(result["userId"])
            if state.get("userId") and state["userId"] != uid:
                raise RuntimeError("TIKTOK_ACCOUNT_ID_CHANGED")
            if (
                result.get("kind") != kind
                or result.get("username") != name
                or result.get("version") != 1
            ):
                raise RuntimeError("TIKTOK_PROVIDER_IDENTITY_INVALID")
            folder = self.folder_for(uid, name)
            if kind == "profile":
                profile = result["profile"]
                item = {
                    "id": hashlib.sha256(
                        json.dumps(profile, sort_keys=True).encode()
                    ).hexdigest(),
                    "authorId": uid,
                    "author": name,
                    "caption": f"Username: {profile['nickname']}\nBio: {profile['bio']}",
                    "publishedAt": 0,
                    "assets": [{"url": media_url(result["avatar"]), "type": "photo"}],
                    "profile": profile,
                }
                digest = item["id"]
                if digest == state.get("profileHash"):
                    rows = []
                else:
                    item["id"] = digest + "_" + str(now)
                    rows = [item]
                state["profileHash"] = digest
                more = False
            else:
                rows, more = result["items"], result["hasMore"]
                if (
                    not isinstance(rows, list)
                    or not isinstance(more, bool)
                    or more
                    and not rows
                ):
                    raise RuntimeError("TIKTOK_PROVIDER_PAGE_INVALID")
                if more:
                    next_cursor = checked_cursor(result.get("cursor"))
                    if next_cursor == checked_cursor(state.get("cursor", "0")):
                        raise RuntimeError("TIKTOK_PAGINATION_STALLED")
            monitor = all(r["monitorOnly"] for r in recipients) and kind in ("post", "repost", "like", "story")
            initial = monitor and not state["baseline"] and not state.get("backfill")
            frontier = set(state.get("head", []))
            overlap = any(item["id"] in frontier for item in rows)
            if state.get("cursor", "0") == "0":
                state["pendingHead"] = [item["id"] for item in rows]
            cutoff = min(r["joinedAt"] for r in recipients)
            reached_old = False
            all_known = bool(rows)
            for item in rows:
                iid = item["id"]
                if kind != "profile":
                    identifier(iid)
                if monitor and not state.get("backfill"):
                    published_at = item.get("publishedAt", 0) or 0
                    unresolved = bool(item.get("unresolvedReason")) or published_at == 0
                    old = kind in ("post", "story") and not unresolved and published_at < cutoff
                    if old or initial and kind in ("repost", "like"):
                        reached_old = iid == rows[-1]["id"]
                        continue
                    if iid in frontier and kind in ("repost", "like"):
                        break
                previous = self.db.execute(
                    "SELECT data FROM items WHERE target=? AND kind=? AND id=?",
                    (uid, kind, iid),
                ).fetchone()
                if previous:
                    record = json.loads(previous[0])
                    if item.get("unresolvedReason"):
                        if record["status"] == "unresolved":
                            record["item"] = item
                            record["reason"] = item["unresolvedReason"]
                    else:
                        if record["status"] in ("unresolved", "unavailable"):
                            record.update(
                                item=item,
                                status="pending",
                                reason=None,
                                failures=0,
                                retryAt=0,
                            )
                        # Refresh expiring URLs without changing original observation or recipients.
                        record["item"]["assets"] = item["assets"]
                        caption_changed = record["item"].get("caption") != item.get(
                            "caption"
                        )
                        record["item"]["caption"] = item.get("caption", "")
                        if caption_changed and record["status"] == "ready":
                            category = {
                                "post": "posts",
                                "repost": "reposts",
                                "story": "stories",
                                "profile": "profile",
                                "like": "likes",
                            }[kind]
                            destination = safe_file(
                                self.root,
                                Path("tiktok") / record["folder"] / category / iid,
                            )
                            atomic_text(
                                destination / "caption.txt",
                                record["item"]["caption"],
                            )
                            metadata_file = destination / "metadata.json"
                            metadata = None
                            if metadata_file.is_file():
                                try:
                                    metadata = json.loads(
                                        metadata_file.read_text(encoding="utf-8")
                                    )
                                except (OSError, ValueError):
                                    metadata = None
                            if not isinstance(metadata, dict):
                                metadata = {
                                    k: v
                                    for k, v in record["item"].items()
                                    if k != "assets"
                                }
                                metadata.update(
                                    kind=kind,
                                    target=uid,
                                    observedAt=record["at"],
                                    files=record.get("files", []),
                                )
                            else:
                                metadata["caption"] = record["item"]["caption"]
                            atomic(metadata_file, metadata)
                    if kind == "story":
                        new = [
                            r
                            for r in recipients
                            if r["enabled"]
                            and record.get("observedGenerations", {}).get(r["userId"])
                            != r["generation"]
                        ]
                        if new:
                            copy_record = {
                                **record,
                                "recipients": [
                                    {
                                        "userId": r["userId"],
                                        "generation": r["generation"],
                                    }
                                    for r in new
                                ],
                                "at": now,
                            }
                            if record["status"] == "ready":
                                self.queue_event(copy_record, record["files"])
                            else:
                                record.setdefault("extraRecipients", []).append(
                                    {"at": now, "recipients": copy_record["recipients"]}
                                )
                    record["observedGenerations"] = {
                        r["userId"]: r["generation"] for r in recipients
                    }
                    self.db.execute(
                        "UPDATE items SET data=? WHERE target=? AND kind=? AND id=?",
                        (json.dumps(record), uid, kind, iid),
                    )
                    continue
                all_known = False
                eligible = [
                    r
                    for r in recipients
                    if r["enabled"]
                    and (
                        kind == "story"
                        or initial
                        or state["baseline"]
                        and state["generations"].get(r["userId"]) == r["generation"]
                    )
                    and not state.get("backfill")
                    and now >= r["joinedAt"]
                    and now >= r["since"]
                ]
                record = {
                    "username": name,
                    "folder": folder,
                    "target": uid,
                    "kind": kind,
                    "item": item,
                    "at": now,
                    "recipients": [
                        {"userId": r["userId"], "generation": r["generation"]}
                        for r in eligible
                    ],
                    "observedGenerations": {
                        r["userId"]: r["generation"] for r in recipients
                    },
                    "files": [],
                    "status": (
                        "unresolved" if item.get("unresolvedReason") else "pending"
                    ),
                    "reason": item.get("unresolvedReason"),
                    "failures": 0,
                    "retryAt": 0,
                }
                self.db.execute(
                    "INSERT INTO items VALUES(?,?,?,?)",
                    (uid, kind, iid, json.dumps(record)),
                )
            if (
                rows
                and all_known
                and not state.get("backfill")
                and not state["baseline"]
                and state.get("cursor", "0") != "0"
            ):
                raise RuntimeError("TIKTOK_PAGINATION_DUPLICATE")
            if state.get("alerted", state["failures"] >= 3):
                self.notice(
                    name,
                    f"TikTok @{name} {kind} 監控已恢復。",
                    recipients,
                    f"recovery:{name}:{kind}:{state['nextAt']}",
                    notice_key=f"catalog:{name}:{kind}", notice_kind="recovery",
                )
            # Explicit backfills traverse every page, including previously seen pages.
            finished = not more or not state.get("backfill") and (
                state["baseline"] and all_known or monitor and (overlap or reached_old)
            )
            if finished:
                state["head"] = state.pop("pendingHead", [])
                state["backfill"] = False
            state.update(
                userId=uid,
                cursor="0" if finished else next_cursor,
                baseline=state["baseline"] or finished,
                failures=0,
                alerted=False,
                reason=None,
                errorType=None,
                lastSuccess=now,
                nextAt=now + max(test_interval_ms, PERIOD[kind] * 1000 if finished else 30000),
                generations=(
                    {r["userId"]: r["generation"] for r in recipients}
                    if finished
                    else state["generations"]
                ),
                phase="監看中" if finished else "分頁封存中",
            )
            if kind == "like" and type(result.get("publicLikes")) is bool:
                state["publicLikes"] = result["publicLikes"]
            self.save_official_counts(uid, name, result.get("officialCounts"))
            self.save_stream(name, kind, state)
            self.db.commit()
        except Exception as error:
            self.db.rollback()
            if isinstance(error, sqlite3.Error):
                raise
            if STOP.is_set():return
            # Neither a failed commit nor a later error may publish a cursor,
            # baseline or profile hash whose page was rolled back.
            state = original_state
            network_error = re.search(r"\bnet::(ERR_[A-Z_]+)\b", str(error))
            # Trace locations identify integration failures without logging private
            # exception messages, request URLs, cookies, or response bodies.
            print(json.dumps({
                "event": "TIKTOK_CATALOG_POLL_FAILED",
                "username": name,
                "kind": kind,
                "exception": type(error).__name__,
                "failureCode": classify_failure(error).safe_code,
                "failureCategory": classify_failure(error).category,
                "browserDiagnostic": getattr(error, "browser_diagnostic", None),
                "networkError": network_error.group(1) if network_error else None,
                "frames": [
                    {"file": Path(frame.filename).name, "line": frame.lineno,
                     "function": frame.name}
                    for frame in traceback.extract_tb(error.__traceback__)[-8:]
                ],
            }), flush=True)
            state["failures"] += 1
            previous_reason = state.get("reason")
            error_text = str(error)
            state["reason"] = (
                error_text
                if isinstance(error, RuntimeError)
                and SAFE_REASON_RE.fullmatch(error_text)
                else "TIKTOK_CATALOG_FETCH_FAILED"
            )
            state["errorType"] = type(error).__name__
            abnormal = state.get("alerted") or state["failures"] >= 3 or needs_attention(error)
            state["phase"] = "異常／重試中" if abnormal else f"等待重試（{state['failures']}/3）"
            state["nextAt"] = now + max(
                test_interval_ms, min(3600000, 30000 * 2 ** min(state["failures"], 6))
            )
            retry_after=getattr(error,"retry_after",0)
            if isinstance(retry_after,(int,float)) and 0<retry_after<=604800:state["nextAt"]=max(state["nextAt"],now+retry_after*1000)
            self.save_stream(name, kind, state)
            if abnormal and (not state.get("alerted") or needs_attention(error) and state["reason"] != previous_reason):
                self.notice(
                    name,
                    f"TikTok @{name} {kind} 監控失敗：{state['reason']}，將持續重試。",
                    recipients,
                    f"error:{name}:{kind}:{now}",
                    notice_key=f"catalog:{name}:{kind}", notice_kind="error",
                )
                state["alerted"] = True
                self.save_stream(name, kind, state)
            self.db.commit()

    def ready_items(self, status, names, limit, stories_first=False):
        """Filter and bound work in SQLite, without loading archived payloads."""
        names = list(names)
        if not names or limit <= 0:
            return []
        placeholders = ",".join("?" for _ in names)
        now = self.clock()
        if stories_first:
            stories = self.db.execute(
                f"""SELECT target,kind,id,data FROM items
                  WHERE json_extract(data,'$.status')=?
                    AND kind='story'
                    AND coalesce(json_extract(data,'$.retryAt'),0)<=?
                    AND json_extract(data,'$.username') IN ({placeholders})
                  LIMIT ?""",
                [status, now, *names, limit],
            ).fetchall()
            remaining = limit - len(stories)
            if remaining <= 0:
                return stories
            others = self.db.execute(
                f"""SELECT target,kind,id,data FROM items
                  WHERE json_extract(data,'$.status')=?
                    AND kind!='story'
                    AND coalesce(json_extract(data,'$.retryAt'),0)<=?
                    AND json_extract(data,'$.username') IN ({placeholders})
                  LIMIT ?""",
                [status, now, *names, remaining],
            ).fetchall()
            return stories + others
        return self.db.execute(
            f"""SELECT target,kind,id,data FROM items
              WHERE json_extract(data,'$.status')=?
                AND coalesce(json_extract(data,'$.retryAt'),0)<=?
                AND json_extract(data,'$.username') IN ({placeholders})
              LIMIT ?""",
            [status, now, *names, limit],
        ).fetchall()

    def repair(self, settings, limit=1):
        """Rehydrate quarantined IDs independently of discovery pagination."""
        active = subscriptions(settings)
        attempted = 0
        for target, kind, iid, data in self.ready_items("unresolved", active, limit):
            record = json.loads(data)
            if (
                record["status"] != "unresolved"
                or record["username"] not in active
                or record.get("retryAt", 0) > self.clock()
            ):
                continue
            if STOP.is_set() or attempted >= limit:
                break
            attempted += 1
            try:
                result = self.fetcher(record["username"], kind, "0", iid)
                item = result["items"][0]
                if (
                    item.get("id") != iid
                    or item.get("unresolvedReason")
                    or not item.get("assets")
                ):
                    raise RuntimeError("TIKTOK_ITEM_IDENTITY_OR_MEDIA_INVALID")
                record.update(
                    item=item, status="pending", reason=None, failures=0, retryAt=0
                )
                if record.pop("repairAlerted", False):
                    self.notice(
                        record["username"],
                        f"TikTok @{record['username']} 有一筆待補查內容已恢復，將繼續下載。",
                        self.target_recipients(settings, record["username"], kind),
                        f"repaired:{target}:{kind}:{iid}:{record['at']}",
                        notice_key=f"repair:{target}:{kind}:{iid}", notice_kind="recovery",
                    )
            except Exception as error:
                if isinstance(error, sqlite3.Error):
                    raise
                if STOP.is_set():
                    self.db.rollback()
                    return
                record["failures"] += 1
                reason = str(error)
                code = (
                    reason
                    if SAFE_REASON_RE.fullmatch(reason)
                    else "TIKTOK_ITEM_REPAIR_FAILED"
                )
                record["reason"] = code
                permanent_repair = (
                    not needs_attention(error)
                    and code
                    in (
                        "TIKTOK_VIDEO_URL_MISSING",
                        "TIKTOK_ITEM_IDENTITY_OR_MEDIA_INVALID",
                        "TIKTOK_ITEM_UNAVAILABLE",
                        "TIKTOK_ITEM_PARSE_FAILED",
                    )
                    and record["failures"] >= 6
                )
                if permanent_repair:
                    record["status"] = "unavailable"
                    record["retryAt"] = 0
                    log_payload = {
                        "event": "TIKTOK_UNRESOLVED_DROPPED",
                        "username": record["username"],
                        "kind": kind,
                        "itemId": iid,
                        "reason": code,
                        "failures": record["failures"],
                    }
                    print(json.dumps(log_payload), flush=True)
                    if record.pop("repairAlerted", False):
                        self.notice(
                            record["username"],
                            f"TikTok @{record['username']} 待補查內容已確認無法取得媒體，已停止重試。",
                            self.target_recipients(settings, record["username"], kind),
                            f"repair-dropped:{target}:{kind}:{iid}:{record['at']}",
                            notice_key=f"repair:{target}:{kind}:{iid}",
                            notice_kind="recovery",
                        )
                else:
                    record["retryAt"] = self.clock() + min(
                        3600000, 30000 * 2 ** min(record["failures"], 6)
                    )
                    if not record.get("repairAlerted") and (
                        record["failures"] >= 3 or needs_attention(error)
                    ):
                        self.notice(
                            record["username"],
                            f"TikTok @{record['username']} 有一筆內容連續補查失敗，其餘內容會繼續封存。",
                            self.target_recipients(settings, record["username"], kind),
                            f"repair-error:{target}:{kind}:{iid}:{record['at']}",
                            notice_key=f"repair:{target}:{kind}:{iid}",
                            notice_kind="error",
                        )
                        record["repairAlerted"] = True
            self.db.execute(
                "UPDATE items SET data=? WHERE target=? AND kind=? AND id=?",
                (json.dumps(record), target, kind, iid),
            )
            self.db.commit()

    def download_asset(self, asset, destination):
        for url in asset.get("urls", [asset["url"]]):
            try:
                kwargs = {"headers": asset["headers"]} if asset.get("headers") else {}
                return self.downloader(url, destination, asset["type"], **kwargs)
            except Exception as error:
                if STOP.is_set() or needs_attention(error):
                    raise
        raise RuntimeError("TIKTOK_MEDIA_DOWNLOAD_FAILED")

    def archive(self, record, reusable=None):
        item, folder, kind = record["item"], record["folder"], record["kind"]
        if record.get("manual"):
            folder = str(Path("manual") / folder)
        category = {
            "post": "posts",
            "repost": "reposts",
            "story": "stories",
            "profile": "profile",
            "like": "likes",
        }[kind]
        relative = Path("tiktok") / folder / category / item["id"]
        destination = safe_file(self.root, relative)
        destination.mkdir(parents=True, exist_ok=True)
        files = []
        for index, asset in enumerate(item["assets"], 1):
            # Origin IDs share media across targets and activities. Profile snapshots use their hash.
            shared = safe_file(
                self.root,
                Path("tiktok") / folder / "media" / f'{item["id"]}_{index:02d}',
            )
            existing = find_media_file(self.root, shared)
            saved = (
                existing
                if existing is not None
                else (reusable[index - 1] if reusable is not None else account_media(
                    self.root, self.db, folder, item["id"], index
                )) or self.download_asset(asset, shared)
            )
            local = destination / f"{index:02d}{saved.suffix}"
            link_status = ensure_archive_link(self.root, saved, local)
            if link_status in ("different", "cross_device"):
                print(json.dumps({"event": "archive_link_conflict", "reason": link_status,
                                  "path": str(local.relative_to(self.root))}), file=sys.stderr, flush=True)
            files.extend(
                str(part.relative_to(self.root)) for part in delivery_parts(local,stop=STOP)
            )
        metadata = {k: v for k, v in item.items() if k != "assets"}
        metadata.update(
            kind=kind, target=record["target"], observedAt=record["at"], files=files
        )
        atomic(destination / "metadata.json", metadata)
        atomic_text(destination / "caption.txt", item.get("caption", ""))
        return files

    def queue_event(self, record, files):
        item, kind = record["item"], record["kind"]
        text = format_content_message(record["username"], kind, item, record["at"])
        event = {
            "username": record["username"],
            "archiveFolder": record["folder"],
            "kind": kind,
            "at": record["at"],
            "text": text,
            "mediaCaption": text,
            "files": files,
            "recipients": record["recipients"],
        }
        recipient_sig = hashlib.sha256(
            json.dumps(
                sorted(
                    (str(r.get("userId", "")), str(r.get("generation", "")))
                    for r in record.get("recipients", [])
                    if isinstance(r, dict)
                ),
                separators=(",", ":"),
            ).encode()
        ).hexdigest()[:16]
        key = hashlib.sha256(
            f'{record["target"]}:{record["kind"]}:{record["item"]["id"]}:{record["at"]}:{recipient_sig}'.encode()
        ).hexdigest()
        self.db.execute(
            "INSERT OR IGNORE INTO outbox VALUES(?,?)", (key, json.dumps(event))
        )

    def drain(self, settings, limit=50, budget_seconds=15):
        """Parallelize media IO only; browser and SQLite stay on this thread."""
        names = subscriptions(settings)
        candidates = list(self.ready_items("pending", names, limit, stories_first=True))
        deadline = time.monotonic() + budget_seconds
        inflight, busy = {}, set()
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="tiktok-media") as pool:
            while candidates or inflight:
                while candidates and len(inflight) < 3 and not STOP.is_set() and time.monotonic() < deadline:
                    # Aliases and different accounts reuse origin media. Serialize
                    # each origin ID so later jobs can reuse the completed file.
                    selected = None
                    for index, row in enumerate(candidates):
                        record = json.loads(row[3])
                        key = record["item"]["id"]
                        if key not in busy:
                            selected = index, row, record, key
                            break
                    if selected is None:
                        break
                    index, (target, kind, iid, _), record, key = selected
                    candidates.pop(index)
                    if record["status"] != "pending" or record["username"] not in names or record.get("retryAt", 0) > self.clock():
                        continue
                    try:
                        if record["failures"] and kind != "profile":
                            refreshed = self.fetcher(record["username"], kind, "0", iid)["items"][0]
                            if refreshed["id"] != iid:
                                raise RuntimeError("TIKTOK_ITEM_IDENTITY_INVALID")
                            record["item"]["assets"] = refreshed["assets"]
                            self.db.execute("UPDATE items SET data=? WHERE target=? AND kind=? AND id=?",(json.dumps(record),target,kind,iid));self.db.commit()
                        folder = str(Path("manual") / record["folder"]) if record.get("manual") else record["folder"]
                        reusable = [
                            account_media(self.root, self.db, folder, record["item"]["id"], i)
                            for i in range(1, len(record["item"]["assets"]) + 1)
                        ]
                        if STOP.is_set() or time.monotonic() >= deadline:
                            break
                        future = pool.submit(self.archive, record, reusable)
                    except Exception as error:
                        if isinstance(error, sqlite3.Error):
                            raise
                        future = Future()
                        future.set_exception(error)
                    inflight[future] = ((target, kind, iid, record), key)
                    busy.add(key)
                if not inflight:
                    break
                done, _ = wait(inflight, return_when=FIRST_COMPLETED)
                for future in done:
                    job, key = inflight.pop(future)
                    busy.remove(key)
                    self.finish_archive(job, future, settings)
                # A deadline/stop only prevents new dispatch. All started jobs
                # must finish and be checkpointed before returning to the scheduler.
                if STOP.is_set() or time.monotonic() >= deadline:
                    candidates.clear()

    def finish_archive(self, job, future, settings):
        target, kind, iid, started_record = job
        row=self.db.execute("SELECT data FROM items WHERE target=? AND kind=? AND id=?",(target,kind,iid)).fetchone()
        if not row:return
        record=json.loads(row[0])
        if record.get("status")!="pending":return
        try:
            files = future.result()
            if len(record["item"]["assets"])!=len(started_record["item"]["assets"]):
                return  # Original durable pending job will reconcile additional media.
            if record["item"].get("caption")!=started_record["item"].get("caption"):
                folder=("manual/" if record.get("manual") else "")+record["folder"]
                category={"post":"posts","repost":"reposts","story":"stories","profile":"profile","like":"likes"}[kind]
                destination=safe_file(self.root,Path("tiktok")/folder/category/iid)
                metadata={k:v for k,v in record["item"].items() if k!="assets"}
                metadata.update(kind=kind,target=target,observedAt=record["at"],files=files)
                atomic(destination/"metadata.json",metadata)
                atomic_text(destination/"caption.txt", record["item"].get("caption", ""))
            self.queue_event(record, files)
            for extra in record.get("extraRecipients", []):
                self.queue_event({**record, **extra}, files)
            record.pop("extraRecipients", None)
            if record.get("archiveAlerted"):
                self.notice(
                    record["username"], "", self.target_recipients(settings, record["username"], kind),
                    f"archive-recovered:{target}:{kind}:{iid}",
                    notice_key=f"archive:{target}:{kind}:{iid}", notice_kind="recovery",
                )
            record.update(status="ready", files=files, reason=None, failures=0, archiveAlerted=False)
        except Exception as error:
            if isinstance(error, sqlite3.Error):
                raise
            if STOP.is_set():
                self.db.rollback()
                return
            record.pop("downloadRefreshed", None)
            record["failures"] += 1
            record["reason"] = "TIKTOK_ARCHIVE_FAILED"
            record["retryAt"] = self.clock() + min(
                3600000, 30000 * 2 ** min(record["failures"], 6)
            )
            if not record.get("archiveAlerted") and (record["failures"] >= 3 or needs_attention(error)):
                self.notice(
                    record["username"],
                    f"TikTok @{record['username']} 內容下載失敗，原進度已保留，將持續重試。",
                    self.target_recipients(settings, record["username"], kind),
                    f'archive:{target}:{kind}:{iid}:{record["failures"]}',
                    notice_key=f"archive:{target}:{kind}:{iid}", notice_kind="error",
                )
                record["archiveAlerted"] = True
        self.db.execute(
            "UPDATE items SET data=? WHERE target=? AND kind=? AND id=?",
            (json.dumps(record), target, kind, iid),
        )
        self.db.commit()

    def flush(self):
        events = self.state_dir / "tiktok/events"
        rows = self.db.execute("SELECT id,data FROM outbox").fetchall()
        if not rows:
            return
        flushed = []
        try:
            for key, data in rows:
                file = events / (key + ".json")
                atomic(file, json.loads(data))
                flushed.append((key,))
        finally:
            if flushed:
                self.db.executemany("DELETE FROM outbox WHERE id=?", flushed)
                self.db.commit()

    def health(self):
        if getattr(self,"coordinator",None):
            current=time.monotonic()
            if current-getattr(self,"_last_health_scan",0)<15:return
            self._last_health_scan=current
        targets = {}
        for name, kind, data in self.db.execute("SELECT name,kind,data FROM streams"):
            if self.active_names is not None and name not in self.active_names:
                continue
            stream = json.loads(data)
            targets.setdefault(name, {})[kind] = {
                k: stream.get(k)
                for k in ("phase", "failures", "reason", "baseline", "lastSuccess", "historyAt", "backfill")
            }
            report = targets[name][kind]
            report["consecutiveFailures"] = stream["failures"]
            report["queryAgeMs"] = max(0,self.clock()-stream["lastSuccess"]) if stream.get("lastSuccess") else None
            report["dueLagMs"] = max(0,self.clock()-stream.get("nextAt",0))
            report["backoffUntil"] = stream.get("nextAt") if stream["failures"] else None
            report.update(ready=0, pending=0, unresolved=0)
            if kind == "like" and "publicLikes" in stream:
                report["publicLikes"] = stream["publicLikes"]
            if not stream.get("alerted") and stream["failures"] < 3:
                report["failures"] = 0
                report["reason"] = None
        pending = unresolved = 0
        for name, kind, status, count in self.db.execute(
            """SELECT json_extract(data,'$.username'),kind,json_extract(data,'$.status'),count(*)
               FROM items WHERE json_extract(data,'$.status') IN ('ready','pending','unresolved')
               GROUP BY json_extract(data,'$.status'),json_extract(data,'$.username'),kind"""
        ):
            if (
                self.active_names is not None
                and name not in self.active_names
            ):
                continue
            if status == "pending":
                pending += count
            elif status == "unresolved":
                unresolved += count
            value = targets.setdefault(name, {}).setdefault(kind, {"ready": 0, "pending": 0, "unresolved": 0})
            value[status] = count
        for kinds in targets.values():
            for value in kinds.values():
                if value.get("unresolved") and value.get("phase"):
                    value["phase"] += f"（{value['unresolved']} 筆待補查）"
        lifecycle = getattr(self.fetcher, "browser_lifecycle", None)
        self.health_snapshot = {
            **({"browserLifecycle": lifecycle} if isinstance(lifecycle, dict) else {}),
            "targets": targets,
            "officialCounts": {name: json.loads(data) for name, data in self.db.execute(
                "SELECT name,data FROM official_counts"
            ) if name in targets},
            "pending": pending,
            "unresolved": unresolved,
            "manualRequired": getattr(self.fetcher, "manual_required", False) is True,
            "anonymousManualRequired": getattr(self.fetcher, "anonymous_manual_required", False) is True,
            "fetchCounters": self.fetcher.fetch_counters if isinstance(
                getattr(self.fetcher, "fetch_counters", None), dict
            ) else {},
            "phase": "running",
        }
        if not getattr(self,"coordinator",None):self.heartbeat()

    def heartbeat(self, stop=None):
        with self._health_lock:
            if self._health_stopped or (stop is not None and stop.is_set()):
                return
            atomic(
                self.folder / "health.json",
                {
                    **self.health_snapshot,
                    "at": self.clock(),
                    "storageBlocked": getattr(self, "storage_blocked", False),
                    "performance": metrics_snapshot(),
                },
                sync=False,
                mode=0o644,
            )

    def mark_stopped(self):
        with self._health_lock:
            self._health_stopped = True
            atomic(self.folder / "health.json", {"at": self.clock(), "phase": "stopped"}, sync=False, mode=0o644)

    def manual_requests(self, settings):
        from urllib.parse import urlparse, urljoin, parse_qs
        import requests

        for rid, request in settings.get("tiktokRequests", {}).items():
            uid = request.get("userId")
            if uid not in settings["allowedIds"] or not re.fullmatch(r"[1-9]\d{0,19}-\d+-\d+", rid) or not rid.startswith(uid + "-"):
                continue
            row = self.db.execute("SELECT attempts,done FROM manual_jobs WHERE id=?", (rid,)).fetchone()
            attempts, done = row or (0, 0)
            if done:
                continue
            event = {"username": "manual", "kind": "notice", "at": request["at"], "text": "TikTok 連結下載失敗，請稍後重新傳送。", "files": [], "recipients": [{"userId": uid, "generation": rid}], "requestId": rid, "requestUrl": request["url"]}
            try:
                url = request["url"]
                for _ in range(6):
                    parsed = urlparse(url)
                    if parsed.scheme != "https" or parsed.hostname not in ("tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com") or parsed.username or parsed.password or parsed.port:
                        raise ValueError("TIKTOK_INVALID_LINK")
                    live = re.fullmatch(r"/@([A-Za-z0-9_][A-Za-z0-9_.]{0,23})/live/?", parsed.path)
                    shared = re.fullmatch(r"/share/live/(\d{1,30})/?", parsed.path)
                    if live or shared:
                        room = shared[1] if shared else parse_qs(parsed.query).get("room_id", [None])[0]
                        if room is not None and not re.fullmatch(r"\d{1,30}", room):
                            raise ValueError("TIKTOK_ROOM_INVALID")
                        pending = self.state_dir / "tiktok/live-requests" / (rid + ".json")
                        atomic(pending, {**request, "name": live[1].lower() if live else None, "room": room})
                        self.db.execute("INSERT OR REPLACE INTO manual_jobs VALUES(?,?,1)", (rid, attempts))
                        self.db.commit()
                        return
                    match = re.fullmatch(r"/@([A-Za-z0-9_][A-Za-z0-9_.]{0,23})/(?:video|photo)/(\d{1,30})/?", parsed.path)
                    if match:
                        break
                    if not re.fullmatch(r"/(?:t/)?[A-Za-z0-9_-]{1,128}/?", parsed.path):
                        raise ValueError("TIKTOK_INVALID_LINK")
                    response = requests.get(url, allow_redirects=False, timeout=20, stream=True)
                    try:
                        if response.status_code not in (301, 302, 303, 307, 308):
                            raise ValueError("TIKTOK_SHORT_LINK_FAILED")
                        url = urljoin(url, response.headers["Location"])
                    finally:
                        response.close()
                else:
                    raise ValueError("TIKTOK_REDIRECT_LIMIT")
                name, iid = match.groups()
                name = name.lower()
                item = self.fetcher(name, "post", item_id=iid)["items"][0]
                if item["id"] != iid:
                    raise ValueError("TIKTOK_ITEM_IDENTITY_INVALID")
                record = {"item": item, "folder": name, "kind": "post", "target": item["authorId"], "at": request["at"], "manual": True}
                text = format_content_message(name, "post", item, request["at"], url=url)
                event.update(username=name, kind="post", manual=True, files=(self.coordinator.archive_manual(record,self.read_settings()) if getattr(self,"coordinator",None) else self.archive(record)), text=text, mediaCaption=text)
                done = 1
            except Exception as error:
                if isinstance(error, sqlite3.Error):
                    raise
                if STOP.is_set():
                    self.db.rollback()
                    return
                attempts += 1
                done = int(attempts >= 3)
            if done:
                key = hashlib.sha256(("manual:" + rid).encode()).hexdigest()
                self.db.execute("INSERT OR IGNORE INTO outbox VALUES(?,?)", (key, json.dumps(event)))
            self.db.execute("INSERT OR REPLACE INTO manual_jobs VALUES(?,?,?)", (rid, attempts, done))
            self.db.commit()
            break

    @staticmethod
    def log_relationship(event, name, kind, **counts):
        print(json.dumps({"event": event, "username": name, "kind": kind, **counts}), flush=True)

    def tick_relationships(self):
        if os.getenv("TIKTOK_RELATIONSHIPS_ENABLED") != "1" or STOP.is_set():
            return
        fetcher = self.relationship_fetcher or self.fetcher
        if fetcher is self.fetcher and getattr(self.fetcher, "manual_required", False):
            return
        return self.relationships.tick(self.active_names, fetcher, self.root,
                                       time.monotonic(), self.log_relationship)

    def tick(self):
        settings = self.read_settings()
        self.active_names = set(subscriptions(settings))
        if os.getenv("IG_TELEGRAM_CONTROL", "1") == "1":
            if getattr(self,"coordinator",None):
                from catalog_scheduler import select_stream
                self.coordinator.pump(settings)
                self.manual_requests(settings)
                selected=select_stream(self,settings,self.clock())
                if selected:
                    self.poll(*selected,settings)
                if getattr(getattr(self, "relationships", None), "background", False):
                    self.tick_relationships()
                elif not selected and not self.coordinator.refresh:
                    self.tick_relationships()
                self.coordinator.refresh_one(settings)
                self.repair(settings)
                self.coordinator.pump(settings)
                self.flush();self.health()
                return
            self.manual_requests(settings)
            for name in subscriptions(settings):
                for kind in KINDS:
                    if STOP.is_set():
                        return
                    self.poll(name, kind, settings)
                    self.health()
            self.drain(settings)
            self.repair(settings)
        self.flush()
        self.health()


def run_catalog_loop(catalog, session, stop):
    busy_failures = 0
    while not stop.is_set():
        try:
            catalog.tick()
        except sqlite3.OperationalError as error:
            if not sqlite_busy(error):
                raise
            catalog.db.rollback()
            catalog.storage_blocked = True
            busy_failures += 1
            delay = min(30, 2 ** min(busy_failures - 1, 5))
            try:
                print(json.dumps({"event": "TIKTOK_CATALOG_STORAGE_BUSY",
                                  "failureCode": "TIKTOK_SQLITE_BUSY",
                                  "retrySeconds": delay,
                                  **safe_diagnostic(error)}), flush=True)
            except OSError:
                pass
            stop.wait(delay)
            continue
        catalog.storage_blocked = False
        busy_failures = 0
        session.idle()
        stop.wait(.25)


def heartbeat_loop(catalog, stop, errors, interval=15):
    while not stop.wait(interval):
        if stop.is_set() is True:
            return
        try:
            catalog.heartbeat()
        except Exception as error:
            errors.append(error)
            stop.set()
            try:
                print(json.dumps({"event": "TIKTOK_CATALOG_HEARTBEAT_FAILED",
                                  "failureCode": classify_failure(error).safe_code,
                                  **safe_diagnostic(error)}), flush=True)
            except OSError:
                # A broken logging pipe must not disable shutdown or expose the
                # original private exception through a thread traceback.
                pass
            return


def main():
    logging.disable(logging.CRITICAL)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())
    from catalog_query import BrowserWorker
    from catalog_scheduler import ArchiveCoordinator
    session = BrowserWorker(stop=STOP)
    catalog = Catalog(
        os.getenv("IG_ARCHIVE_DIR", "/downloads"),
        os.getenv("IG_STATE_DIR", "/app/state"),
        os.getenv("IG_CONTROL_DIR", "/app/control"),
        fetcher=session,
    )

    rel_mode = (os.getenv("TIKTOK_RELATIONSHIP_MODE") or "anonymous").strip().lower()
    use_anonymous_rel = rel_mode != "browser"
    if use_anonymous_rel:
        from catalog_relationship_client import AnonymousRelationshipClient
        catalog.relationship_fetcher = AnonymousRelationshipClient(stop_event=STOP)
    cooldown_seconds = int(os.getenv("TIKTOK_RELATIONSHIPS_COOLDOWN_SECONDS", str(DEFAULT_COOLDOWN_SECONDS)))
    max_daily_scans = int(os.getenv("TIKTOK_RELATIONSHIP_MAX_DAILY_SCANS", str(DEFAULT_MAX_DAILY_SCANS)))
    catalog.relationships = TikTokRelationships(
        cooldown_seconds=max(0, min(3600, cooldown_seconds)),
        max_daily_scans=max(0, min(24, max_daily_scans)),
        jitter_ratio=0.15,
        background=use_anonymous_rel,
    )
    catalog.coordinator = ArchiveCoordinator(catalog, STOP)
    session.pump = lambda: catalog.coordinator.pump(catalog.read_settings())

    heartbeat_errors = []
    heartbeat = threading.Thread(target=heartbeat_loop,
                                 args=(catalog, STOP, heartbeat_errors), daemon=True)
    catalog.health()
    catalog.heartbeat()
    heartbeat.start()
    try:
        run_catalog_loop(catalog, session, STOP)
    finally:
        STOP.set()
        heartbeat.join(timeout=2)
        try:
            catalog.relationships.close(root=catalog.root, now=time.monotonic(), log=catalog.log_relationship)
            session.close()
            catalog.coordinator.close(catalog.read_settings())
        finally:
            catalog.db.close()
            catalog.mark_stopped()
    if heartbeat_errors:
        raise RuntimeError("TIKTOK_CATALOG_HEARTBEAT_FAILED") from None


if __name__ == "__main__":
    main()
