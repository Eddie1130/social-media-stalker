import json
import threading
import contextlib
import io
import errno
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
import shutil
import subprocess

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tiktok"))
from catalog_provider import (
    ProviderError,
    checked_page,
    media_url,
    normalize,
    normalize_page,
    official_counts,
)
from catalog_worker import Catalog, download, SessionProvider, STOP
from catalog_regular_browser import RegularBrowserTransport
from catalog_browser import BrowserTransport
from catalog_login import prepare_profile
from catalog_media import delivery_parts


class CatalogTests(unittest.TestCase):
    def test_post_and_repost_notification_headers(self):
        observed_at = 1792083600000
        for kind, expected, url in (
            ("post", ["[TikTok Post]", "123", "2026-10-16 01:00:00 JST", "caption"],
             "https://www.tiktok.com/@bob/video/123"),
            ("story", ["[TikTok Story]", "123", "2026-10-16 01:00:00 JST", "caption"],
             "https://www.tiktok.com/@bob/video/123"),
            ("repost", ["[TikTok Repost]", "123", "Captured: 2026-10-16 02:00:00 JST",
                        "Original: 2026-10-16 01:00:00 JST", "Author: @bob", "caption"],
             "https://www.tiktok.com/@bob/video/123"),
            ("like", ["[TikTok Like]", "123", "Captured: 2026-10-16 02:00:00 JST",
                      "Original: 2026-10-16 01:00:00 JST", "Author: @bob", "caption"],
             "https://www.tiktok.com/@bob/video/123"),
            ("profile", ["[TikTok Profile]", "Captured: 2026-10-16 02:00:00 JST",
                         "Username: Alice", "Bio: hi"],
             "https://www.tiktok.com/@alice"),
        ):
            caption = "Username: Alice\nBio: hi" if kind == "profile" else "caption"
            self.catalog.queue_event({
                "username": "alice", "target": "alice", "folder": "alice",
                "kind": kind, "at": observed_at, "recipients": [],
                "item": {"id": "123", "author": "bob", "caption": caption,
                         "publishedAt": 1792080000000},
            }, ["video.mp4"])
            event = next(event for (data,) in self.catalog.db.execute("SELECT data FROM outbox")
                         if (event := json.loads(data))["kind"] == kind)
            self.assertEqual(event["text"].splitlines(), ["@alice", *expected, url])
            self.assertEqual(event["mediaCaption"], event["text"])

    def test_long_tiktok_caption_is_preserved_for_delivery_splitting(self):
        long_caption = "字" * 1500
        self.catalog.queue_event({
            "username": "alice", "target": "alice", "folder": "alice",
            "kind": "post", "at": 1792083600000, "recipients": [],
            "item": {"id": "123", "author": "alice", "caption": long_caption,
                     "publishedAt": 1792080000000},
        }, ["video.mp4"])
        event = json.loads(self.catalog.db.execute("SELECT data FROM outbox").fetchone()[0])
        self.assertEqual(event["mediaCaption"], event["text"])
        self.assertTrue(event["mediaCaption"].endswith("https://www.tiktok.com/@alice/video/123"))


    def test_archive_repairs_existing_identical_copy_without_downloading(self):
        self.fetch.return_value = self.page()
        self.catalog.poll("alice", "post", self.settings)
        self.catalog.drain(self.settings)
        record = self.records()[0]
        folder, iid = record["folder"], record["item"]["id"]
        source = self.catalog.root / "tiktok" / folder / "media" / f"{iid}_01.mp4"
        target = self.catalog.root / "tiktok" / folder / "posts" / iid / "01.mp4"
        data = target.read_bytes()
        target.unlink()
        target.write_bytes(data)
        self.assertFalse(target.samefile(source))
        self.download.reset_mock()
        self.catalog.archive(record)
        self.assertTrue(target.samefile(source))
        self.download.assert_not_called()

    def test_drain_downloads_three_items_concurrently_and_commits_on_owner_thread(self):
        self.fetch.return_value = self.page(rows=[self.row(str(i)) for i in range(1, 7)])
        self.catalog.poll("alice", "post", self.settings)
        original = self.download.side_effect
        barrier = threading.Barrier(3)
        threads = set()
        lock = threading.Lock()
        def concurrent_download(*args, **kwargs):
            with lock:
                threads.add(threading.get_ident())
            barrier.wait(timeout=3)
            return original(*args, **kwargs)
        self.download.side_effect = concurrent_download
        self.catalog.drain(self.settings)
        self.assertEqual(len(threads), 3)
        self.assertNotIn(threading.get_ident(), threads)
        self.assertEqual(sum(r["status"] == "ready" for r in self.records()), 6)
        self.assertEqual(self.catalog.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 6)

    def test_drain_batch_caps_at_fifty_items(self):
        self.fetch.return_value = self.page(rows=[self.row(str(i)) for i in range(1, 56)])
        self.catalog.poll("alice", "post", self.settings)
        self.catalog.drain(self.settings)
        self.assertEqual(self.download.call_count, 50)
        self.assertEqual(sum(r["status"] == "pending" for r in self.records()), 5)

    def test_drain_deadline_stops_dispatch_but_finishes_inflight(self):
        self.fetch.return_value = self.page(rows=[self.row(str(i)) for i in range(1, 8)])
        self.catalog.poll("alice", "post", self.settings)
        original = self.download.side_effect
        clock = [0.0]
        def slow(*args, **kwargs):
            clock[0] = 16.0
            return original(*args, **kwargs)
        self.download.side_effect = slow
        with patch("catalog_worker.time.monotonic", side_effect=lambda: clock[0]):
            self.catalog.drain(self.settings)
        ready = sum(r["status"] == "ready" for r in self.records())
        self.assertGreaterEqual(ready, 1)
        self.assertLessEqual(ready, 3)
        self.assertEqual(ready, self.download.call_count)

    def test_drain_serializes_shared_media_and_retains_failed_job(self):
        self.fetch.return_value = self.page(rows=[self.row("1"), self.row("2")])
        self.catalog.poll("alice", "post", self.settings)
        self.fetch.return_value = self.page(kind="repost", rows=[self.row("1")])
        self.catalog.poll("alice", "repost", self.settings)
        original = self.download.side_effect
        def download_or_fail(url, dest, kind):
            if dest.name.startswith("2_"):
                raise TimeoutError()
            return original(url, dest, kind)
        self.download.side_effect = download_or_fail
        self.catalog.drain(self.settings)
        records = self.records()
        self.assertEqual(sum(r["status"] == "ready" for r in records), 2)
        failed = next(r for r in records if r["item"]["id"] == "2")
        self.assertEqual(failed["status"], "pending")
        self.assertEqual(failed["failures"], 1)
        self.assertGreater(failed["retryAt"], self.time)
        self.assertEqual(self.download.call_count, 2)

    def test_drain_stop_prevents_new_dispatch_and_checkpoints_started_jobs(self):
        self.fetch.return_value = self.page(rows=[self.row(str(i)) for i in range(1, 8)])
        self.catalog.poll("alice", "post", self.settings)
        original = self.download.side_effect
        def stop_during_download(*args, **kwargs):
            STOP.set()
            return original(*args, **kwargs)
        self.download.side_effect = stop_during_download
        try:
            self.catalog.drain(self.settings)
        finally:
            STOP.clear()
        ready = sum(r["status"] == "ready" for r in self.records())
        self.assertGreaterEqual(ready, 1)
        self.assertLessEqual(ready, 3)
        self.assertEqual(ready, self.download.call_count)
        self.assertEqual(self.catalog.db.execute("SELECT count(*) FROM outbox").fetchone()[0], ready)

    def test_drain_retry_refresh_stays_on_owner_thread(self):
        self.fetch.return_value = self.page(rows=[self.row("1"), self.row("2")])
        self.catalog.poll("alice", "post", self.settings)
        self.catalog.db.execute("UPDATE items SET data=json_set(data,'$.failures',1)")
        self.catalog.db.commit()
        owner = threading.get_ident()
        def refresh(name, kind, cursor, iid):
            self.assertEqual(threading.get_ident(), owner)
            return {"items": [self.row(iid)]}
        self.fetch.side_effect = refresh
        self.catalog.drain(self.settings)
        self.assertTrue(all(r["status"] == "ready" for r in self.records()))

    def test_cookie_marker_does_not_skip_missing_login_after_restart(self):
        browser = BrowserTransport.__new__(BrowserTransport)
        browser.context = Mock()
        browser.context.cookies.return_value = [{"name": "msToken", "value": "fresh-device-token"}]
        values = {"sessionid": "imported-login", "msToken": "old-device-token"}
        with tempfile.TemporaryDirectory() as folder:
            profile = Path(folder)
            prepare_profile(profile, values)
            browser.restore_cookies(profile, values)
        browser.context.add_cookies.assert_called_once_with([
            {"name": "sessionid", "value": "imported-login", "domain": ".tiktok.com", "path": "/", "secure": True}
        ])

    def test_cookie_restore_never_mixes_imported_credentials_into_manual_login(self):
        for login_name in ("sessionid", "sessionid_ss", "sid_tt", "sid_ucp_v1", "ssid_ucp_v1"):
            with self.subTest(login_name=login_name):
                browser = BrowserTransport.__new__(BrowserTransport)
                browser.context = Mock()
                browser.context.cookies.return_value = [{"name": login_name, "value": "new-manual-login"}]
                values = {"sessionid": "old-imported-login", "sid_tt": "old-imported-ticket"}
                with tempfile.TemporaryDirectory() as folder:
                    profile = Path(folder)
                    prepare_profile(profile, values)
                    browser.restore_cookies(profile, values)
                browser.context.add_cookies.assert_not_called()

    def test_changed_cookie_file_still_refreshes_the_browser_session(self):
        browser = BrowserTransport.__new__(BrowserTransport)
        browser.context = Mock()
        browser.context.cookies.return_value = [{"name": "sessionid", "value": "old-login"}]
        with tempfile.TemporaryDirectory() as folder:
            profile = Path(folder)
            prepare_profile(profile, {"sessionid": "old-login"})
            old_marker = (profile / ".cookie-version").read_text()
            browser.restore_cookies(profile, {"sessionid": "refreshed-login"})
            self.assertNotEqual((profile / ".cookie-version").read_text(), old_marker)
        browser.context.add_cookies.assert_called_once_with([
            {"name": "sessionid", "value": "refreshed-login", "domain": ".tiktok.com", "path": "/", "secure": True}
        ])

    def test_browser_waits_for_slow_cdp_startup_within_deadline(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        browser.chrome = Mock()
        browser.chrome.poll.return_value = None
        clock = [0.0]

        def connect(*args, **kwargs):
            if clock[0] < 22:
                raise OSError("not ready")
            return io.BytesIO(b"{}")

        with patch("catalog_regular_browser.time.monotonic", side_effect=lambda: clock[0]), patch(
            "catalog_regular_browser.time.sleep", side_effect=lambda _: clock.__setitem__(0, clock[0] + 11)
        ), patch("catalog_regular_browser.urllib.request.urlopen", side_effect=connect):
            browser.wait_for_cdp()
        self.assertEqual(clock[0], 22)

    def test_browser_cdp_startup_has_a_finite_deadline(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        browser.chrome = Mock()
        browser.chrome.poll.return_value = None
        clock = [0.0]
        with patch("catalog_regular_browser.time.monotonic", side_effect=lambda: clock[0]), patch(
            "catalog_regular_browser.time.sleep", side_effect=lambda _: clock.__setitem__(0, clock[0] + 30)
        ), patch("catalog_regular_browser.urllib.request.urlopen", side_effect=OSError):
            with self.assertRaisesRegex(RuntimeError, "TIKTOK_BROWSER_CONNECT_TIMEOUT"):
                browser.wait_for_cdp()
        self.assertEqual(clock[0], 60)

    def test_poll_failure_logs_source_without_exception_payload(self):
        secret = "https://private.example/cookie-token-secret net::ERR_CONNECTION_RESET"

        def broken_fetch(*args):
            raise ValueError(secret)

        self.fetch.side_effect = broken_fetch
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.catalog.poll("alice", "post", self.settings)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event"], "TIKTOK_CATALOG_POLL_FAILED")
        self.assertEqual(rows[0]["exception"], "ValueError")
        self.assertEqual(rows[0]["failureCode"], "TIKTOK_NETWORK_FAILED")
        self.assertEqual(rows[0]["failureCategory"], "network")
        self.assertEqual(rows[0]["networkError"], "ERR_CONNECTION_RESET")
        self.assertEqual(rows[0]["frames"][-1]["function"], "broken_fetch")
        self.assertNotIn(secret, output.getvalue())
        self.assertNotIn("private.example", output.getvalue())
        self.assertEqual(self.catalog.stream("alice", "post")["failures"], 1)

    def test_pending_health_counts_are_available_per_account(self):
        rows = [
            ("123", "post", "1", json.dumps({"username": "alice", "status": "pending"})),
            ("123", "post", "2", json.dumps({"username": "alice", "status": "pending"})),
            ("456", "post", "3", json.dumps({"username": "bob", "status": "pending"})),
        ]
        self.catalog.db.executemany("INSERT INTO items VALUES(?,?,?,?)", rows)
        self.catalog.db.commit()
        self.catalog.health()
        snapshot = self.catalog.health_snapshot
        self.assertEqual(snapshot["pending"], 3)
        self.assertEqual(snapshot["targets"]["alice"]["post"]["pending"], 2)
        self.assertEqual(snapshot["targets"]["bob"]["post"]["pending"], 1)

    def test_official_counts_prefer_precise_fields_and_fall_back_individually(self):
        counts = official_counts({
            "stats": {"followerCount": 12000, "videoCount": 9, "heartCount": 0, "diggCount": False},
            "statsV2": {"followerCount": "12345", "videoCount": "unknown", "followingCount": "0"},
        })
        self.assertEqual(counts["posts"], 9)
        self.assertEqual(counts["followers"], 12345)
        self.assertEqual(counts["following"], 0)
        self.assertEqual(counts["extra"], {"hearts": 0, "approximateFollowers": False})
        self.assertNotIn("likes", counts)
        self.assertIsNone(official_counts({"statsV2": {"videoCount": "1.2K", "followerCount": "9007199254740992"}}))
        self.assertTrue(official_counts({"stats": {"followerCount": 12000}})["extra"]["approximateFollowers"])

    def test_legacy_catalog_migrates_and_counts_ready_pending_unresolved_per_kind(self):
        self.catalog.db.execute("DROP TABLE official_counts")
        self.catalog.db.commit()
        legacy = self.catalog
        self.catalog = Catalog(legacy.root, legacy.state_dir, legacy.control, self.fetch, self.download, lambda: self.time)
        self.addCleanup(self.catalog.db.close)
        first = self.page()
        first["officialCounts"] = {"source": "profile_query", "observedAt": 10, "posts": 72, "followers": 0}
        self.fetch.return_value = first
        self.catalog.poll("alice", "post", self.settings)
        self.catalog.drain(self.settings)

        self.time += 300001
        self.fetch.return_value = {
            **self.page(rows=[self.row("2"), {**self.row("3"), "unresolvedReason": "TIKTOK_NO_MEDIA"}]),
            "officialCounts": {"source": "profile_query", "observedAt": 20, "posts": None, "following": 3},
        }
        self.catalog.poll("alice", "post", self.settings)
        self.catalog.health()
        snapshot = self.catalog.health_snapshot
        counts = snapshot["officialCounts"]["alice"]
        self.assertEqual((counts["posts"], counts["followers"], counts["following"]), (72, 0, 3))
        self.assertEqual(counts["fieldObservedAt"], {"posts": 10, "followers": 10, "following": 20})
        report = snapshot["targets"]["alice"]["post"]
        self.assertEqual([report[key] for key in ("ready", "pending", "unresolved")], [1, 1, 1])
        self.assertTrue(report["baseline"])
        self.assertFalse(report["backfill"])

    def test_archived_payloads_are_not_loaded_for_idle_work_or_health(self):
        record = {"username": "alice", "kind": "post", "status": "ready", "raw": "x" * 10000}
        self.catalog.db.executemany(
            "INSERT INTO items VALUES(?,?,?,?)",
            [("123", "post", str(i), json.dumps(record)) for i in range(100)],
        )
        self.catalog.db.commit()
        with patch("catalog_worker.json.loads", wraps=json.loads) as loads:
            self.catalog.drain(self.settings)
            self.catalog.repair(self.settings)
            self.catalog.health()
            self.assertEqual(loads.call_count, 0)

    def test_reader_page_closes_restored_tabs_and_future_popups(self):
        browser = BrowserTransport.__new__(BrowserTransport)
        browser.context = Mock()
        old = [Mock(), Mock(), Mock()]
        current = browser.context.new_page.return_value
        browser.context.pages = old + [current]
        browser.prepare_reader_page()
        for page in old:
            page.close.assert_called_once()
        current.close.assert_not_called()
        popup = Mock()
        callback = browser.context.on.call_args.args[1]
        callback(popup)
        popup.close.assert_called_once()
        callback(current)
        current.close.assert_not_called()

    def test_reader_blocks_heavy_assets_but_keeps_scripts_and_catalog_api(self):
        for resource, blocked in [("image", True), ("media", True), ("font", True), ("stylesheet", True), ("script", False), ("fetch", False)]:
            route = Mock()
            route.request = SimpleNamespace(method="GET", url="https://www.tiktok.com/asset", resource_type=resource)
            BrowserTransport.__new__(BrowserTransport).guard(route)
            self.assertEqual(route.abort.called, blocked)

        # Relationship dialog layout keeps stylesheets while still blocking media.
        rel_browser = BrowserTransport.__new__(BrowserTransport)
        rel_browser.allow_relationship_assets = True
        for resource, blocked in [("media", True), ("stylesheet", False), ("image", False)]:
            route = Mock()
            route.request = SimpleNamespace(method="GET", url="https://www.tiktok.com/asset", resource_type=resource)
            rel_browser.guard(route)
            self.assertEqual(route.abort.called, blocked)

    def test_session_recycles_aged_browser_and_keeps_one_transport(self):
        old, replacement = Mock(), Mock()
        with patch("catalog_regular_browser.RegularBrowserTransport", side_effect=[old, replacement]) as launch, patch(
            "catalog_worker.cookies", return_value={}
        ), patch("catalog_provider.fetch_page", return_value={"items": []}), patch(
            "catalog_worker.time.monotonic", side_effect=[10, 11, 20, 21, 3610, 3610, 3611]
        ), patch.dict("os.environ", {"TIKTOK_CATALOG_BROWSER_MAX_AGE_SECONDS": "3600"}):
            session = SessionProvider()
            session("alice", "post")
            session("alice", "repost")
            self.assertEqual(launch.call_count, 1)
            session("alice", "story")
            old.close.assert_called_once()
            self.assertIs(session.browser, replacement)
            self.assertEqual(launch.call_count, 2)
            session.close()

    def test_reader_freezes_only_between_fetches_and_resumes_before_navigation(self):
        browser = Mock()
        operations = []
        browser.resume.side_effect = lambda: operations.append("resume")
        browser.pause.side_effect = lambda: operations.append("pause")
        browser.navigate.side_effect = lambda name: operations.append("navigate")
        with patch("catalog_regular_browser.RegularBrowserTransport", return_value=browser), patch(
            "catalog_worker.cookies", return_value={}
        ), patch("catalog_provider.fetch_page", side_effect=lambda *_: operations.append("fetch") or {"items": []}):
            session = SessionProvider()
            session("alice", "post")
            session("bob", "story")
        self.assertEqual(operations, ["fetch", "pause", "resume", "navigate", "fetch", "pause"])

    def test_regular_page_lifecycle_freeze_can_be_resumed(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        browser.lifecycle = Mock()
        browser.pause()
        browser.resume()
        self.assertEqual(
            [(c.args[0], c.args[1]) for c in browser.lifecycle.send.call_args_list],
            [("Emulation.setScriptExecutionDisabled", {"value": True}), ("Emulation.setScriptExecutionDisabled", {"value": False})],
        )

    def test_idle_releases_renderer_once_then_reloads_target_for_next_work(self):
        browser = Mock()
        with patch("catalog_regular_browser.RegularBrowserTransport", return_value=browser), patch(
            "catalog_worker.cookies", return_value={}
        ), patch("catalog_provider.fetch_page", return_value={"items": []}), patch.dict(
            "os.environ", {"TIKTOK_CATALOG_PAGE_IDLE_SECONDS": "0", "CHROMIUM_IDLE_RELEASE_SECONDS": "0"}
        ):
            session = SessionProvider()
            session("alice", "post")
            session.idle()
            session.idle()
            browser.park.assert_called_once()
            self.assertIsNone(session.name)
            session("alice", "story")
            browser.navigate.assert_called_once_with("alice")
            session.close()

    def test_bounded_lifecycle_keeps_warm_page_then_parks_then_releases_browser(self):
        first, second = Mock(), Mock()
        first.select_anonymous.return_value = False
        first.memory_rss_mb.return_value = 300.0
        second.memory_rss_mb.return_value = 250.0
        clock = [100.0]
        with patch("catalog_regular_browser.RegularBrowserTransport", side_effect=[first, second]) as launch, patch(
            "catalog_worker.cookies", return_value={}
        ), patch("catalog_provider.fetch_page", return_value={"items": []}), patch(
            "catalog_worker.time.monotonic", side_effect=lambda: clock[0]
        ), patch.dict(
            "os.environ",
            {
                "TIKTOK_CATALOG_PAGE_IDLE_SECONDS": "30",
                "CHROMIUM_IDLE_RELEASE_SECONDS": "180",
                "TIKTOK_CATALOG_BROWSER_MAX_RSS_MB": "768",
            },
        ):
            session = SessionProvider()
            session("alice", "story")
            clock[0] = 110.0
            session.idle()
            first.park.assert_not_called()
            first.close.assert_not_called()
            # Same target and identity within warm window skips redundant navigation.
            session("alice", "repost")
            first.navigate.assert_not_called()
            # Past page idle window -> parks renderer without killing browser.
            clock[0] = 145.0
            session.idle()
            first.park.assert_called_once()
            first.close.assert_not_called()
            # Past browser idle release window -> closes browser completely.
            clock[0] = 295.0
            session.idle()
            first.close.assert_called_once()
            self.assertIsNone(session.browser)
            # Next query relaunches on demand.
            session("alice", "story")
            self.assertEqual(launch.call_count, 2)
            self.assertIs(session.browser, second)
            session.close()

    def test_long_reused_query_starts_both_idle_windows_after_completion(self):
        browser = Mock()
        browser.select_anonymous.return_value = False
        clock = [0]

        def fetch(*_):
            clock[0] += 200
            return {"items": []}

        with patch("catalog_regular_browser.RegularBrowserTransport", return_value=browser), patch(
            "catalog_worker.cookies", return_value={}
        ), patch("catalog_provider.fetch_page", side_effect=fetch), patch(
            "catalog_worker.time.monotonic", side_effect=lambda: clock[0]
        ), patch.dict("os.environ", {
            "TIKTOK_CATALOG_PAGE_IDLE_SECONDS": "30", "CHROMIUM_IDLE_RELEASE_SECONDS": "180",
            "TIKTOK_CATALOG_BROWSER_MAX_AGE_SECONDS": "0",
        }):
            session = SessionProvider()
            for _ in range(2):
                session("alice", "story")
                clock[0] += 29
                session.idle()
                browser.park.assert_not_called()
                browser.close.assert_not_called()
            clock[0] += 1
            session.idle()
            browser.park.assert_called_once()
            clock[0] += 149
            session.idle()
            browser.close.assert_not_called()
            clock[0] += 1
            session.idle()
            browser.close.assert_called_once()

    def test_proc_group_rss_and_pss_ignore_partial_and_unrelated_processes(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        browser.chrome = Mock(pid=100)
        browser.chrome.poll.return_value = None
        browser.display = Mock(pid=200)
        with tempfile.TemporaryDirectory() as tmp, patch("catalog_regular_browser.time.monotonic") as clock:
            root = Path(tmp)

            def process(pid, stat, rss):
                entry = root / str(pid)
                entry.mkdir()
                (entry / "stat").write_text(f"{pid} (chrome ) worker) {stat}")
                (entry / "status").write_text(f"VmRSS: {rss * 1024} kB\n")
                return entry

            chrome = process(100, "S 1 100 100", 400)
            renderer = process(101, "R 100 100 100", 400)
            display = process(200, "S 1 1 1", 32)
            process(102, "S 1", 500)
            process(103, "R 1 invalid", 500)
            process(104, "S 1 999 999", 500)
            process(105, "S 1 100 100", 500).joinpath("status").unlink()
            chrome.joinpath("smaps_rollup").write_text("Pss: 204800 kB\nPss_Anon: 102400 kB\n")
            renderer.joinpath("smaps").write_text("Pss: 51200 kB\nPss: 51200 kB\n")
            display.joinpath("smaps_rollup").write_text("Pss: 16384 kB\n")
            self.assertEqual(browser.memory_rss_mb(root), 832)
            clock.return_value = 10
            self.assertEqual(browser.memory_pss_mb(root), 316)
            clock.return_value = 39
            self.assertIsNone(browser.memory_pss_mb(root))
            clock.return_value = 40
            self.assertEqual(browser.memory_pss_mb(root), 316)
            self.assertIsNone(browser.memory_rss_mb(root / "missing"))
            browser.chrome.poll.return_value = 0
            self.assertIsNone(browser.memory_rss_mb(root))

    def test_initial_pss_confirmation_waits_for_navigation_to_settle(self):
        with patch.object(RegularBrowserTransport, "open"), patch(
            "catalog_regular_browser.time.monotonic", return_value=100
        ) as clock:
            browser = RegularBrowserTransport("alice", {}, anonymous=True)
            browser.memory_rss_mb = Mock(return_value=900)
            browser._memory_mb = Mock(return_value=800)
            browser.close = Mock()
            session = SessionProvider()
            session.browser = browser
            session.max_rss_mb = 768
            clock.return_value = 129
            session.idle()
            browser._memory_mb.assert_not_called()
            browser.close.assert_not_called()
            clock.return_value = 130
            with patch("catalog_worker.record") as metrics:
                session.idle()
                metrics.assert_called_once_with("browser_restart", 1, {"platform": "tt", "reason": "memory"})
            browser.close.assert_called_once()

    def test_unreadable_empty_and_aggregate_proc_samples(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            browser, "_memory_processes", return_value=[Path(tmp)]
        ), patch("catalog_regular_browser.time.monotonic", side_effect=[0, 30, 60]):
            rollup = Path(tmp) / "smaps_rollup"
            rollup.touch()
            self.assertIsNone(browser.memory_pss_mb())
            with patch.object(Path, "open", side_effect=PermissionError):
                self.assertIsNone(browser.memory_pss_mb())
                self.assertIsNone(browser.memory_rss_mb())
            rollup.write_bytes(b"Pss: 1024 kB\nPss: 2048 kB\n")
            self.assertEqual(browser.memory_pss_mb(), 1)

    def test_shared_rss_or_unavailable_pss_does_not_restart_browser(self):
        session = SessionProvider()
        session.max_rss_mb = 768
        browser = session.browser = Mock()
        browser.memory_rss_mb.side_effect = [767, 832, 832]
        browser.memory_pss_mb.side_effect = [316, None]
        session.idle()
        browser.memory_pss_mb.assert_not_called()
        session.idle()
        session.idle()
        self.assertEqual(browser.memory_pss_mb.call_count, 2)
        browser.close.assert_not_called()

    def test_rss_limit_recycles_browser_at_safe_point(self):
        heavy, fresh = Mock(), Mock()
        heavy.memory_rss_mb.return_value = 900.0
        heavy.memory_pss_mb.return_value = 768.0
        fresh.memory_rss_mb.return_value = 200.0
        with patch("catalog_regular_browser.RegularBrowserTransport", side_effect=[heavy, fresh]) as launch, patch(
            "catalog_worker.cookies", return_value={}
        ), patch("catalog_provider.fetch_page", return_value={"items": []}), patch.dict(
            "os.environ", {"TIKTOK_CATALOG_BROWSER_MAX_RSS_MB": "768", "CHROMIUM_IDLE_RELEASE_SECONDS": "0"}
        ):
            session = SessionProvider()
            session("alice", "story")
            session.idle()
            heavy.close.assert_called_once()
            self.assertIsNone(session.browser)
            session("alice", "story")
            self.assertEqual(launch.call_count, 2)
            self.assertIs(session.browser, fresh)
            session.close()

    def test_error_classification_separates_transport_network_and_http_from_parse_contract(self):
        from catalog_errors import classify_failure

        self.assertEqual(classify_failure(RuntimeError("TIKTOK_BROWSER_START_FAILED")).category, "transport")
        self.assertTrue(classify_failure(RuntimeError("TIKTOK_BROWSER_START_FAILED")).retryable)
        self.assertEqual(classify_failure(RuntimeError("TIKTOK_POST_FETCH_FAILED")).category, "network")
        self.assertTrue(classify_failure(RuntimeError("TIKTOK_POST_FETCH_FAILED")).retryable)
        self.assertEqual(classify_failure(RuntimeError("TIKTOK_HTTP_REJECTED")).category, "http")
        self.assertEqual(classify_failure(RuntimeError("TIKTOK_STOPPING")).category, "stopping")
        self.assertEqual(classify_failure(RuntimeError("TIKTOK_ITEMS_INVALID")).category, "parse_contract")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.time = 10000
        self.settings = {
            "version": 1,
            "allowedIds": ["100", "200"],
            "users": {
                uid: {
                    "tiktokTargets": {
                        "alice": {
                            "generation": uid,
                            "joinedAt": 1000,
                            "notifications": {
                                kind: {"enabled": True, "since": 1000}
                                for kind in ("post", "repost", "story", "profile")
                            },
                        }
                    }
                }
                for uid in ("100", "200")
            },
        }
        self.fetch = Mock()

        def download(url, file, kind):
            file.parent.mkdir(parents=True, exist_ok=True)
            dest = file.with_suffix(".mp4" if kind == "video" else ".jpg")
            dest.write_bytes(
                b"\x00\x00\x00\x18ftypisom" + b"x" * 5000
                if kind == "video"
                else b"\xff\xd8\xff" + b"x" * 32
            )
            return dest

        self.download = Mock(side_effect=download)
        self.catalog = Catalog(
            root / "downloads",
            root / "state",
            root / "control",
            self.fetch,
            self.download,
            lambda: self.time,
        )
        self.addCleanup(self.catalog.db.close)

    def notices(self):
        return [json.loads(data) for (data,) in self.catalog.db.execute("SELECT data FROM outbox")
                if json.loads(data).get("kind") == "notice"]

    @patch.dict(sys.modules, {"requests": Mock()})
    def test_manual_links_archive_separately_and_reuse_media(self):
        self.fetch.return_value = self.page()
        request = {"userId": "100", "url": "https://www.tiktok.com/@alice/video/1", "at": self.time}
        self.settings["tiktokRequests"] = {"100-1-0": request}
        self.catalog.manual_requests(self.settings)
        event = json.loads(self.catalog.db.execute("SELECT data FROM outbox").fetchone()[0])
        self.assertTrue(event["manual"])
        self.assertEqual(event["files"], ["tiktok/manual/alice/posts/1/01.mp4"])
        base = self.catalog.root / "tiktok/manual/alice"
        self.assertTrue((base / "posts/1/metadata.json").is_file())
        self.assertTrue((base / "posts/1/caption.txt").is_file())
        self.assertTrue((base / "media/1_01.mp4").samefile(base / "posts/1/01.mp4"))
        self.assertFalse((self.catalog.root / "tiktok/alice/posts/1").exists())
        self.settings["tiktokRequests"]["100-2-0"] = dict(request)
        self.catalog.manual_requests(self.settings)
        self.assertEqual(self.download.call_count, 1)
        self.assertEqual(self.catalog.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 2)

    @patch.dict(sys.modules, {"requests": Mock()})
    def test_shared_live_redirect_dispatches_once_without_downloading_post(self):
        rid = "100-1-0"
        url = "https://vt.tiktok.com/ZS9PRKm1TY14Y-ljFyz/"
        self.settings["tiktokRequests"] = {rid: {"id": rid, "userId": "100", "at": self.time, "url": url}}
        response = sys.modules["requests"].get.return_value
        response.status_code = 302
        response.headers = {"Location": "https://www.tiktok.com/@alice/live?room_id=123"}
        self.catalog.manual_requests(self.settings)
        pending = self.catalog.state_dir / "tiktok/live-requests" / (rid + ".json")
        self.assertEqual(json.loads(pending.read_text())["room"], "123")
        self.assertEqual(json.loads(pending.read_text())["name"], "alice")
        pending.unlink()
        self.catalog.manual_requests(self.settings)
        self.assertFalse(pending.exists())
        self.fetch.assert_not_called()

    @patch("catalog_worker.POST_POLL_TEST_INTERVAL", 3600)
    def test_post_poll_test_waits_an_hour_on_failure_and_success(self):
        self.fetch.side_effect = RuntimeError("TIKTOK_EMPTY_RESPONSE")
        start = self.time
        self.catalog.poll("alice", "post", self.settings)
        self.assertEqual(self.catalog.stream("alice", "post")["nextAt"], start + 3600000)
        self.time = start + 3599999
        self.catalog.poll("alice", "post", self.settings)
        self.assertEqual(self.fetch.call_count, 1)
        self.time = start + 3600000
        self.fetch.side_effect = None
        self.fetch.return_value = self.page()
        self.catalog.poll("alice", "post", self.settings)
        self.assertEqual(self.catalog.stream("alice", "post")["nextAt"], start + 7200000)

    def test_transient_poll_notifies_only_third_failure_and_recovery(self):
        self.fetch.side_effect = RuntimeError("TIKTOK_PROVIDER_TIMEOUT")
        for attempt in range(1, 5):
            self.catalog.poll("alice", "post", self.settings)
            state = self.catalog.stream("alice", "post")
            self.catalog.health()
            health = json.loads((self.catalog.folder / "health.json").read_text())
            self.assertEqual(bool(health["targets"]["alice"]["post"]["failures"]), attempt >= 3)
            self.assertEqual(len(self.notices()), int(attempt >= 3))
            self.time = state["nextAt"]
        self.fetch.side_effect = None
        self.fetch.return_value = self.page()
        self.catalog.poll("alice", "post", self.settings)
        self.assertEqual(len(self.notices()), 2)

    def test_two_transient_poll_failures_recover_silently_and_reset(self):
        self.fetch.side_effect = RuntimeError("TIKTOK_PROVIDER_TIMEOUT")
        for _ in range(2):
            self.catalog.poll("alice", "post", self.settings)
            self.time = self.catalog.stream("alice", "post")["nextAt"]
        self.fetch.side_effect = None
        self.fetch.return_value = self.page()
        self.catalog.poll("alice", "post", self.settings)
        self.assertEqual(self.notices(), [])
        self.time = self.catalog.stream("alice", "post")["nextAt"]
        self.fetch.side_effect = RuntimeError("TIKTOK_PROVIDER_TIMEOUT")
        self.catalog.poll("alice", "post", self.settings)
        self.assertEqual(self.notices(), [])

    def test_archive_waits_three_failures_before_notifying(self):
        self.fetch.return_value = self.page()
        self.catalog.poll("alice", "post", self.settings)
        self.download.side_effect = TimeoutError()
        for attempt in range(1, 5):
            self.catalog.drain(self.settings)
            self.assertEqual(len(self.notices()), int(attempt >= 3))
            self.time = self.records()[0]["retryAt"]

    def test_captcha_still_alerts_immediately(self):
        self.fetch.side_effect = RuntimeError("TIKTOK_CAPTCHA_REQUIRED")
        self.catalog.poll("alice", "post", self.settings)
        self.assertEqual(len(self.notices()), 1)
        self.catalog.health()
        health = json.loads((self.catalog.folder / "health.json").read_text())
        self.assertEqual(health["targets"]["alice"]["post"]["failures"], 1)

    def test_real_download_disk_full_is_not_masked_as_a_transient_network_error(self):
        self.fetch.return_value = self.page()
        self.catalog.poll("alice", "post", self.settings)
        self.download.side_effect = OSError(errno.ENOSPC, "disk full")
        self.catalog.drain(self.settings)
        self.assertEqual(len(self.notices()), 1)
        self.assertTrue(self.records()[0]["archiveAlerted"])

    def test_unresolved_content_waits_three_repairs_and_recovers_only_after_alert(self):
        self.fetch.return_value = self.page("repost", rows=[self.unresolved()])
        self.catalog.poll("alice", "repost", self.settings)
        self.assertEqual(self.notices(), [])
        self.fetch.side_effect = RuntimeError("TIKTOK_ITEM_UNAVAILABLE")
        for attempt in range(1, 5):
            self.catalog.repair(self.settings)
            self.assertEqual(len(self.notices()), int(attempt >= 3))
            self.time = self.records()[0]["retryAt"]
        self.fetch.side_effect = None
        self.fetch.return_value = {"items": [self.row("2")]}
        self.catalog.repair(self.settings)
        self.assertEqual(len(self.notices()), 2)

    def test_pending_poll_failure_count_survives_reopening_database(self):
        self.fetch.side_effect = RuntimeError("TIKTOK_PROVIDER_TIMEOUT")
        for _ in range(2):
            self.catalog.poll("alice", "post", self.settings)
            self.time = self.catalog.stream("alice", "post")["nextAt"]
        restarted = Catalog(self.catalog.root, self.catalog.state_dir, self.catalog.control,
                            self.fetch, self.download, lambda: self.time)
        self.addCleanup(restarted.db.close)
        restarted.poll("alice", "post", self.settings)
        self.assertEqual(restarted.stream("alice", "post")["failures"], 3)
        self.assertEqual(len(self.notices()), 1)

    def row(self, iid="1", caption="caption"):
        return {
            "id": iid,
            "authorId": "10",
            "author": "alice",
            "caption": caption,
            "publishedAt": 1,
            "assets": [{"type": "video", "url": "https://v.tiktokcdn.com/test.mp4"}],
        }

    def page(self, kind="post", rows=None, more=False, cursor="0", uid="10"):
        return {
            "version": 1,
            "userId": uid,
            "username": "alice",
            "kind": kind,
            "items": rows if rows is not None else [self.row()],
            "hasMore": more,
            "cursor": cursor,
        }

    def records(self):
        return [
            json.loads(row[0])
            for row in self.catalog.db.execute("SELECT data FROM items")
        ]

    def test_monitor_only_waits_for_explicit_history(self):
        for user in self.settings["users"].values():
            user["tiktokTargets"]["alice"].update(monitorOnly=True, joinedAt=100)
        self.fetch.return_value = self.page(more=True, cursor="2")
        self.catalog.poll("alice", "post", self.settings)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.catalog.stream("alice", "post")["cursor"], "0")
        self.settings["users"]["100"]["tiktokTargets"]["alice"]["historyAt"] = self.time
        self.catalog.poll("alice", "post", self.settings)
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.catalog.stream("alice", "post")["cursor"], "2")

    def test_monitor_only_preserves_unresolved_items_with_zero_published_at(self):
        for user in self.settings["users"].values():
            user["tiktokTargets"]["alice"].update(monitorOnly=True, joinedAt=5000)
        old_item = self.row("1")
        old_item["publishedAt"] = 1000
        unresolved_item = self.row("2")
        unresolved_item.update(publishedAt=0, assets=[], unresolvedReason="TIKTOK_MEDIA_MISSING")
        self.fetch.return_value = self.page(rows=[unresolved_item, old_item], more=False)
        self.catalog.poll("alice", "post", self.settings)
        records = self.records()
        self.assertEqual([r["item"]["id"] for r in records], ["2"])
        self.assertEqual(records[0]["status"], "unresolved")
        self.assertEqual(records[0]["item"]["unresolvedReason"], "TIKTOK_MEDIA_MISSING")

    def test_initial_baseline_all_pages_quiet_then_new_post_notifies_both(self):
        self.fetch.return_value = self.page(more=True, cursor="2")
        self.catalog.poll("alice", "post", self.settings)
        self.assertFalse(self.catalog.stream("alice", "post")["baseline"])
        self.time += 30001
        self.fetch.return_value = self.page(rows=[self.row("2")])
        self.catalog.poll("alice", "post", self.settings)
        self.assertTrue(self.catalog.stream("alice", "post")["baseline"])
        self.assertTrue(all(not r["recipients"] for r in self.records()))
        self.time += 300001
        self.fetch.return_value = self.page(rows=[self.row("3"), self.row("1")])
        self.catalog.poll("alice", "post", self.settings)
        self.assertEqual(len(self.records()[-1]["recipients"]), 2)
        self.catalog.drain(self.settings)
        self.catalog.flush()
        events = [
            json.loads(f.read_text())
            for f in (self.catalog.state_dir / "tiktok/events").glob("*.json")
        ]
        self.assertEqual(sum(bool(e["recipients"]) for e in events), 1)

    def test_story_first_scan_eligible_disable_does_not_disable_archive(self):
        self.settings["users"]["200"]["tiktokTargets"]["alice"]["notifications"][
            "story"
        ]["enabled"] = False
        self.fetch.return_value = self.page("story")
        self.catalog.poll("alice", "story", self.settings)
        record = self.records()[0]
        self.assertEqual([r["userId"] for r in record["recipients"]], ["100"])
        self.catalog.drain(self.settings)
        self.assertEqual(self.records()[0]["status"], "ready")

    def test_error_preserves_baseline_and_history_and_other_kind_independent(self):
        self.fetch.return_value = self.page()
        self.catalog.poll("alice", "post", self.settings)
        self.time += 300001
        self.fetch.side_effect = RuntimeError("TIKTOK_RESPONSE_INVALID")
        self.catalog.poll("alice", "post", self.settings)
        state = self.catalog.stream("alice", "post")
        self.assertTrue(state["baseline"])
        self.assertEqual(state["failures"], 1)
        self.assertEqual(len(self.records()), 1)
        self.assertFalse(self.catalog.stream("alice", "story")["baseline"])

    def test_repost_old_original_is_new_activity_and_shared_download(self):
        self.fetch.return_value = self.page()
        self.catalog.poll("alice", "post", self.settings)
        self.fetch.return_value = self.page("repost", rows=[])
        self.catalog.poll("alice", "repost", self.settings)
        self.time += 300001
        self.fetch.return_value = self.page("repost")
        self.catalog.poll("alice", "repost", self.settings)
        self.assertEqual(len(self.records()[1]["recipients"]), 2)
        self.catalog.drain(self.settings)
        self.assertEqual(self.download.call_count, 1)
        self.assertEqual(self.records()[0]["files"][0].split("/")[-1], "01.mp4")

    def test_new_subscriber_gets_active_story_without_resending_to_original(self):
        original = self.settings["users"]["200"]["tiktokTargets"].pop("alice")
        self.fetch.return_value = self.page("story")
        self.catalog.poll("alice", "story", self.settings)
        self.catalog.drain(self.settings)
        self.catalog.flush()
        self.settings["users"]["200"]["tiktokTargets"]["alice"] = original
        self.time += 120001
        self.catalog.poll("alice", "story", self.settings)
        self.catalog.flush()
        events = [
            json.loads(f.read_text())
            for f in (self.catalog.state_dir / "tiktok/events").glob("*.json")
        ]
        self.assertEqual(
            sorted([r["userId"] for e in events for r in e["recipients"]]),
            ["100", "200"],
        )

    def test_pending_story_new_subscriber_uses_new_event_timestamp(self):
        new_sub = self.settings["users"]["200"]["tiktokTargets"].pop("alice")
        self.fetch.return_value = self.page("story")
        self.catalog.poll("alice", "story", self.settings)
        self.time += 120001
        new_sub["joinedAt"] = self.time
        new_sub["notifications"]["story"]["since"] = self.time
        self.settings["users"]["200"]["tiktokTargets"]["alice"] = new_sub
        self.catalog.poll("alice", "story", self.settings)
        self.catalog.drain(self.settings)
        self.catalog.flush()
        events = [
            json.loads(f.read_text())
            for f in (self.catalog.state_dir / "tiktok/events").glob("*.json")
        ]
        delivered = [(r["userId"], e["at"]) for e in events for r in e["recipients"]]
        self.assertIn(("100", 10000), delivered)
        self.assertIn(("200", new_sub["joinedAt"]), delivered)
        self.assertEqual(len(delivered), 2)

    def test_profile_revert_is_a_distinct_change(self):
        def page(nickname):
            return {
                "version": 1,
                "userId": "10",
                "username": "alice",
                "kind": "profile",
                "profile": {
                    "id": "10",
                    "username": "alice",
                    "nickname": nickname,
                    "bio": "bio",
                    "avatarKey": "/a.jpg",
                },
                "avatar": "https://p.tiktokcdn.com/a.jpg",
            }

        for nickname in ["A", "B", "A"]:
            self.fetch.return_value = page(nickname)
            self.catalog.poll("alice", "profile", self.settings)
            self.time += 1800001
        self.assertEqual(len(self.records()), 3)
        self.assertEqual(sum(bool(r["recipients"]) for r in self.records()), 2)

    def test_retry_refreshes_urls_without_changing_recipients_or_observed_time(self):
        self.fetch.return_value = self.page("story")
        self.catalog.poll("alice", "story", self.settings)
        self.download.side_effect = RuntimeError("expired")
        self.catalog.drain(self.settings)
        before = self.records()[0]
        self.time += 60001
        fresh = self.row()
        fresh["assets"][0]["url"] = "https://v.tiktokcdn.com/fresh.mp4"
        self.fetch.return_value = {"items": [fresh]}
        self.catalog.drain(self.settings)
        record = self.records()[0]
        self.assertEqual(
            record["item"]["assets"][0]["url"], "https://v.tiktokcdn.com/fresh.mp4"
        )
        self.assertEqual(record["recipients"], before["recipients"])
        self.assertEqual(record["at"], before["at"])

    def test_caption_edits_update_local_text_without_new_event(self):
        self.fetch.return_value = self.page()
        self.catalog.poll("alice", "post", self.settings)
        self.catalog.drain(self.settings)
        self.catalog.flush()
        self.time += 300001
        self.fetch.return_value = self.page(rows=[self.row(caption="edited")])
        self.catalog.poll("alice", "post", self.settings)
        self.assertEqual(
            (self.catalog.root / "tiktok/alice/posts/1/caption.txt").read_text(),
            "edited",
        )
        self.assertEqual(
            self.catalog.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0
        )

    def test_last_unsubscribe_stops_pending_work_and_keeps_history(self):
        self.fetch.return_value = self.page()
        self.catalog.poll("alice", "post", self.settings)
        for user in self.settings["users"].values():
            user["tiktokTargets"] = {}
        self.catalog.drain(self.settings)
        self.download.assert_not_called()
        self.assertEqual(len(self.records()), 1)

    def test_download_tries_valid_alternatives_and_preserves_browser_headers(self):
        asset = {
            "url": "https://a.tiktokcdn.com/a.mp4",
            "urls": ["https://a.tiktokcdn.com/a.mp4", "https://b.tiktokcdn.com/a.mp4"],
            "type": "video",
            "headers": {
                "User-Agent": "Browser UA",
                "Referer": "https://www.tiktok.com/",
            },
        }
        destination = self.catalog.root / "sample"
        saved = destination.with_suffix(".mp4")
        self.download.side_effect = [RuntimeError("403"), saved]
        self.assertEqual(self.catalog.download_asset(asset, destination), saved)
        self.assertEqual(
            [call.args[0] for call in self.download.call_args_list], asset["urls"]
        )
        self.assertEqual(
            self.download.call_args.kwargs["headers"]["User-Agent"], "Browser UA"
        )

    def unresolved(self, iid="2"):
        row = self.row(iid)
        row.update(
            assets=[],
            unresolvedReason="TIKTOK_VIDEO_URL_MISSING",
            raw={"id": iid, "video": {"duration": 5}},
        )
        return row

    def test_partial_page_advances_and_archives_valid_items_without_losing_bad_record(
        self,
    ):
        self.fetch.return_value = self.page(
            "repost", rows=[self.row("1"), self.unresolved("2")], more=True, cursor="2"
        )
        self.catalog.poll("alice", "repost", self.settings)
        state = self.catalog.stream("alice", "repost")
        self.assertEqual(state["cursor"], "2")
        self.assertEqual(state["failures"], 0)
        records = {r["item"]["id"]: r for r in self.records()}
        self.assertEqual(records["2"]["status"], "unresolved")
        self.assertEqual(records["2"]["item"]["raw"]["video"], {"duration": 5})
        self.catalog.drain(self.settings)
        records = {r["item"]["id"]: r for r in self.records()}
        self.assertEqual(records["1"]["status"], "ready")
        self.assertEqual(records["2"]["status"], "unresolved")
        self.catalog.health()
        h = json.loads((self.catalog.folder / "health.json").read_text())
        self.assertEqual(h["unresolved"], 1)
        self.assertIn("待補查", h["targets"]["alice"]["repost"]["phase"])

    def test_unresolved_retry_survives_restart_and_preserves_silent_baseline(self):
        self.fetch.return_value = self.page("repost", rows=[self.unresolved()])
        self.catalog.poll("alice", "repost", self.settings)
        before = self.records()[0]
        self.fetch.side_effect = RuntimeError("TIKTOK_ITEM_UNAVAILABLE")
        self.catalog.repair(self.settings)
        self.assertEqual(self.records()[0]["status"], "unresolved")
        self.assertGreater(self.records()[0]["retryAt"], self.time)
        self.catalog.db.close()
        restarted = Catalog(
            self.catalog.root,
            self.catalog.state_dir,
            self.catalog.control,
            self.fetch,
            self.download,
            lambda: self.time,
        )
        self.addCleanup(restarted.db.close)
        self.time += 120001
        self.fetch.side_effect = None
        self.fetch.return_value = {"version": 1, "items": [self.row("2")]}
        restarted.repair(self.settings)
        restarted.drain(self.settings)
        record = json.loads(
            restarted.db.execute("SELECT data FROM items").fetchone()[0]
        )
        self.assertEqual(record["status"], "ready")
        self.assertEqual(record["at"], before["at"])
        self.assertEqual(record["recipients"], [])
        self.assertNotIn("raw", record["item"])

    def test_bad_refresh_does_not_downgrade_an_already_archived_item(self):
        self.fetch.return_value = self.page()
        self.catalog.poll("alice", "post", self.settings)
        self.catalog.drain(self.settings)
        before = self.records()[0]
        self.time += 300001
        self.fetch.return_value = self.page(rows=[self.unresolved("1")])
        self.catalog.poll("alice", "post", self.settings)
        after = self.records()[0]
        self.assertEqual(after["status"], "ready")
        self.assertEqual(after["files"], before["files"])
        self.assertEqual(after["item"]["assets"], before["item"]["assets"])

    def test_unresolved_new_activity_keeps_original_recipients_and_retry_deadline(self):
        self.fetch.return_value = self.page("repost", rows=[])
        self.catalog.poll("alice", "repost", self.settings)
        self.time += 300001
        self.fetch.return_value = self.page("repost", rows=[self.unresolved()])
        self.catalog.poll("alice", "repost", self.settings)
        before = self.records()[0]
        self.assertEqual(len(before["recipients"]), 2)
        self.fetch.side_effect = RuntimeError("TIKTOK_ITEM_UNAVAILABLE")
        self.catalog.repair(self.settings)
        calls = self.fetch.call_count
        self.catalog.repair(self.settings)
        self.assertEqual(self.fetch.call_count, calls)
        self.time += 120001
        self.fetch.side_effect = None
        self.fetch.return_value = {"version": 1, "items": [self.row("2")]}
        self.catalog.repair(self.settings)
        after = self.records()[0]
        self.assertEqual(after["status"], "pending")
        self.assertEqual(after["recipients"], before["recipients"])
        self.assertEqual(after["at"], before["at"])

    def test_unresolved_permanent_media_loss_drops_after_six_repairs_and_resolves_alert(self):
        self.fetch.return_value = self.page("repost", rows=[self.unresolved()])
        self.catalog.poll("alice", "repost", self.settings)
        self.fetch.return_value = {"version": 1, "items": [self.unresolved()]}
        for i in range(6):
            self.time += 3600001
            self.catalog.repair(self.settings)
            record = self.records()[0]
            if i < 5:
                self.assertEqual(record["status"], "unresolved")
            else:
                self.assertEqual(record["status"], "unavailable")
                self.assertEqual(record["retryAt"], 0)
                self.assertFalse(record.get("repairAlerted"))
        self.catalog.health()
        h = json.loads((self.catalog.folder / "health.json").read_text())
        self.assertEqual(h["unresolved"], 0)
        notices = [
            json.loads(row[0])
            for row in self.catalog.db.execute("SELECT data FROM outbox").fetchall()
        ]
        self.assertTrue(any(n.get("noticeKind") == "recovery" for n in notices))

        # Subsequent poll with missing URL stays unavailable; valid URL revives it.
        self.time += 300001
        self.fetch.return_value = self.page("repost", rows=[self.unresolved()])
        self.catalog.poll("alice", "repost", self.settings)
        self.assertEqual(self.records()[0]["status"], "unavailable")
        self.time += 300001
        self.fetch.return_value = self.page("repost", rows=[self.row("2")])
        self.catalog.poll("alice", "repost", self.settings)
        self.assertEqual(self.records()[0]["status"], "pending")

    def test_unresolved_transient_network_errors_keep_retrying_beyond_six_attempts(self):
        self.fetch.return_value = self.page("repost", rows=[self.unresolved()])
        self.catalog.poll("alice", "repost", self.settings)
        self.fetch.side_effect = RuntimeError("TIKTOK_NETWORK_FAILED")
        for _ in range(7):
            self.time += 3600001
            self.catalog.repair(self.settings)
        record = self.records()[0]
        self.assertEqual(record["status"], "unresolved")
        self.assertEqual(record["failures"], 7)

    def test_new_account_media_is_local_and_cross_account_repost_deduplicates(self):
        import copy

        self.settings["users"]["100"]["tiktokTargets"]["bob"] = copy.deepcopy(
            self.settings["users"]["100"]["tiktokTargets"]["alice"]
        )
        self.fetch.return_value = self.page()
        self.catalog.poll("alice", "post", self.settings)
        self.fetch.return_value = {**self.page("repost", uid="20"), "username": "bob"}
        self.catalog.poll("bob", "repost", self.settings)
        self.catalog.drain(self.settings)
        alice = self.catalog.root / "tiktok/alice/media/1_01.mp4"
        bob = self.catalog.root / "tiktok/bob/media/1_01.mp4"
        self.assertTrue(alice.exists())
        self.assertTrue(bob.exists())
        self.assertTrue(alice.samefile(bob))
        self.assertEqual(self.download.call_count, 1)
        self.assertFalse((self.catalog.root / "tiktok/media").exists())
        for record in self.records():
            self.assertTrue((self.catalog.root / record["files"][0]).exists())

    def test_marker_prevents_missing_history_replacement(self):
        file = self.catalog.folder / "catalog.sqlite"
        file.unlink()
        with self.assertRaisesRegex(RuntimeError, "HISTORY_MISSING"):
            Catalog(self.catalog.root, self.catalog.state_dir, self.catalog.control)

    def test_reused_username_does_not_silently_switch_account_identity(self):
        self.fetch.return_value = self.page()
        self.catalog.poll("alice", "post", self.settings)
        self.time += 300001
        self.fetch.return_value = self.page(uid="99", rows=[self.row("99")])
        self.catalog.poll("alice", "post", self.settings)
        self.assertEqual(
            self.catalog.stream("alice", "post")["reason"], "TIKTOK_ACCOUNT_ID_CHANGED"
        )
        self.assertEqual(len(self.records()), 1)

    def test_repeated_cursor_and_bad_identity_are_failed_not_empty(self):
        self.fetch.return_value = self.page(more=True, cursor="0")
        self.catalog.poll("alice", "post", self.settings)
        self.assertEqual(self.catalog.stream("alice", "post")["failures"], 1)
        self.assertEqual(self.records(), [])


class ProviderTests(unittest.TestCase):
    def test_page_normalizes_good_rows_and_quarantines_only_bad_media(self):
        ex = Mock()
        ex.catalog_headers = {}
        ex._extract_video_urls.side_effect = lambda v: (
            [v["playAddr"]] if v.get("playAddr") else []
        )
        good = {
            "id": "1",
            "author": {"id": "10", "uniqueId": "alice"},
            "createTime": 1,
            "desc": "good",
            "video": {"playAddr": "https://v.tiktokcdn.com/a.mp4"},
        }
        bad = {
            "id": "2",
            "author": {"id": "10", "uniqueId": "alice"},
            "createTime": 1,
            "desc": "bad",
            "video": {"duration": 5},
        }
        rows = normalize_page([good, bad], ex)
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(rows[0]["assets"]), 1)
        self.assertEqual(rows[1]["unresolvedReason"], "TIKTOK_VIDEO_URL_MISSING")
        self.assertEqual(rows[1]["raw"], bad)
        self.assertEqual(rows[1]["id"], "2")
        with self.assertRaises(ProviderError):
            normalize_page([{"video": {"duration": 5}}], ex)

    def test_session_provider_recovers_crashed_page_that_is_not_closed(self):
        browser = Mock()
        browser.page.is_closed.return_value = False
        with patch(
            "catalog_regular_browser.RegularBrowserTransport", return_value=browser
        ), patch("catalog_worker.cookies", return_value={}), patch(
            "catalog_provider.fetch_page",
            side_effect=RuntimeError("Page.goto: Page crashed"),
        ):
            session = SessionProvider()
            with self.assertRaisesRegex(RuntimeError, "TRANSPORT_FAILED"):
                session("alice", "post")
            browser.close.assert_called_once()
            self.assertIsNone(session.browser)

    def test_regular_context_bypasses_and_unregisters_tiktok_service_workers(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        browser.context, browser.page = Mock(), Mock()
        cdp = browser.context.new_cdp_session.return_value
        browser.lifecycle = cdp

        def registrations(event, handler):
            handler(
                {
                    "registrations": [
                        {"scopeURL": "https://www.tiktok.com/"},
                        {"scopeURL": "https://accounts.google.com/"},
                    ]
                }
            )

        cdp.on.side_effect = registrations
        browser.guard_workers()
        self.assertIn(
            ("Network.setBypassServiceWorker", {"bypass": True}),
            [
                (c.args[0], c.args[1])
                for c in cdp.send.call_args_list
                if len(c.args) == 2
            ],
        )
        scopes = [
            c.args[1]["scopeURL"]
            for c in cdp.send.call_args_list
            if c.args[0] == "ServiceWorker.unregister"
        ]
        self.assertEqual(scopes, ["https://www.tiktok.com/"])
        self.assertIn(
            "ServiceWorkerContainer.prototype.register",
            browser.context.add_init_script.call_args.args[0],
        )

    def test_session_provider_recovers_closed_browser_without_captcha_retry(self):
        browser, replacement = Mock(), Mock()
        browser.page.is_closed.return_value = True
        with patch(
            "catalog_regular_browser.RegularBrowserTransport",
            side_effect=[browser, replacement],
        ), patch("catalog_worker.cookies", return_value={}), patch(
            "catalog_provider.fetch_page",
            side_effect=[RuntimeError("browser has been closed"), {"items": []}],
        ):
            session = SessionProvider()
            with self.assertRaisesRegex(RuntimeError, "TRANSPORT_FAILED"):
                session("alice", "post")
            browser.close.assert_called_once()
            self.assertIsNone(session.browser)
            self.assertEqual(session("alice", "post"), {"items": []})
            self.assertIs(session.browser, replacement)
            session.close()

    def test_session_provider_reuses_browser_and_stops_requests_after_captcha(self):
        browser = Mock()
        with patch(
            "catalog_regular_browser.RegularBrowserTransport", return_value=browser
        ) as launch, patch("catalog_worker.cookies", return_value={}), patch(
            "catalog_provider.fetch_page", return_value={"items": []}
        ) as fetch:
            session = SessionProvider()
            session("alice", "post")
            session("alice", "repost")
            launch.assert_called_once()
            browser.navigate.assert_called_once_with("alice")
            browser.navigate.reset_mock()
            session("bob", "post")
            browser.navigate.assert_called_once_with("bob")
            fetch.side_effect = RuntimeError("TIKTOK_CAPTCHA_REQUIRED")
            with self.assertRaisesRegex(RuntimeError, "CAPTCHA"):
                session("bob", "story")
            before = fetch.call_count
            with self.assertRaisesRegex(RuntimeError, "CAPTCHA"):
                session("alice", "post")
            self.assertEqual(fetch.call_count, before)
            session.close()
            browser.close.assert_called_once()

    def test_asset_cookie_headers_are_never_forwarded(self):
        session, response = Mock(), Mock()
        response.status_code = 200
        response.iter_content.return_value = [b"\x00\x00\x00\x18ftypisom" + b"x" * 20]
        session.get.return_value = response
        with tempfile.TemporaryDirectory() as folder:
            file = download(
                "https://v.tiktokcdn.com/a.mp4",
                Path(folder) / "sample",
                "video",
                session,
                headers={"Cookie": "never-forward", "User-Agent": "Browser UA"},
            )
            self.assertEqual(file.suffix, ".mp4")
        self.assertNotIn("Cookie", session.get.call_args.kwargs["headers"])
        self.assertEqual(
            session.get.call_args.kwargs["headers"]["User-Agent"], "Browser UA"
        )

    def test_browser_guard_rejects_writes_and_unexpected_api(self):
        for method, path, blocked in [
            ("POST", "/api/story/item_list/", True),
            ("GET", "/api/story/view/", True),
            ("GET", "/api/story/item_list/", False),
        ]:
            route = Mock()
            route.request = SimpleNamespace(
                method=method, url="https://www.tiktok.com" + path
            )
            BrowserTransport.__new__(BrowserTransport).guard(route)
            self.assertEqual(route.abort.called, blocked)
            self.assertEqual(route.continue_.called, not blocked)

    def test_automated_reader_preserves_manually_prepared_session(self):
        factory, engine, context = Mock(), Mock(), Mock()
        factory.start.return_value = engine
        engine.chromium.launch_persistent_context.return_value = context
        context.pages = []
        context.cookies.return_value = [{"name": "example", "value": "manually-refreshed-value"}]
        with tempfile.TemporaryDirectory() as folder:
            profile = Path(folder)
            values = {"example": "test-cookie-value"}
            prepare_profile(profile, values)
            with patch.dict(
                "os.environ", {"TIKTOK_CATALOG_PROFILE": str(profile)}
            ), patch.dict(
                sys.modules,
                {
                    "playwright.sync_api": SimpleNamespace(
                        sync_playwright=lambda: factory
                    )
                },
            ):
                browser = BrowserTransport("alice", values)
                context.add_cookies.assert_not_called()
                route = Mock()
                handler = context.route_web_socket.call_args.args[1]
                handler(route)
                route.close.assert_not_called()
                route.connect_to_server.assert_not_called()
                browser.close()
        self.assertEqual(
            engine.chromium.launch_persistent_context.call_args.kwargs[
                "service_workers"
            ],
            "block",
        )

    def test_failed_browser_initialization_closes_resources(self):
        transport = BrowserTransport.__new__(BrowserTransport)
        engine, context = Mock(), Mock()

        def fail(*_):
            transport.engine, transport.context = engine, context
            raise RuntimeError("failed navigation")

        with patch.object(BrowserTransport, "open", side_effect=fail):
            with self.assertRaises(RuntimeError):
                transport.__init__("alice", {})
        engine.stop.assert_called_once()
        context.close.assert_called_once()

    def test_failed_http_download_closes_response_and_redirect_rejects_private_host(
        self,
    ):
        session, response = Mock(), Mock()
        session.get.return_value = response
        response.status_code = 403
        response.raise_for_status.side_effect = RuntimeError("403")
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(RuntimeError):
                download(
                    "https://v.tiktokcdn.com/a.mp4",
                    Path(folder) / "x",
                    "video",
                    session,
                )
        response.close.assert_called_once()
        session, response = Mock(), Mock()
        session.get.return_value = response
        response.status_code = 302
        response.headers = {"Location": "http://127.0.0.1/private"}
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ProviderError):
                download(
                    "https://v.tiktokcdn.com/a.mp4",
                    Path(folder) / "x",
                    "video",
                    session,
                )
        self.assertEqual(session.get.call_count, 1)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg unavailable")
    def test_catalog_split_keeps_full_video_and_caps_delivery_parts(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "test.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=128x128:rate=10",
                    "-t",
                    "10",
                    "-c:v",
                    "mpeg4",
                    "-g",
                    "5",
                    str(file),
                ],
                check=True,
            )
            original = file.stat().st_size
            parts = delivery_parts(file, limit=50000)
            self.assertEqual(file.stat().st_size, original)
            self.assertGreater(len(parts), 1)
            self.assertTrue(all(p.stat().st_size <= 50000 for p in parts))

    def test_strict_empty_page_and_rejected_or_incomplete_payload(self):
        self.assertEqual(
            checked_page(
                {"statusCode": 0, "itemList": [], "hasMore": False}, "post", "0"
            )[0],
            [],
        )
        for payload in (
            {},
            {"statusCode": 10222, "itemList": [], "hasMore": False},
            {"statusCode": 0, "hasMore": False},
            {"statusCode": 0, "itemList": [], "hasMore": True},
        ):
            with self.assertRaises(ProviderError):
                checked_page(payload, "post", "0")

    def test_explicit_zero_story_without_itemlist_is_empty_but_incomplete_is_error(
        self,
    ):
        payload = {
            "statusCode": 0,
            "status_code": 0,
            "TotalCount": "0",
            "HasMoreAfter": False,
            "HasMoreBefore": False,
        }
        self.assertEqual(checked_page(payload, "story", "0"), ([], "0", False))
        for field, value in [
            ("TotalCount", "1"),
            ("HasMoreBefore", True),
            ("status_code", 1),
        ]:
            invalid = {**payload, field: value}
            with self.assertRaises(ProviderError):
                checked_page(invalid, "story", "0")
        for key in ("statusCode", "status_code"):
            invalid = {k: v for k, v in payload.items() if k != key}
            with self.assertRaises(ProviderError):
                checked_page(invalid, "story", "0")

    def test_photo_order_and_reject_unknown_media(self):
        item = {
            "id": "1",
            "author": {"id": "10", "uniqueId": "alice"},
            "createTime": 1,
            "desc": "test",
            "imagePost": {
                "images": [
                    {"imageURL": {"urlList": ["https://p.tiktokcdn.com/1.jpg"]}},
                    {"imageURL": {"urlList": ["https://p.tiktokcdn.com/2.jpg"]}},
                ]
            },
        }
        row = normalize(item, None)
        self.assertTrue(row["assets"][0]["url"].endswith("1.jpg"))
        self.assertEqual(len(row["assets"]), 2)
        with self.assertRaises(ProviderError):
            media_url("https://tiktokcdn.com.evil.test/x")
        with self.assertRaises(ProviderError):
            media_url("http://p.tiktokcdn.com/x")


if __name__ == "__main__":
    unittest.main()
