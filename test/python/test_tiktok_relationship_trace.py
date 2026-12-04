import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
for directory in (ROOT, ROOT / "tiktok"):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from tiktok.catalog_browser import BrowserTransport
from tiktok.catalog_regular_browser import RegularBrowserTransport
from tiktok.catalog_relationship_trace import (
    MAX_SUMMARY_BYTES,
    RelationshipTrace,
    normalize_host,
    normalize_path,
)
from tiktok.catalog_relationships import fetch_relationship_scan
from catalog_worker import SessionProvider


def make_response(url, *, status=200, headers=None, req_headers=None):
    request = SimpleNamespace(
        url=url,
        method="GET",
        headers=req_headers or {},
    )
    return SimpleNamespace(
        url=url,
        status=status,
        headers=headers or {},
        request=request,
        body=lambda: b"",
    )


class TikTokRelationshipTraceTest(unittest.TestCase):
    def test_host_and_path_normalization_strips_queries_and_identifiers(self):
        self.assertEqual(normalize_host("WWW.TIKTOK.COM"), "www.tiktok.com")
        self.assertEqual(normalize_host("sf16-website-login.neutral.ttwstatic.com"), "sf16-website-login.neutral.ttwstatic.com")
        self.assertEqual(normalize_host("analytics.evil-tracker.example"), "other")

        self.assertEqual(
            normalize_path("/@alice/video/7234567890123?secUid=SECRET&msToken=ABC"),
            "/@{user}/video/{n}",
        )
        long_token = "MS4wLjABAAAA" + "A" * 24
        self.assertEqual(normalize_path(f"/api/user/list/{long_token}/extra/fifth"), "/api/user/list/{x}")

    def test_guard_records_blocked_and_allowed_only_when_trace_present(self):
        transport = BrowserTransport.__new__(BrowserTransport)
        plain_route = Mock(
            request=SimpleNamespace(
                url="https://www.tiktok.com/api/commit/follow/user/",
                method="POST",
                resource_type="fetch",
            )
        )
        transport.guard(plain_route)
        plain_route.abort.assert_called_once()

        trace = RelationshipTrace(fresh_browser=True, browser_age_s=0, scan_index=1)
        transport.relationship_trace = trace

        checks = (
            ("https://www.tiktok.com/pic.jpg", "GET", "image", False),
            ("https://www.tiktok.com/api/user/list/?scene=67", "GET", "fetch", False),
            ("https://www.tiktok.com/api/commit/follow/user/", "POST", "fetch", False),
            ("https://www.tiktok.com/api/unknown/endpoint/", "GET", "fetch", False),
            ("https://www.tiktok.com/story/view/", "GET", "fetch", False),
            ("https://www.tiktok.com/@alice", "GET", "document", True),
        )
        for url, method, resource_type, allowed in checks:
            route = Mock(request=SimpleNamespace(url=url, method=method, resource_type=resource_type))
            transport.guard(route)
            self.assertEqual(route.continue_.called, allowed)

        reg = RegularBrowserTransport.__new__(RegularBrowserTransport)
        reg.allow_relationship_assets = False
        reg.allow_post_list = False
        reg.post_list_token = None
        reg.relationship_trace = trace
        post_route = Mock(
            request=SimpleNamespace(
                url="https://www.tiktok.com/api/post/item_list/?count=20",
                method="GET",
                resource_type="fetch",
                headers={},
            )
        )
        reg.guard(post_route)
        post_route.abort.assert_called_once()

        summary = trace.summary()
        self.assertEqual(summary["allowed"].get("GET www.tiktok.com"), 1)
        self.assertIn("resource:image GET www.tiktok.com /pic.jpg", summary["blocked"])
        self.assertIn("user_list GET www.tiktok.com /api/user/list", summary["blocked"])
        self.assertIn("method POST www.tiktok.com /api/commit/follow/user", summary["blocked"])
        self.assertIn("api GET www.tiktok.com /api/unknown/endpoint", summary["blocked"])
        self.assertIn("word GET www.tiktok.com /story/view", summary["blocked"])
        self.assertIn("post_list GET www.tiktok.com /api/post/item_list", summary["blocked"])

    def test_user_list_scrubs_secrets_and_tracks_verify_signal_and_cookies(self):
        trace = RelationshipTrace(fresh_browser=False, browser_age_s=120, scan_index=3)
        resp = make_response(
            "https://www.tiktok.com/api/user/list/?scene=67&secUid=fixture&msToken=SECRETTOKEN&X-Bogus=abc&user=alice",
            status=200,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Content-Length": "0",
                "Server": "nginx",
                "x-vc-bdturing-parameters": "opaque-secret-value-1234567890",
            },
            req_headers={"x-ms-token": "SECRETTOKEN", "cookie": "sessionid=xyz"},
        )
        trace.user_list(resp, matched=True)
        trace.set_bytes(0)
        trace.cookies(
            [
                {"name": "msToken", "value": "val1", "domain": ".tiktok.com", "expires": 9999999999},
                {"name": "sessionid", "value": "secret-session", "domain": ".tiktok.com", "expires": 9999999999},
            ],
            "start",
        )
        trace.cookies(
            [
                {"name": "msToken", "value": "val2", "domain": ".tiktok.com", "expires": 9999999999},
                {"name": "sessionid", "value": "secret-session", "domain": ".tiktok.com", "expires": 9999999999},
            ],
            "end",
        )

        summary = trace.summary()
        serialized = json.dumps(summary)
        for secret in ("fixture", "SECRETTOKEN", "abc", "alice", "secret-session", "val1", "val2"):
            self.assertNotIn(secret, serialized)
        entry = summary["userList"][0]
        self.assertIn("msToken", entry["queryKeys"])
        self.assertIn("X-Bogus", entry["queryKeys"])
        self.assertTrue(entry["verifySignal"])
        self.assertIn("x-vc-bdturing-parameters", entry["respHeaders"])
        self.assertEqual(entry["bytes"], 0)
        self.assertEqual(summary["cookies"]["start"]["sessionid"], {"present": True})
        self.assertTrue(summary["cookies"]["msTokenChanged"])

    def test_summary_stays_within_4096_bytes_under_heavy_load(self):
        trace = RelationshipTrace(fresh_browser=True, browser_age_s=0, scan_index=1)
        for i in range(1000):
            trace.blocked(
                SimpleNamespace(
                    url=f"https://mon{i}.tiktok.com/api/v{i}/telemetry/event_{i}?k=v",
                    method="POST",
                ),
                "api",
            )
        for i in range(50):
            trace.user_list(
                make_response(
                    f"https://www.tiktok.com/api/user/list/?scene=67&p={i}&msToken=tok{i}",
                    headers={"content-type": "application/json", "x-tt-logid": f"id{i}"},
                ),
                matched=True,
            )
        summary = trace.summary()
        raw = json.dumps(summary).encode("utf-8")
        self.assertLessEqual(len(raw), MAX_SUMMARY_BYTES)
        self.assertEqual(summary["userListDropped"], 38)

    def test_dom_probe_exception_does_not_change_scan_reason(self):
        transport = BrowserTransport.__new__(BrowserTransport)
        transport.page = Mock()
        transport.context = Mock()
        transport.context.cookies.return_value = []
        transport.relationship_trace = RelationshipTrace(fresh_browser=True, browser_age_s=0, scan_index=1)
        transport.page.evaluate.side_effect = RuntimeError("probe boom")

        dialog, count = Mock(), Mock()
        dialog.count.return_value = 0
        transport.page.locator.side_effect = [dialog, count]

        initial = SimpleNamespace(
            status=200,
            body=lambda: b"",
            headers={"content-length": "0"},
            url="https://www.tiktok.com/api/user/list/?scene=67&secUid=fixture&minCursor=0",
            request=SimpleNamespace(
                method="GET",
                url="https://www.tiktok.com/api/user/list/?scene=67&secUid=fixture&minCursor=0",
                headers={},
            ),
        )

        def emit_empty(**_):
            for call in transport.page.on.call_args_list:
                if call.args[0] == "requestfinished":
                    call.args[1](SimpleNamespace(url=initial.url, response=lambda: initial))

        count.first.click.side_effect = emit_empty
        playwright = ModuleType("playwright")
        playwright.sync_api = ModuleType("playwright.sync_api")
        playwright.sync_api.TimeoutError = TimeoutError

        with patch.dict(sys.modules, {"playwright": playwright, "playwright.sync_api": playwright.sync_api}):
            result = fetch_relationship_scan(
                transport,
                {"id": "42", "secUid": "fixture"},
                {"stats": {"followerCount": 10}},
                "followers",
            )
        self.assertEqual(result["diagnostics"]["reason"], "empty_response")
        self.assertIn("trace", result["diagnostics"])
        self.assertEqual(result["diagnostics"]["trace"]["userList"][0]["bytes"], 0)

    def test_fetch_relationship_scan_attaches_trace_only_for_real_trace(self):
        mock_transport = Mock()
        mock_transport.relationship_dialog_scan.return_value = "end_of_list"
        res_mock = fetch_relationship_scan(
            mock_transport,
            {"id": "42", "secUid": "fixture"},
            {"stats": {"followerCount": 0}},
            "followers",
        )
        self.assertNotIn("trace", res_mock["diagnostics"])

        real_trace = RelationshipTrace(fresh_browser=True, browser_age_s=0, scan_index=1)
        traced_transport = Mock(relationship_trace=real_trace)
        traced_transport.relationship_dialog_scan.return_value = "end_of_list"
        res_traced = fetch_relationship_scan(
            traced_transport,
            {"id": "42", "secUid": "fixture"},
            {"stats": {"followerCount": 0}},
            "followers",
        )
        self.assertIn("trace", res_traced["diagnostics"])
        self.assertIn("end", res_traced["diagnostics"]["trace"]["marks"])

    def test_session_provider_fresh_browser_switch_closes_before_recreate(self):
        session = SessionProvider()
        old_browser = Mock()
        session.browser = old_browser
        session.name = "alice"
        session.opened_at = 10**12
        calls = []
        old_browser.close.side_effect = lambda: calls.append("close_old")

        created = []

        def make_browser(*args, **kwargs):
            calls.append(("create", bool(kwargs.get("relationship_trace"))))
            inst = Mock()
            inst.relationship_trace = kwargs.get("relationship_trace")
            created.append(inst)
            return inst

        def fake_fetch(_req, transport):
            calls.append(("fetch", transport.relationship_trace.fresh_browser))
            return {"diagnostics": {"reason": "end_of_list"}}

        with patch.dict("os.environ", {"TIKTOK_RELATIONSHIP_FRESH_BROWSER": "1", "TIKTOK_RELATIONSHIP_TRACE": "1"}), \
             patch("catalog_worker.cookies", return_value={"sessionid": "private"}), \
             patch("catalog_regular_browser.RegularBrowserTransport", side_effect=make_browser), \
             patch("catalog_provider.fetch_page", side_effect=fake_fetch):
            session._query("alice", "followers")

        self.assertEqual(calls, ["close_old", ("create", True), ("fetch", True)])
        self.assertIsNone(created[0].relationship_trace)
        created[0].park.assert_called_once()


if __name__ == "__main__":
    unittest.main()
