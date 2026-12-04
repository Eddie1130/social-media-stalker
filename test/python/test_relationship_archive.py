import asyncio
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[2]
for _dir in (ROOT / "shared", ROOT / "x_worker", ROOT):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

from relationship_archive import Scan, save
from x_relationships import POOL_EXHAUSTED, bottom_cursor, collect, observed_api, relationship_entries
from tiktok.catalog_relationships import RelationshipScan, fetch_relationship_scan


class RelationshipsTest(unittest.TestCase):
    def test_partial_does_not_change_baseline(self):
        with tempfile.TemporaryDirectory() as root:
            def record(rows, expected, complete=True, kind="followers"):
                return save(root, "instagram", "watched", kind, "100", expected, rows, complete)

            self.assertTrue(record({"1": "old", "2": "removed"}, 2))
            self.assertFalse(record({}, 2))
            self.assertTrue(record({"3": "following"}, 1, kind="following"))
            self.assertTrue(record({"1": "new", "3": "added"}, 2))
            with closing(sqlite3.connect(Path(root) / "relationships/instagram.sqlite3")) as db:
                statuses = db.execute("SELECT complete FROM snapshots ORDER BY id").fetchall()
                changes = db.execute("SELECT snapshot_id, account_id, action FROM changes ORDER BY account_id").fetchall()
            self.assertEqual(statuses, [(1,), (0,), (1,), (1,)])
            self.assertEqual(changes, [(4, "1", "renamed"), (4, "2", "removed"), (4, "3", "added")])

    def test_scan_rejects_cycle_and_truncation(self):
        def page(cursor, more, users, expected=3):
            return {"userId": "99", "expected": expected,
                    "items": [{"id": str(i), "username": str(i)} for i in users],
                    "hasMore": more, "cursor": cursor}

        scan = Scan()
        self.assertIsNone(scan.add(page("10", True, [1, 2])))
        self.assertIsNone(scan.add(page("20", True, [2, 3])))
        self.assertEqual(scan.add(page("10", True, [3])), "partial")
        self.assertEqual(Scan().add(page("", False, [1])), "partial")
        scan = Scan()
        self.assertIsNone(scan.add(page("10", True, [1, 2])))
        self.assertEqual(scan.add(page("", False, [2, 3])), "complete")

    def test_x_archives_both_directions_and_marks_interrupted_list_partial(self):
        class Client:
            async def user_by_login(self, name):
                return SimpleNamespace(id=90071992547409999, username=name, followersCount=2, friendsCount=1)

            @staticmethod
            def page(uid, username):
                value = {"__typename": "TimelineUser", "user_results": {
                    "result": {"rest_id": str(uid), "core": {"screen_name": username}}}}
                return SimpleNamespace(json=lambda: {"data": value})

            async def followers_raw(self, uid):
                yield self.page(1, "first")
                raise TimeoutError()

            async def following_raw(self, uid):
                yield self.page(2, "second")

        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(asyncio.run(collect(Client(), root, "watched")))
            with closing(sqlite3.connect(Path(root) / "relationships/x.sqlite3")) as db:
                rows = db.execute("SELECT kind, complete, target_id FROM snapshots ORDER BY id").fetchall()
            self.assertEqual(rows, [("followers", 0, "90071992547409999"), ("following", 1, "90071992547409999")])

    def test_tiktok_uses_direction_and_platform_cursor(self):
        def scan_dialog(kind, sec_uid, scan):
            self.assertEqual((kind, sec_uid), ("following", "secure"))
            for request, cursor, more, user_id in (("0", "17", True, "100"), ("17", "0", False, "101")):
                reason = scan.add_response({"minCursor": [request]}, SimpleNamespace(status=200,
                    body=lambda: json.dumps({"statusCode": 0, "hasMore": more, "minCursor": cursor,
                        "userList": [{"user": {"id": user_id, "uniqueId": "member" + user_id}}]}).encode()))
            return reason

        profile = {"id": "999", "secUid": "secure"}
        result = fetch_relationship_scan(SimpleNamespace(relationship_dialog_scan=scan_dialog), profile,
                                         {"stats": {"followingCount": "20"}}, "following")
        self.assertEqual(result["expected"], 20)
        self.assertEqual(result["rows"], {"100": "member100", "101": "member101"})

    def test_x_retains_verified_unavailable_ids(self):
        node = {"entryId": "user-123",
                "content": {"itemContent": {"__typename": "TimelineUser",
                    "user_results": {"result": {"__typename": "UserUnavailable"}}}}}
        self.assertEqual(list(relationship_entries(node)), [("123", None)])
        node["entryId"] = "cursor-123"
        self.assertEqual(list(relationship_entries(node)), [])
        with tempfile.TemporaryDirectory() as root:
            self.assertTrue(save(root, "x", "watched", "followers", "100", 1, {"123": None}, True))
            self.assertTrue(save(root, "x", "watched", "followers", "100", 1, {"123": "visible"}, True))
            with closing(sqlite3.connect(Path(root) / "relationships/x.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM changes").fetchone(), (0,))

    def test_x_resumes_cursor_after_account_pool_limit(self):
        class NoAccountError(Exception):
            pass

        class Client:
            resumed = None
            following_calls = 0

            async def user_by_login(self, name):
                return SimpleNamespace(id=100, username=name, followersCount=2, friendsCount=0)

            @staticmethod
            def page(uid, cursor=None):
                return SimpleNamespace(json=lambda: {"data": [
                    {"__typename": "TimelineUser", "user_results": {"result": {
                        "rest_id": str(uid), "core": {"screen_name": "member" + str(uid)}}}},
                    {"cursorType": "Bottom", "value": cursor},
                ]})

            async def followers_raw(self, uid, kv=None):
                if not kv:
                    yield self.page(1, "next")
                    raise NoAccountError()
                self.resumed = kv
                yield self.page(2)

            async def following_raw(self, uid):
                self.following_calls += 1
                return
                yield

        with tempfile.TemporaryDirectory() as root:
            client = Client()
            self.assertIs(asyncio.run(collect(client, root, "watched", state=root)), POOL_EXHAUSTED)
            self.assertTrue(asyncio.run(collect(client, root, "watched", state=root)))
            self.assertEqual(client.resumed, {"cursor": "next"})
            self.assertEqual(client.following_calls, 1)
            self.assertFalse((Path(root) / "relationships/100-followers.json").exists())


    def test_tiktok_empty_response_preserves_expected_count_as_partial(self):
        scan = RelationshipScan("followers")
        reason = scan.add_response({}, SimpleNamespace(status=200, body=lambda: b""))
        result = scan.result("999", 120, reason)
        self.assertEqual(result["scanStatus"], "partial")
        self.assertEqual(result["expected"], 120)
        self.assertEqual(result["diagnostics"]["reason"], "empty_response")

    def test_x_does_not_treat_end_instruction_with_live_cursor_as_final(self):
        class Client:
            async def user_by_login(self, name):
                return SimpleNamespace(id=100, username=name, followersCount=2, friendsCount=0)

            async def followers_raw(self, uid):
                data = [{"__typename": "TimelineUser", "user_results": {
                    "result": {"rest_id": "1", "core": {"screen_name": "member"}}}},
                    {"cursorType": "Bottom", "value": "still-present"},
                    {"type": "TimelineTerminateTimeline", "direction": "Bottom"}]
                yield SimpleNamespace(json=lambda: {"data": data})

            async def following_raw(self, uid):
                return
                yield

        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(asyncio.run(collect(Client(), root, "watched")))
            with closing(sqlite3.connect(Path(root) / "relationships/x.sqlite3")) as db:
                row = db.execute("SELECT complete, details FROM snapshots JOIN snapshot_diagnostics "
                                 "ON id=snapshot_id WHERE kind='followers'").fetchone()
            self.assertEqual(row[0], 0)
            self.assertEqual(json.loads(row[1])["reason"], "cursor_unconfirmed")

    def test_x_observes_end_on_filtered_out_metadata_page(self):
        class Client:
            def _gql_entries(self, response):
                return []

            def _get_cursor(self, response):
                return bottom_cursor(response)

            async def user_by_login(self, name):
                return SimpleNamespace(id=100, username=name, followersCount=1, friendsCount=0)

            async def followers_raw(self, uid):
                data = [{"__typename": "TimelineUser", "user_results": {"result": {
                    "rest_id": "1", "core": {"screen_name": "member"}}}},
                    {"cursorType": "Bottom", "value": "continue"}]
                yield SimpleNamespace(json=lambda: {"data": data})
                self._gql_entries({"data": {"type": "TimelineTerminateTimeline", "direction": "Bottom"}})

            async def following_raw(self, uid):
                self._gql_entries({"data": {"instructions": []}})
                return
                yield

        with tempfile.TemporaryDirectory() as root:
            self.assertTrue(asyncio.run(collect(observed_api(Client)(), root, "watched")))
            with closing(sqlite3.connect(Path(root) / "relationships/x.sqlite3")) as db:
                row = db.execute("SELECT details FROM snapshots JOIN snapshot_diagnostics "
                                 "ON id=snapshot_id WHERE kind='followers'").fetchone()
            self.assertEqual(json.loads(row[0])["reason"], "explicit_end")

    def test_x_distinguishes_unconfirmed_pagination_stops(self):
        class Client:
            def __init__(self, stopped):
                self.stopped = stopped

            def _gql_entries(self, response):
                return []

            def _get_cursor(self, response):
                return bottom_cursor(response)

            def _is_stalled(self, queue, entries, cursor, seen):
                return self.stopped == "cursor_repeated"

            async def user_by_login(self, name):
                return SimpleNamespace(id=100, username=name, followersCount=2, friendsCount=0)

            async def followers_raw(self, uid):
                member = {"__typename": "TimelineUser", "user_results": {
                    "result": {"rest_id": "1", "core": {"screen_name": "member"}}}}
                cursor = {"cursorType": "Bottom", "value": "continue"}
                first_frame = {"data": [member, cursor]}
                self._gql_entries(first_frame)
                yield SimpleNamespace(json=lambda: first_frame)
                frame = {"data": {} if self.stopped == "cursorless_filtered_response" else cursor}
                for _ in range(3 if self.stopped == "empty_pages_with_cursor" else 1):
                    self._gql_entries(frame)
                self._is_stalled("Followers", [], self._get_cursor(frame), set())

            async def following_raw(self, uid):
                return
                yield

        for reason in ("cursor_repeated", "empty_pages_with_cursor", "cursorless_filtered_response"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as root:
                self.assertFalse(asyncio.run(collect(observed_api(Client)(reason), root, "watched")))
                with closing(sqlite3.connect(Path(root) / "relationships/x.sqlite3")) as db:
                    complete, details = db.execute(
                        "SELECT complete, details FROM snapshots JOIN snapshot_diagnostics "
                        "ON id=snapshot_id WHERE kind='followers'").fetchone()
                self.assertEqual(complete, 0)
                diagnostic = json.loads(details)
                self.assertEqual(diagnostic["reason"], reason)
                self.assertFalse(diagnostic["wire"]["earlierExplicitEnd"])
                self.assertFalse(diagnostic["wire"]["explicitEnd"])
                self.assertNotIn("continue", details)

    def test_x_can_continue_past_filtered_pages_to_recover_members(self):
        class Client:
            def __init__(self):
                self.starts = []

            def _gql_entries(self, response):
                return response.get("members", [])

            def _get_cursor(self, response):
                return bottom_cursor(response)

            async def user_by_login(self, name):
                return SimpleNamespace(id=100, username=name, followersCount=2, friendsCount=0)

            async def followers_raw(self, uid, kv=None):
                self.starts.append(kv)
                member_id = "2" if kv else "1"
                member = {"__typename": "TimelineUser", "user_results": {
                    "result": {"rest_id": member_id, "core": {"screen_name": "user" + member_id}}}}
                data = [member] if kv else [member, {"cursorType": "Bottom", "value": "member-page"}]
                frame = {"data": data, "members": [member]}
                self._gql_entries(frame)
                yield SimpleNamespace(json=lambda: frame)
                if not kv:
                    for value in ("empty-1", "empty-2", "empty-3"):
                        self._gql_entries({"data": {"cursorType": "Bottom", "value": value}})

            async def following_raw(self, uid):
                self._gql_entries({"data": {"instructions": []}})
                return
                yield

        with tempfile.TemporaryDirectory() as root:
            client = observed_api(Client)()
            self.assertTrue(asyncio.run(collect(client, root, "watched")))
            self.assertEqual(client.starts, [None, {"cursor": "empty-3"}])
            with closing(sqlite3.connect(Path(root) / "relationships/x.sqlite3")) as db:
                complete, members, details = db.execute(
                    "SELECT complete, members, details FROM snapshots JOIN snapshot_diagnostics "
                    "ON id=snapshot_id WHERE kind='followers'").fetchone()
            self.assertEqual(complete, 1)
            self.assertEqual(json.loads(members), {"1": "user1", "2": "user2"})
            self.assertEqual(json.loads(details)["wire"]["emptyTailResumes"], 1)
            self.assertNotIn("empty-3", details)
