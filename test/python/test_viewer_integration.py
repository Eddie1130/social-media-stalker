import http.client
import json
import os
import tempfile
import threading
import unittest

from viewer.server import build_server
from viewer_fixture import create_archive


class ViewerIntegrationTest(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.env = {
            **os.environ,
            **create_archive(fixture.name),
            "ARCHIVE_VIEWER_BIND": "127.0.0.1",
            "ARCHIVE_VIEWER_DEV_BYPASS": "1",
        }

    def start_server(self, env, *, index=True):
        server = build_server(env=env, address=("127.0.0.1", 0))
        self.addCleanup(server.server_close)
        if index:
            server.index.refresh()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        connection = http.client.HTTPConnection(*server.server_address, timeout=5)
        self.addCleanup(connection.close)
        return connection

    def response(self, connection, path, *, status=200, method="GET", headers=None):
        connection.request(method, path, headers=headers or {})
        reply = connection.getresponse()
        body = reply.read()
        self.assertEqual(reply.status, status, (path, body[:240]))
        return reply, body

    def read_json(self, connection, path):
        reply, body = self.response(connection, path)
        self.assertIn("application/json", reply.getheader("Content-Type"))
        return json.loads(body)

    def test_archive_status_relationships_and_media_over_http(self):
        conn = self.start_server(self.env)
        health = self.read_json(conn, "/health")
        self.assertTrue(health["ready"])
        self.assertGreaterEqual(health["totalAccounts"], 3)
        status = self.read_json(conn, "/api/status")
        self.assertIn("archive-viewer", json.dumps(status["services"]))
        for platform, relation in (("ig", "instagram"), ("x", "x"), ("tt", "tiktok")):
            with self.subTest(platform=platform):
                accounts = self.read_json(conn, f"/api/accounts?platform={platform}")["items"]
                self.assertTrue(any(row["username"] == "alice" and row["hasRelationships"] for row in accounts))
                posts = self.read_json(conn, f"/api/posts?platform={platform}&account=alice")
                self.assertGreaterEqual(posts["total"], 1)
                self.response(conn, f"/{platform}/alice/relationships")
                params = f"platform={relation}&target=123"
                members = self.read_json(conn, f"/api/relationships/members?{params}&tab=mutual")
                self.assertEqual(members["counts"]["mutual"], 1)
                self.assertEqual(members["items"][0]["username"], "bravo")
                self.read_json(conn, f"/api/relationships/targets?platform={relation}")
                self.read_json(conn, f"/api/relationships/changes?{params}")
                self.response(conn, f"/api/avatar/{relation}/456", status=404)
                reply, csv = self.response(conn, f"/api/relationships/export.csv?{params}&kind=followers")
                self.assertEqual(reply.getheader("Cache-Control"), "no-store")
                self.assertTrue(csv.startswith(b"\xef\xbb\xbf"))
                self.assertIn("bravo", csv.decode("utf-8-sig"))

        posts = self.read_json(conn, "/api/posts?platform=x&q=timeline&limit=1")
        post = posts["items"][0]
        for sort in ("published_desc", "published_asc", "file_desc", "file_asc", "size_desc", "size_asc", "media_desc", "media_asc"):
            sorted_posts = self.read_json(conn, f"/api/posts?platform=x&account=alice&sort={sort}")
            self.assertGreaterEqual(sorted_posts["total"], 1)
        self.response(conn, "/api/posts?platform=x&account=alice&sort=bad_sort", status=400)
        self.assertEqual(self.read_json(conn, "/api/posts/" + post["id"])["id"], post["id"])
        media = post["media"][0]["url"]
        reply, body = self.response(conn, media, status=206, headers={"Range": "bytes=0-3"})
        self.assertTrue(reply.getheader("Content-Range").startswith("bytes 0-3/"))
        self.assertEqual(body, b"\x89PNG")
        self.response(conn, media, method="HEAD")
        self.response(conn, media, status=416, headers={"Range": "bytes=9999-"})
        self.response(conn, "/api/missing", status=404)
        self.response(conn, "/media/missing", status=404)
        reply, page = self.response(conn, "/status")
        self.assertIn("text/html", reply.getheader("Content-Type"))
        self.assertIn("frame-ancestors 'none'", reply.getheader("Content-Security-Policy"))
        self.assertIn(b"/app.js", page)
        page_etag = reply.getheader("ETag")
        self.assertTrue(page_etag)
        reply_304, body_304 = self.response(conn, "/status", status=304, headers={"If-None-Match": page_etag})
        self.assertEqual(body_304, b"")
        self.assertEqual(reply_304.getheader("ETag"), page_etag)

        js_reply, _ = self.response(conn, "/app.js")
        js_etag = js_reply.getheader("ETag")
        self.assertTrue(js_etag)
        _, js_304 = self.response(conn, "/app.js", status=304, headers={"If-None-Match": js_etag})
        self.assertEqual(js_304, b"")

    def test_origin_denies_unauthenticated_requests(self):
        try:
            import jwt  # noqa: F401
        except ImportError:
            self.skipTest("install viewer/requirements.txt to exercise production JWT mode")
        host = "viewer.example.com"
        env = {**self.env, "ARCHIVE_VIEWER_DEV_BYPASS": "0", "ARCHIVE_VIEWER_HOST": host,
               "ARCHIVE_VIEWER_ACCESS_TEAM_DOMAIN": "team.cloudflareaccess.com", "ARCHIVE_VIEWER_ACCESS_AUD": "test-audience"}
        conn = self.start_server(env, index=False)
        self.response(conn, "/health", status=503)
        for path in ("/", "/app.js", "/api/accounts", "/api/status", "/api/relationships/targets",
                     "/api/profiles", "/api/avatar/x/456", "/media/" + "0" * 64):
            with self.subTest(path=path):
                self.response(conn, path, status=401, headers={"Host": host})
                self.response(conn, path, status=401, headers={"Host": host, "Cf-Access-Jwt-Assertion": "bad"})
                self.response(conn, path, status=403, headers={"Host": "invalid.example.com"})

    def test_index_refresh_retries_short_interval_while_not_ready(self):
        server = build_server(
            env={**self.env, "ARCHIVE_VIEWER_INDEX_INTERVAL_SECONDS": "900"},
            address=("127.0.0.1", 0),
            attach_extensions=False,
        )
        self.addCleanup(server.server_close)
        waits = []
        outcomes = [False, True]

        def fake_refresh():
            ok = outcomes.pop(0)
            if ok:
                server.index.current = object()
            return ok

        def fake_wait(seconds):
            waits.append(seconds)
            if len(waits) >= 2:
                server._stop_index.set()
            return server._stop_index.is_set()

        server.index.refresh = fake_refresh
        server._stop_index.wait = fake_wait
        server._refresh()
        self.assertEqual(waits, [15, 900])

    def test_server_close_joins_index_worker_before_closing_relationships(self):
        server = build_server(env=self.env, address=("127.0.0.1", 0))
        events = []
        started = threading.Event()

        def fake_refresh():
            started.set()
            server._stop_index.wait(2)
            events.append("index_exited")

        original_close = server.relationships.close

        def tracked_close():
            events.append("relationships_closed")
            original_close()

        server._refresh = fake_refresh
        server.relationships.close = tracked_close
        server.start_index()
        self.assertTrue(started.wait(timeout=2))
        self.assertEqual(server._executor._max_workers, 16)
        server.server_close()
        self.assertEqual(events, ["index_exited", "relationships_closed"])

    def test_control_gate_blocks_until_enabled_in_settings(self):
        env = {**self.env, "ARCHIVE_VIEWER_CONTROL_GATE": "1"}
        settings_path = os.path.join(env["ARCHIVE_VIEWER_CONTROL_ROOT"], "settings.json")
        conn = self.start_server(env)

        # Health endpoint stays 200 for Docker healthchecks while reporting viewerEnabled=False.
        health = self.read_json(conn, "/health")
        self.assertTrue(health["ready"])
        self.assertFalse(health["viewerEnabled"])

        # Pages return 503 HTML; API, static assets, and media return 503 VIEWER_DISABLED JSON.
        reply, html = self.response(conn, "/", status=503)
        self.assertIn("text/html", reply.getheader("Content-Type"))
        self.assertEqual(reply.getheader("Cache-Control"), "no-store")
        self.assertIn("/viewer", html.decode("utf-8"))
        for path in ("/api/status", "/api/accounts?platform=x", "/app.js", "/media/" + "0" * 64):
            with self.subTest(disabled_path=path):
                _, body = self.response(conn, path, status=503)
                self.assertEqual(json.loads(body), {"error": "VIEWER_DISABLED"})

        # Enabling in settings.json activates the viewer immediately without restart.
        with open(settings_path, "w", encoding="utf-8") as stream:
            json.dump({"version": 1, "viewer": {"enabled": True, "updatedAt": 1000}}, stream)
        self.assertTrue(self.read_json(conn, "/health")["viewerEnabled"])
        self.response(conn, "/", status=200)
        self.read_json(conn, "/api/status")

        # Disabling again immediately blocks requests.
        with open(settings_path + ".tmp", "w", encoding="utf-8") as stream:
            json.dump({"version": 1, "viewer": {"enabled": False, "updatedAt": 2000}}, stream)
        os.replace(settings_path + ".tmp", settings_path)
        self.assertFalse(self.read_json(conn, "/health")["viewerEnabled"])
        self.response(conn, "/", status=503)
        _, body = self.response(conn, "/api/status", status=503)
        self.assertEqual(json.loads(body), {"error": "VIEWER_DISABLED"})

    def test_refresh_skips_background_scans_while_viewer_disabled(self):
        env = {**self.env, "ARCHIVE_VIEWER_CONTROL_GATE": "1", "ARCHIVE_VIEWER_INDEX_INTERVAL_SECONDS": "1"}
        server = build_server(env, ("127.0.0.1", 0))
        self.addCleanup(server.server_close)
        calls = []
        original_refresh = server.index.refresh

        def tracked_refresh():
            calls.append(1)
            return original_refresh()

        server.index.refresh = tracked_refresh
        waits = []

        def fake_wait(timeout):
            waits.append(timeout)
            if len(waits) >= 3:
                server._stop_index.set()
            return server._stop_index.is_set()

        server._stop_index.wait = fake_wait
        server._refresh()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(waits), 3)


if __name__ == "__main__":
    unittest.main()
