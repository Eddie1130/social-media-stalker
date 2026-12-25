"""Offline post fixtures shared by the browser and direct gallery-dl paths."""

import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tiktok"))
from catalog_provider import ProviderError, checked_page, fetch_page
from catalog_worker import SessionProvider

try:
    from gallery_dl.extractor import tiktok
except ModuleNotFoundError as error:
    if error.name != "gallery_dl":
        raise
    tiktok = None


class PostContractTests(unittest.TestCase):
    def test_unknown_or_truncated_page_cannot_end_a_scan(self):
        page = {"statusCode": 0, "itemList": [{"id": "1"}], "hasMore": True}
        for change, reason in (
            ({"itemList": {"items": []}}, "ITEMS_INVALID"),
            ({"itemList": [{"id": "1"}, None]}, "ITEMS_INVALID"),
            ({"hasMore": "false"}, "PAGINATION_INVALID"),
            ({}, "PAGINATION_STALLED"),
            ({"cursor": 42}, "PAGINATION_STALLED"),
            ({"cursor": 43, "itemList": []}, "PAGINATION_STALLED"),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(
                ProviderError, f"^TIKTOK_{reason}$"
            ):
                checked_page({**page, **change}, "post", "42")

    def test_anonymous_failure_never_retries_with_login_identity(self):
        browser = Mock()
        browser.page.is_closed.return_value = False
        error = ProviderError("TIKTOK_ITEMS_INVALID")
        with patch.dict(os.environ, {
            "TIKTOK_CATALOG_BROWSER": "1", "TIKTOK_CATALOG_ANONYMOUS_POSTS": "1",
        }), patch("catalog_worker.cookies") as cookies, patch(
            "catalog_regular_browser.RegularBrowserTransport", return_value=browser
        ) as launch, patch("catalog_provider.fetch_page", side_effect=error) as fetch:
            with self.assertRaisesRegex(ProviderError, "TIKTOK_ITEMS_INVALID"):
                SessionProvider()("alice", "post", "42")
            cookies.assert_not_called()
            launch.assert_called_once_with("alice", {}, anonymous=True, allow_post_list=True)
            browser.restore_cookies.assert_not_called()
            fetch.assert_called_once_with(
                {"username": "alice", "kind": "post", "cursor": "42", "cookies": {}},
                browser,
            )

    @unittest.skipIf(tiktok is None, "requires the pinned gallery-dl runtime")
    def test_anonymous_provider_preserves_page_order_and_best_media_on_both_paths(self):
        user = {"id": "123", "secUid": "fixture", "uniqueId": "alice"}
        scope = {
            "webapp.user-detail": {"statusCode": 0, "userInfo": {"user": user}},
            "webapp.app-context": {},
        }
        html = (
            '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
            + json.dumps({"__DEFAULT_SCOPE__": scope}) + "</script>"
        )
        base = "https://p.tiktokcdn.com/"
        pinned = {
            "id": "1", "author": user, "isPinnedItem": True, "createTime": 100,
            "video": {"bitrateInfo": [
                {"PlayAddr": {"Width": 360, "Height": 640, "UrlList": [base + "low"]}},
                {"PlayAddr": {"Width": 720, "Height": 1280, "UrlList": [base + "high"]}},
            ]},
        }
        album = {
            "id": "2", "author": user, "createTime": 200,
            "imagePost": {"images": [
                {"imageURL": {"urlList": [base + "first"]}},
                {"imageURL": {"urlList": [base + "second"]}},
            ]},
        }
        pages = {
            "0": {"statusCode": 0, "itemList": [pinned, album], "hasMore": True, "cursor": 42},
            "42": {"statusCode": 0, "itemList": [pinned], "hasMore": False},
        }

        def replay(url, **kwargs):
            parsed = urlsplit(url)
            if parsed.path == "/@alice":
                body = html
            else:
                self.assertEqual(parsed.path, "/api/post/item_list/")
                cursor, = parse_qs(parsed.query)["cursor"]
                body = json.dumps(pages[cursor])
            return SimpleNamespace(status_code=200, text=body, url=url, history=[])

        # Feed identical fixtures at the request boundary. The scheduler owns deduplication.
        for use_browser in (False, True):
            browser = Mock()
            browser.page.evaluate.return_value = "fixture"
            browser.request.side_effect = replay
            transport = browser if use_browser else None
            with self.subTest(browser=use_browser), patch.object(
                tiktok.TiktokExtractor, "request", side_effect=replay
            ) as direct:
                request = {"username": "alice", "kind": "post", "cookies": {}}
                first = fetch_page(request, transport)
                self.assertEqual((first["cursor"], first["hasMore"]), ("42", True))
                video, photos = first["items"]
                self.assertEqual((video["id"], photos["id"]), ("1", "2"))
                self.assertEqual(video["assets"][0]["url"], base + "high")
                self.assertEqual(
                    [a["url"] for a in photos["assets"]], [base + "first", base + "second"]
                )
                last = fetch_page({**request, "cursor": first["cursor"]}, transport)
                self.assertEqual((last["cursor"], last["hasMore"]), ("0", False))
                self.assertEqual([item["id"] for item in last["items"]], ["1"])
                self.assertEqual(direct.call_count, 0 if use_browser else 4)
                self.assertEqual(browser.request.call_count, 4 if use_browser else 0)
