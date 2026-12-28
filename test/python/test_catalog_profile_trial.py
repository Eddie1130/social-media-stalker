"""Replay authenticated profile requests without a platform or a real browser."""

import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tiktok"))
from catalog_provider import fetch_page
from catalog_worker import SessionProvider

try:
    from gallery_dl.extractor import tiktok
except ModuleNotFoundError as error:
    if error.name != "gallery_dl":
        raise
    tiktok = None


def session():
    with patch.dict(os.environ, {
        "TIKTOK_CATALOG_HTTP_TEST_TARGET": "alice",
        "TIKTOK_CATALOG_PROFILE_FETCH_MODE": "auto",
        "TIKTOK_CATALOG_BROWSER": "1",
    }):
        return SessionProvider()


def response(*, omit=None, status=0, **changes):
    user = {
        "uniqueId": "Alice", "id": "123", "secUid": "fixture",
        "nickname": "Example", "signature": "Example bio",
        "avatarLarger": "https://p.tiktokcdn.com/avatar.jpg?size=large",
        "avatarThumb": "https://p.tiktokcdn.com/thumb.jpg", **changes,
    }
    scope = {
        "webapp.user-detail": {"statusCode": status, "userInfo": {
            "user": user, "statsV2": {"followerCount": "37"},
        }},
        "webapp.app-context": {},
    }
    if omit in ("statusCode", "userInfo"):
        del scope["webapp.user-detail"][omit]
    elif omit == "user":
        del scope["webapp.user-detail"]["userInfo"]["user"]
    elif omit:
        del user[omit]
    html = ('<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
            + json.dumps({"__DEFAULT_SCOPE__": scope}) + "</script>")
    return SimpleNamespace(url="https://www.tiktok.com/@alice", history=[], status_code=200, text=html)


@unittest.skipIf(tiktok is None, "requires pinned gallery-dl")
class ProfileTrialTests(unittest.TestCase):
    def test_missing_fields_and_unknown_status_are_not_profile_edits(self):
        for change in (
            {"omit": "statusCode"}, {"status": False}, {"status": 0.0}, {"status": "0"},
            {"status": None}, {"status": 10222}, {"omit": "userInfo"}, {"omit": "user"},
            {"omit": "nickname"}, {"omit": "signature"}, {"nickname": None}, {"signature": []},
        ):
            candidate = session()
            with self.subTest(change=change), patch(
                "catalog_worker.cookies", return_value={"sessionid": "fixture"}
            ), patch.object(tiktok.TiktokExtractor, "request", return_value=response(**change)) as send, \
                    patch.object(candidate, "_query") as browser:
                with self.assertRaisesRegex(RuntimeError, "TIKTOK_PROVIDER_PROFILE_INVALID"):
                    candidate("alice", "profile")
                send.assert_called_once()
                browser.assert_not_called()
                self.assertNotIn("http_successes", candidate.policy.snapshot()["profile"])

    def test_explicit_empty_profile_strings_are_valid(self):
        with patch("catalog_worker.cookies", return_value={"sessionid": "fixture"}), patch.object(
            tiktok.TiktokExtractor, "request", return_value=response(nickname="", signature="")
        ):
            result = session()("alice", "profile")
        self.assertEqual(result["profile"]["nickname"], "")
        self.assertEqual(result["profile"]["bio"], "")

    def test_profile_browser_fallback_also_rejects_incomplete_profile(self):
        candidate = session()
        browser = Mock(anonymous=False)
        browser.page.evaluate.return_value = "fixture"
        browser.page.is_closed.return_value = False
        browser.request.return_value = response(omit="signature")

        def preflight_failure(request, transport=None, **kwargs):
            if transport is None:
                raise RuntimeError("TIKTOK_NETWORK_FAILED")
            return fetch_page(request, transport, **kwargs)

        with patch("catalog_worker.cookies", return_value={"sessionid": "fixture"}), patch(
            "catalog_regular_browser.RegularBrowserTransport", return_value=browser
        ), patch("catalog_provider.fetch_page", side_effect=preflight_failure):
            with self.assertRaisesRegex(RuntimeError, "TIKTOK_PROVIDER_PROFILE_INVALID"):
                candidate("alice", "profile")
            browser.request.assert_called_once_with("https://www.tiktok.com/@alice")
            self.assertNotIn("browser_successes", candidate.policy.snapshot()["profile"])

    def test_profile_only_uses_the_authorized_landing_page_and_matches_browser(self):
        candidate = session()
        reply = response()
        browser = Mock(anonymous=False)
        browser.page.evaluate.return_value = "fixture"
        browser.request.return_value = reply
        with patch("catalog_worker.cookies", return_value={"sessionid": "fixture"}), patch.object(
            tiktok.TiktokExtractor, "request", return_value=reply
        ) as send, patch("catalog_regular_browser.RegularBrowserTransport", return_value=browser) as launch:
            result = candidate("alice", "profile")
            launch.assert_not_called()
            with patch.dict(os.environ, {
                "TIKTOK_CATALOG_PROFILE_FETCH_MODE": "browser", "TIKTOK_CATALOG_BROWSER": "1",
            }):
                reference = SessionProvider()("alice", "profile")
            browser.request.assert_called_once_with(reply.url)
            send.assert_called_once()
            self.assertEqual(send.call_args.args, (reply.url,))
            self.assertIs(send.call_args.kwargs["allow_redirects"], False)
            self.assertEqual(send.call_args.kwargs["retries"], 0)
        for row in (result, reference):
            self.assertGreater(row["officialCounts"].pop("observedAt"), 0)
            self.assertEqual(row["officialCounts"]["followers"], 37)
        self.assertEqual(result, reference)
        self.assertEqual(result["profile"], {
            "username": "Alice", "id": "123", "nickname": "Example", "bio": "Example bio",
            "avatarKey": "/avatar.jpg",
        })
        self.assertEqual(result["avatar"], "https://p.tiktokcdn.com/avatar.jpg?size=large")
        self.assertEqual(candidate.policy.snapshot()["profile"]["http_requests"], 1)

    def test_identity_and_avatar_errors_never_fallback(self):
        for change, error in (
            ({"uniqueId": "bob"}, "PROVIDER_IDENTITY_INVALID"),
            ({"avatarLarger": "https://example.com/avatar.jpg"}, "MEDIA_HOST_REJECTED"),
            ({"avatarLarger": None, "avatarThumb": None}, "MEDIA_URL_MISSING"),
        ):
            candidate = session()
            with self.subTest(change=change), patch(
                "catalog_worker.cookies", return_value={"sessionid": "fixture"}
            ), patch.object(tiktok.TiktokExtractor, "request", return_value=response(**change)) as send, \
                    patch.object(candidate, "_query") as browser:
                with self.assertRaisesRegex(RuntimeError, error):
                    candidate("alice", "profile")
                send.assert_called_once()
                browser.assert_not_called()
                self.assertNotIn("http_successes", candidate.policy.snapshot()["profile"])

    def test_missing_session_stops_before_request(self):
        candidate = session()
        with patch("catalog_worker.cookies", return_value={}), patch.object(
            tiktok.TiktokExtractor, "request"
        ) as send, patch.object(candidate, "_query") as browser:
            with self.assertRaisesRegex(RuntimeError, "IDENTITY_INVALID"):
                candidate("alice", "profile")
            send.assert_not_called()
            browser.assert_not_called()
