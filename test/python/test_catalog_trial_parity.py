"""Replay catalog list pages at both request boundaries without network access."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tiktok"))
from catalog_browser import BrowserTransport
from catalog_worker import SessionProvider
from catalog_provider import fetch_page

try:
    from gallery_dl.extractor import tiktok
except ModuleNotFoundError as error:
    if error.name != "gallery_dl":
        raise
    tiktok = None


USER = {"id": "123", "uniqueId": "alice", "secUid": "fixture"}
SCOPE = {
    "webapp.user-detail": {"statusCode": 0, "userInfo": {"user": USER}},
    "webapp.app-context": {},
}
LANDING = ('<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
           + json.dumps({"__DEFAULT_SCOPE__": SCOPE}) + "</script>")
CDN = "https://p.tiktokcdn.com/"
NEXT = {"story": "12345678901234567", "post": "98765432109876543", "repost": "2"}


def preflight_failure(request, transport=None, **kwargs):
    if transport is None:
        raise RuntimeError("TIKTOK_NETWORK_FAILED")
    return fetch_page(request, transport, **kwargs)


def pages(kind):
    author = {"id": "456", "uniqueId": "bob"} if kind == "repost" else USER
    video = {
        "author": author, "id": "1", "createTime": 100, "isPinnedItem": kind == "post",
        "video": {"bitrateInfo": [
            {"PlayAddr": {"Width": 360, "Height": 640, "UrlList": [CDN + "low"]}},
            {"PlayAddr": {"Width": 720, "Height": 1280, "UrlList": [CDN + "high"]}},
        ]},
    }
    album = {
        "author": author, "id": "2", "createTime": 200,
        "imagePost": {"images": [
            {"imageURL": {"urlList": [CDN + "first"]}},
            {"imageURL": {"urlList": [CDN + "second"]}},
        ]},
    }
    more, cursor = ("HasMoreAfter", "MaxCursor") if kind == "story" else ("hasMore", "cursor")
    return {
        "0": {"statusCode": 0, "itemList": [video, album], more: True,
              cursor: 999 if kind == "repost" else int(NEXT[kind])},
        NEXT[kind]: {"statusCode": 0, "itemList": [video], more: False},
    }


class PostRedirectTests(unittest.TestCase):
    def test_default_post_redirect_is_never_retried(self):
        for status in (0, 301, 307):
            page = Mock()
            page.evaluate.return_value = {"meta": {"status": status}, "redirect": True}
            transport = SimpleNamespace(page=page)

            def post(*args):
                return BrowserTransport.post_response(transport, "https://www.tiktok.com/api/post/item_list/")

            with self.subTest(status=status), patch.dict(os.environ, {
                "TIKTOK_CATALOG_POST_FETCH_MODE": "browser",
            }), patch("catalog_worker.POST_REQUEST_GAP_MS", 0), patch(
                "catalog_worker.POST_POLL_TEST_INTERVAL", 0
            ), patch.object(SessionProvider, "_query", side_effect=post):
                with self.assertRaisesRegex(RuntimeError, "^TIKTOK_REDIRECT_REJECTED$"):
                    SessionProvider()("alice", "post")
                page.evaluate.assert_called_once()
                script = page.evaluate.call_args.args[0]
                self.assertIn("redirect:'manual'", script)
                self.assertIn("opaqueredirect", script)


@unittest.skipIf(tiktok is None, "requires pinned gallery-dl")
class TrialParityTests(unittest.TestCase):
    @contextmanager
    def session(self, kind, mode, replay):
        browser = Mock(anonymous=kind == "post")
        browser.page.evaluate.return_value = "fixture"
        browser.page.is_closed.return_value = False
        browser.request.side_effect = replay
        with patch.dict(os.environ, {
            "TIKTOK_CATALOG_BROWSER": "1", "TIKTOK_CATALOG_ANONYMOUS_POSTS": "1",
            "TIKTOK_CATALOG_HTTP_TEST_TARGET": "alice",
            f"TIKTOK_CATALOG_{kind.upper()}_FETCH_MODE": mode,
        }), patch("catalog_worker.cookies", return_value={"sessionid": "fixture"}), patch(
            "catalog_regular_browser.RegularBrowserTransport", return_value=browser
        ) as launch, patch.object(tiktok.TiktokExtractor, "request", side_effect=replay) as send:
            yield SessionProvider()
            if mode == "browser":
                send.assert_not_called()
            elif mode == "http":
                launch.assert_not_called()

    def test_two_nonempty_pages_keep_media_order_author_and_exact_cursor(self):
        for kind in NEXT:
            fixtures = pages(kind)
            seen = []

            def replay(url, **kwargs):
                parsed = urlsplit(url)
                if parsed.path == "/@alice":
                    body = LANDING
                else:
                    self.assertEqual(parsed.path, f"/api/{kind}/item_list/")
                    cursor, = parse_qs(parsed.query)["cursor"]
                    seen.append(cursor)
                    body = json.dumps(fixtures[cursor])
                return SimpleNamespace(url=url, history=[], status_code=200, text=body)

            outputs = []
            for mode in ("http", "browser"):
                with self.subTest(kind=kind, mode=mode), self.session(kind, mode, replay) as session:
                    first = session("alice", kind)
                    self.assertTrue(first["hasMore"])
                    self.assertEqual(first["cursor"], NEXT[kind])
                    second = session("alice", kind, first["cursor"])
                    self.assertFalse(second["hasMore"])
                    self.assertEqual([row["id"] for row in second["items"]], ["1"])
                    video, album = first["items"]
                    self.assertEqual((video["id"], album["id"]), ("1", "2"))
                    self.assertEqual(video["authorId"], "456" if kind == "repost" else "123")
                    self.assertEqual((video["publishedAt"], album["publishedAt"]), (100000, 200000))
                    self.assertEqual(video["assets"][0]["url"], CDN + "high")
                    self.assertEqual([a["url"] for a in album["assets"]], [CDN + "first", CDN + "second"])
                    for row in first["items"] + second["items"]:
                        for asset in row["assets"]:
                            headers = asset["headers"].copy()
                            self.assertTrue(headers.pop("User-Agent"))
                            asset["headers"] = headers
                    outputs.append((first, second))
            self.assertEqual(seen, ["0", NEXT[kind]] * 2)
            self.assertEqual(outputs[0], outputs[1])

    def test_empty_200_on_landing_or_list_is_metered_and_never_retried(self):
        for kind in NEXT:
            for budget in (1, 2):
                def replay(url, **kwargs):
                    body = LANDING if budget == 2 and url.endswith("/@alice") else " "
                    return SimpleNamespace(url=url, history=[], status_code=200, text=body)

                with self.subTest(kind=kind, budget=budget), self.session(kind, "auto", replay) as session:
                    with self.assertRaisesRegex(RuntimeError, "^TIKTOK_EMPTY_RESPONSE$"):
                        session("alice", kind)
                    counts = session.policy.snapshot()[kind]
                    self.assertEqual(counts["http_requests"], budget)
                    self.assertEqual(counts["errors_empty_response"], 1)
                    self.assertNotIn("fallbacks", counts)
                    self.assertNotIn("http_successes", counts)

    def test_incomplete_pages_cannot_succeed_on_http_or_auto_fallback(self):
        for kind in NEXT:
            changes = [
                {"createTime": value} for value in (None, 0, True, 1.5, "-1", "bad")
            ] + [{"author": {}}, {"author": {"uniqueId": "bob"}}, {"video": {}}]
            changes.extend({"imagePost": value} for value in (
                {}, None, {"images": []}, {"images": "invalid"},
            ))
            if kind != "repost":
                changes.extend([
                    {"author": {"id": "456", "uniqueId": "alice"}},
                    {"author": {"id": "123", "uniqueId": "bob"}},
                ])
            for change in changes:
                page = pages(kind)["0"]
                page["itemList"][0].update(change)

                def replay(url, **kwargs):
                    text = LANDING if url.endswith("/@alice") else json.dumps(page)
                    return SimpleNamespace(url=url, history=[], status_code=200, text=text)

                for mode, handler in (("http", fetch_page), ("auto", preflight_failure)):
                    with self.subTest(kind=kind, change=change, mode=mode), self.session(
                        kind, mode, replay
                    ) as session, patch("catalog_provider.fetch_page", side_effect=handler):
                        with self.assertRaisesRegex(RuntimeError, "^TIKTOK_PROVIDER_PAGE_INVALID$"):
                            session("alice", kind)
                        counts = session.policy.snapshot()[kind]
                        self.assertEqual(counts["errors_parse_contract"], 1)
                        self.assertNotIn("http_successes", counts)
                        self.assertNotIn("browser_successes", counts)
                        self.assertEqual(counts.get("fallbacks", 0), int(mode == "auto"))

    def test_default_browser_keeps_unresolved_item_for_recovery(self):
        page = pages("story")["0"]
        page["itemList"][0]["video"] = {}

        def replay(url, **kwargs):
            text = LANDING if url.endswith("/@alice") else json.dumps(page)
            return SimpleNamespace(url=url, history=[], status_code=200, text=text)

        with self.session("story", "browser", replay) as session:
            broken, valid = session("alice", "story")["items"]
        self.assertEqual(broken["unresolvedReason"], "TIKTOK_ITEM_UNSUPPORTED")
        self.assertEqual(len(valid["assets"]), 2)

    def test_auto_fallback_rejects_challenge_or_invalid_json_without_another_request(self):
        for kind in NEXT:
            for body, error in (
                ("Verify to continue", "CAPTCHA_REQUIRED"),
                ("{", "RESPONSE_INVALID"),
                ("", "EMPTY_RESPONSE"),
            ):
                requests = []

                def replay(url, **kwargs):
                    requests.append(urlsplit(url).path)
                    text = LANDING if url.endswith("/@alice") else body
                    return SimpleNamespace(url=url, history=[], status_code=200, text=text)

                with self.subTest(kind=kind, error=error), self.session(
                    kind, "auto", replay
                ) as session, patch("catalog_provider.fetch_page", side_effect=preflight_failure), patch.object(
                    tiktok.TiktokExtractor, "_solve_challenge"
                ) as solve:
                    with self.assertRaisesRegex(RuntimeError, f"^TIKTOK_{error}$"):
                        session("alice", kind)
                    solve.assert_not_called()
                    self.assertEqual(requests, ["/@alice", f"/api/{kind}/item_list/"])
                    self.assertEqual(session.policy.snapshot()[kind]["fallbacks"], 1)
                    if error == "CAPTCHA_REQUIRED":
                        self.assertEqual(session.manual_required, kind != "post")
                        self.assertEqual(session.anonymous_manual_required, kind == "post")

    def test_trial_rejects_conflicting_status_and_contradictory_empty_story(self):
        empty = {"statusCode": 0, "status_code": 0, "TotalCount": "0",
                 "HasMoreBefore": False, "HasMoreAfter": False}
        for mode, handler in (("http", fetch_page), ("auto", preflight_failure)):
            for kind, page, valid in (
                ("story", empty, True),
                ("story", dict(empty, itemList=[]), True),
                ("story", dict(empty, itemList=[], TotalCount="5"), False),
                ("story", dict(empty, itemList=[], HasMoreBefore=True), False),
                ("story", dict(empty, itemList=[], status_code=401,
                               TotalCount="5", HasMoreBefore=True), False),
                *((key, dict(pages(key)["0"], status_code=401), False) for key in NEXT),
                ("post", dict(pages("post")["0"], statusCode=None, status_code=0), False),
            ):
                def replay(url, **kwargs):
                    text = LANDING if url.endswith("/@alice") else json.dumps(page)
                    return SimpleNamespace(url=url, history=[], status_code=200, text=text)

                with self.subTest(kind=kind, mode=mode, page=page), self.session(
                    kind, mode, replay
                ) as session, patch("catalog_provider.fetch_page", side_effect=handler):
                    if valid:
                        result = session("alice", kind)
                        self.assertEqual(result["items"], [])
                        self.assertFalse(result["hasMore"])
                    else:
                        with self.assertRaisesRegex(RuntimeError, "^TIKTOK_RESPONSE_REJECTED$"):
                            session("alice", kind)
                        counts = session.policy.snapshot()[kind]
                        self.assertEqual(counts["errors_parse_contract"], 1)
                        self.assertNotIn("http_successes", counts)
                        self.assertNotIn("browser_successes", counts)

    def test_trial_landing_must_not_hide_a_conflicting_status(self):
        scope = json.loads(json.dumps(SCOPE))
        detail = scope["webapp.user-detail"]
        detail["status_code"] = 401
        detail["userInfo"]["user"].update(nickname="Alice", signature="", avatarLarger=CDN + "avatar")
        landing = LANDING.replace(json.dumps(SCOPE), json.dumps(scope))

        for kind in (*NEXT, "profile"):
            for mode, handler in (("http", fetch_page), ("auto", preflight_failure)):
                requests = []

                def replay(url, **kwargs):
                    requests.append(urlsplit(url).path)
                    return SimpleNamespace(url=url, history=[], status_code=200, text=landing)

                with self.subTest(kind=kind, mode=mode), self.session(
                    kind, mode, replay
                ) as session, patch("catalog_provider.fetch_page", side_effect=handler):
                    with self.assertRaisesRegex(RuntimeError, "^TIKTOK_PROVIDER_PROFILE_INVALID$"):
                        session("alice", kind)
                    self.assertEqual(requests, ["/@alice"])
