"""Idle memory checks must not weaken the pre-query guard."""

from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tiktok"))
from catalog_regular_browser import RegularBrowserTransport
from catalog_worker import SessionProvider


class IdleMemoryTests(unittest.TestCase):
    def setUp(self):
        clock = patch("catalog_worker.time.monotonic", return_value=100)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.session = SessionProvider()
        self.session.max_rss_mb = 768
        self.session.idle_release_seconds = 0
        self.session.max_age = 0
        self.browser = self.attach_browser()

    def attach_browser(self):
        with patch.object(RegularBrowserTransport, "open"):
            browser = RegularBrowserTransport("alice", {})
        browser._memory_mb = Mock()
        browser.close = Mock()
        self.session.browser = browser
        return browser

    def test_skip_only_idle_rss_while_pss_cannot_confirm(self):
        scans = self.browser._memory_mb
        scans.side_effect = [900, 300, 900, 768]
        for second in range(100, 160):
            self.clock.return_value = second
            self.session.idle()
        self.assertEqual([call.args[1] for call in scans.call_args_list], ["status", "smaps_rollup"])
        self.browser.close.assert_not_called()
        self.clock.return_value = 160
        self.session.idle()
        self.assertEqual(scans.call_count, 4)
        self.browser.close.assert_called_once()
        self.assertIsNone(self.session.browser)

    def test_query_still_checks_rss_during_cooldown(self):
        self.clock.return_value = 110
        self.session.name = "alice"
        self.browser._memory_mb.return_value = 900
        with patch.dict("os.environ", {"TIKTOK_CATALOG_BROWSER": "1"}), patch(
            "catalog_worker.cookies", return_value={}
        ), patch.object(self.browser, "resume"), patch.object(self.browser, "pause"), patch(
            "catalog_provider.fetch_page", return_value={"items": []}
        ):
            self.session._query("alice", "story")
        self.browser._memory_mb.assert_called_once_with(Path("/proc"), "status", b"VmRSS:")
        self.browser.close.assert_not_called()

    def test_timeouts_and_new_browser_cooldown_are_independent(self):
        self.session.last_activity_at = 90
        self.session.name = "alice"
        self.session.page_idle_seconds = 15
        self.session.idle_release_seconds = 30
        self.clock.return_value = 105
        with patch.object(self.browser, "park") as park:
            self.session.idle()
            park.assert_called_once()
        self.clock.return_value = 120
        self.session.idle()
        self.browser._memory_mb.assert_not_called()
        self.browser.close.assert_called_once()
        fresh = self.attach_browser()
        self.clock.return_value = 130
        self.session.idle()
        fresh._memory_mb.assert_not_called()
        fresh._memory_mb.return_value = 200
        self.clock.return_value = 150
        self.session.idle()
        fresh._memory_mb.assert_called_once_with(Path("/proc"), "status", b"VmRSS:")
        self.session.max_rss_mb = 0
        self.session.idle()
        self.assertEqual(fresh._memory_mb.call_count, 1)
