"""Transport integration without platform, login state, or browser access."""

import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tiktok"))
from catalog_browser_worker import serve
from catalog_errors import classify_failure
from catalog_query import BrowserWorker
from catalog_worker import Catalog, SessionProvider

try:
    from gallery_dl.extractor import tiktok
except ModuleNotFoundError as error:
    if error.name != "gallery_dl":
        raise
    tiktok = None


def candidate(kind="post", mode="auto"):
    with patch.dict(os.environ, {
        f"TIKTOK_CATALOG_{kind.upper()}_FETCH_MODE": mode,
        "TIKTOK_CATALOG_HTTP_TEST_TARGET": "alice",
    }):
        return SessionProvider()


def response(url, body, status=200):
    return SimpleNamespace(url=url, history=[], headers={}, status_code=status, text=body)


class CandidateTests(unittest.TestCase):
    def test_anonymous_challenge_leaves_logged_in_browser_available(self):
        session = candidate()
        session.browser = Mock(anonymous=False)
        with patch("catalog_provider.fetch_page", side_effect=RuntimeError("TIKTOK_AUTH_REQUIRED")):
            with self.assertRaisesRegex(RuntimeError, "AUTH_REQUIRED"):
                session("alice", "post")
        self.assertTrue(session.anonymous_manual_required)
        self.assertFalse(session.manual_required)
        session.browser.close.assert_not_called()
        with patch.object(session, "_query", return_value={}) as query:
            with self.assertRaisesRegex(RuntimeError, "CAPTCHA_REQUIRED"):
                session("bob", "post")
            session("bob", "story")
            query.assert_called_once_with("bob", "story", "0", None)

    def test_login_challenge_pauses_other_logged_in_targets(self):
        session = candidate("story")
        with patch("catalog_worker.cookies", return_value={"sessionid": "fixture"}), patch(
            "catalog_provider.fetch_page", side_effect=RuntimeError("TIKTOK_AUTH_REQUIRED")
        ):
            with self.assertRaisesRegex(RuntimeError, "AUTH_REQUIRED"):
                session("alice", "story")
        self.assertTrue(session.manual_required)
        with patch.object(session, "_query") as query:
            with self.assertRaisesRegex(RuntimeError, "CAPTCHA_REQUIRED"):
                session("bob", "repost")
            query.assert_not_called()

    def test_login_challenge_also_pauses_anonymous_work_in_shared_session(self):
        with patch.dict(os.environ, {
            "TIKTOK_CATALOG_ANONYMOUS_POSTS": "1",
            "TIKTOK_CATALOG_POST_FETCH_MODE": "auto",
        }), patch("catalog_worker.cookies", return_value={"sessionid": "fixture"}), patch(
            "catalog_provider.fetch_page", side_effect=RuntimeError("TIKTOK_AUTH_REQUIRED")
        ) as fetch:
            session = candidate("story")
            with self.assertRaisesRegex(RuntimeError, "AUTH_REQUIRED"):
                session("alice", "story")
            with patch.object(session, "_query") as browser:
                for name in ("alice", "bob"):
                    with self.assertRaisesRegex(RuntimeError, "CAPTCHA_REQUIRED"):
                        session(name, "post")
                browser.assert_not_called()
            fetch.assert_called_once()
            self.assertNotIn("post", session.policy.snapshot())

    def test_other_target_keeps_existing_transport(self):
        session = candidate()
        with patch.object(session, "_query", return_value={}) as query:
            session("bob", "post")
            query.assert_called_once_with("bob", "post", "0", None)
            self.assertEqual(session.policy.snapshot(), {})

    def test_auto_presend_recovery_uses_anonymous_browser_once(self):
        session = candidate()
        browser = Mock(anonymous=True)
        result = {
            "version": 1, "username": "alice", "kind": "post", "userId": "123",
            "items": [], "cursor": "0", "hasMore": False,
        }
        with patch("catalog_worker.cookies") as cookies, patch(
            "catalog_regular_browser.RegularBrowserTransport", return_value=browser
        ) as launch, patch("catalog_provider.fetch_page", side_effect=[
            RuntimeError("TIKTOK_NETWORK_FAILED"), result,
        ]):
            self.assertEqual(session("alice", "post"), result)
            launch.assert_called_once_with("alice", {}, anonymous=True, allow_post_list=True)
            cookies.assert_not_called()
            self.assertEqual(session.policy.snapshot()["post"]["fallbacks"], 1)

    def test_mismatched_browser_never_fetches(self):
        session = candidate()
        with patch("catalog_regular_browser.RegularBrowserTransport", return_value=Mock(
            anonymous=False, **{"page.is_closed.return_value": False}
        )), patch("catalog_provider.fetch_page", side_effect=RuntimeError("TIKTOK_NETWORK_FAILED")) as fetch:
            with self.assertRaisesRegex(RuntimeError, "IDENTITY_INVALID"):
                session("alice", "post")
            fetch.assert_called_once()

    def test_child_counter_snapshot_reaches_health_on_failure(self):
        session = candidate()
        job = {"name": "alice", "kind": "post", "requestId": "1", "epoch": "test"}
        reader = io.StringIO(json.dumps(job) + "\n")
        writer = io.StringIO()
        with patch("catalog_browser_worker.select.select", return_value=([reader], [], [])), patch(
            "catalog_provider.fetch_page", side_effect=RuntimeError("TIKTOK_RATE_LIMITED")
        ):
            serve(reader, writer, session)
        row = json.loads(writer.getvalue())
        worker = BrowserWorker()
        worker.epoch = "test"
        worker.results.put(row)
        with patch.object(worker, "submit", return_value="1"):
            with self.assertRaisesRegex(RuntimeError, "RATE_LIMITED"):
                worker("alice", "post")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = Catalog(root / "media", root / "state", root / "control", worker)
            try:
                catalog.health()
                health = json.loads((catalog.folder / "health.json").read_text())
                counters = health["fetchCounters"]
                self.assertEqual(counters["post"]["errors_rate_limit"], 1)
                self.assertNotIn("alice", json.dumps(counters))
            finally:
                catalog.db.close()
        row["fetchCounters"] = {"post": {"private": 1}}
        worker.results.put(row)
        with patch.object(worker, "submit", return_value="1"):
            with self.assertRaisesRegex(ValueError, "INVALID_FETCH_METRICS"):
                worker("alice", "post")


@unittest.skipIf(tiktok is None, "requires pinned gallery-dl")
class HTTPTests(unittest.TestCase):
    def test_pinned_request_layer_preserves_transport_failures(self):
        import requests

        for error in (requests.Timeout(), requests.ConnectionError()):
            with self.subTest(error=type(error)), patch.object(
                requests.Session, "request", side_effect=error
            ) as send:
                session = candidate()
                with patch.object(session, "_query") as browser:
                    with self.assertRaisesRegex(RuntimeError, "^TIKTOK_NETWORK_FAILED$") as caught:
                        session("alice", "post")
                    self.assertEqual(classify_failure(caught.exception).category, "network")
                    self.assertEqual(session.policy.snapshot()["post"]["errors_network"], 1)
                    send.assert_called_once()
                    browser.assert_not_called()

    def test_pinned_request_layer_rejects_unknown_html_and_stops_challenges(self):
        import requests

        for body, code, category in (
            ("<html>_wafchallengeid Please wait</html>", "WAF_CHALLENGE", "captcha"),
            ("<html>Verify to continue</html>", "CAPTCHA_REQUIRED", "captcha"),
            ("<html>Unexpected</html>", "RESPONSE_INVALID", "parse_contract"),
        ):
            reply = response("https://www.tiktok.com/@alice", body)
            with self.subTest(code=code), patch.object(
                requests.Session, "request", return_value=reply
            ) as send, patch.object(tiktok.TiktokExtractor, "_solve_challenge") as solver:
                session = candidate()
                with self.assertRaisesRegex(RuntimeError, "^TIKTOK_" + code + "$") as caught:
                    session("alice", "post")
                self.assertEqual(classify_failure(caught.exception).category, category)
                self.assertEqual(session.anonymous_manual_required, category == "captcha")
                send.assert_called_once()
                solver.assert_not_called()

    def test_profile_and_list_are_metered_without_redirects_or_retries(self):
        scope = {
            "webapp.user-detail": {"statusCode": 0, "userInfo": {
                "user": {"uniqueId": "alice", "id": "123", "secUid": "fixture"},
            }},
            "webapp.app-context": {},
        }
        html = ('<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
                + json.dumps({"__DEFAULT_SCOPE__": scope}) + "</script>")
        for kind in ("post", "repost", "story"):
            def replay(url, **kwargs):
                self.assertIs(kwargs["allow_redirects"], False)
                self.assertEqual(kwargs["retries"], 0)
                if url.endswith("/@alice"):
                    return response(url, html)
                self.assertTrue(url.startswith(f"https://www.tiktok.com/api/{kind}/item_list/?"))
                return response(url, json.dumps({
                    "statusCode": 0, "itemList": [], "hasMore": False, "HasMoreAfter": False,
                }))

            with self.subTest(kind=kind), patch("catalog_worker.cookies", return_value={
                "sessionid": "fixture",
            }) as cookies, patch.object(tiktok.TiktokExtractor, "request", side_effect=replay) as send:
                session = candidate(kind, "http")
                self.assertFalse(session("alice", kind)["hasMore"])
                self.assertEqual(send.call_count, 2)
                self.assertEqual(cookies.call_count, int(kind != "post"))
                self.assertEqual(session.policy.snapshot()[kind]["http_requests"], 2)

    def test_no_repeat_or_fallback_on_challenge_rate_limit_redirect_or_network_failure(self):
        for status, body, code in (
            (429, "", "RATE_LIMITED"), (403, "", "AUTH_REQUIRED"),
            (200, "Verify to continue", "CAPTCHA_REQUIRED"), (302, "", "REDIRECT_REJECTED"),
            (0, "", "NETWORK_FAILED"),
        ):
            def reply(url, **kwargs):
                if not status:
                    raise RuntimeError("TIKTOK_NETWORK_FAILED")
                return response(url, body, status)

            with self.subTest(status=status), patch.object(
                tiktok.TiktokExtractor, "request", side_effect=reply
            ) as send:
                session = candidate()
                with patch.object(session, "_query") as browser:
                    with self.assertRaisesRegex(RuntimeError, code):
                        session("alice", "post")
                    if status in (429, 403, 200):
                        with self.assertRaisesRegex(RuntimeError, "RATE_LIMITED|CAPTCHA_REQUIRED"):
                            session("alice", "post")
                    browser.assert_not_called()
                    if status == 403:
                        session("bob", "repost")
                        browser.assert_called_once_with("bob", "repost", "0", None)
                    send.assert_called_once()
                    self.assertEqual(session.policy.snapshot()["post"]["http_requests"], 1)
