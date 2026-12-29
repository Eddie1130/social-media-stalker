"""Reopen an isolated catalog after suspending a failed HTTP trial."""

import json
import os
import unittest
from unittest.mock import Mock, patch

import test_tiktok_catalog as fixtures
from catalog_worker import Catalog, SessionProvider


class TrialRollbackTests(unittest.TestCase):
    def test_browser_resumes_failed_trial_without_skipping_or_redelivering(self):
        for kind in ("post", "story", "repost"):
            with self.subTest(kind=kind), patch.dict(os.environ, {
                "TIKTOK_CATALOG_BROWSER": "1",
                "TIKTOK_CATALOG_ANONYMOUS_POSTS": "1",
                "TIKTOK_CATALOG_HTTP_TEST_TARGET": "alice",
                f"TIKTOK_CATALOG_{kind.upper()}_FETCH_MODE": "auto",
            }), patch("catalog_worker.cookies", return_value={"sessionid": "fixture"}):
                self.exercise_rollback(kind)

    def exercise_rollback(self, kind):
        f = fixtures.CatalogTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        anonymous = kind == "post"
        trial = f.catalog.fetcher = SessionProvider()

        def http(request, *, attempt):
            attempt.before_request(anonymous)
            if request["cursor"] == "0":
                return f.page(kind, more=True, cursor="20")
            raise RuntimeError("TIKTOK_EMPTY_RESPONSE")

        with patch("catalog_provider.fetch_page", side_effect=http) as send, patch(
            "catalog_regular_browser.RegularBrowserTransport"
        ) as launch:
            f.catalog.poll("alice", kind, f.settings)
            before = f.catalog.stream("alice", kind)
            self.assertEqual(before["cursor"], "20")
            f.time = before["nextAt"]
            with patch("builtins.print"):
                f.catalog.poll("alice", kind, f.settings)
            self.assertEqual(send.call_count, 2)
            launch.assert_not_called()
        counts = trial.policy.snapshot()[kind]
        self.assertEqual(counts["auto_jobs"], 2)
        self.assertEqual(counts["http_requests"], 2)
        self.assertEqual(counts.get("fallbacks", 0), 0)
        failed = f.catalog.stream("alice", kind)
        self.assertEqual(failed["reason"], "TIKTOK_EMPTY_RESPONSE")
        self.assertEqual(failed["failures"], 1)
        self.assertEqual(failed["cursor"], "20")
        self.assertEqual(failed["lastSuccess"], before["lastSuccess"])
        self.assertFalse(failed["baseline"])
        self.assertEqual([row["status"] for row in f.records()], ["pending"])

        # Preserve the existing SQLite checkpoint and respect its backoff on restart.
        old = f.catalog
        old.db.close()
        os.environ[f"TIKTOK_CATALOG_{kind.upper()}_FETCH_MODE"] = "browser"
        restored = SessionProvider()
        self.addCleanup(restored.close)
        f.catalog = Catalog(old.root, old.state_dir, old.control, restored, f.download, old.clock)
        self.addCleanup(f.catalog.db.close)
        browser = Mock(anonymous=anonymous)
        browser.select_anonymous.return_value = False
        page = f.page(kind, rows=[f.row("1"), f.row("2")])
        with patch("catalog_regular_browser.RegularBrowserTransport", return_value=browser), patch(
            "catalog_provider.fetch_page", return_value=page
        ) as fetch:
            f.time = failed["nextAt"] - 1
            f.catalog.poll("alice", kind, f.settings)
            fetch.assert_not_called()
            f.time += 1
            f.catalog.poll("alice", kind, f.settings)
            fetch.assert_called_once()
            request, transport = fetch.call_args.args
            self.assertIs(transport, browser)
            self.assertEqual(request["cursor"], "20")
            recovered = f.catalog.stream("alice", kind)
            self.assertTrue(recovered["baseline"])
            self.assertEqual(recovered["cursor"], "0")
            self.assertEqual(recovered["lastSuccess"], f.time)
            self.assertEqual(recovered["failures"], 0)
            self.assertIsNone(recovered["reason"])
            self.assertIsNone(recovered["errorType"])
            f.catalog.drain(f.settings)
            self.assertCountEqual(
                [(r["item"]["id"], r["status"]) for r in f.records()],
                [("1", "ready"), ("2", "ready")],
            )
            f.catalog.flush()
            events = f.catalog.state_dir / "tiktok/events"
            deliveries = [json.loads(path.read_text()) for path in events.glob("*.json")]
            self.assertCountEqual(
                [(event["kind"], event["text"].splitlines()[2]) for event in deliveries],
                [(kind, "1"), (kind, "2")],
            )

            # Replay the overlapping page after delivery to catch duplicate enqueue.
            f.time = recovered["nextAt"]
            f.catalog.poll("alice", kind, f.settings)
            f.catalog.drain(f.settings)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(f.catalog.stream("alice", kind)["lastSuccess"], f.time)
            self.assertEqual(f.download.call_count, 2)
            self.assertEqual(len(f.records()), 2)
            self.assertEqual(f.catalog.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
