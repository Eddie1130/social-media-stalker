import codecs
from contextlib import closing
import csv
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.relationship_archive import save, update_profiles
from shared.relationship_export import (
    enrichment_candidates, list_targets, open_database, read_avatar, read_relationships, render_csv,
)


class RelationshipArchiveLifecycleTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.file = self.root / "relationships/instagram.sqlite3"

    def save(self, rows, expected, kind="followers", **kwargs):
        return save(self.root, "instagram", "watched", kind, "100", expected, rows, **kwargs)

    def test_preserves_legacy_reads_and_migrates_existing_snapshots(self):
        self.file.parent.mkdir()
        with closing(sqlite3.connect(self.file)) as db, db:
            db.executescript("""
                CREATE TABLE snapshots (id INTEGER PRIMARY KEY, target_id TEXT NOT NULL, username TEXT NOT NULL,
                    kind TEXT NOT NULL, observed_at INTEGER NOT NULL, expected INTEGER NOT NULL,
                    complete INTEGER NOT NULL, members TEXT NOT NULL);
                INSERT INTO snapshots VALUES
                    (1,'100','watched','followers',10,2,1,'{"1":"first","2":"second"}'),
                    (2,'100','watched','followers',20,2,0,'{"1":"first"}');
                CREATE TABLE changes (snapshot_id INTEGER NOT NULL, account_id TEXT NOT NULL, action TEXT NOT NULL,
                    username TEXT NOT NULL, previous_username TEXT, PRIMARY KEY(snapshot_id, account_id));
                INSERT INTO changes VALUES(1,'1','added','first',NULL);
            """)
        dataset = read_relationships(self.file, "WATCHED")
        self.assertEqual(list_targets(self.file), [{"id": "100", "username": "watched"}])
        stream = dataset["snapshots"]["followers"]
        self.assertEqual((stream["id"], stream["coverage_ratio"], stream["completeness"]), (1, 1.0, "exact"))
        self.assertEqual(stream["latest_observation"]["coverage_ratio"], 0.5)
        self.assertEqual(dataset["changes"][0]["confidence"], "high")
        self.assertIsNone(read_avatar(self.file, "1"))

        payload = {"root": str(self.root), "platform": "instagram", "name": "watched", "kind": "followers",
                   "target": "100", "expected": 0, "rows": {}, "complete": True}
        result = subprocess.run([sys.executable, str(ROOT / "shared/relationship_archive.py")], check=True,
                                input=json.dumps(payload), text=True, capture_output=True)
        self.assertEqual(json.loads(result.stdout), {"complete": True})
        self.assertTrue(self.save({}, 0, complete=True))
        with closing(open_database(self.file)) as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT completeness,coverage_ratio FROM snapshots")],
                             [("exact", 1.0), ("partial", 0.5), ("exact", 1.0), ("exact", 1.0)])
            self.assertEqual(db.execute("SELECT confidence FROM changes WHERE snapshot_id=1").fetchone()[0], "high")
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM snapshots")

    def test_read_before_initial_writer_commit(self):
        self.file.parent.mkdir()
        self.file.touch()
        self.assertEqual(list_targets(self.file), [])
        self.assertIsNone(read_relationships(self.file, "100"))

    def test_profiles_merge_and_receipts_are_idempotent(self):
        self.assertTrue(self.save({"1": "first"}, 1, scan_status="exhausted", observation_id="first",
                                  profiles={"1": {"followers": 5, "name": "Display", "verified": True,
                                                  "bio": "Description", "detail_source": "enrich",
                                                  "detail_updated_at": 10, "avatar": "https://cdn.example.com/a"}}))
        self.assertTrue(self.save({}, 0, scan_status="exhausted", observation_id="first"))
        with self.assertRaisesRegex(ValueError, "RELATIONSHIP_OBSERVATION_CONFLICT"):
            self.save({}, 0, "following", scan_status="exhausted", observation_id="first")
        self.assertTrue(self.save({"1": "first"}, 1, scan_status="exhausted", observation_id="second",
                                  profiles={"1": {"followers": 0, "verified": False, "name": " ", "bio": None,
                                                  "avatar": "http://cdn.example.com/a", "listed": False,
                                                  "detail_source": "list"}, "2": {"name": "Outsider"}}))
        self.assertEqual(read_avatar(self.file, "1"), "https://cdn.example.com/a")
        dataset = read_relationships(self.file, "100")
        self.assertNotIn("avatar", dataset["profiles"]["1"])
        with closing(open_database(self.file)) as db:
            profile = json.loads(db.execute("SELECT data FROM member_profiles WHERE account_id='1'").fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM snapshots").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM checkpoint_receipts").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM member_profiles").fetchone()[0], 1)
        self.assertEqual(profile["followers"], 0)
        self.assertIs(profile["verified"], False)
        self.assertEqual(profile["name"], "Display")
        self.assertEqual(profile["bio"], "Description")
        self.assertEqual(profile["detail_source"], "enrich")
        self.assertNotIn("listed", profile)

    def test_scan_grades_fail_closed_and_cover_boundaries(self):
        examples = (
            (1, 1, "exhausted", False, "exact"),
            (98, 100, "exhausted", False, "near_complete"),
            (95, 100, "exhausted", False, "near_complete"),
            (105, 100, "exhausted", False, "near_complete"),
            (111, 100, "exhausted", False, "partial"),
            (0, 1, "exhausted", False, "partial"),
            (89, 100, "exhausted", False, "partial"),
            (1, 0, "exhausted", False, "partial"),
            (1, 1, "exhausted", True, "partial"),
            (2, 10, "capped", False, "capped"),
            (0, 5, "privacy_restricted", False, "privacy_restricted"),
            (1, 1, "partial", False, "partial"),
        )
        for count, expected, scan_status, had_errors, grade in examples:
            with self.subTest(grade=grade, scan_status=scan_status, count=count, expected=expected):
                rows = {str(key): f"member{key}" for key in range(1, count + 1)}
                self.assertEqual(self.save(rows, expected, scan_status=scan_status, had_errors=had_errors),
                                 grade in ("exact", "near_complete"))
                with closing(open_database(self.file)) as db:
                    self.assertEqual(db.execute("SELECT completeness FROM snapshots ORDER BY id DESC").fetchone()[0],
                                     grade)
        with closing(open_database(self.file)) as db:
            self.assertIsNone(db.execute("SELECT coverage_ratio FROM snapshots WHERE expected=0").fetchone()[0])
        dataset = read_relationships(self.file, "100")
        self.assertEqual(dataset["snapshots"]["followers"]["completeness"], "partial")

    def test_near_complete_removals_are_debounced(self):
        members = {str(member): f"member{member}" for member in range(1, 11)}
        self.assertTrue(self.save(members, 10, scan_status="exhausted"))
        # First miss is noise. Returning member is renamed, without recording added.
        first_miss = {key: username for key, username in members.items() if key != "1"}
        self.assertTrue(self.save(first_miss, 10, scan_status="exhausted"))
        next_members = {key: username for key, username in members.items() if key not in ("2", "3")}
        next_members["1"] = "renamed"
        next_members["11"] = "added"
        self.assertTrue(self.save(next_members, 10, scan_status="exhausted"))
        self.assertFalse(self.save({}, 10, scan_status="partial"))
        self.assertTrue(self.save(next_members, 10, scan_status="exhausted"))
        self.assertTrue(self.save(next_members, 10, scan_status="exhausted"))
        with closing(open_database(self.file)) as db:
            changes = [tuple(row) for row in db.execute("""
                SELECT snapshot_id,account_id,action,confidence FROM changes ORDER BY snapshot_id,account_id
            """)]
        self.assertEqual(changes, [(3, "1", "renamed", "medium"), (3, "11", "added", "medium"),
                                   (5, "2", "removed", "medium"), (5, "3", "removed", "medium")])

    def test_privacy_snapshot_prevents_fallback_to_older_members(self):
        self.save({"1": "member"}, 1, scan_status="exhausted")
        self.save({}, 1, scan_status="privacy_restricted")
        private = read_relationships(self.file, "100")["snapshots"]["followers"]
        self.assertEqual((private["completeness"], private["members"]), ("privacy_restricted", {}))
        self.save({}, 1, scan_status="partial")
        interrupted = read_relationships(self.file, "100")["snapshots"]["followers"]
        self.assertEqual((interrupted["completeness"], interrupted["members"]), ("partial", {}))

    def test_union_of_multiple_scans_can_qualify_for_debounced_changes(self):
        self.save({"1": "member"}, 1, scan_status="exhausted")
        self.assertTrue(self.save({"2": "added"}, 1, scan_status="exhausted", near_complete_only=True))
        dataset = read_relationships(self.file, "100")
        self.assertEqual(dataset["snapshots"]["followers"]["completeness"], "near_complete")
        self.assertEqual([(change["action"], change["confidence"]) for change in dataset["changes"]],
                         [("added", "medium")])

    def test_csv_and_enrichment_use_interest_and_profile_data(self):
        self.save({"1": "mutual", "2": "follower", "3": "private", "4": "fresh", "5": "unknown"}, 5,
                  scan_status="exhausted", profiles={
                      "1": {"name": "First, Second", "bio": 'line one\n"quoted"', "is_private": False,
                            "avatar": "https://cdn.example.com/a", "followers": 0, "verified": False},
                      "2": {"bio": "=1+1", "is_private": False}, "3": {"is_private": True},
                      "4": {"is_private": False, "followers": 0, "detail_updated_at": 200},
                  })
        self.save({"1": "mutual", "6": "following"}, 2, "following", scan_status="exhausted",
                  profiles={"6": {"is_private": False}})
        self.assertEqual(enrichment_candidates(self.root, "instagram", ["watched"], 100, 10),
                         [{"id": "1", "username": "mutual", "is_private": False},
                          {"id": "6", "username": "following", "is_private": False},
                          {"id": "2", "username": "follower", "is_private": False}])
        self.assertEqual(update_profiles(self.root, "instagram", {
            "1": {"posts": 0, "detail_updated_at": 200}, "99": {"posts": 10}}), {"updated": 1})
        self.assertEqual(enrichment_candidates(self.root, "instagram", ["watched"], 100, 1, ["6"]),
                         [{"id": "2", "username": "follower", "is_private": False}])
        query = {"operation": "enrichment_candidates", "root": str(self.root), "platform": "instagram",
                 "names": ["watched"], "fresh_after": 100, "limit": 1, "excluded_ids": ["6"]}
        result = subprocess.run([sys.executable, str(ROOT / "shared/relationship_archive.py")], check=True,
                                input=json.dumps(query), text=True, capture_output=True)
        self.assertEqual(json.loads(result.stdout), [{"id": "2", "username": "follower", "is_private": False}])
        dataset = read_relationships(self.file, "watched", include_avatars=True)
        contents = render_csv(dataset, "followers")
        self.assertTrue(contents.startswith(codecs.BOM_UTF8))
        reader = csv.DictReader(io.StringIO(contents.decode("utf-8-sig"), newline=""))
        self.assertEqual(reader.fieldnames, ["id", "username", "display_name", "bio", "profile_image_url",
                                             "followers", "following", "posts_count", "listed_count", "created_at",
                                             "verified", "is_private", "has_avatar", "has_bio", "relationship"])
        entries = {row["id"]: row for row in reader}
        self.assertEqual(entries["1"]["relationship"], "mutual")
        self.assertEqual(entries["1"]["display_name"], "First, Second")
        self.assertEqual(entries["1"]["bio"], 'line one\n"quoted"')
        self.assertEqual(entries["1"]["profile_image_url"], "https://cdn.example.com/a")
        self.assertEqual(entries["1"]["verified"], "False")
        self.assertEqual(entries["1"]["followers"], "0")
        self.assertEqual(entries["2"]["bio"], "'=1+1")
        self.assertEqual(entries["2"]["relationship"], "follower")

        destination = self.root / "csv"
        subprocess.run([sys.executable, str(ROOT / "shared/relationship_export.py"), str(self.file), "watched",
                        "--output", str(destination)], check=True)
        self.assertEqual((destination / "watched_followers.csv").read_bytes(), contents)
        summary = json.loads((destination / "watched_summary.json").read_text())
        self.assertEqual(summary["following"]["archived"], 2)
        self.assertEqual(summary["followers"]["completeness"], "exact")
        self.assertNotIn("members", summary["followers"])
