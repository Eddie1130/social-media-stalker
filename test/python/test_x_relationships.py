import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "x_worker"))
import x_relationships as relationships


END = {"type": "TimelineTerminateTimeline", "direction": "Bottom"}


class NoAccountError(Exception):
    pass


def user(uid, **profile):
    return {"__typename": "TimelineUser", "user_results": {"result": {"rest_id": str(uid), **profile}}}


def page(*members, cursor=None, end=False, errors=False):
    instructions = [{"type": "TimelineAddEntries", "entries": list(members)}]
    if cursor:
        instructions.append({"cursorType": "Bottom", "value": cursor})
    if end:
        instructions.append(END)
    return {"data": {"timeline": {"instructions": instructions}}, **({"errors": [{"code": 1}]} if errors else {})}


class FakeAPI:
    """Model the pinned client's filtered-page loop without an account or network."""

    def __init__(self, pages, expected=1):
        self.pages = pages
        self.expected = expected
        self.requests = []
        self.frames = 0

    async def user_by_login(self, name):
        return SimpleNamespace(id=100, username=name, followersCount=self.expected, friendsCount=0)

    def _gql_entries(self, response):
        return response["data"]["timeline"]["instructions"][0]["entries"]

    def _get_cursor(self, response):
        return relationships.bottom_cursor(response)

    def _is_end(self, response, queue, entries, cursor, count, limit):
        return (response if entries else None), count + len(entries), cursor is not None

    async def followers_raw(self, uid, kv=None):
        self.requests.append(kv)
        for response in self.pages:
            if isinstance(response, Exception):
                raise response
            self.frames += 1
            entries = self._gql_entries(response)
            cursor = self._get_cursor(response)
            response, _, active = self._is_end(response, "Followers", entries, cursor, 0, -1)
            if response:
                yield SimpleNamespace(json=lambda: response)
            if not active:
                return

    async def following_raw(self, uid, kv=None):
        self._gql_entries(page())
        return
        yield


class XRelationshipTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "downloads"
        self.state = Path(folder.name) / "state"
        self.database = self.root / "relationships/x.sqlite3"
        self.checkpoint = self.state / "relationships/100-followers.json"
        self.pending = self.state / "relationships/observation-watched-followers.json"

    def collect(self, pages, expected=1, page_size=20):
        api = relationships.observed_api(FakeAPI)(pages, expected)
        result = asyncio.run(relationships.collect(api, self.root, "watched", state=self.state, page_size=page_size))
        return result, api

    def query(self, sql):
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as database:
            return database.execute(sql).fetchall()

    def test_live_2026_relationship_counts_and_tweet_counts_are_archived(self):
        row = user(
            3,
            core={"screen_name": "carol", "name": "Carol", "created_at": "Wed Jan 05 12:34:56 +0000 2022"},
            profile_bio={"description": "Live bio"},
            avatar={"image_url": "https://pbs.twimg.com/profile_images/3/c.jpg"},
            verification={"verified": False},
            privacy={"protected": False},
            relationship_counts={"followers": 1234, "following": 56},
            tweet_counts={"tweets": 789, "media_tweets": 45},
        )
        success, _api = self.collect([page(row, end=True)], expected=1)
        self.assertTrue(success)
        stored = json.loads(self.query("SELECT data FROM member_profiles WHERE account_id='3'")[0][0])
        self.assertEqual(
            {k: stored[k] for k in ("username", "name", "bio", "followers", "following", "posts", "verified", "is_private", "has_avatar", "has_bio")},
            {
                "username": "carol", "name": "Carol", "bio": "Live bio",
                "followers": 1234, "following": 56, "posts": 789,
                "verified": False, "is_private": False, "has_avatar": True, "has_bio": True,
            },
        )

    def test_explicit_end_stops_after_first_empty_page_and_archives_profile_fields(self):
        modern = user(1, core={"screen_name": "alice", "name": "Alice", "created_at": "2022-01-05T12:34:56+08:00"},
                      profile_bio={"description": "Example"}, avatar={"image_url": "https://pbs.twimg.com/profile_images/1/a.jpg"},
                      verification={"verified": True}, privacy={"protected": False},
                      public_metrics={"followers_count": 2, "following_count": 3, "tweet_count": 4, "listed_count": 5})
        legacy = user(2, legacy={"screen_name": "bob", "name": "Bob", "created_at": "Wed Jan 05 12:34:56 +0000 2022",
                    "description": " ", "profile_image_url_https": "https://abs.twimg.com/default_profile_images/default.jpg",
                    "followers_count": 0, "friends_count": 0, "statuses_count": 0, "listed_count": 0,
                    "verified": False, "protected": False})
        success, api = self.collect([page(modern, cursor="next", end=True), page(legacy, cursor="tail"),
                                     page(cursor="still-present"), page(cursor="never-read")], expected=2, page_size=100)
        self.assertTrue(success)
        self.assertEqual(api.frames, 3)
        self.assertEqual(api.requests, [{"count": 100}])
        row = self.query("SELECT completeness, details FROM snapshots JOIN snapshot_diagnostics ON id=snapshot_id "
                         "WHERE kind='followers'")[0]
        self.assertEqual(row[0], "exact")
        self.assertEqual(json.loads(row[1])["wire"]["emptyTail"], 1)
        self.assertEqual(json.loads(row[1])["reason"], "explicit_end")
        modern_fields, legacy_fields = [json.loads(row[0]) for row in self.query("SELECT data FROM member_profiles ORDER BY account_id")]
        self.assertEqual({key: modern_fields[key] for key in (
            "username", "name", "bio", "avatar", "created_at", "followers", "following", "posts", "listed",
            "verified", "is_private", "has_avatar", "has_bio")}, {
            "username": "alice", "name": "Alice", "bio": "Example", "avatar": "https://pbs.twimg.com/profile_images/1/a.jpg",
            "created_at": "2022-01-05T04:34:56+00:00", "followers": 2, "following": 3, "posts": 4, "listed": 5,
            "verified": True, "is_private": False, "has_avatar": True, "has_bio": True,
        })
        self.assertEqual(legacy_fields["created_at"], "2022-01-05T12:34:56+00:00")
        self.assertTrue(all(type(legacy_fields[field]) is int and legacy_fields[field] == 0
                            for field in ("followers", "following", "posts", "listed")))
        self.assertTrue(all(legacy_fields[field] is False for field in ("verified", "is_private", "has_avatar", "has_bio")))

    def test_graphql_errors_remain_partial_after_resume_and_cursor_checkpoint_does_not_publish(self):
        member = user(1, core={"screen_name": "alice", "name": "Alice"})
        result, _ = self.collect([page(member, cursor="next", end=True, errors=True), NoAccountError()])
        self.assertIs(result, relationships.POOL_EXHAUSTED)
        self.assertEqual(self.query("SELECT kind FROM snapshots"), [("following",)])
        saved = json.loads(self.checkpoint.read_text())
        self.assertTrue(saved["hadErrors"])
        self.assertEqual(saved["profiles"]["1"]["name"], "Alice")
        result, api = self.collect([page(cursor="tail"), page(cursor="never-read")], page_size=100)
        self.assertFalse(result)
        self.assertEqual(api.requests, [{"count": 100, "cursor": "next"}])
        self.assertEqual(api.frames, 1)
        self.assertEqual(self.query("SELECT completeness FROM snapshots WHERE kind='followers'"), [("partial",)])
        self.assertFalse(self.checkpoint.exists())

    def test_failed_commit_replays_same_observation_after_commit_or_before_it(self):
        member = user(1, core={"screen_name": "alice"})
        pages = [page(member, end=True)]
        actual_save = relationships.save
        with patch.object(relationships, "save", side_effect=sqlite3.OperationalError("fixture")):
            with self.assertRaises(sqlite3.OperationalError):
                self.collect(pages)
        observation = json.loads(self.pending.read_text())["observation"]
        self.assertRegex(observation["id"], r"^[a-f0-9]{32}$")

        def commit_with_interrupted_ack(*args, **kwargs):
            self.assertEqual(kwargs["observation_id"], observation["id"])
            actual_save(*args, **kwargs)
            raise sqlite3.OperationalError("fixture")

        with patch.object(relationships, "save", side_effect=commit_with_interrupted_ack):
            with self.assertRaises(sqlite3.OperationalError):
                self.collect([])
        self.assertTrue(self.pending.exists())
        with patch.object(FakeAPI, "user_by_login", side_effect=NoAccountError):
            with self.assertRaises(NoAccountError):
                self.collect([])
        self.assertFalse(self.pending.exists())
        success, api = self.collect([])
        self.assertTrue(success)
        self.assertEqual(api.requests, [])
        self.assertEqual(self.query("SELECT count(*) FROM snapshots WHERE kind='followers'"), [(1,)])

    def test_checkpoint_expiration_uses_last_progress_and_keeps_pending_observation(self):
        self.checkpoint.parent.mkdir(parents=True)
        self.checkpoint.write_text(json.dumps({"cursor": "next", "lastProgressAt": 1}))
        with patch.object(relationships.time, "time", return_value=relationships.CHECKPOINT_TTL + 2):
            self.assertEqual(relationships.resume_checkpoint(self.checkpoint), {})
            self.checkpoint.write_text(json.dumps({"observation": {"id": "fixture"}, "lastProgressAt": 1}))
            self.assertIn("observation", relationships.resume_checkpoint(self.checkpoint))

    def test_empty_transport_without_timeline_stays_partial_even_when_target_count_is_zero(self):
        success, _ = self.collect([], expected=0)
        self.assertFalse(success)
        self.assertEqual(self.query("SELECT completeness FROM snapshots WHERE kind='followers'"), [("partial",)])

    def test_independent_following_daily_and_followers_weekly_or_manual_intervals(self):
        member = user(1, core={"screen_name": "alice"})
        success, _ = self.collect([page(member, end=True)], expected=1)
        self.assertTrue(success)
        self.assertEqual(len(self.query("SELECT id FROM snapshots WHERE kind='followers'")), 1)
        self.assertEqual(len(self.query("SELECT id FROM snapshots WHERE kind='following'")), 1)

        # Simulate 25 hours later: following is due again, followers is still within 7-day window
        two_days_ago = int(relationships.time.time()) - 25 * 3600
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("UPDATE snapshots SET observed_at = ?", (two_days_ago,))
            db.commit()
        api = relationships.observed_api(FakeAPI)([page(member, end=True)], expected=1)
        result = asyncio.run(
            relationships.collect(
                api, self.root, "watched", state=self.state,
                following_interval=relationships.DAY,
                followers_interval=7 * relationships.DAY,
            )
        )
        self.assertTrue(result)
        self.assertEqual(api.requests, [])  # followers skipped; only following ran
        self.assertEqual(len(self.query("SELECT id FROM snapshots WHERE kind='followers'")), 1)
        self.assertEqual(len(self.query("SELECT id FROM snapshots WHERE kind='following'")), 2)

        # followers_interval=0 disables automatic followers scans, while explicit kinds=('followers',) runs manually
        api_auto = relationships.observed_api(FakeAPI)([page(member, end=True)], expected=1)
        self.assertTrue(asyncio.run(relationships.collect(api_auto, self.root, "watched", state=self.state, followers_interval=0)))
        self.assertEqual(api_auto.requests, [])
        api_manual = relationships.observed_api(FakeAPI)([page(member, end=True)], expected=1)
        self.assertTrue(asyncio.run(relationships.collect(api_manual, self.root, "watched", state=self.state, kinds=("followers",), followers_interval=0)))
        self.assertEqual(len(api_manual.requests), 1)
        self.assertEqual(len(self.query("SELECT id FROM snapshots WHERE kind='followers'")), 2)

    def test_daily_page_budget_checkpoints_and_resumes_cleanly(self):
        first = user(1, core={"screen_name": "alice"})
        second = user(2, core={"screen_name": "bob"})
        api = relationships.observed_api(FakeAPI)(
            [page(first, cursor="c1"), page(second, end=True)],
            expected=2,
        )
        result = asyncio.run(
            relationships.collect(
                api, self.root, "watched", state=self.state,
                kinds=("followers",), daily_page_budget=1,
            )
        )
        self.assertIs(result, relationships.DAILY_BUDGET_REACHED)
        self.assertTrue(self.checkpoint.exists())
        saved = json.loads(self.checkpoint.read_text())
        self.assertEqual(saved["cursor"], "c1")
        self.assertEqual(saved["rows"], {"1": "alice"})

        # Next day (higher budget): resumes from c1 and completes exact snapshot
        api2 = relationships.observed_api(FakeAPI)([page(second, end=True)], expected=2)
        result2 = asyncio.run(
            relationships.collect(
                api2, self.root, "watched", state=self.state,
                kinds=("followers",), daily_page_budget=10,
            )
        )
        self.assertTrue(result2)
        self.assertEqual(api2.requests, [{"cursor": "c1"}])
        self.assertFalse(self.checkpoint.exists())

    def test_abort_req_error_signals_suspected_ban(self):
        class AbortReqError(Exception):
            pass

        api = relationships.observed_api(FakeAPI)([AbortReqError("Failed to get XClIdGen")], expected=1)
        result = asyncio.run(
            relationships.collect(api, self.root, "watched", state=self.state, kinds=("followers",))
        )
        self.assertIs(result, relationships.ACCOUNT_SUSPECTED_BANNED)

    def test_cursor_cycle_stops_and_corrupt_or_null_details_are_safe(self):
        first = user(1, core={"screen_name": "alice"})
        second = user(2, core={"screen_name": "bob"})
        # A -> B -> A cursor cycle must halt instead of looping forever
        success, api = self.collect(
            [page(first, cursor="A"), page(second, cursor="B"), page(first, cursor="A"), page(second, cursor="B")],
            expected=2,
        )
        self.assertFalse(success)
        self.assertEqual(api.frames, 3)
        details = json.loads(
            self.query(
                "SELECT details FROM snapshots JOIN snapshot_diagnostics ON id=snapshot_id WHERE kind='followers' ORDER BY id DESC LIMIT 1"
            )[0][0]
        )
        self.assertEqual(details["reason"], "cursor_repeated")

        # resume_checkpoint tolerates corrupt JSON and rejects symlinks
        self.checkpoint.parent.mkdir(parents=True, exist_ok=True)
        self.checkpoint.write_text("{corrupt", encoding="utf-8")
        self.assertEqual(relationships.resume_checkpoint(self.checkpoint), {})
        self.assertFalse(self.checkpoint.exists())
        target = self.checkpoint.parent / "target.json"
        target.write_text("{}", encoding="utf-8")
        self.checkpoint.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "X_UNSAFE_PATH"):
            relationships.resume_checkpoint(self.checkpoint)

        # recent_finished_directions safely ignores malformed or NULL details
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("UPDATE snapshot_diagnostics SET details = '{broken'")
            db.commit()
        self.assertEqual(relationships.recent_finished_directions(self.root, "100"), {})
        alt_root = self.root / "null_details_case"
        alt_db = alt_root / "relationships" / "x.sqlite3"
        alt_db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(alt_db)) as db:
            db.execute("CREATE TABLE snapshots(id INTEGER PRIMARY KEY, target_id TEXT, kind TEXT, complete INTEGER, observed_at INTEGER)")
            db.execute("CREATE TABLE snapshot_diagnostics(snapshot_id INTEGER, details TEXT)")
            db.execute("INSERT INTO snapshots VALUES(1, '100', 'followers', 1, ?)", (int(relationships.time.time()),))
            db.execute("INSERT INTO snapshot_diagnostics VALUES(1, NULL)")
            db.commit()
        self.assertEqual(relationships.recent_finished_directions(alt_root, "100"), {})

    def test_main_defers_cleanly_when_pool_active_is_zero_and_still_replays_pending_observation(self):
        accounts_db = self.state / "accounts.db"
        accounts_db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(accounts_db)) as conn:
            conn.execute("CREATE TABLE accounts(username TEXT, active INTEGER, locks TEXT)")
            conn.executemany("INSERT INTO accounts VALUES(?,?,?)", [("a1", 0, "{}"), ("a2", 0, "{}"), ("a3", 0, "{}")])
            conn.commit()

        # Existing mid-scan cursor checkpoint must be preserved untouched while active=0
        self.checkpoint.parent.mkdir(parents=True, exist_ok=True)
        checkpoint_payload = {"expected": 10, "cursor": "cur-keep", "rows": {"1": "alice"}, "profiles": {}, "lastProgressAt": int(relationships.time.time())}
        self.checkpoint.write_text(json.dumps(checkpoint_payload), encoding="utf-8")

        rc = relationships.main(["watched", str(self.root), str(accounts_db), str(self.state)])
        self.assertEqual(rc, 4)
        self.assertFalse(self.database.exists(), "must not create incomplete snapshot while pool active=0")
        self.assertEqual(json.loads(self.checkpoint.read_text(encoding="utf-8"))["cursor"], "cur-keep")

        # An already-finished pending observation still commits cleanly even when active=0 (no silent data loss)
        pending_payload = {
            "target": "100",
            "expected": 1,
            "rows": {"1": "alice"},
            "profiles": {},
            "hadErrors": False,
            "observation": {
                "id": "a" * 32,
                "scanStatus": "exhausted",
                "diagnostics": {"pages": 1, "rawRows": 1, "reason": "explicit_end"},
            },
        }
        self.pending.write_text(json.dumps(pending_payload), encoding="utf-8")
        rc2 = relationships.main(["watched", str(self.root), str(accounts_db), str(self.state)])
        self.assertEqual(rc2, 4)
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.query("SELECT completeness FROM snapshots WHERE kind='followers'"), [("exact",)])
