from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from shared.relationship_archive import begin_archive_write
from viewer.status_collector import StatusCollector


class ViewerStatusTests(unittest.TestCase):
    now = 1_796_000_000_000

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.watch, self.control, self.watchdog, self.export, self.downloads = [
            base / key for key in ("watch", "control", "watchdog", "export", "downloads")
        ]
        self.collector = StatusCollector(
            self.watch, self.control, self.watchdog, self.export, self.downloads,
            lambda: {"ready": True, "lastSuccess": self.now, "totalPosts": 42, "skippedRecords": 1},
            lambda: {"files": 2, "bytes": 512},
        )
        now = self.now
        self.write(self.watch, "health.json", {
            "at": now, "telegramOk": True, "archiveOk": True, "catalogOk": True,
            "targets": [{"username": "alice", "target": "1000", "catalogCoverage": {"mainGridPosts": 3}}],
        })
        self.write(self.watch, "monitor/health.json", {"at": now, "workerDeadline": now + 50_000, "phase": "watching"})
        self.write(self.watchdog, "health.json", {"at": now, "telegramOk": True})
        self.write(self.watch, "x/health.json", {"at": now, "targets": [{"username": "bob", "lastSuccess": now}]})
        self.write(self.watch, "tiktok/catalog/health.json", {"at": now})
        self.write(self.watch, "tiktok/health.json", {"at": now})
        self.write(self.control, "health.json", {"at": now, "lastPollAt": now, "pollOk": True})
        self.write(self.control, "settings.json", {"allowedIds": ["800200"], "users": {"800200": {"targets": {"alice": {}}}}})
        self.write_catalog()

    @staticmethod
    def write(root, relative, value):
        file = root / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(value), encoding="utf-8")

    def write_catalog(self, **changes):
        complete = {"baseline": True, "historyCompleted": True}
        value = {"posts": complete, "reels": complete, "highlights": complete, "officialCounts": {"posts": 12}}
        self.write(self.watch, "catalog-1000.json", {**value, **changes})

    def collect(self, platform=None, now=None):
        return self.collector.collect(platform, now=self.now if now is None else now)

    @staticmethod
    def statuses(report):
        return {service["id"]: service for service in report["services"]}

    def test_all_services_and_same_scope_archive_coverage(self):
        result = self.collect()
        self.assertEqual(result["summary"]["overallStatus"], "healthy")
        self.assertEqual(result["summary"]["healthyServices"], 7)
        self.assertEqual(result["summary"]["totalServices"], 8)
        self.assertEqual(self.statuses(result)["archive-export"]["status"], "disabled")
        self.assertEqual(self.statuses(result)["archive-viewer"]["avatarCache"], {"files": 2, "bytes": 512})
        ig = result["platforms"]["ig"]["accounts"][0]
        self.assertTrue(ig["archived"])
        self.assertEqual((ig["coverage"]["mainGridPosts"], ig["officialCounts"]["posts"]), (3, 12))
        self.assertEqual(tuple(self.collect("x")["platforms"]), ("x",))

    def test_stale_and_corrupt_state_does_not_hide_other_accounts(self):
        self.write(self.watchdog, "health.json", {"at": self.now - 180_000, "telegramOk": True})
        (self.control / "settings.json").write_text("{", encoding="utf-8")
        (self.watch / "catalog-1000.json").unlink()
        response = self.collect()
        self.assertEqual(self.statuses(response)["social-media-stalker-watchdog"]["status"], "stale")
        self.assertIn("SETTINGS_UNREADABLE", response["summary"]["readErrors"])
        self.assertIn("IG_CATALOG_UNREADABLE", response["summary"]["readErrors"])
        self.assertEqual(response["platforms"]["ig"]["accounts"][0]["status"], "degraded")
        self.assertEqual(response["platforms"]["x"]["accounts"][0]["username"], "bob")

    def test_catalog_and_history_reports_hide_private_values(self):
        self.write_catalog(posts={"baseline": False, "backfill": True, "cursor": "PRIVATE-CURSOR"}, assets={
            "post:100:1": {"archiveDone": False, "url": "https://example.com/?token=PRIVATE-TOKEN"},
        })
        self.write(self.control, "settings.json", {
            "ownerId": "800200", "allowedIds": ["800200"],
            "users": {"800200": {"xTargets": {"bob": {}}}},
            "xRequests": {"private-key": {"id": "800200-123-2", "username": "bob", "type": "history"}},
        })
        self.write(self.watch, "x/jobs/800200-123-2.json", {
            "id": "800200-123-2", "username": "bob", "requestId": "800200-123-2", "status": "partial",
            "progressUpdatedAt": self.now, "progress": {"partialWindows": 2, "failedWindows": 1},
            "phase": "/private/PATH", "cookies": "PRIVATE-COOKIES",
        })
        response = self.collect()
        instagram = response["platforms"]["ig"]["accounts"][0]
        self.assertEqual(instagram["pending"], 1)
        self.assertTrue(instagram["backfilling"])
        self.assertTrue(instagram["streams"]["posts"]["cursorPending"])
        x = response["platforms"]["x"]["accounts"][0]
        self.assertEqual(x["historyJobs"][0]["progress"], {"partialWindows": 2, "failedWindows": 1})
        self.assertEqual(x["status"], "degraded")
        serialized = json.dumps(response)
        for secret in ("ownerId", "allowedIds", "800200", "PRIVATE-CURSOR", "PRIVATE-TOKEN", "PRIVATE-COOKIES", "/private/PATH"):
            self.assertNotIn(secret, serialized)

    def test_tiktok_manual_storage_and_live_status(self):
        self.write(self.watch, "tiktok/catalog/health.json", {
            "at": self.now, "manualRequired": True, "storageBlocked": True,
            "targets": {"carol": {"post": {"pending": 6, "lastSuccess": self.now - 421_000}, "like": {"publicLikes": False}}},
            "officialCounts": {"carol": {"followers": 1_234_000, "extra": {"approximateFollowers": True}}},
        })
        self.write(self.watch, "tiktok/health.json", {"at": self.now, "targets": {"carol": {"phase": "錄影中"}}})
        result = self.collect()
        catalog = self.statuses(result)["tiktok-catalog"]
        account = result["platforms"]["tt"]["accounts"][0]
        self.assertEqual(catalog["status"], "error")
        self.assertTrue(catalog["flags"]["manualRequired"])
        self.assertTrue(catalog["flags"]["storageBlocked"])
        self.assertEqual(account["live"]["phase"], "錄影中")
        self.assertEqual(account["pending"], 6)
        self.assertTrue(account["officialCounts"]["approximateFollowers"])
        self.assertTrue(account["streams"]["post"]["stale"])
        self.assertFalse(account["streams"]["like"]["publicLikes"])

    def test_watchdog_self_ok_false_reports_error(self):
        self.write(self.watchdog, "health.json", {"at": self.now, "phase": "running", "selfOk": False, "telegramOk": True})
        response = self.collect()
        wd = self.statuses(response)["social-media-stalker-watchdog"]
        self.assertEqual(wd["status"], "error")
        self.assertFalse(wd["flags"]["selfOk"])

    def test_database_read_only_and_latest_observation_retained(self):
        file = self.downloads / "relationships" / "instagram.sqlite3"
        file.parent.mkdir(parents=True)
        with closing(sqlite3.connect(file)) as db:
            with db:
                begin_archive_write(db)
                db.executemany("""
                    INSERT INTO snapshots(target_id,username,kind,observed_at,expected,complete,members,completeness,coverage_ratio)
                    VALUES ('1000',?,?,?,?,?,?,?,?)
                """, [
                    ("old_alice", "followers", 1_795_999_990, 2, 1, '{"10":"bob","20":"carol"}', "exact", 1.0),
                    ("old_alice", "following", 1_795_999_999, 1, 1, '{"10":"bob"}', "exact", 1.0),
                    ("alice", "followers", 1_796_000_000, 2, 0, '{"10":"bob"}', "partial", 0.5),
                ])
        size, stamp = file.stat().st_size, file.stat().st_mtime_ns
        with patch("shared.relationship_export.sqlite3.connect", wraps=sqlite3.connect) as connect:
            result = self.collect("ig")
        connect.assert_called_once()
        self.assertTrue(connect.call_args.args[0].endswith("?mode=ro"))
        self.assertTrue(connect.call_args.kwargs["uri"])
        account = result["platforms"]["ig"]["accounts"][0]
        self.assertEqual(account["relationships"]["followers"], {
            "observedAt": self.now, "archived": 1, "expected": 2, "coverageRatio": 0.5, "completeness": "partial",
        })
        self.assertEqual(account["relationships"]["following"]["archived"], 1)
        self.assertEqual((file.stat().st_size, file.stat().st_mtime_ns), (size, stamp))
        self.assertEqual(list(file.parent.iterdir()), [file])

    def test_symlinked_health_file_is_not_followed(self):
        (self.watch / "health.json").unlink()
        private = self.watchdog / "health.json"
        (self.watch / "health.json").symlink_to(private)
        self.assertIn("IG_HEALTH_UNREADABLE", self.collect()["summary"]["readErrors"])

    def test_missing_worker_deadline_is_not_error_and_past_deadline_is_error(self):
        self.write(self.watch, "monitor/health.json", {"at": self.now, "phase": "watching"})
        self.assertEqual(self.statuses(self.collect())["ig-watch"]["status"], "healthy")
        self.write(self.watch, "monitor/health.json", {"at": self.now, "workerDeadline": self.now - 1, "phase": "watching"})
        self.assertEqual(self.statuses(self.collect())["ig-watch"]["status"], "error")

    def test_relationship_sidecar_symlinks_are_rejected_and_signature_cache_reuses_unchanged_db(self):
        file = self.downloads / "relationships" / "instagram.sqlite3"
        file.parent.mkdir(parents=True)
        with closing(sqlite3.connect(file)) as db:
            with db:
                begin_archive_write(db)
                db.execute("""
                    INSERT INTO snapshots(target_id,username,kind,observed_at,expected,complete,members,completeness,coverage_ratio)
                    VALUES ('1000','alice','followers',1796000000,1,1,'{"10":"bob"}','exact',1.0)
                """)
        with patch("shared.relationship_export.sqlite3.connect", wraps=sqlite3.connect) as connect:
            first = self.collect("ig")
            second = self.collect("ig")
        connect.assert_called_once()
        self.assertEqual(first["platforms"]["ig"]["accounts"][0]["relationships"]["followers"]["archived"], 1)
        self.assertEqual(second["platforms"]["ig"]["accounts"][0]["relationships"]["followers"]["archived"], 1)

        # Reject symlinked WAL/SHM sidecars even when the main database file is regular.
        outside = self.watchdog / "health.json"
        for suffix in ("-wal", "-shm"):
            sidecar = file.with_name(file.name + suffix)
            sidecar.symlink_to(outside)
            try:
                report = self.collect("ig")
                self.assertIn("IG_RELATIONSHIPS_UNREADABLE", report["summary"]["readErrors"])
                self.assertEqual(report["platforms"]["ig"]["accounts"][0]["relationships"], {})
            finally:
                sidecar.unlink()

    def test_ig_catalog_signature_cache_invalidates_on_change(self):
        self.assertEqual(self.collect("ig")["platforms"]["ig"]["accounts"][0]["pending"], 0)
        self.write_catalog(assets={"post:1:1": {"archiveDone": False}})
        self.assertEqual(self.collect("ig")["platforms"]["ig"]["accounts"][0]["pending"], 1)

    def test_x_watch_pool_active_zero_surfaces_degraded_without_leaking_private_fields(self):
        self.write(self.watch, "x/health.json", {
            "at": self.now,
            "targets": [{"username": "bob", "lastSuccess": self.now}],
            "pool": {
                "total": 3, "active": 0, "inactive": 3, "locked": 0, "available": 0,
                "minActive": 1, "degraded": True, "checkedAt": self.now, "secretField": "MUST_NOT_LEAK",
            },
        })
        result = self.collect("x")
        x_service = self.statuses(result)["x-watch"]
        self.assertEqual(x_service["status"], "degraded")
        self.assertEqual(x_service["pool"]["active"], 0)
        self.assertEqual(x_service["pool"]["total"], 3)
        self.assertEqual(x_service["pool"]["degraded"], True)
        self.assertNotIn("MUST_NOT_LEAK", json.dumps(result))
