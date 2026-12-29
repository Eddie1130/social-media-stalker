"""Exercise browser reuse with a guarded in-memory page, without credentials or network."""

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tiktok"))
import catalog_regular_browser as regular
from catalog_worker import SessionProvider


class PageReuseTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "TIKTOK_CATALOG_BROWSER": "1",
            "TIKTOK_CATALOG_ANONYMOUS_POSTS": "1",
            "TIKTOK_CATALOG_HTTP_TEST_TARGET": "",
            "TIKTOK_CATALOG_FREEZE_IDLE": "0",
            "TIKTOK_CATALOG_VERIFY_REUSE": "1",
            "TIKTOK_RELATIONSHIP_FRESH_BROWSER": "0",
        }))
        self.enterContext(patch.dict(regular._navigation_counts))
        self.enterContext(patch("catalog_worker.cookies", return_value={}))
        browser = self.browser = regular.RegularBrowserTransport.__new__(regular.RegularBrowserTransport)
        browser.authenticated_context = browser.context = Mock()
        browser.anonymous = False
        browser.anonymous_context = None
        browser.page = self.page = Mock(context=browser.context)
        self.page.is_closed.return_value = False
        self.page.goto.side_effect = self.goto
        self.page.locator.return_value.inner_text.return_value = "ok"
        self.page.content.return_value = "profile"
        browser.memory_rss_mb = Mock(return_value=None)
        browser.close = Mock()
        self.session = SessionProvider()
        self.enterContext(patch.object(regular, "RegularBrowserTransport", side_effect=self.open))
        self.fetch = self.enterContext(patch("catalog_provider.fetch_page", side_effect=self.read))

    def goto(self, url, **kwargs):
        self.page.url = url
        return Mock(url=url, status=200, request=Mock(redirected_from=None))

    def open(self, name, cookies, **kwargs):
        self.browser.navigate(name)
        return self.browser

    def read(self, request, browser):
        return browser.request(f'https://www.tiktok.com/@{request["username"]}').text

    def test_same_target_reuses_page_but_each_stream_fetches_fresh_data(self):
        self.page.content.side_effect = ["one", "two", "three", "four"]
        self.assertEqual(self.session("alice", "story"), "one")
        self.assertEqual(self.session("alice", "repost"), "two")
        self.assertEqual(self.session("alice", "profile"), "three")
        self.assertEqual(self.session("bob", "story"), "four")
        self.assertEqual(self.fetch.call_count, 4)
        self.assertEqual(self.page.goto.call_count, 3)
        self.assertEqual(self.page.locator.call_count, 4)
        snapshot = self.session.lifecycle_snapshot()
        self.assertEqual(snapshot["queries"]["repost"]["pageReuses"], 1)
        self.assertEqual(snapshot["navigation"]["goto_attempts"], 3)

    def test_redirected_page_cannot_be_read_under_previous_name(self):
        self.session("alice", "story")
        self.page.url = "https://www.tiktok.com/@bob"
        with self.assertRaisesRegex(RuntimeError, "^TIKTOK_FETCH_IDENTITY_INVALID$"):
            self.session("alice", "repost")
        self.assertEqual(self.page.content.call_count, 1)
        self.assertEqual(self.page.goto.call_count, 1)
        self.assertIsNone(self.session.browser)
        self.assertEqual(self.session.lifecycle_snapshot()["queries"]["repost"]["pageReuses"], 0)

    def test_disabled_preserves_existing_reuse_without_extra_probe(self):
        with patch.dict(os.environ, {"TIKTOK_CATALOG_VERIFY_REUSE": "0"}):
            session = SessionProvider()
            session("alice", "story")
            session("alice", "repost")
        self.page.on.assert_not_called()
        self.assertEqual(self.page.goto.call_count, 1)
        self.assertEqual(self.page.content.call_count, 2)
        self.assertEqual(self.page.locator.call_count, 2)

    def test_repeated_stream_reissues_each_api_call_without_reusing_payload(self):
        url = "https://www.tiktok.com/api/story/item_list/"
        self.fetch.side_effect = lambda request, browser: browser.request(url).text
        self.page.evaluate.side_effect = [
            {"status": 200, "text": "first"}, {"status": 200, "text": "second"}
        ]
        self.assertEqual(self.session("alice", "story"), "first")
        self.assertEqual(self.session("alice", "story"), "second")
        self.assertEqual([c.args[1] for c in self.page.evaluate.call_args_list], [url, url])
        self.page.goto.assert_called_once()

    def test_closed_page_wrong_context_identity_or_redirect_chain_are_rejected(self):
        self.session("alice", "story")
        for obj, attr, value in (
            (self.browser, "context", Mock()),
            (self.page, "context", Mock()),
            (self.browser, "anonymous", True),
            (self.page, "is_closed", Mock(return_value=True)),
            (self.browser.navigation, "status", 503),
            (self.browser.navigation.request, "redirected_from", Mock()),
            (self.browser.navigation, "url", "https://example.com/@alice"),
        ):
            with self.subTest(attr=attr), patch.object(obj, attr, value):
                with self.assertRaisesRegex(RuntimeError, "^TIKTOK_FETCH_IDENTITY_INVALID$"):
                    self.browser.verify_reuse("alice", False)
        self.page.goto.assert_called_once()
        self.fetch.assert_called_once()

    def test_main_frame_reload_invalidates_even_on_same_url(self):
        self.session("alice", "story")
        listener = self.page.on.call_args.args[1]
        listener(Mock())
        self.session("alice", "repost")
        listener(self.page.main_frame)
        with self.assertRaisesRegex(RuntimeError, "^TIKTOK_FETCH_IDENTITY_INVALID$"):
            self.session("alice", "story")
        self.page.goto.assert_called_once()
        self.assertEqual(self.fetch.call_count, 2)

    def test_target_change_during_read_rejects_response(self):
        self.session("alice", "story")

        def redirect():
            self.page.url = "https://www.tiktok.com/@bob"
            return "wrong target"

        self.page.content.side_effect = redirect
        with self.assertRaisesRegex(RuntimeError, "^TIKTOK_FETCH_IDENTITY_INVALID$"):
            self.session("alice", "repost")
        self.assertIsNone(self.session.browser)
        self.page.goto.assert_called_once()

    def test_challenge_on_item_refresh_stops_before_fetch_and_prevents_retry(self):
        self.session("alice", "story")
        self.page.locator.return_value.inner_text.return_value = "Verify to continue"
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "^TIKTOK_CAPTCHA_REQUIRED$"):
                self.session("alice", "repost", item_id="123")
        self.assertTrue(self.session.manual_required)
        self.assertIsNone(self.session.browser)
        self.page.goto.assert_called_once()
        self.fetch.assert_called_once()

    def test_challenge_redirect_during_fetch_discards_response_without_retry(self):
        self.session("alice", "story")

        def challenge(*args):
            self.page.url = "https://www.tiktok.com/verify/"
            return {"status": 200, "text": "unexpected"}

        self.page.evaluate.side_effect = challenge
        self.fetch.side_effect = lambda request, browser: browser.request(
            "https://www.tiktok.com/api/story/item_list/"
        )
        with self.assertRaisesRegex(RuntimeError, "^TIKTOK_CAPTCHA_REQUIRED$"):
            self.session("alice", "story")
        self.assertTrue(self.session.manual_required)
        self.assertIsNone(self.session.browser)
        self.page.goto.assert_called_once()
        self.page.evaluate.assert_called_once()

    def test_challenge_on_reused_document_skips_list_and_stops(self):
        self.session("alice", "story")
        self.page.locator.return_value.inner_text.return_value = "Drag the slider"
        with self.assertRaisesRegex(RuntimeError, "^TIKTOK_CAPTCHA_REQUIRED$"):
            self.session("alice", "repost")
        self.assertTrue(self.session.manual_required)
        self.assertIsNone(self.session.browser)
        self.page.goto.assert_called_once()
        self.page.content.assert_called_once()
        self.page.evaluate.assert_not_called()

    def test_failed_health_probe_discards_browser_and_redacts_error(self):
        self.session("alice", "story")
        self.page.locator.return_value.inner_text.side_effect = TimeoutError("private")
        with self.assertRaisesRegex(RuntimeError, "^TIKTOK_BROWSER_TRANSPORT_FAILED$"):
            self.session("alice", "repost")
        self.assertIsNone(self.session.browser)
        self.page.goto.assert_called_once()
        self.assertEqual(self.fetch.call_count, 2)
        self.page.content.assert_called_once()

    def redirect_and_raise(self, *args, **kwargs):
        self.page.url = "https://www.tiktok.com/verify/"
        raise RuntimeError("Execution context was destroyed")

    def assert_challenge_paused(self, item_id=None):
        with self.assertRaisesRegex(RuntimeError, "^TIKTOK_CAPTCHA_REQUIRED$"):
            self.session("alice", "story", item_id=item_id)
        self.assertTrue(self.session.manual_required)
        self.assertIsNone(self.session.browser)
        self.browser.close.assert_called_once()
        with self.assertRaisesRegex(RuntimeError, "^TIKTOK_CAPTCHA_REQUIRED$"):
            self.session("bob", "repost")
        self.page.goto.assert_called_once()

    def test_challenge_redirect_interrupting_evaluate_blocks_other_targets(self):
        self.session("alice", "story")
        self.page.evaluate.side_effect = self.redirect_and_raise
        self.fetch.side_effect = lambda request, browser: browser.request(
            "https://www.tiktok.com/api/story/item_list/"
        )
        self.assert_challenge_paused()
        self.page.evaluate.assert_called_once()
        self.assertEqual(self.fetch.call_count, 2)

    def test_challenge_redirect_interrupting_item_probe_blocks_other_targets(self):
        self.session("alice", "story")
        self.page.locator.return_value.inner_text.side_effect = self.redirect_and_raise
        self.assert_challenge_paused(item_id="123")
        self.page.evaluate.assert_not_called()
        self.fetch.assert_called_once()
