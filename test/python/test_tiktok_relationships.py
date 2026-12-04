from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
for directory in (ROOT, ROOT / "tiktok"):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from tiktok.catalog_browser import BrowserTransport, relationship_response_query
from tiktok.catalog_regular_browser import RegularBrowserTransport
from tiktok.catalog_relationships import DAY, PRIVACY_RECHECK, RelationshipScan, TikTokRelationships


def browser_response(data, cursor="0", scene="67", sec_uid="fixture", method="GET", status=200):
    url=f"https://www.tiktok.com/api/user/list/?scene={scene}&secUid={sec_uid}&minCursor={cursor}"
    return SimpleNamespace(status=status, body=lambda: json.dumps(data).encode(), headers={},
        url=url, request=SimpleNamespace(method=method, url=url))


def page(items, more=False, cursor="0"):
    return {"statusCode": 0, "userList": items, "hasMore": more, "minCursor": cursor}


def member(uid, **data):
    return {"user": {"id": str(uid), "uniqueId": f"member{uid}", **data}}


class TikTokRelationshipTest(unittest.TestCase):
    def test_regular_browser_allows_profile_to_hydrate_before_opening_list(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        browser.page = Mock()
        browser.anonymous = False
        scan = RelationshipScan("followers")
        def collect_after_hydration(*_args):
            browser.page.wait_for_timeout.assert_called_once_with(7000)
            return "end_of_list"

        with patch.object(RegularBrowserTransport.__bases__[0], "relationship_dialog_scan", side_effect=collect_after_hydration) as collect:
            self.assertEqual(browser.relationship_dialog_scan("followers", "fixture", scan), "end_of_list")
            collect.assert_called_once_with("followers", "fixture", scan)

    def test_browser_intercepts_open_and_scroll_responses(self):
        initial = browser_response(page([member(1)], True, "20"))
        later = browser_response(page([member(1), member(2)]), cursor="20")
        unrelated = browser_response(page([member(3)]), scene="21")
        transport = BrowserTransport.__new__(BrowserTransport)
        transport.page = Mock()
        dialog, count = Mock(), Mock()
        dialog.count.return_value = 0
        transport.page.locator.side_effect = [dialog, count]

        def respond(*responses):
            observer = transport.page.on.call_args.args[1]
            for response in responses:
                observer(SimpleNamespace(url=response.url, response=lambda: response))

        count.first.click.side_effect = lambda **_: (dialog.count.configure_mock(return_value=1), respond(unrelated, initial))
        dialog.evaluate_all.side_effect = lambda *_, **__: respond(later)
        scan = RelationshipScan("followers")
        playwright = ModuleType("playwright")
        playwright.sync_api = ModuleType("playwright.sync_api")
        playwright.sync_api.TimeoutError = TimeoutError
        with patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": playwright.sync_api}):
            reason = transport.relationship_dialog_scan("followers", "fixture", scan)
        self.assertEqual(reason, "end_of_list")
        self.assertEqual(scan.rows, {"1": "member1", "2": "member2"})
        diagnostics = scan.result("42", 2, reason)["diagnostics"]
        self.assertEqual([diagnostics[k] for k in ("reason", "pages", "rawRows", "duplicates")], ["end_of_list", 2, 3, 1])
        self.assertGreater(diagnostics["responseBytes"], 0)
        transport.page.wait_for_timeout.assert_not_called()
        transport.page.keyboard.press.assert_called_once_with("Escape")
        transport.page.remove_listener.assert_called_once_with("requestfinished", transport.page.on.call_args.args[1])
        dialog.evaluate_all.assert_called_once()

    def test_rejects_wrong_direction_identity_or_write_method(self):
        transport = BrowserTransport.__new__(BrowserTransport)
        self.assertIsNone(relationship_response_query(browser_response({}, scene="21"), "fixture", "followers"))
        self.assertIsNone(relationship_response_query(browser_response({}, sec_uid="other"), "fixture", "followers"))
        self.assertIsNone(relationship_response_query(browser_response({}, method="POST"), "fixture", "followers"))
        for path, method, allowed in (("/api/user/list/", "GET", False), ("/api/user/list/", "POST", False),
            ("/api/commit/follow/user/", "GET", False), ("/api/story/view/", "GET", False),
            ("/api/message/mark_read", "GET", False), ("/api/commit/item/digg/", "POST", False)):
            transport_route = Mock()
            transport_route.request = SimpleNamespace(url="https://www.tiktok.com" + path,
                                                     method=method, resource_type="fetch")
            transport.guard(transport_route)
            self.assertEqual(transport_route.continue_.called, allowed)
        transport.relationship_scope = ("fixture", "followers")
        for scene, sec_uid, allowed in (("67", "fixture", True), ("21", "fixture", False), ("67", "other", False)):
            request = browser_response({}, scene=scene, sec_uid=sec_uid).request
            request.resource_type = "fetch"
            route = Mock(request=request)
            transport.guard(route)
            self.assertEqual(route.continue_.called, allowed)
        transport.profile_url = "https://www.tiktok.com/@alice"
        transport.page = Mock()
        with self.assertRaisesRegex(RuntimeError, "TIKTOK_READ_GUARD_REJECTED"):
            transport.request("https://www.tiktok.com/api/user/list/?scene=67")
        transport.page.evaluate.assert_not_called()

    def test_browser_uses_explicit_dialog_privacy_for_unknown_rejection(self):
        refused = browser_response({"statusCode": 10222}, scene="21")
        transport = BrowserTransport.__new__(BrowserTransport)
        dialog, count = Mock(), Mock()
        dialog.count.side_effect = [0, 1, 1]
        dialog.inner_text.return_value = "This user's following list is private."
        transport.page = Mock()
        transport.page.locator.side_effect = [dialog, count]
        count.first.click.side_effect = lambda **_: transport.page.on.call_args.args[1](
            SimpleNamespace(url=refused.url, response=lambda: refused))
        playwright = ModuleType("playwright")
        playwright.sync_api = ModuleType("playwright.sync_api")
        playwright.sync_api.TimeoutError = TimeoutError
        with patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": playwright.sync_api}):
            self.assertEqual(transport.relationship_dialog_scan("following", "fixture", RelationshipScan("following")),
                             "privacy_restricted")

    def test_extracts_legacy_and_precise_stats_without_losing_zero_or_false(self):
        row = member(1, nickname=" Member ", signature=" Line 1\nLine 2 ", verified=False,
                     privateAccount=False, avatarMedium="https://media.tiktokcdn.com/member.jpg")
        row["stats"] = {"followerCount": 10000, "followingCount": "0", "videoCount": 3}
        row["statsV2"] = {"followerCount": "10023", "followingCount": False}
        scan = RelationshipScan("followers")
        reason = scan.add_response({}, browser_response(page([row])))
        self.assertEqual(scan.result("42", 1, reason)["profiles"]["1"], {
            "username": "member1", "name": "Member", "bio": "Line 1\nLine 2",
            "avatar": "https://media.tiktokcdn.com/member.jpg", "has_avatar": True,
            "has_bio": True, "is_private": False, "verified": False, "followers": 10023,
            "following": 0, "posts": 3, "detail_source": "list"})

    def test_mixed_member_page_preserves_valid_rows_without_certifying_completion(self):
        scan = RelationshipScan("followers")
        first = browser_response(page([
            member(1), {"user": {"id": "99", "nickname": "Unavailable"}}, member(2),
        ], True, "20"))
        self.assertIsNone(scan.add_response({}, first))
        reason = scan.add_response({"minCursor": ["20"]}, browser_response(page([member(3)])))
        result = scan.result("42", 4, reason)
        self.assertEqual(result["rows"], {"1": "member1", "2": "member2", "3": "member3"})
        self.assertEqual(result["scanStatus"], "partial")
        self.assertEqual(result["diagnostics"]["rejectedRows"], 1)

    def test_unknown_platform_status_remains_partial_and_keeps_only_the_code(self):
        scan = RelationshipScan("following")
        reason = scan.add_response({}, browser_response({"statusCode": 999, "statusMsg": "Unavailable"}))
        result = scan.result("42", 3, reason)
        self.assertEqual(result["scanStatus"], "partial")
        self.assertEqual(result["diagnostics"]["platformStatusCode"], 999)
        self.assertNotIn("Unavailable", json.dumps(result))

    def test_differentiates_privacy_login_and_an_unknown_error(self):
        text = "This user's following list is private."
        following, followers = RelationshipScan("following"), RelationshipScan("followers")
        self.assertEqual(following.dialog_reason(text), "privacy_restricted")
        self.assertIsNone(followers.dialog_reason(text))
        self.assertIsNone(following.dialog_reason("This account is private"))
        self.assertEqual(following.dialog_reason("Log in to TikTok"), "login_required")
        self.assertEqual(following.dialog_reason("Verify to continue"), "captcha_required")
        reason = following.add_response({}, browser_response({"statusCode": 999, "statusMsg": text}))
        self.assertEqual(following.result("42", 10, reason)["scanStatus"], "privacy_restricted")
        reason = followers.add_response({}, browser_response({"statusCode": 999}))
        self.assertEqual(followers.result("42", 10, reason)["scanStatus"], "partial")
        reason = followers.add_response({}, browser_response({"statusCode": 10102}))
        self.assertEqual(reason, "login_required")

    def test_stalled_cursor_and_positive_count_with_empty_result_stay_partial(self):
        scan = RelationshipScan("followers")
        self.assertIsNone(scan.add_response({}, browser_response(page([member(1)], True, "20"))))
        reason = scan.add_response({"minCursor": ["20"]}, browser_response(page([member(2)], True, "20")))
        result = scan.result("42", 3, reason)
        self.assertEqual((result["scanStatus"], result["diagnostics"]["reason"]), ("partial", "cursor_stalled"))
        empty = RelationshipScan("followers")
        reason = empty.add_response({}, browser_response(page([])))
        self.assertEqual(empty.result("42", 1, reason)["scanStatus"], "partial")
        self.assertEqual(empty.result("42", 0, reason)["scanStatus"], "exhausted")

    def test_known_cap_requires_explicit_terminal_response(self):
        scan = RelationshipScan("followers")
        with patch("tiktok.catalog_relationships.PLATFORM_CAP", 2):
            reason = scan.add_response({}, browser_response(page([member(1), member(2)])))
            self.assertEqual(scan.result("42", 10, reason)["scanStatus"], "capped")
            self.assertEqual(scan.result("42", 2, reason)["scanStatus"], "exhausted")
            self.assertEqual(scan.result("42", 10, "page_budget")["scanStatus"], "partial")

    def test_privacy_retry_is_durable_and_does_not_delay_followers(self):
        def fetch(kind):
            scan = RelationshipScan(kind)
            if kind == "following":
                return scan.result("42", 4, "privacy_restricted")
            reason = scan.add_response({}, browser_response(page([member(1, nickname="Monitored", verified=False)])))
            return scan.result("42", 1, reason)

        with tempfile.TemporaryDirectory() as root:
            scheduler = TikTokRelationships()
            log = Mock()
            fetcher = Mock(side_effect=lambda _name, kind: fetch(kind))
            scheduler.tick(["alice"], fetcher, root, 100, log)
            scheduler.tick(["alice"], fetcher, root, 100, log)
            path = (Path(root) / "relationships/tiktok.sqlite3").as_uri()
            with closing(sqlite3.connect(path + "?mode=ro", uri=True)) as db:
                self.assertEqual(db.execute("SELECT kind, completeness FROM snapshots ORDER BY id").fetchall(),
                                 [("followers", "exact"), ("following", "privacy_restricted")])
                self.assertEqual(db.execute("SELECT count(*) FROM snapshot_diagnostics").fetchone(), (2,))
                profile = json.loads(db.execute("SELECT data FROM member_profiles WHERE account_id='1'").fetchone()[0])
                self.assertEqual((profile["name"], profile["verified"]), ("Monitored", False))
            self.assertEqual(scheduler.streams["alice", "following"][0], 100 + PRIVACY_RECHECK)
            restarted = TikTokRelationships()
            fetcher.reset_mock()
            restarted.tick(["alice"], fetcher, root, 200, log)
            restarted.tick(["alice"], fetcher, root, 200 + DAY, log)
            self.assertEqual([call.args for call in fetcher.call_args_list], [("alice", "followers")])

    def test_save_failure_retries_same_observation(self):
        with tempfile.TemporaryDirectory() as root:
            scheduler = TikTokRelationships()
            scan = RelationshipScan("followers")
            result = scan.result("42", 0, "end_of_list")
            other = RelationshipScan("following").result("42", 0, "end_of_list")
            fetcher = Mock(side_effect=[result, other])
            with patch("tiktok.catalog_relationships.save", side_effect=[sqlite3.OperationalError(), True, True]) as save:
                scheduler.tick(["alice"], fetcher, root, 100, Mock())
                scheduler.tick(["alice"], fetcher, root, 160, Mock())
                # Following was the next previously due direction.
                scheduler.tick(["alice"], fetcher, root, 160, Mock())
                self.assertEqual([call.kwargs["observation_id"] for call in save.call_args_list],
                                 [result["observationId"], other["observationId"], result["observationId"]])
            self.assertEqual([call.args for call in fetcher.call_args_list],
                             [("alice", "followers"), ("alice", "following")])


    def test_empty_response_retries_later_without_allowing_a_complete_snapshot(self):
        scan = RelationshipScan("followers")
        reason = scan.add_response({}, SimpleNamespace(status=200, headers={}, body=lambda: b""))
        result = scan.result("42", 1, reason)
        self.assertEqual(result["diagnostics"]["responseBytes"], 0)
        self.assertEqual(result["scanStatus"], "partial")
        scheduler = TikTokRelationships()
        fetch = Mock(return_value=result)
        with tempfile.TemporaryDirectory() as root:
            scheduler.tick(["alice"], fetch, root, 100, Mock())
            self.assertEqual(scheduler.streams[("alice", "followers")][0], 400)
            scheduler.tick(["alice"], fetch, root, 101, Mock())
            scheduler.tick(["alice"], fetch, root, 399, Mock())
            self.assertEqual(fetch.call_count, 2)

    def test_status_10222_is_classified_as_privacy_restricted_without_dialog_text(self):
        scan = RelationshipScan("following")
        reason = scan.add_response({}, browser_response({"statusCode": 10222, "statusMsg": ""}, scene="21"))
        result = scan.result("42", 82, reason)
        self.assertEqual(reason, "privacy_restricted")
        self.assertEqual(result["scanStatus"], "privacy_restricted")
        self.assertEqual(result["diagnostics"]["platformStatusCode"], 10222)

    def test_duplicate_requested_cursor_and_null_max_cursor_continue_pagination(self):
        first_data = {"statusCode": 0, "userList": [member(1)], "hasMore": True, "minCursor": 20, "maxCursor": None}
        second_data = {"statusCode": 0, "userList": [member(2)], "hasMore": True, "minCursor": 40, "maxCursor": None}
        third_data = {"statusCode": 0, "userList": [member(3)], "hasMore": False, "minCursor": 0, "maxCursor": None}
        scan = RelationshipScan("followers")
        self.assertIsNone(scan.add_response({"minCursor": ["0"], "maxCursor": ["0"]}, browser_response(first_data)))
        self.assertIsNone(scan.add_response({"minCursor": ["20"], "maxCursor": ["0"]}, browser_response(second_data, cursor="20")))
        # Duplicate in-flight response for the same cursor must be ignored idempotently.
        self.assertEqual(
            scan.add_response({"minCursor": ["20"], "maxCursor": ["0"]}, browser_response(second_data, cursor="20")),
            "duplicate_request",
        )
        reason = scan.add_response({"minCursor": ["40"], "maxCursor": ["0"]}, browser_response(third_data, cursor="40"))
        result = scan.result("42", 3, reason)
        self.assertEqual(reason, "end_of_list")
        self.assertEqual(result["scanStatus"], "exhausted")
        self.assertEqual(result["rows"], {"1": "member1", "2": "member2", "3": "member3"})
        self.assertEqual(result["diagnostics"]["pages"], 3)
        self.assertEqual(result["diagnostics"]["rawRows"], 3)

    def test_relationship_assets_guard_and_nested_dialogs_and_wheel_scroll(self):
        transport = BrowserTransport.__new__(BrowserTransport)
        for rtype, allowed in (("image", False), ("font", False), ("media", False)):
            route = Mock(request=SimpleNamespace(url="https://www.tiktok.com/x", method="GET", resource_type=rtype))
            transport.guard(route)
            self.assertEqual(route.continue_.called, allowed)
        transport.allow_relationship_assets = True
        for rtype, allowed in (("image", True), ("font", True), ("media", False)):
            route = Mock(request=SimpleNamespace(url="https://www.tiktok.com/x", method="GET", resource_type=rtype))
            transport.guard(route)
            self.assertEqual(route.continue_.called, allowed)
        # Nested dialogs (count == 2) still resolve dialog_reason via dialog.first and trigger mouse wheel on scroll.
        refused = browser_response({"statusCode": 999}, scene="21")
        dialog, count = Mock(), Mock()
        dialog.count.side_effect = [0, 2, 2]
        dialog.first.inner_text.return_value = "This account's following list is private"
        transport.page = Mock()
        transport.page.locator.side_effect = [dialog, count]
        count.first.click.side_effect = lambda **_: transport.page.on.call_args.args[1](
            SimpleNamespace(url=refused.url, response=lambda: refused))
        playwright = ModuleType("playwright")
        playwright.sync_api = ModuleType("playwright.sync_api")
        playwright.sync_api.TimeoutError = TimeoutError
        with patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": playwright.sync_api}):
            self.assertEqual(transport.relationship_dialog_scan("following", "fixture", RelationshipScan("following")),
                             "privacy_restricted")

    def test_preload_apis_allowed_only_for_relationship_warmup_and_unavailable_tombstones_tracked(self):
        browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
        browser.allow_post_list = False
        browser.post_list_token = None
        browser.allow_relationship_assets = False
        for path in ("/api/post/item_list/", "/api/user/list/"):
            route = Mock(request=SimpleNamespace(url="https://www.tiktok.com" + path, method="GET", resource_type="fetch"))
            browser.guard(route)
            self.assertFalse(route.continue_.called)
        browser.allow_relationship_assets = True
        for path, method, expected in (
            ("/api/post/item_list/", "GET", True),
            ("/api/post/item_list/", "POST", False),
            ("/api/user/list/", "GET", True),
            ("/api/user/list/", "POST", False),
        ):
            route = Mock(request=SimpleNamespace(url="https://www.tiktok.com" + path, method=method, resource_type="fetch"))
            browser.guard(route)
            self.assertEqual(route.continue_.called, expected)
        # Once inside relationship_scope, mismatched /api/user/list/ requests are still blocked.
        browser.relationship_scope = ("fixture", "followers")
        wrong_scene = browser_response({}, scene="21", sec_uid="fixture").request
        wrong_scene.resource_type = "fetch"
        route = Mock(request=wrong_scene)
        browser.guard(route)
        self.assertFalse(route.continue_.called)
        # Unavailable placeholder (id="0", uniqueId="") is recorded without poisoning completion as invalid_member.
        scan = RelationshipScan("followers")
        tombstone = {"user": {"id": "0", "uniqueId": "", "nickname": ""}}
        reason = scan.add_response({}, browser_response(page([member(1), tombstone, member(2)])))
        result = scan.result("42", 3, reason)
        self.assertEqual(result["scanStatus"], "exhausted")
        self.assertEqual(result["rows"], {"1": "member1", "2": "member2"})
        self.assertEqual(result["diagnostics"]["unavailableRows"], 1)
        self.assertNotIn("rejectedRows", result["diagnostics"])

    def test_session_provider_parks_before_relationship_scan_and_restores_guard(self):
        from catalog_worker import SessionProvider

        browser = Mock()
        browser.select_anonymous.return_value = False
        session = SessionProvider()
        session.browser = browser
        session.name = "alice"
        session.opened_at = 10**12
        calls = []
        browser.park.side_effect = lambda: calls.append("park")
        browser.navigate.side_effect = lambda name: calls.append(("navigate", name))

        def fake_fetch(_req, transport):
            calls.append(("fetch", transport.allow_relationship_assets))
            return {"diagnostics": {"reason": "end_of_list"}}

        with patch("catalog_worker.cookies", return_value={"sessionid": "private"}), patch(
            "catalog_provider.fetch_page", side_effect=fake_fetch
        ):
            session._query("alice", "followers")
        self.assertEqual(calls, ["park", ("navigate", "alice"), ("fetch", True), "park"])
        self.assertFalse(browser.allow_relationship_assets)
        self.assertIsNone(session.name)

    def test_global_cooldown_and_tiktok_near_complete_ratio_for_exhausted_list(self):
        def exhausted_scan():
            scan = RelationshipScan("followers")
            items = [member(i) for i in range(1, 98)] + [{"user": {"id": "0", "uniqueId": ""}}]
            reason = scan.add_response({}, browser_response(page(items)))
            return scan.result("42", 100, reason)

        empty_scan = RelationshipScan("following")
        empty_reason = empty_scan.add_response({}, SimpleNamespace(status=200, headers={}, body=lambda: b""))
        empty_result = empty_scan.result("42", 10, empty_reason)

        with tempfile.TemporaryDirectory() as root:
            scheduler = TikTokRelationships(cooldown_seconds=180)
            log = Mock()
            fetcher = Mock(side_effect=[exhausted_scan(), empty_result, exhausted_scan()])
            # First scan is 1-page exhausted (97/100 = 97% >= 95% TikTok near_complete threshold).
            self.assertTrue(scheduler.tick(["alice"], fetcher, root, 1000, log))
            path = (Path(root) / "relationships/tiktok.sqlite3").as_uri()
            with closing(sqlite3.connect(path + "?mode=ro", uri=True)) as db:
                self.assertEqual(
                    db.execute("SELECT complete, completeness FROM snapshots ORDER BY id").fetchall(),
                    [(1, "near_complete")],
                )
            # Short 30s breather after single-page exhausted scan.
            self.assertFalse(scheduler.tick(["alice"], fetcher, root, 1020, log))
            # Next direction hits empty_response -> triggers full 180s global cooldown across streams.
            self.assertTrue(scheduler.tick(["alice"], fetcher, root, 1030, log))
            self.assertFalse(scheduler.tick(["alice", "bob"], fetcher, root, 1200, log))
            self.assertTrue(scheduler.tick(["alice", "bob"], fetcher, root, 1210, log))
            self.assertEqual(fetcher.call_count, 3)

    def test_benign_preexisting_dialog_is_dismissed_while_captcha_dialog_aborts(self):
        playwright = ModuleType("playwright")
        playwright.sync_api = ModuleType("playwright.sync_api")
        playwright.sync_api.TimeoutError = TimeoutError

        # Benign preexisting modal -> dismissed via Escape, then scan proceeds normally.
        transport = BrowserTransport.__new__(BrowserTransport)
        transport.page = Mock()
        dialog, count = Mock(), Mock()
        dialog.count.side_effect = [1, 1, 0, 0]
        dialog.inner_text.return_value = "Keyboard shortcuts"
        transport.page.locator.side_effect = [dialog, count]
        initial = browser_response(page([member(1)]))
        count.first.click.side_effect = lambda **_: transport.page.on.call_args.args[1](
            SimpleNamespace(url=initial.url, response=lambda: initial)
        )
        scan = RelationshipScan("followers")
        with patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": playwright.sync_api}):
            self.assertEqual(transport.relationship_dialog_scan("followers", "fixture", scan), "end_of_list")
        self.assertEqual(scan.rows, {"1": "member1"})
        transport.page.keyboard.press.assert_called_once_with("Escape")

        # CAPTCHA modal -> returned immediately without dismissing or clicking.
        captcha_transport = BrowserTransport.__new__(BrowserTransport)
        captcha_transport.page = Mock()
        captcha_dialog = Mock()
        captcha_dialog.count.side_effect = [1, 1]
        captcha_dialog.inner_text.return_value = "Verify to continue"
        captcha_transport.page.locator.return_value = captcha_dialog
        with patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": playwright.sync_api}):
            self.assertEqual(
                captcha_transport.relationship_dialog_scan("followers", "fixture", RelationshipScan("followers")),
                "captcha_required",
            )
        captcha_transport.page.keyboard.press.assert_not_called()

    def test_timeout_after_matched_page_is_not_masked_by_earlier_unmatched_request(self):
        playwright = ModuleType("playwright")
        playwright.sync_api = ModuleType("playwright.sync_api")
        playwright.sync_api.TimeoutError = TimeoutError

        transport = BrowserTransport.__new__(BrowserTransport)
        transport.page = Mock()
        dialog, count = Mock(), Mock()
        dialog.count.return_value = 0
        dialog.evaluate_all.return_value = None
        transport.page.locator.side_effect = [dialog, count]
        unrelated = browser_response(page([member(9)]), scene="21")
        initial = browser_response(page([member(1)], True, "20"))

        def open_dialog(**_):
            observer = transport.page.on.call_args.args[1]
            observer(SimpleNamespace(url=unrelated.url, response=lambda: unrelated))
            observer(SimpleNamespace(url=initial.url, response=lambda: initial))

        count.first.click.side_effect = open_dialog
        scan = RelationshipScan("followers")
        # Advance monotonic clock past the 20s per-page deadline after page 1 succeeds.
        clock = iter([0, 0, 1, 1, 2, 2, 3, 25, 25, 25, 25, 25])
        with patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": playwright.sync_api}), patch(
            "tiktok.catalog_browser.time.monotonic", side_effect=lambda: next(clock, 25)
        ):
            reason = transport.relationship_dialog_scan("followers", "fixture", scan, timeout=100)
        self.assertEqual(reason, "timeout")
        self.assertEqual(scan.rows, {"1": "member1"})

    def test_legacy_backoff_restores_sixth_step_and_lowered_daily_cap(self):
        from tiktok.catalog_relationships import restore_stream_state, save

        wall = 2_000_000
        with tempfile.TemporaryDirectory() as root:
            for offset in (90_000, 85_000, 84_000, 83_000, 82_000, 81_000):
                with patch("tiktok.catalog_relationships.time.time", return_value=wall - offset):
                    save(root, "tiktok", "alice", "followers", "42", 1, {},
                         diagnostics={"reason": "timeout"}, scan_status="partial")
            key = ("alice", "followers")
            due, _, _ = restore_stream_state(root, {key}, 0, wall - 80_999)
            self.assertEqual(due[key], 43_199)
            with patch("tiktok.catalog_relationships.time.time", return_value=wall):
                save(root, "tiktok", "alice", "following", "42", 1, {},
                     diagnostics={"reason": "privacy_restricted"}, scan_status="privacy_restricted")
                scheduler = TikTokRelationships(max_daily_scans=2)
                fetcher = Mock(return_value=RelationshipScan("followers").result("42", 1, "timeout"))
                self.assertFalse(scheduler.tick(["alice"], fetcher, root, 0, Mock()))
            # Five snapshots are in the rolling window. The fourth must expire before a scan.
            with patch("tiktok.catalog_relationships.time.time", return_value=wall + 4_399):
                self.assertFalse(scheduler.tick(["alice"], fetcher, root, 4_399, Mock()))
            fetcher.assert_not_called()
            with patch("tiktok.catalog_relationships.time.time", return_value=wall + 4_400):
                self.assertTrue(scheduler.tick(["alice"], fetcher, root, 4_400, Mock()))
            self.assertEqual(fetcher.call_args.args, ("alice", "followers"))
            self.assertEqual(scheduler.streams[("alice", "followers")][0], 4_400 + 43_200)

    def test_sixth_retry_preserves_jitter_across_restart_and_empty_scans_never_remove(self):
        wall = 2_000_000
        completed = RelationshipScan("followers")
        completed.add_response({}, browser_response(page([member(1), member(2)])))
        private = RelationshipScan("following").result("42", 2, "privacy_restricted")
        with tempfile.TemporaryDirectory() as root:
            scheduler = TikTokRelationships(jitter_ratio=0.15)
            with patch("tiktok.catalog_relationships.random.uniform", return_value=0.1), \
                 patch("tiktok.catalog_relationships.time.time") as clock:
                def tick(now, result):
                    clock.return_value = wall + now
                    self.assertTrue(scheduler.tick(["alice"], Mock(return_value=result), root, now, Mock()))

                tick(0, completed.result("42", 2, "end_of_list"))
                tick(0, private)
                key = ("alice", "followers")
                for delay in (300, 900, 3600, 10800, 21600, 43200):
                    now = scheduler.streams[key][0]
                    tick(now, RelationshipScan("followers").result("42", 2, "empty_response"))
                    self.assertEqual(scheduler.streams[key][0], now + delay * 11 // 10)

                due = scheduler.streams[key][0]
                clock.return_value = wall + due - 1
                restarted = TikTokRelationships(jitter_ratio=0.15)
                fetcher = Mock()
                self.assertFalse(restarted.tick(["alice"], fetcher, root, 100, Mock()))
                self.assertEqual(restarted.streams[key][0], 101)
                self.assertEqual(restarted.transient_attempts[key], 6)
                fetcher.assert_not_called()

            path = (Path(root) / "relationships/tiktok.sqlite3").as_uri()
            with closing(sqlite3.connect(path + "?mode=ro", uri=True)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM changes").fetchone()[0], 0)

    def test_completed_cooldown_survives_restart_with_daily_cap_disabled(self):
        wall = 2_000_000
        complete = RelationshipScan("followers")
        complete.add_response({}, browser_response(page([member(1)])))
        private = RelationshipScan("following").result("42", 1, "privacy_restricted")
        with tempfile.TemporaryDirectory() as root:
            scheduler = TikTokRelationships(max_daily_scans=0)
            fetcher = Mock(side_effect=[complete.result("42", 1, "end_of_list"), private])
            with patch("tiktok.catalog_relationships.time.time", return_value=wall):
                self.assertTrue(scheduler.tick(["alice"], fetcher, root, 0, Mock()))
                self.assertTrue(scheduler.tick(["alice"], fetcher, root, 0, Mock()))

            restarted = TikTokRelationships(max_daily_scans=0)
            fetcher.reset_mock()
            with patch("tiktok.catalog_relationships.time.time", return_value=wall + 1):
                self.assertFalse(restarted.tick(["alice"], fetcher, root, 0, Mock()))
            fetcher.assert_not_called()
            self.assertEqual(restarted.streams[("alice", "followers")][0], DAY - 1)

    def test_failed_fetch_and_failed_archive_each_count_as_one_attempt_after_restart(self):
        wall = 2_000_000
        with tempfile.TemporaryDirectory() as root:
            scheduler = TikTokRelationships()
            fetcher = Mock(side_effect=[
                TimeoutError(), RelationshipScan("following").result("42", 1, "timeout"),
            ])
            with patch("tiktok.catalog_relationships.time.time", return_value=wall), \
                 patch("tiktok.catalog_relationships.save", side_effect=sqlite3.OperationalError):
                self.assertTrue(scheduler.tick(["alice"], fetcher, root, 0, Mock()))
                self.assertTrue(scheduler.tick(["alice"], fetcher, root, 0, Mock()))

            restarted = TikTokRelationships(max_daily_scans=1)
            fetcher.reset_mock()
            with patch("tiktok.catalog_relationships.time.time", return_value=wall + 600):
                self.assertFalse(restarted.tick(["alice"], fetcher, root, 0, Mock()))
            fetcher.assert_not_called()
            for key in (("alice", "followers"), ("alice", "following")):
                self.assertEqual(restarted.recent_scans[key], [-600])
                self.assertEqual(restarted.streams[key][0], DAY - 600)
            with patch("tiktok.catalog_relationships.time.time", return_value=wall + 1):
                uncapped = TikTokRelationships()
                self.assertFalse(uncapped.tick(["alice"], fetcher, root, 0, Mock()))
                self.assertEqual(uncapped.streams[("alice", "following")][0], 299)


if __name__ == "__main__":
    unittest.main()
