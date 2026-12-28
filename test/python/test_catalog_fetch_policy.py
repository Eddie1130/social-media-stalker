"""Offline catalog transport policy tests. No credentials or platform traffic."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tiktok"))
from catalog_fetch_policy import FetchPolicy, validated_snapshot


def page(kind="post"):
    return {
        "version": 1, "kind": kind, "username": "alice", "userId": "9",
        "items": [], "cursor": "0", "hasMore": False,
    }


class FetchPolicyTests(unittest.TestCase):
    def setUp(self):
        self.now = 42.0
        self.policy = FetchPolicy({"post": "auto"}, test_target="alice", clock=lambda: self.now)
        self.http = Mock(side_effect=RuntimeError("TIKTOK_NETWORK_FAILED"))
        self.browser = Mock(return_value=page())

    def fetch(self, **kwargs):
        return self.policy.run("post", name="alice", anonymous=True,
                               http=self.http, browser=self.browser, **kwargs)

    def test_modes_are_independent_and_configuration_fails_closed(self):
        self.policy = FetchPolicy.from_env({
            "TIKTOK_CATALOG_STORY_FETCH_MODE": "http", "TIKTOK_CATALOG_HTTP_TEST_TARGET": "alice",
        })
        self.assertEqual(self.policy.mode_for("story", "alice"), "http")
        self.assertEqual(self.policy.mode_for("story", "bob"), "browser")
        self.assertEqual(self.policy.mode_for("story"), "browser")
        for kind in ("post", "repost", "like", "profile", "following"):
            self.assertEqual(self.policy.mode_for(kind, "alice"), "browser")
        self.assertEqual(self.fetch(), page())
        self.http.assert_not_called()
        for env in (
            {"TIKTOK_CATALOG_POST_FETCH_MODE": "unknown"},
            {"TIKTOK_CATALOG_POST_FETCH_MODE": "http"},
            {"TIKTOK_CATALOG_POST_FETCH_MODE": "auto", "TIKTOK_CATALOG_HTTP_TEST_TARGET": "*"},
            {"TIKTOK_CATALOG_FALLBACK_COOLDOWN_SECONDS": "abc"},
            {"TIKTOK_CATALOG_FALLBACK_COOLDOWN_SECONDS": "0"},
            {"TIKTOK_CATALOG_FALLBACK_COOLDOWN_SECONDS": "86401"},
        ):
            with self.subTest(env=env), self.assertRaises(ValueError):
                FetchPolicy.from_env(env)

    def test_http_never_falls_back(self):
        self.policy = FetchPolicy({"post": "http"}, test_target="alice")
        with self.assertRaisesRegex(RuntimeError, "NETWORK_FAILED"):
            self.fetch()
        self.browser.assert_not_called()

    def test_unlisted_target_stays_on_existing_browser_path(self):
        self.browser.return_value = dict(page(), username="bob")
        self.policy.run("post", name="bob", anonymous=True, http=self.http, browser=self.browser)
        self.http.assert_not_called()
        self.browser.assert_called_once()

    def test_only_auto_before_any_send_can_fallback_once_and_cooldown_survives_failure(self):
        self.browser.side_effect = RuntimeError("TIKTOK_BROWSER_TRANSPORT_FAILED")
        with self.assertRaisesRegex(RuntimeError, "BROWSER_TRANSPORT_FAILED"):
            self.fetch()
        self.assertIs(self.http.call_args.args[0], self.browser.call_args.args[0])
        self.assertTrue(self.browser.call_args.args[0].anonymous)
        self.now += 299
        with self.assertRaisesRegex(RuntimeError, "NETWORK_FAILED"):
            self.fetch()
        self.browser.assert_called_once()
        self.now += 1
        self.browser.side_effect = None
        self.assertEqual(self.fetch(), page())
        counts = self.policy.snapshot()["post"]
        self.assertEqual(counts["fallbacks"], 2)
        self.assertEqual(counts["auto_jobs"], 3)
        self.assertEqual(counts["browser_attempts"], 2)
        self.assertEqual(counts["browser_successes"], 1)
        self.assertNotIn("http_requests", counts)

    def test_fallback_cannot_change_identity(self):
        self.browser.side_effect = lambda attempt: attempt.check_identity(False)
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_INVALID"):
            self.fetch()
        self.http.side_effect = lambda attempt: attempt.before_request(False)
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_INVALID"):
            self.fetch()
        self.assertNotIn("http_requests", self.policy.snapshot()["post"])
        with self.assertRaises(ValueError):
            self.policy.run("story", anonymous=True, http=self.http, browser=self.browser)

    def test_attempt_after_one_send_cannot_launch_browser_even_on_timeout(self):
        def timeout(attempt):
            attempt.before_request(True)
            raise RuntimeError("TIKTOK_PROVIDER_TIMEOUT")

        self.http.side_effect = timeout
        with self.assertRaisesRegex(RuntimeError, "TIMEOUT"):
            self.fetch()
        self.browser.assert_not_called()
        self.assertEqual(self.policy.snapshot()["post"]["http_requests"], 1)

    def test_request_budget_applies_before_dispatch(self):
        sent = []

        def fetch(attempt):
            for _ in range(2):
                attempt.before_request(True)
                sent.append(True)
            return page()

        self.http.side_effect = fetch
        self.assertEqual(self.fetch(), page())
        for extra in ({"request_budget": 1}, {"item_id": "1"}):
            with self.assertRaisesRegex(RuntimeError, "BUDGET_EXHAUSTED"):
                self.fetch(**extra)
        self.assertEqual(len(sent), 4)
        for invalid in (0, True, 3):
            with self.assertRaises(ValueError):
                self.fetch(request_budget=invalid)
        self.browser.assert_not_called()

    def test_unmetered_and_incomplete_results_cannot_be_reported_as_successes(self):
        self.http.side_effect = lambda attempt: page()
        with self.assertRaisesRegex(RuntimeError, "UNMETERED"):
            self.fetch()
        for invalid in (
            None, {}, {"error": "unknown"}, page("repost"), dict(page(), hasMore=0),
            dict(page(), username="bob"),
            dict(page(), items=None), dict(page(), items=[{}]), dict(page(), hasMore=True),
            dict(page(), items=[{"id": "1"}], hasMore=True, cursor="bad"),
            dict(page(), items=[{"id": "1"}], hasMore=True, cursor="0"),
            dict(page(), items=[{"id": "1"}], hasMore=True, cursor="000"),
        ):
            def fetch(attempt):
                attempt.before_request(True)
                return invalid

            self.http.side_effect = fetch
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                self.fetch()
        self.browser.assert_not_called()
        self.assertNotIn("http_successes", self.policy.snapshot()["post"])

    def test_rate_limit_honors_retry_after_without_browser_retry(self):
        error = RuntimeError("TIKTOK_RATE_LIMITED")
        error.retry_after = 70
        self.http.side_effect = error
        with self.assertRaisesRegex(RuntimeError, "RATE_LIMITED"):
            self.fetch()
        self.now += 10
        with self.assertRaisesRegex(RuntimeError, "RATE_LIMITED") as raised:
            self.fetch()
        self.assertEqual(raised.exception.retry_after, 60)
        self.http.assert_called_once()
        self.browser.assert_not_called()
        self.now += 60
        self.http.side_effect = lambda attempt: (attempt.before_request(True), page())[1]
        self.assertEqual(self.fetch(), page())

    def test_challenge_pauses_identity_until_manual_recovery(self):
        for reason in ("CAPTCHA_REQUIRED", "AUTH_REQUIRED", "WAF_CHALLENGE", "2FA_REQUIRED",
                       "CHECKPOINT_REQUIRED"):
            self.policy = FetchPolicy({"post": "auto"}, test_target="alice")
            self.http.reset_mock()
            self.http.side_effect = RuntimeError("TIKTOK_" + reason)
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(RuntimeError, reason):
                    self.fetch()
                with self.assertRaisesRegex(RuntimeError, "CAPTCHA_REQUIRED"):
                    self.fetch()
                self.http.assert_called_once()
                self.browser.assert_not_called()

    def test_unknown_errors_and_empty_responses_never_trigger_fallback_or_leak(self):
        for reason in ("TIKTOK_EMPTY_RESPONSE", "TIKTOK_STOPPING", "TIKTOK_HTTP_REJECTED",
                       "TIKTOK_RESPONSE_INVALID", "TIKTOK_PRIVATE_VALUE", "alice"):
            self.http.side_effect = RuntimeError(reason)
            with self.assertRaises(RuntimeError):
                self.fetch()
        self.browser.assert_not_called()
        snapshot = self.policy.snapshot()
        self.assertNotIn("PRIVATE_VALUE", json.dumps(snapshot))
        self.assertNotIn("alice", json.dumps(snapshot))
        snapshot["post"].clear()
        self.assertEqual(self.policy.snapshot()["post"]["auto_jobs"], 6)

    def test_ipc_rejects_untrusted_dimensions_values_and_payloads(self):
        self.fetch()
        original = self.policy.snapshot()
        copied = validated_snapshot(original)
        self.assertEqual(copied, original)
        copied["post"].clear()
        self.assertEqual(original["post"]["fallbacks"], 1)
        for invalid in (
            None, [], {"alice": {}}, {"post": []}, {"post": {"raw": 1}},
            {"post": {"http_requests": "alice"}}, {"story": {"auto_jobs": True}},
            {"post": {"fallbacks": -1}}, {"post": {"fallbacks": 2**53}},
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                ValueError, "TIKTOK_INVALID_FETCH_METRICS"
            ):
                validated_snapshot(invalid)

    def test_profile_accepts_only_one_authenticated_request_without_pagination(self):
        policy = FetchPolicy.from_env({
            "TIKTOK_CATALOG_PROFILE_FETCH_MODE": "auto", "TIKTOK_CATALOG_HTTP_TEST_TARGET": "alice",
        })
        self.assertEqual(policy.mode_for("profile", "alice"), "auto")
        self.assertEqual(policy.mode_for("profile", "bob"), "browser")
        self.assertEqual(policy.mode_for("post", "alice"), "browser")
        for invalid in ({"anonymous": True}, {"item_id": "1"}, {"cursor": "2"}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "REQUEST_INVALID"):
                policy.run("profile", name="alice", http=self.http, browser=self.browser,
                           **{"anonymous": False, **invalid})
        self.http.assert_not_called()

        def over_budget(attempt):
            attempt.before_request(False)
            attempt.before_request(False)

        with self.assertRaisesRegex(RuntimeError, "BUDGET_EXHAUSTED"):
            policy.run("profile", name="alice", anonymous=False, http=over_budget, browser=self.browser)
        self.browser.assert_not_called()
        self.assertEqual(validated_snapshot(policy.snapshot())["profile"]["http_requests"], 1)

    def test_profile_rejects_bad_identity_avatar_or_incomplete_metadata(self):
        policy = FetchPolicy({"profile": "auto"}, test_target="alice")
        profile = {
            "id": "9", "username": "Alice", "nickname": "", "bio": "", "avatarKey": "/avatar",
        }
        valid = dict(page("profile"), profile=profile, avatar="https://p.tiktokcdn.com/avatar")
        for change in (
            {"items": [{"id": "9"}]}, {"cursor": "1"}, {"profile": None},
            {"profile": dict(profile, id="10")}, {"profile": dict(profile, username="bob")},
            {"profile": dict(profile, nickname=None)}, {"profile": dict(profile, bio=[])},
            {"profile": dict(profile, avatarKey="/other")}, {"avatar": None},
            {"avatar": "https://example.com/avatar"}, {"avatar": "http://p.tiktokcdn.com/avatar"},
            {"avatar": "https://p.tiktokcdn.com/", "profile": dict(profile, avatarKey="/")},
        ):
            def reply(attempt):
                attempt.before_request(False)
                return {**valid, **change}

            with self.subTest(change=change), self.assertRaises(RuntimeError):
                policy.run("profile", name="alice", anonymous=False, http=reply, browser=self.browser)
        self.browser.assert_not_called()
        self.assertNotIn("http_successes", policy.snapshot()["profile"])
