"""Public post reads must not inherit account authentication."""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tiktok"))
from catalog_errors import classify_failure
from catalog_worker import SessionProvider
from catalog_regular_browser import POST_LIST_HEADER, RegularBrowserTransport


class AnonymousPostsTests(unittest.TestCase):
    def test_only_explicit_post_list_request_can_reach_the_endpoint(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        for allow_post, path, method, marker, blocked in (
            (False, "/api/post/item_list/", "GET", "active", True),
            (False, "/api/story/item_list/", "GET", None, False),
            (True, "/api/post/item_list/", "GET", None, True),
            (True, "/api/post/item_list/", "GET", "stale", True),
            (True, "/api/post/item_list/", "POST", "active", True),
            (True, "/api/post/item_list/", "GET", "active", False),
        ):
            with self.subTest(allow_post=allow_post, path=path, method=method, marker=marker):
                browser.allow_post_list = allow_post
                browser.post_list_token = "active"
                route = Mock()
                route.request.url = f"https://www.tiktok.com{path}?count=20"
                route.request.resource_type = "fetch"
                route.request.method = method
                headers = {"accept": "application/json"}
                if marker:
                    headers[POST_LIST_HEADER] = marker
                route.request.headers = headers
                route.request.all_headers.return_value = headers.copy()
                browser.guard(route)
                self.assertEqual(route.abort.called, blocked)
                self.assertEqual(route.continue_.called, not blocked)
                if not blocked and marker:
                    route.continue_.assert_called_once_with(headers={"accept": "application/json"})
                    self.assertIsNone(browser.post_list_token)

    def test_post_uses_empty_cookie_input_and_authenticated_story_restores_identity(self):
        browser = Mock()
        browser.select_anonymous.return_value = True
        session = SessionProvider()
        with patch.dict(os.environ, {"TIKTOK_CATALOG_ANONYMOUS_POSTS": "1"}), patch(
            "catalog_worker.cookies", return_value={"sessionid": "private"}
        ) as cookie_source, patch("catalog_regular_browser.RegularBrowserTransport", return_value=browser) as factory, patch(
            "catalog_provider.fetch_page", return_value={"items": []}
        ) as fetch:
            session._query("alice", "post")
            cookie_source.assert_not_called()
            factory.assert_called_once_with("alice", {}, anonymous=True, allow_post_list=True)
            self.assertEqual(fetch.call_args.args[0]["cookies"], {})
            session._query("alice", "story")
            browser.select_anonymous.assert_called_with(False)
            self.assertFalse(browser.allow_post_list)
            self.assertEqual(fetch.call_args.args[0]["cookies"], {"sessionid": "private"})
            self.assertEqual(factory.call_count, 1)

    def test_idle_anonymous_park_prepares_login_before_same_target_story(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        browser.anonymous = True
        browser.authenticated_context = auth = Mock()
        browser.context = browser.anonymous_context = anon = Mock()
        auth.pages = []
        browser.page = Mock()
        browser.lifecycle = Mock()
        browser.memory_rss_mb = Mock(return_value=None)
        events = []
        browser.guard_workers = Mock(side_effect=lambda: events.append(("guard", browser.context)))
        browser.restore_cookies = Mock(side_effect=lambda *_: events.append(("restore", browser.context)))
        browser.navigate = Mock(side_effect=lambda _: events.append(("navigate", browser.context)))
        with patch.dict(os.environ, {
            "TIKTOK_CATALOG_PAGE_IDLE_SECONDS": "0",
            "TIKTOK_CATALOG_EPHEMERAL_ANONYMOUS_CONTEXT": "1",
            "TIKTOK_CATALOG_ANONYMOUS_POSTS": "1",
        }), patch("catalog_regular_browser.RegularBrowserTransport", return_value=browser), patch(
            "catalog_worker.cookies", return_value={"sessionid": "fixture"}
        ) as source, patch("catalog_provider.fetch_page", return_value={"items": []}):
            session = SessionProvider()
            session("alice", "post")
            session.idle()
            session.idle()
            anon.close.assert_called_once()
            source.assert_not_called()
            session("alice", "story")
            session("alice", "story")
            self.assertEqual(events, [("guard", auth), ("restore", auth), ("navigate", auth)])
            anon.add_cookies.assert_not_called()

    def test_switch_transport_failure_is_counted_once_without_inline_retry(self):
        class TargetClosedError(Exception):
            pass

        for error, cleanup in (
            (TargetClosedError("closed"), None),
            (TargetClosedError("closed"), RuntimeError("cleanup failed")),
            (RuntimeError("Target page, context or browser has been closed"), None),
        ):
            old, fresh = Mock(), Mock()
            old.select_anonymous.side_effect = error
            old.close.side_effect = cleanup
            with self.subTest(error=error, cleanup=cleanup), patch(
                "catalog_regular_browser.RegularBrowserTransport", side_effect=[old, fresh]
            ) as launch, patch("catalog_worker.cookies", return_value={}), patch(
                "catalog_provider.fetch_page", return_value={}
            ) as fetch, patch("catalog_worker.record") as metrics:
                session = SessionProvider()
                session("alice", "post")
                with self.assertRaises(Exception) as caught:
                    session("alice", "story")
                failure = classify_failure(caught.exception)
                self.assertEqual(failure.category, "transport")
                self.assertEqual(failure.safe_code, "TIKTOK_BROWSER_TRANSPORT_FAILED")
                self.assertTrue(failure.retryable)
                restarts = [c.args for c in metrics.call_args_list if c.args[0] == "browser_restart"]
                self.assertEqual(restarts, [("browser_restart", 1, {"platform": "tt", "reason": "transport"})])
                old.close.assert_called_once()
                self.assertIsNone(session.browser)
                self.assertFalse(session.auth_restore_pending)
                self.assertEqual(launch.call_count, 1)
                fetch.assert_called_once()
                session("alice", "story")
                self.assertIs(fetch.call_args.args[1], fresh)

    def test_failed_idle_park_discards_session_before_authenticated_query(self):
        old, fresh = Mock(), Mock()
        old.park.side_effect = RuntimeError("park failed")
        with patch.dict(os.environ, {"TIKTOK_CATALOG_PAGE_IDLE_SECONDS": "0"}), patch(
            "catalog_regular_browser.RegularBrowserTransport", side_effect=[old, fresh]
        ) as launch, patch("catalog_worker.cookies", return_value={"sessionid": "fixture"}), patch(
            "catalog_provider.fetch_page", return_value={}
        ), patch("catalog_worker.record") as metrics:
            session = SessionProvider()
            session("alice", "post")
            session.idle()
            session.idle()
            old.close.assert_called_once()
            metrics.assert_any_call("browser_restart", 1, {"platform": "tt", "reason": "park"})
            session("alice", "story")
            launch.assert_called_with("alice", {"sessionid": "fixture"}, anonymous=False, allow_post_list=False)

    def test_non_ephemeral_park_reuses_anonymous_context_without_login_cookies(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        browser.anonymous = True
        browser.authenticated_context = auth = Mock()
        browser.context = browser.anonymous_context = anon = Mock()
        auth.pages = anon.pages = []
        browser.lifecycle = browser.page = Mock()
        browser.memory_rss_mb = Mock(return_value=None)
        browser.navigate = Mock()
        browser.guard_workers = Mock()
        restored = []
        browser.restore_cookies = lambda *_: restored.append(browser.context)
        with patch.dict(os.environ, {
            "TIKTOK_CATALOG_PAGE_IDLE_SECONDS": "0",
            "TIKTOK_CATALOG_EPHEMERAL_ANONYMOUS_CONTEXT": "0",
            "TIKTOK_CATALOG_ANONYMOUS_POSTS": "1",
        }), patch("catalog_regular_browser.RegularBrowserTransport", return_value=browser), patch(
            "catalog_worker.cookies", return_value={"sessionid": "fixture"}
        ) as cookies, patch("catalog_provider.fetch_page", return_value={}) as fetch:
            session = SessionProvider()
            session("alice", "post")
            session.idle()
            self.assertIs(browser.context, anon)
            cookies.assert_not_called()
            session("alice", "story")
            session("alice", "post")
            self.assertIs(browser.context, anon)
            self.assertEqual(restored, [auth])
            self.assertEqual(fetch.call_args.args[0]["cookies"], {})
            anon.close.assert_not_called()
            anon.add_cookies.assert_not_called()

    def test_partial_identity_switch_discards_live_page_before_reuse(self):
        old, fresh = Mock(), Mock()
        old.page.is_closed.return_value = False
        old.select_anonymous.side_effect = RuntimeError("guard failed")
        with patch("catalog_regular_browser.RegularBrowserTransport", side_effect=[old, fresh]), patch(
            "catalog_worker.cookies", return_value={}
        ), patch("catalog_provider.fetch_page", return_value={"items": []}) as fetch:
            session = SessionProvider()
            session._query("alice", "post")
            with self.assertRaisesRegex(RuntimeError, "guard failed"):
                session._query("alice", "story")
            old.close.assert_called_once()
            self.assertIsNone(session.browser)
            session._query("alice", "story")
            self.assertEqual(fetch.call_count, 2)
            self.assertIs(fetch.call_args.args[1], fresh)

    def test_opt_out_keeps_authenticated_posts(self):
        session = SessionProvider()
        with patch.dict(os.environ, {"TIKTOK_CATALOG_ANONYMOUS_POSTS": "0"}), patch(
            "catalog_worker.cookies", return_value={"sessionid": "private"}
        ), patch("catalog_regular_browser.RegularBrowserTransport", return_value=Mock()) as factory, patch(
            "catalog_provider.fetch_page", return_value={}
        ) as fetch:
            session._query("alice", "post")
            factory.assert_called_once_with(
                "alice", {"sessionid": "private"}, anonymous=False, allow_post_list=True
            )
            self.assertEqual(fetch.call_args.args[0]["cookies"], {"sessionid": "private"})

    def test_context_switch_destroys_ephemeral_anonymous_context_by_default(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        browser.anonymous = False
        browser.authenticated_context = Mock()
        browser.anonymous_context = None
        browser.context = browser.authenticated_context
        browser.remote = Mock()
        anon1, anon2 = Mock(), Mock()
        browser.remote.new_context.side_effect = [anon1, anon2]
        browser.prepare_reader_page = Mock()
        browser.guard_workers = Mock()
        browser.page = Mock()
        browser.lifecycle = Mock()
        browser.park = Mock()
        with patch.dict(os.environ, {"TIKTOK_CATALOG_EPHEMERAL_ANONYMOUS_CONTEXT": "1"}):
            self.assertTrue(browser.select_anonymous(True))
            self.assertIs(browser.context, anon1)
            anon1.add_cookies.assert_not_called()
            self.assertFalse(browser.select_anonymous(True))
            self.assertTrue(browser.select_anonymous(False))
            anon1.close.assert_called_once()
            self.assertIsNone(browser.anonymous_context)
            self.assertIs(browser.context, browser.authenticated_context)
            self.assertTrue(browser.select_anonymous(True))
            self.assertIs(browser.context, anon2)
            anon2.add_cookies.assert_not_called()
            self.assertEqual(browser.remote.new_context.call_count, 2)

    def test_context_switch_reuses_anonymous_context_when_ephemeral_disabled(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        browser.anonymous = False
        browser.authenticated_context = Mock()
        browser.anonymous_context = None
        browser.context = browser.authenticated_context
        browser.remote = Mock()
        browser.prepare_reader_page = Mock()
        browser.guard_workers = Mock()
        browser.page = Mock()
        browser.lifecycle = Mock()
        browser.park = Mock()
        with patch.dict(os.environ, {"TIKTOK_CATALOG_EPHEMERAL_ANONYMOUS_CONTEXT": "0"}):
            self.assertTrue(browser.select_anonymous(True))
            anon = browser.remote.new_context.return_value
            self.assertIs(browser.context, anon)
            anon.add_cookies.assert_not_called()
            self.assertFalse(browser.select_anonymous(True))
            self.assertTrue(browser.select_anonymous(False))
            self.assertIs(browser.context, browser.authenticated_context)
            self.assertTrue(browser.select_anonymous(True))
            self.assertEqual(browser.remote.new_context.call_count, 1)
