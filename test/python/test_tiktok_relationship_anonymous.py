from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[2]
for directory in (ROOT, ROOT / "tiktok", ROOT / "shared"):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from tiktok.catalog_relationship_client import (
    AnonymousRelationshipClient,
    HttpResponse,
    bootstrap_anonymous_session,
    check_allowed_request,
    parse_app_context,
)
from tiktok.catalog_relationships import (
    DAY,
    LARGE_PARTIAL_MIN_BACKOFF,
    PLATFORM_CAP,
    RelationshipScan,
    TikTokRelationships,
    response_cursors,
)
from tiktok import catalog_tiktok_signer as signer


def _member(uid, **extra):
    return {
        "user": {
            "id": str(uid),
            "uniqueId": f"member{uid}",
            "nickname": f"Member {uid}",
            "signature": f"Bio {uid}",
            "verified": False,
            "privateAccount": False,
            "avatarMedium": f"https://media.tiktokcdn.com/avatar/{uid}.jpg",
            **extra,
        },
        "statsV2": {"followerCount": "10", "followingCount": "5", "videoCount": "2"},
    }


def _rehydration_html(wid="7300000000000000001", region="US", csrf="csrf_token_1"):
    payload = {
        "__DEFAULT_SCOPE__": {
            "webapp.app-context": {
                "wid": wid,
                "region": region,
                "csrfToken": csrf,
                "abTestVersion": {"versionName": "70508271"},
            }
        }
    }
    return (
        '<html><head><script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
        + json.dumps(payload)
        + "</script></head><body></body></html>"
    )


def _user_detail_json(username="alice", uid="42", sec_uid="MS4wLjAB_alice", followers=100, following=20):
    return json.dumps({
        "statusCode": 0,
        "userInfo": {
            "user": {"id": uid, "uniqueId": username, "secUid": sec_uid},
            "statsV2": {
                "followerCount": str(followers),
                "followingCount": str(following),
                "videoCount": "12",
            },
        },
    }).encode("utf-8")


def _list_json(items, *, has_more=False, min_cursor="0", max_cursor="0", status_code=0):
    return json.dumps({
        "statusCode": status_code,
        "userList": items,
        "hasMore": has_more,
        "minCursor": min_cursor,
        "maxCursor": max_cursor,
    }).encode("utf-8")


class ScriptedTransport:
    """In-memory transport enforcing check_allowed_request and serving scripted responses."""

    def __init__(self, handler, *, session_index, recorded):
        self.handler = handler
        self.session_index = session_index
        self.recorded = recorded
        self.closed = False

    def request(self, method, url, *, headers=None, body=None, timeout=25):
        check_allowed_request(method, url)
        self.recorded.append((self.session_index, method, url, dict(headers or {})))
        return self.handler(self.session_index, method, url, headers or {}, body)

    def close(self):
        self.closed = True


class TikTokSignerTest(unittest.TestCase):
    def test_signer_matches_reference_golden_vector(self):
        pairs = [
            ("aid", "1988"),
            ("secUid", "MS4wLjAB_test"),
            ("count", "20"),
            ("minCursor", "0"),
            ("maxCursor", "0"),
            ("scene", "67"),
            ("ua_space", 'a b"<`#中'),
        ]
        ua = (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
        key1 = list(range(1, 13))
        key2 = [101 * i for i in range(1, 13)]
        expected_dyn = (
            "MKeqYIuKIhOqLkYRiSvtpA6yV/AK63X-p2GwW71KTAF-RgSllWhYhMDF9DlHbavg2jRl62UlCKI/"
            "ROZ2BX3J6nyU-VNYdqP3nSApVwJrExS1VUzG4Pe02Y9XjmbTR0HiFCpQJrbPrfkR/ZN7/vgcA4OMMv/"
            "fsymv8Mv0uuuuuIuuuueuuuubuuuu0ZuuuuAuuuuUuuuu9uuuuuWuuuuDuuuu9kuuuukuuu9k2/"
            "A0Y6w9Po8A71s5Pim9YS3sGEyuILC/l7saMKlzUiAY-omahDfAxXPhyeM3I0Ts9hrn24DpVNUGoiOr4R"
            "d1X49c7hQspFRoF5jOv0Ix846b6qz1Ff7Z0IIQClfvJE19w9ibu1drEK4zKXK8oLmTNMbl/xYZug8FWwWiVB-f"
        )
        expected_gn = (
            "MCZ670N9sWDdTf/EPlqiYs-rAHCMK6YQDxiF-r-evwJasswXFBqkhQcyBPwFFf6V8EVzZQsHyxUZBOlUoaqH"
            "d1TL1SFJXAGfwP7OC65Yd-6ZJrbp0jqtXGUTB3Cs6iFh2lI-d10YekzuCpnZ/Hgi3deMkQzUjkYL6Uj86BzY"
            "kw0ZcAkPR51ZSgjYdFYJPV-pUvcSuUzm5QnzZpHY23zuuutDuuuuEkbuugZ0uutxuZuusIvuuee9uuuGukuu"
            "lZeuu-vtuu0s0uuuyuZuuUPJRBc-axcSk/yBWItXoWO3EOg3wWYk4zsAOXDD-8HUBjrpl-G="
        )
        self.assertEqual(
            signer.encode_query(pairs),
            "aid=1988&secUid=MS4wLjAB_test&count=20&minCursor=0&maxCursor=0&scene=67&ua_space=a%20b%22%3C%60%23%E4%B8%AD",
        )
        result = signer.sign_request(
            pairs,
            user_agent=ua,
            ms_token="tok_test",
            timestamp=1700000000,
            nonce=123456789,
            nonce2=987654321,
            sequence=1,
            dynosaur_key=key1,
            gnarly_key=key2,
        )
        self.assertEqual(result["parameters"]["X-Dynosaur"], expected_dyn)
        self.assertEqual(result["parameters"]["X-Bogus"], "1")
        self.assertEqual(result["parameters"]["X-Gnarly"], expected_gn)
        self.assertIn("&X-Bogus=1&X-Gnarly=", result["query"])


class AnonymousRelationshipClientTest(unittest.TestCase):
    def _make_factory(self, list_handler, *, detail_followers=100, detail_following=20):
        created = []
        recorded = []

        def handler(session_idx, method, url, headers, _body):
            parsed = urlparse(url)
            path = parsed.path
            if path == "/ttwid/union/register/":
                return HttpResponse(200, {}, b"{}", [("ttwid", f"ttwid_{session_idx}")])
            if path == "/explore":
                return HttpResponse(
                    200,
                    {"content-type": "text/html"},
                    _rehydration_html(wid=f"730000000000000000{session_idx}").encode("utf-8"),
                    [("ttwid", f"ttwid_{session_idx}")],
                )
            if path == "/api/recommend/item_list/":
                return HttpResponse(200, {"content-type": "application/json"}, b"{}", [("msToken", f"ms_{session_idx}")])
            if path == "/api/user/detail/":
                return HttpResponse(
                    200,
                    {"content-type": "application/json"},
                    _user_detail_json(followers=detail_followers, following=detail_following),
                )
            if path == "/api/user/list/":
                qs = parse_qs(parsed.query)
                return list_handler(session_idx, qs, headers)
            raise AssertionError(f"Unexpected path: {path}")

        def factory():
            inst = ScriptedTransport(handler, session_index=len(created) + 1, recorded=recorded)
            created.append(inst)
            return inst

        return factory, created, recorded

    def test_read_guard_rejects_writes_and_non_allowlisted_endpoints(self):
        for method, url in (
            ("GET", "https://www.tiktok.com/api/user/list/?scene=67"),
            ("GET", "https://www.tiktok.com/api/user/detail/?uniqueId=alice"),
            ("GET", "https://www.tiktok.com/explore"),
            ("POST", "https://www.tiktok.com/ttwid/union/register/"),
        ):
            check_allowed_request(method, url)

        for method, url in (
            ("POST", "https://www.tiktok.com/api/user/list/"),
            ("POST", "https://www.tiktok.com/api/commit/follow/user/"),
            ("GET", "https://www.tiktok.com/api/story/view/"),
            ("GET", "https://www.tiktok.com/api/message/mark_read"),
            ("GET", "http://www.tiktok.com/api/user/list/"),
            ("GET", "https://evil.example/api/user/list/"),
            ("GET", "https://www.tiktok.com:8443/api/user/list/"),
        ):
            with self.assertRaisesRegex(RuntimeError, "TIKTOK_READ_GUARD_REJECTED"):
                check_allowed_request(method, url)

    def test_bootstrap_fails_closed_without_ttwid_and_never_sends_login_cookies(self):
        self.assertIsNotNone(parse_app_context(_rehydration_html()))

        def no_ttwid_factory():
            return ScriptedTransport(
                lambda *_args: HttpResponse(200, {"content-type": "text/html"}, b"<html></html>"),
                session_index=1,
                recorded=[],
            )

        with self.assertRaisesRegex(RuntimeError, "TIKTOK_ANON_SESSION_BOOTSTRAP_FAILED"):
            bootstrap_anonymous_session(no_ttwid_factory)

    def test_multi_session_resume_resets_empty_streak_on_progress(self):
        calls = []

        def list_handler(session_idx, qs, headers):
            cursor = qs["minCursor"][0]
            calls.append((session_idx, cursor, qs["count"][0]))
            self.assertNotIn("sessionid", headers.get("Cookie", ""))
            self.assertIn("X-Dynosaur", qs)
            self.assertIn("X-Gnarly", qs)
            self.assertEqual(qs.get("X-Bogus"), ["1"])
            if cursor == "0":
                return HttpResponse(200, {"content-type": "application/json"}, _list_json([_member(1), _member(2)], has_more=True, min_cursor="100"))
            if cursor == "100" and session_idx == 1:
                return HttpResponse(200, {"content-length": "0"}, b"")
            if cursor == "100" and session_idx == 2:
                return HttpResponse(200, {"content-type": "application/json"}, _list_json([_member(2), _member(3)], has_more=True, min_cursor="200"))
            if cursor == "200" and session_idx == 2:
                return HttpResponse(200, {"content-type": "application/json"}, b'{"statusCode":0,"log_pb":{}}')
            if cursor == "200" and session_idx == 3:
                return HttpResponse(200, {"content-type": "application/json"}, _list_json([_member(4)], has_more=False, min_cursor="0", max_cursor="-1"))
            raise AssertionError(f"Unexpected cursor={cursor} session={session_idx}")

        factory, created, _recorded = self._make_factory(list_handler, detail_followers=4)
        client = AnonymousRelationshipClient(
            transport_factory=factory,
            page_size=50,  # Must be clamped to 30 to avoid upstream 100002.
            page_delay=0.0,
            rotate_delay=0.0,
            jitter_fn=lambda: 0.0,
        )
        result = client.fetch("alice", "followers")

        self.assertEqual(client.page_size, 30)
        self.assertEqual(result["scanStatus"], "exhausted")
        self.assertEqual(result["rows"], {"1": "member1", "2": "member2", "3": "member3", "4": "member4"})
        self.assertEqual(result["profiles"]["1"]["followers"], 10)
        self.assertEqual(result["diagnostics"]["reason"], "end_of_list")
        self.assertEqual(result["diagnostics"]["mode"], "anonymous")
        self.assertEqual(result["diagnostics"]["pageSize"], 30)
        self.assertEqual(result["diagnostics"]["sessionsUsed"], 3)
        self.assertEqual(result["diagnostics"]["sessionRotations"], 2)
        self.assertEqual(result["diagnostics"]["emptyRecoveries"], 2)
        self.assertEqual(result["diagnostics"]["duplicates"], 1)
        self.assertTrue(all(t.closed for t in created))
        self.assertEqual(calls, [(1, "0", "30"), (1, "100", "30"), (2, "100", "30"), (2, "200", "30"), (3, "200", "30")])

    def test_consecutive_empty_on_same_cursor_stops_and_preserves_partial_rows(self):
        def list_handler(_session_idx, qs, _headers):
            if qs["minCursor"][0] == "0":
                return HttpResponse(200, {"content-type": "application/json"}, _list_json([_member(1)], has_more=True, min_cursor="50"))
            return HttpResponse(200, {"content-length": "0"}, b"")

        factory, created, _ = self._make_factory(list_handler, detail_followers=10)
        client = AnonymousRelationshipClient(
            transport_factory=factory, page_delay=0.0, rotate_delay=0.0, jitter_fn=lambda: 0.0
        )
        result = client.fetch("alice", "followers")
        self.assertEqual(result["scanStatus"], "partial")
        self.assertEqual(result["diagnostics"]["reason"], "empty_response")
        self.assertEqual(result["rows"], {"1": "member1"})
        self.assertEqual(result["diagnostics"]["sessionsUsed"], 2)
        self.assertEqual(result["diagnostics"]["sessionRotations"], 1)
        self.assertEqual(result["diagnostics"]["emptyRecoveries"], 0)
        self.assertTrue(all(t.closed for t in created))

    def test_real_upstream_429_stops_immediately_without_session_rotation(self):
        def list_handler(_session_idx, qs, _headers):
            if qs["minCursor"][0] == "0":
                return HttpResponse(200, {"content-type": "application/json"}, _list_json([_member(1)], has_more=True, min_cursor="50"))
            return HttpResponse(429, {"retry-after": "120"}, b"rate limited")

        factory, created, _ = self._make_factory(list_handler, detail_followers=10)
        client = AnonymousRelationshipClient(
            transport_factory=factory, page_delay=0.0, rotate_delay=0.0, jitter_fn=lambda: 0.0
        )
        result = client.fetch("alice", "followers")
        self.assertEqual(result["scanStatus"], "partial")
        self.assertEqual(result["diagnostics"]["reason"], "rate_limited")
        self.assertEqual(result["retryAfter"], 120)
        self.assertEqual(result["rows"], {"1": "member1"})
        self.assertEqual(result["diagnostics"]["sessionsUsed"], 1)
        self.assertEqual(result["diagnostics"]["sessionRotations"], 0)
        self.assertTrue(all(t.closed for t in created))

    def test_privacy_10222_and_app_status_10101_and_waf_challenge(self):
        # 10222 -> privacy_restricted
        factory_priv, _, _ = self._make_factory(
            lambda *_: HttpResponse(200, {"content-type": "application/json"}, _list_json([], status_code=10222)),
            detail_following=50,
        )
        res_priv = AnonymousRelationshipClient(
            transport_factory=factory_priv, page_delay=0.0, rotate_delay=0.0, jitter_fn=lambda: 0.0
        ).fetch("alice", "following")
        self.assertEqual(res_priv["scanStatus"], "privacy_restricted")
        self.assertEqual(res_priv["diagnostics"]["platformStatusCode"], 10222)

        # 10101 on page 2 -> partial with preserved page 1 rows
        def status_10101(_s, qs, _h):
            if qs["minCursor"][0] == "0":
                return HttpResponse(200, {"content-type": "application/json"}, _list_json([_member(1)], has_more=True, min_cursor="50"))
            return HttpResponse(200, {"content-type": "application/json"}, _list_json([], status_code=10101))

        factory_10101, _, _ = self._make_factory(status_10101, detail_followers=100)
        res_10101 = AnonymousRelationshipClient(
            transport_factory=factory_10101, page_delay=0.0, rotate_delay=0.0, jitter_fn=lambda: 0.0
        ).fetch("alice", "followers")
        self.assertEqual(res_10101["scanStatus"], "partial")
        self.assertEqual(res_10101["diagnostics"]["reason"], "response_rejected")
        self.assertEqual(res_10101["diagnostics"]["platformStatusCode"], 10101)
        self.assertEqual(res_10101["rows"], {"1": "member1"})

        # WAF HTML challenge -> waf_challenge (partial)
        factory_waf, _, _ = self._make_factory(
            lambda *_: HttpResponse(200, {"content-type": "text/html"}, b"<html>_wafchallengeid Please wait</html>"),
            detail_followers=10,
        )
        res_waf = AnonymousRelationshipClient(
            transport_factory=factory_waf, page_delay=0.0, rotate_delay=0.0, jitter_fn=lambda: 0.0
        ).fetch("alice", "followers")
        self.assertEqual(res_waf["scanStatus"], "partial")
        self.assertEqual(res_waf["diagnostics"]["reason"], "waf_challenge")

    def test_negative_max_cursor_and_10k_cap_and_sub_95_coverage_stays_partial(self):
        self.assertEqual(response_cursors({"minCursor": 200, "maxCursor": -1}), ("200", "0"))
        self.assertEqual(PLATFORM_CAP, 10000)

        # Sample B-like ratio (946 / 1000 = 94.6% < 95%, shortage 54 > tolerance 10) -> archived as partial.
        def list_handler(_s, _qs, _h):
            return HttpResponse(200, {"content-type": "application/json"}, _list_json([_member(i) for i in range(1, 947)], has_more=False))

        factory, _, _ = self._make_factory(list_handler, detail_followers=1000)
        client = AnonymousRelationshipClient(
            transport_factory=factory, page_delay=0.0, rotate_delay=0.0, jitter_fn=lambda: 0.0
        )
        result = client.fetch("alice", "followers")
        self.assertEqual(result["scanStatus"], "exhausted")
        with tempfile.TemporaryDirectory() as root:
            scheduler = TikTokRelationships()
            scheduler.tick(["alice"], lambda *_: result, root, 1000, Mock())
            path = (Path(root) / "relationships/tiktok.sqlite3").as_uri()
            with closing(sqlite3.connect(path + "?mode=ro", uri=True)) as db:
                self.assertEqual(
                    db.execute("SELECT complete, completeness FROM snapshots").fetchall(),
                    [(0, "partial")],
                )
                self.assertEqual(db.execute("SELECT count(*) FROM changes").fetchone(), (0,))
                self.assertEqual(db.execute("SELECT count(*) FROM member_profiles").fetchone(), (946,))

    def test_background_scheduler_is_non_blocking_and_restores_slot_on_stopping(self):
        started = threading.Event()
        release = threading.Event()

        def slow_fetch(_name, kind):
            started.set()
            release.wait(timeout=5)
            scan = RelationshipScan(kind)
            scan.pages = 60  # Large partial scan -> must back off >= LARGE_PARTIAL_MIN_BACKOFF.
            return scan.result("42", 500, "empty_response")

        with tempfile.TemporaryDirectory() as root:
            scheduler = TikTokRelationships(background=True)
            log = Mock()
            try:
                # Tick 1: dispatches background job immediately without blocking.
                self.assertTrue(scheduler.tick(["alice"], slow_fetch, root, 1000, log))
                self.assertTrue(started.wait(timeout=2))
                # Tick 2 while inflight: returns False immediately.
                self.assertFalse(scheduler.tick(["alice"], slow_fetch, root, 1001, log))
                release.set()
                # Wait briefly for worker thread to finish, then harvest on main thread.
                scheduler._inflight[1].result(timeout=5)
                self.assertTrue(scheduler.tick(["alice"], slow_fetch, root, 1005, log))
                self.assertEqual(scheduler.streams[("alice", "followers")][0], 1005 + LARGE_PARTIAL_MIN_BACKOFF)
            finally:
                scheduler.close()

        # Stopping during inflight restores the reserved schedule slot instead of locking for 24h.
        with tempfile.TemporaryDirectory() as root:
            scheduler = TikTokRelationships(background=True)
            stop_gate = threading.Event()

            def stopping_fetch(_name, _kind):
                stop_gate.wait(timeout=5)
                raise RuntimeError("TIKTOK_STOPPING")

            scheduler.tick(["alice"], stopping_fetch, root, 2000, Mock())
            stop_gate.set()
            scheduler.close(root=root, now=2005, log=Mock())
            path = (Path(root) / "relationships/tiktok.sqlite3").as_uri()
            with closing(sqlite3.connect(path + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT next_due_at, recent FROM tiktok_scan_schedule WHERE username='alice'").fetchone()
                self.assertEqual(json.loads(row[1]), [])

    def test_duplicate_request_breaks_loop_without_infinite_pagination(self):
        calls = []

        def list_handler(_s, qs, _h):
            cursor = (qs["minCursor"][0], qs["maxCursor"][0])
            calls.append(cursor)
            if len(calls) == 1:
                return HttpResponse(
                    200,
                    {"content-type": "application/json"},
                    _list_json([_member(1)], has_more=True, min_cursor="50", max_cursor="10"),
                )
            # Same minCursor with different maxCursor bypasses seen_cursors,
            # causing the client to re-request ("50", "0") -> duplicate_request.
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                _list_json([_member(2)], has_more=True, min_cursor="50", max_cursor="20"),
            )

        factory, _, _ = self._make_factory(list_handler, detail_followers=100)
        client = AnonymousRelationshipClient(
            transport_factory=factory,
            page_delay=0.0,
            rotate_delay=0.0,
            jitter_fn=lambda: 0.0,
            max_pages=20,
        )
        result = client.fetch("alice", "followers")
        self.assertEqual(calls, [("0", "0"), ("50", "0"), ("50", "0")])
        self.assertEqual(result["scanStatus"], "partial")
        self.assertEqual(result["diagnostics"]["reason"], "duplicate_request")
        self.assertEqual(result["rows"], {"1": "member1", "2": "member2"})


if __name__ == "__main__":
    unittest.main()
