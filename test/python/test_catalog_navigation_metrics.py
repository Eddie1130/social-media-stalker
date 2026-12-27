"""Chromium lifecycle counters and idle behaviour without a live browser."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tiktok"))
import catalog_regular_browser as regular


class NavigationMetricsTests(unittest.TestCase):
    def setUp(self):
        self.start = regular.nav_snapshot()
        self.assertEqual(set(self.start), {"chrome_spawns", "goto_attempts", "goto_successes"})
        self.enterContext(patch.dict(regular._navigation_counts, self.start))

    def test_failed_cdp_handshake_counts_spawn_but_not_display_or_navigation(self):
        display, chrome = Mock(), Mock()
        modules = {"playwright": Mock(), "playwright.sync_api": Mock()}
        with tempfile.TemporaryDirectory() as profile, patch.dict(
            os.environ, {"TIKTOK_CATALOG_PROFILE": profile}
        ), patch.dict(sys.modules, modules), patch.object(
            regular, "ProfileLease"
        ), patch.object(regular.time, "sleep"), patch.object(
            regular.subprocess, "Popen", side_effect=[display, chrome]
        ), patch.object(
            regular.RegularBrowserTransport, "wait_for_cdp", side_effect=TimeoutError
        ):
            with self.assertRaises(TimeoutError):
                regular.RegularBrowserTransport("alice", {})
        self.assertEqual(regular.nav_snapshot(), {
            **self.start, "chrome_spawns": self.start["chrome_spawns"] + 1,
        })

    def test_goto_attempts_are_distinct_from_returns_and_http_outcomes(self):
        browser = regular.RegularBrowserTransport.__new__(regular.RegularBrowserTransport)
        browser.page = Mock()
        browser.page.goto.side_effect = [TimeoutError, Mock(status=429)]
        with self.assertRaises(TimeoutError):
            browser.navigate("alice")
        browser.navigate("bob")
        self.assertEqual(browser.page.goto.call_count, 2)
        self.assertEqual(regular.nav_snapshot(), {
            **self.start,
            "goto_attempts": self.start["goto_attempts"] + 2,
            "goto_successes": self.start["goto_successes"] + 1,
        })
        snapshot = regular.nav_snapshot()
        snapshot.clear()
        self.assertEqual(regular.nav_snapshot()["goto_attempts"], self.start["goto_attempts"] + 2)


class IdleFreezeTests(unittest.TestCase):
    def test_anonymous_to_authenticated_switch_resumes_the_correct_cdp_session(self):
        freeze = "Emulation.setScriptExecutionDisabled"
        for enabled in ("0", "1"):
            with self.subTest(enabled=enabled), patch.dict(os.environ, {
                "TIKTOK_CATALOG_FREEZE_IDLE": enabled,
                "TIKTOK_CATALOG_EPHEMERAL_ANONYMOUS_CONTEXT": "1",
            }):
                browser = regular.RegularBrowserTransport.__new__(regular.RegularBrowserTransport)
                browser.anonymous = True
                browser.anonymous_context = anon = Mock()
                browser.context = anon
                browser.authenticated_context = auth = Mock()
                auth.pages = []
                browser.lifecycle = old = Mock()
                live = auth.new_cdp_session.return_value
                browser.guard_workers = Mock()
                before = regular.nav_snapshot()
                browser.pause()
                browser.resume()
                self.assertTrue(browser.select_anonymous(False))
                browser.pause()
                browser.resume()
                expected = [call(freeze, {"value": True}), call(freeze, {"value": False})]
                for lifecycle in (old, live):
                    self.assertEqual(lifecycle.send.call_args_list, expected if enabled == "1" else [])
                old.detach.assert_called_once_with()
                anon.close.assert_called_once_with()
                self.assertIs(browser.context, auth)
                self.assertFalse(browser.anonymous)
                self.assertEqual(regular.nav_snapshot(), before)
