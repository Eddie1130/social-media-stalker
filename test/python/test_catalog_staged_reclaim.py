"""Idle pressure can only replace authenticated pages already due for navigation."""

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tiktok"))
from catalog_metrics import validated_browser_lifecycle
from catalog_regular_browser import RegularBrowserTransport
from catalog_worker import SessionProvider


class StagedReclaimTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "TIKTOK_CATALOG_STAGED_RECLAIM": "1",
            "TIKTOK_CATALOG_BROWSER": "1",
            "TIKTOK_CATALOG_BROWSER_MAX_RSS_MB": "768",
            "TIKTOK_CATALOG_PAGE_IDLE_SECONDS": "30",
            "CHROMIUM_IDLE_RELEASE_SECONDS": "180",
            "TIKTOK_CATALOG_BROWSER_MAX_AGE_SECONDS": "3600",
            "TIKTOK_CATALOG_EPHEMERAL_ANONYMOUS_CONTEXT": "1",
            "TIKTOK_CATALOG_ANONYMOUS_POSTS": "1",
        }))
        self.enterContext(patch("catalog_worker.cookies", return_value={}))
        self.fetch = self.enterContext(patch("catalog_provider.fetch_page", return_value={"items": []}))
        self.clock = self.enterContext(patch("catalog_worker.time.monotonic", return_value=100))
        self.session = SessionProvider()
        self.browser = Mock()
        self.browser.pss_cooling_down.return_value = False
        self.browser.memory_rss_mb.return_value = 900
        self.browser.memory_pss_mb.return_value = 700
        self.browser.anonymous = False
        self.browser.select_anonymous.return_value = False
        self.attach(self.session, self.browser)

    @staticmethod
    def attach(session, browser):
        session.browser = browser
        session.name = "alice"
        session.opened_at = 50
        session.last_activity_at = 97

    def test_disabled_or_missing_flag_preserves_warm_page(self):
        for flag in (None, "0"):
            if flag is None:
                os.environ.pop("TIKTOK_CATALOG_STAGED_RECLAIM")
            else:
                os.environ["TIKTOK_CATALOG_STAGED_RECLAIM"] = flag
            session = SessionProvider()
            self.attach(session, self.browser)
            session.idle()
            self.browser.park.assert_not_called()
            self.assertEqual(session.name, "alice")
            self.assertEqual(session.lifecycle_snapshot()["reclaim"]["triggers"], 0)

    def test_invalid_flag_fails_closed(self):
        os.environ["TIKTOK_CATALOG_STAGED_RECLAIM"] = "yes"
        with self.assertRaisesRegex(ValueError, "TIKTOK_INVALID_STAGED_RECLAIM"):
            SessionProvider()

    def test_normal_park_at_deadline_does_not_count_as_early(self):
        self.clock.return_value = 127
        self.session.idle()
        self.browser.park.assert_called_once()
        self.assertEqual(self.session.lifecycle_snapshot()["reclaim"]["triggers"], 0)

    def test_soft_pressure_marks_once_and_preserves_idle_deadline(self):
        self.session.idle()
        self.session.idle()
        self.browser.park.assert_not_called()
        self.assertEqual(self.session.name, "alice")
        self.assertIs(self.session.browser, self.browser)
        self.assertEqual(self.session.last_activity_at, 97)
        self.clock.return_value = 277
        self.session.idle()
        self.browser.close.assert_called_once()
        snapshot = validated_browser_lifecycle(self.session.lifecycle_snapshot())
        self.assertEqual(snapshot["closes"], {"idle": 1})
        self.assertEqual(snapshot["reclaim"], {"triggers": 1, "parks": 0, "failures": 0})

    def test_soft_path_does_not_trigger_extra_pss_or_bypass_cooldown(self):
        with patch.object(RegularBrowserTransport, "open"):
            browser = RegularBrowserTransport("alice", {})
        self.attach(self.session, browser)
        browser.park = Mock()
        browser.close = Mock()
        browser._memory_mb = Mock(side_effect=[767, 900, 700, 900, 768])
        self.session.page_idle_seconds = 120
        self.session.idle()
        browser._memory_mb.assert_not_called()
        self.clock.return_value = 130
        self.session.idle()
        self.assertEqual(browser._memory_mb.call_count, 1)
        self.clock.return_value = 131
        self.session.idle()
        browser.park.assert_not_called()
        self.assertEqual(self.session.lifecycle_snapshot()["reclaim"]["triggers"], 1)
        self.clock.return_value = 160
        self.session.idle()
        self.assertEqual(browser._memory_mb.call_count, 3)
        self.clock.return_value = 161
        self.session.idle()
        browser.close.assert_called_once()
        self.assertEqual(self.session.lifecycle_snapshot()["closes"], {"memory": 1})

    def test_no_soft_park_without_confirmed_pressure(self):
        for pss in (None, 691, "700", float("nan")):
            self.browser.memory_pss_mb.return_value = pss
            self.session.idle()
        self.browser.park.assert_not_called()
        self.browser.close.assert_not_called()
        self.session.max_rss_mb = 0
        self.browser.memory_pss_mb.return_value = 900
        self.session.idle()
        self.browser.park.assert_not_called()
        self.browser.close.assert_not_called()
        self.assertEqual(self.session.lifecycle_snapshot()["reclaim"]["triggers"], 0)

    def test_hard_limit_wins_even_if_page_is_warm(self):
        self.browser.memory_pss_mb.return_value = 768
        self.session.idle()
        self.browser.park.assert_not_called()
        self.browser.close.assert_called_once()
        self.assertEqual(self.session.lifecycle_snapshot()["closes"], {"memory": 1})

    def test_same_target_reuse_cancels_pending_park(self):
        self.session.idle()
        self.session("alice", "story")
        self.browser.park.assert_not_called()
        self.browser.close.assert_not_called()
        self.browser.navigate.assert_not_called()
        self.session("bob", "story")
        self.browser.park.assert_not_called()
        self.browser.navigate.assert_called_once_with("bob")

    def test_different_target_and_forced_profile_each_get_one_navigation(self):
        result = {"items": [{"id": "123"}], "cursor": "42", "hasMore": True}
        self.fetch.return_value = result
        for kind in ("story", "profile"):
            self.session.idle()
            self.browser.reset_mock()
            self.assertEqual(self.session("bob", kind), result)
            self.browser.assert_has_calls([call.park(), call.navigate("bob")])
            self.browser.park.assert_called_once()
            self.browser.navigate.assert_called_once()
        self.assertEqual(self.fetch.call_count, 2)
        snapshot = validated_browser_lifecycle(self.session.lifecycle_snapshot())
        self.assertEqual(snapshot["reclaim"], {"triggers": 2, "parks": 2, "failures": 0})

    def test_identity_switch_skips_extra_park(self):
        self.session.idle()
        self.browser.select_anonymous.return_value = True
        self.session("alice", "post")
        self.browser.park.assert_not_called()
        self.browser.navigate.assert_called_once_with("alice")
        self.assertEqual(self.fetch.call_args.args[0]["cookies"], {})

    def test_pressure_cleared_or_missing_at_next_idle_cancels_park(self):
        for pss in (None, 450):
            self.browser.memory_pss_mb.return_value = 700
            self.session.idle()
            self.browser.memory_pss_mb.return_value = pss
            self.session.idle()
            self.session("alice", "profile")
            self.browser.park.assert_not_called()

    def test_hard_pre_query_release_wins_over_pending_park(self):
        self.session.idle()
        self.browser.memory_pss_mb.return_value = 768
        with patch("catalog_regular_browser.RegularBrowserTransport") as launch:
            self.session("bob", "story")
        self.browser.close.assert_called_once()
        self.browser.park.assert_not_called()
        launch.return_value.park.assert_not_called()
        self.assertEqual(self.session.lifecycle_snapshot()["closes"], {"memory": 1})

    def test_pre_query_recheck_cancels_stale_pressure_except_during_cooldown(self):
        for cooling, pss, parks in ((False, 450, 0), (False, None, 0), (True, None, 1)):
            self.browser.pss_cooling_down.return_value = False
            self.browser.memory_pss_mb.return_value = 700
            self.session.idle()
            self.browser.pss_cooling_down.return_value = cooling
            self.browser.memory_pss_mb.return_value = pss
            self.session("alice", "profile")
            self.assertEqual(self.browser.park.call_count, parks)

    def test_relationship_uses_its_normal_parks_only(self):
        self.session.idle()
        self.fetch.return_value = {"diagnostics": {"reason": "complete"}}
        with patch.dict(os.environ, {"TIKTOK_RELATIONSHIP_FRESH_BROWSER": "0"}):
            self.session("bob", "followers")
        self.assertEqual(self.browser.park.call_count, 2)
        self.browser.navigate.assert_called_once_with("bob")
        self.assertEqual(self.session.lifecycle_snapshot()["reclaim"]["parks"], 0)

    def test_anonymous_page_waits_for_normal_deadline_and_restores_login(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        browser.authenticated_context = auth = Mock()
        auth.pages = []
        browser.context = browser.anonymous_context = anon = Mock()
        browser.anonymous = True
        browser.page = Mock()
        browser.lifecycle = Mock()
        browser.guard_workers = Mock()
        browser.restore_cookies = Mock()
        browser.navigate = Mock()
        browser.memory_rss_mb = Mock(return_value=900)
        browser.memory_pss_mb = Mock(return_value=700)
        self.attach(self.session, browser)
        self.session.auth_restore_pending = True
        result = {"items": [{"id": "123"}], "cursor": "42", "hasMore": True}
        with patch("catalog_worker.cookies", return_value={}) as source, patch(
            "catalog_provider.fetch_page", return_value=result
        ):
            self.session.idle()
            anon.close.assert_not_called()
            self.assertEqual(self.session.lifecycle_snapshot()["reclaim"]["triggers"], 0)
            self.clock.return_value = 127
            self.session.idle()
            anon.close.assert_called_once()
            source.assert_not_called()
            self.assertIs(browser.context, auth)
            self.assertEqual(self.session("alice", "story"), result)
        browser.restore_cookies.assert_called_once()
        browser.navigate.assert_called_once_with("alice")
        auth.close.assert_not_called()
        anon.add_cookies.assert_not_called()

    def test_park_failure_discards_browser_and_hides_private_data(self):
        self.browser.park.side_effect = RuntimeError("private")
        self.session.idle()
        with self.assertRaisesRegex(RuntimeError, "^TIKTOK_BROWSER_TRANSPORT_FAILED$"):
            self.session("bob", "story")
        self.browser.navigate.assert_not_called()
        self.fetch.assert_not_called()
        self.browser.close.assert_called_once()
        self.assertIsNone(self.session.browser)
        snapshot = validated_browser_lifecycle(self.session.lifecycle_snapshot())
        self.assertEqual(snapshot["closes"], {"park": 1})
        self.assertEqual(snapshot["reclaim"], {"triggers": 1, "parks": 0, "failures": 1})
        self.assertNotIn("private", repr(snapshot))
        with patch("catalog_regular_browser.RegularBrowserTransport") as launch:
            self.assertEqual(self.session("bob", "story"), {"items": []})
        launch.assert_called_once()
        launch.return_value.park.assert_not_called()
        self.fetch.assert_called_once()
