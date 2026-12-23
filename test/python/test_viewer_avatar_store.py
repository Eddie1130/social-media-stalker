from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from shared.relationship_archive import main as save_snapshot
from viewer.avatar_cache import AvatarCache
from viewer.avatar_store import AvatarSQLiteArchive, url_identity
from viewer.relationships_api import RelationshipsAPI


JPEG_A = b"\xff\xd8\xffavatar-a"
JPEG_B = b"\xff\xd8\xffavatar-b"
PNG_A = b"\x89PNG\r\n\x1a\navatar-p"


class ViewerAvatarStoreTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.downloads = self.root / "downloads"
        self.cache = self.root / "cache"
        self.downloads.mkdir()
        self.cache.mkdir()

    def _seed_platform(self, platform, target_id, username, kind, rows, profiles):
        save_snapshot({
            "root": str(self.downloads),
            "platform": platform,
            "name": username,
            "kind": kind,
            "target": target_id,
            "expected": len(rows),
            "rows": rows,
            "profiles": profiles,
            "complete": True,
        })

    def test_sync_archives_three_platforms_with_priority_and_dedup(self):
        self._seed_platform(
            "instagram", "100", "alice", "followers",
            {"1": "follower_one", "2": "mutual_two", "3": "no_avatar", "4": "bad_host"},
            {
                "1": {"username": "follower_one", "avatar": "https://cdn.cdninstagram.com/pic1.jpg?oe=111", "has_avatar": True},
                "2": {"username": "mutual_two", "avatar": "https://cdn.cdninstagram.com/pic2.jpg?oe=111", "has_avatar": True},
                "3": {"username": "no_avatar", "avatar": "https://cdn.cdninstagram.com/default.jpg", "has_avatar": False},
                "4": {"username": "bad_host", "avatar": "https://evil.example.com/pic4.jpg", "has_avatar": True},
            },
        )
        self._seed_platform(
            "instagram", "100", "alice", "following",
            {"2": "mutual_two"},
            {"2": {"username": "mutual_two", "avatar": "https://cdn.cdninstagram.com/pic2.jpg?oe=111", "has_avatar": True}},
        )
        self._seed_platform(
            "x", "200", "bob", "following",
            {"10": "x_friend"},
            {"10": {"username": "x_friend", "avatar": "https://pbs.twimg.com/profile_images/10/a.jpg", "has_avatar": True}},
        )
        self._seed_platform(
            "tiktok", "300", "carol", "followers",
            {"20": "tt_fan"},
            {"20": {"username": "tt_fan", "avatar": "https://p16.tiktokcdn.com/tos/20.png?x-expires=1", "has_avatar": True}},
        )

        fetched = []

        def fake_download(platform, url):
            fetched.append((platform, url))
            if platform == "tiktok":
                return (PNG_A, "png"), False
            return (JPEG_A, "jpg"), False

        store = AvatarSQLiteArchive(
            self.cache / "avatars.sqlite3", self.downloads,
            delay_ms=0, batch_size=3, background=False, downloader=fake_download,
        )
        self.addCleanup(store.close)

        # First batch of 3 picks one per platform: IG priority member '2' before '1', plus X '10' and TikTok '20'.
        first = store.sync_once(now=1700000000)
        self.assertEqual(first, {"saved": 3, "failed": 0})
        self.assertEqual([item[0] for item in fetched], ["instagram", "x", "tiktok"])
        self.assertIn("pic2.jpg", fetched[0][1])

        # Second batch picks remaining IG follower '1' and skips has_avatar=False and disallowed host.
        second = store.sync_once(now=1700000100)
        self.assertEqual(second, {"saved": 1, "failed": 0})
        self.assertEqual(len(fetched), 4)
        self.assertIn("pic1.jpg", fetched[3][1])

        # Rotating signed query parameters do not trigger re-download.
        self._seed_platform(
            "instagram", "100", "alice", "following",
            {"2": "mutual_two"},
            {"2": {"username": "mutual_two", "avatar": "https://cdn.cdninstagram.com/pic2.jpg?oe=222&sig=new", "has_avatar": True}},
        )
        third = store.sync_once(now=1700000200)
        self.assertEqual(third, {"saved": 0, "failed": 0})
        self.assertEqual(len(fetched), 4)

        # Raw signed URL is never persisted in SQLite.
        with closing(sqlite3.connect(self.cache / "avatars.sqlite3")) as db:
            keys = [row[0] for row in db.execute("SELECT source_key FROM avatars")]
            self.assertIn(url_identity("https://cdn.cdninstagram.com/pic2.jpg?oe=111"), keys)
            self.assertFalse(any("oe=" in key or "https://" in key for key in keys))

        # Foreground get serves directly from SQLite with zero network calls.
        self.assertEqual(store.get("instagram", "2", lambda: None, lambda: None), (JPEG_A, "jpg"))
        self.assertEqual(store.get("tiktok", "20", lambda: None, lambda: None), (PNG_A, "png"))
        self.assertEqual(len(fetched), 4)

        # Reopening restores summary counts across all three platforms.
        store.close()
        reopened = AvatarSQLiteArchive(
            self.cache / "avatars.sqlite3", self.downloads,
            delay_ms=0, batch_size=10, background=False, downloader=fake_download,
        )
        self.addCleanup(reopened.close)
        health = reopened.health()
        self.assertEqual(health["mode"], "sqlite")
        self.assertEqual(health["files"], 4)
        self.assertEqual(health["byPlatform"], {"instagram": 2, "x": 1, "tiktok": 1})

    def test_avatar_change_updates_and_failure_cooldown_respects_refreshed_url(self):
        self._seed_platform(
            "instagram", "100", "alice", "following",
            {"5": "user_five"},
            {"5": {"username": "user_five", "avatar": "https://cdn.cdninstagram.com/old.jpg?oe=1", "has_avatar": True}},
        )
        responses = [(None, True), ((JPEG_A, "jpg"), False), ((JPEG_B, "jpg"), False)]
        fake_download = Mock(side_effect=responses)
        store = AvatarSQLiteArchive(
            self.cache / "avatars.sqlite3", self.downloads,
            delay_ms=0, batch_size=10, retry_hours=24, background=False, downloader=fake_download,
        )
        self.addCleanup(store.close)

        # Expired signed URL records failure and is skipped while URL is unchanged within retry_hours.
        self.assertEqual(store.sync_once(now=1700000000), {"saved": 0, "failed": 1})
        self.assertEqual(store.sync_once(now=1700003600), {"saved": 0, "failed": 0})
        self.assertEqual(fake_download.call_count, 1)

        # Once a fresh signed query arrives, cooldown is bypassed and avatar is archived.
        self._seed_platform(
            "instagram", "100", "alice", "following",
            {"5": "user_five"},
            {"5": {"username": "user_five", "avatar": "https://cdn.cdninstagram.com/old.jpg?oe=2", "has_avatar": True}},
        )
        self.assertEqual(store.sync_once(now=1700003700), {"saved": 1, "failed": 0})
        self.assertEqual(store.get("instagram", "5", lambda: None, lambda: None), (JPEG_A, "jpg"))

        # When avatar path itself changes, new image replaces stored blob.
        self._seed_platform(
            "instagram", "100", "alice", "following",
            {"5": "user_five"},
            {"5": {"username": "user_five", "avatar": "https://cdn.cdninstagram.com/new.jpg?oe=3", "has_avatar": True}},
        )
        self.assertEqual(store.sync_once(now=1700003800), {"saved": 1, "failed": 0})
        self.assertEqual(store.get("instagram", "5", lambda: None, lambda: None), (JPEG_B, "jpg"))

    def test_consecutive_transient_errors_back_off_platform(self):
        rows = {str(i): f"u{i}" for i in range(1, 10)}
        profiles = {
            str(i): {"username": f"u{i}", "avatar": f"https://pbs.twimg.com/p/{i}.jpg", "has_avatar": True}
            for i in range(1, 10)
        }
        self._seed_platform("x", "200", "bob", "following", rows, profiles)
        fake_download = Mock(return_value=(None, False))
        store = AvatarSQLiteArchive(
            self.cache / "avatars.sqlite3", self.downloads,
            delay_ms=0, batch_size=20, background=False, downloader=fake_download,
        )
        self.addCleanup(store.close)
        result = store.sync_once(now=1700000000)
        self.assertEqual(result, {"saved": 0, "failed": 5})
        self.assertEqual(fake_download.call_count, 5)

    def test_relationships_api_feature_toggle_and_symlink_rejection(self):
        default_api = RelationshipsAPI(self.downloads, self.cache, env={"AVATAR_LOCAL_ARCHIVE_ENABLED": "0"})
        self.addCleanup(default_api.close)
        self.assertIsInstance(default_api.avatars, AvatarCache)

        sqlite_api = RelationshipsAPI(self.downloads, self.cache, env={"AVATAR_LOCAL_ARCHIVE_ENABLED": "1"})
        self.addCleanup(sqlite_api.close)
        self.assertIsInstance(sqlite_api.avatars, AvatarSQLiteArchive)
        self.assertTrue((self.cache / "avatars.sqlite3").is_file())

        link_dir = self.root / "linked"
        link_dir.mkdir()
        (link_dir / "avatars.sqlite3").symlink_to(self.cache / "avatars.sqlite3")
        with self.assertRaises(OSError):
            AvatarSQLiteArchive(link_dir / "avatars.sqlite3", self.downloads, background=False)

    def test_health_reads_summary_without_waiting_on_lock(self):
        import threading

        store = AvatarSQLiteArchive(self.cache / "avatars.sqlite3", self.downloads, background=False)
        self.addCleanup(store.close)
        locked = threading.Event()
        release = threading.Event()

        def hold_lock():
            with store.lock:
                locked.set()
                release.wait(timeout=5)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(locked.wait(timeout=2))
        try:
            health = store.health()
            self.assertEqual(health["mode"], "sqlite")
            self.assertEqual(health["files"], 0)
        finally:
            release.set()
            holder.join(timeout=2)

    def test_covering_index_no_cross_lock_transaction_and_error_rollback(self):
        self._seed_platform(
            "x", "200", "bob", "following",
            {"1": "u1", "2": "u2"},
            {
                "1": {"username": "u1", "avatar": "https://pbs.twimg.com/p/1.jpg", "has_avatar": True},
                "2": {"username": "u2", "avatar": "https://pbs.twimg.com/p/2.jpg", "has_avatar": True},
            },
        )
        observed_in_tx = []

        def fake_download(platform, url):
            observed_in_tx.append(store.conn.in_transaction)
            return (JPEG_A, "jpg"), False

        store = AvatarSQLiteArchive(
            self.cache / "avatars.sqlite3", self.downloads,
            delay_ms=0, batch_size=10, background=False, downloader=fake_download,
        )
        self.addCleanup(store.close)
        result = store.sync_once(now=1700000000)
        self.assertEqual(result, {"saved": 2, "failed": 0})
        self.assertEqual(observed_in_tx, [False, False])
        self.assertFalse(store.conn.in_transaction)

        with closing(sqlite3.connect(self.cache / "avatars.sqlite3")) as db:
            plan = " ".join(
                row[3] for row in db.execute(
                    "EXPLAIN QUERY PLAN SELECT platform, COUNT(*), COALESCE(SUM(size), 0) FROM avatars GROUP BY platform"
                )
            )
            self.assertIn("idx_avatars_platform_size", plan)
            source_plan = " ".join(
                row[3] for row in db.execute(
                    "EXPLAIN QUERY PLAN SELECT account_id, source_key FROM avatars WHERE platform=?",
                    ("x",),
                )
            )
            self.assertIn("idx_avatars_platform_account_source", source_plan)

        # Simulate SQLite error mid-batch and verify rollback clears dirty transaction state.
        store.conn.execute("CREATE TEMP TRIGGER fail_second_avatar BEFORE INSERT ON avatars WHEN NEW.account_id = '99' BEGIN SELECT RAISE(ABORT, 'boom'); END;")
        batch = [
            ("ok", "x", "98", JPEG_A, "jpg", "https://pbs.twimg.com/p/98.jpg", 1700000001),
            ("ok", "x", "99", JPEG_B, "jpg", "https://pbs.twimg.com/p/99.jpg", 1700000001),
        ]
        self.assertEqual(store._flush_batch(batch), (0, 0, False))
        self.assertFalse(store.conn.in_transaction)
        self.assertIsNone(store._read_existing("x", "98"))

    def test_open_archive_db_uses_memory_temp_store_for_legacy_index_migration(self):
        db_path = self.cache / "avatars.sqlite3"
        with closing(sqlite3.connect(db_path)) as legacy:
            legacy.execute("PRAGMA journal_mode=WAL")
            legacy.executescript("""
                CREATE TABLE avatars (
                    platform TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    suffix TEXT NOT NULL,
                    data BLOB NOT NULL,
                    size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    fetched_at INTEGER NOT NULL,
                    PRIMARY KEY (platform, account_id)
                );
                CREATE INDEX idx_avatars_platform_size ON avatars(platform, size);
            """)
            legacy.executemany(
                "INSERT INTO avatars VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("x", str(i), "jpg", JPEG_A, len(JPEG_A), f"{i:064x}", f"{i:032x}", 1700000000)
                    for i in range(1, 50)
                ],
            )
            legacy.commit()

        store = AvatarSQLiteArchive(db_path, self.downloads, background=False)
        self.addCleanup(store.close)
        # PRAGMA temp_store == 2 (MEMORY) avoids disk temp files in read-only containers during CREATE INDEX.
        self.assertEqual(store.conn.execute("PRAGMA temp_store").fetchone()[0], 2)
        plan = " ".join(
            row[3] for row in store.conn.execute(
                "EXPLAIN QUERY PLAN SELECT account_id, source_key FROM avatars WHERE platform=?",
                ("x",),
            )
        )
        self.assertIn("idx_avatars_platform_account_source", plan)
        self.assertEqual(store.health()["byPlatform"]["x"], 49)
