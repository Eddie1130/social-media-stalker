from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from export_service.snapshot import safe_open
from viewer.catalog_index import CatalogIndex


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "downloads"
        self.state = self.base / "watch"
        self.root.mkdir()
        self.state.mkdir()
        self.index = CatalogIndex(self.root, self.state)

    def write(self, root, path, content):
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
        return file

    def ig(self):
        self.write(self.state, "archive-layout.json", {"accounts": {"123": "old_folder"}})
        self.write(self.state, "health.json", {
            "targets": [{"target": "123", "username": "alice", "catalogCoverage": {"officialCounts": {
                "posts": 2, "followers": 0, "source": "profile_query", "token": "test-hidden"}}}],
        })
        assets = {}
        for index in (10, 2, 1):
            path = f"posts/album/{index:02}.jpg"
            self.write(self.root, f"instagram/old_folder/{path}", b"photo")
            assets[str(index)] = {"archiveDone": True, "kind": "post", "parent": "777", "id": str(index),
                                  "relativePath": path, "code": "ABC777", "takenAt": "2026-01-01T15:00:00Z"}
        path = "highlight/group/001_20260101_000001.jpg"
        self.write(self.root, f"instagram/old_folder/{path}", b"highlight")
        assets["highlight"] = {"archiveDone": True, "kind": "highlight", "parent": "highlight:991", "id": "991",
                               "relativePath": path, "title": "  山景  ", "takenAt": "2025-12-31T15:00:00Z"}
        self.write(self.state, "catalog-123.json", {"assets": assets, "captions": {"777": {"text": "  Album garden  "}}})
        self.write(self.root, "instagram/old_folder/posts/album/@eaDir/ignore.jpg", b"ignore")
        self.write(self.root, "instagram/old_folder/posts/album/SYNOFILE_THUMB_preview.jpg", b"ignore")

    def x(self):
        paths = [{"relativePath": "x/alice/media/101_01.jpg"}]
        self.write(self.root, paths[0]["relativePath"], b"photo")
        self.write(self.root, "x/alice/posts/101.json", {
            "result": {"contentId": "101", "kind": "quote", "caption": "Timeline", "files": paths,
                       "url": "https://x.com/alice/status/101?signature=test-hidden"},
            "event": {"publishedAt": "2026-01-02T15:00:00Z", "authorUsername": "alice",
                      "media": [{"sourceId": "101", "index": 1, "altText": "描述 山景"}],
                      "raw": {"quote": {"author": {"screen_name": "bravo"}, "id": "99", "text": "quoted",
                                        "url": "https://x.com/bravo/status/99?sig=test-hidden"}}},
        })
        self.write(self.root, "x/alice/posts/102.json", {
            "result": {"contentId": "102", "kind": "post", "caption": "  \n\t  ", "files": []}, "event": {},
        })
        self.write(self.root, "x/alice/posts/103.json", {
            "result": {"contentId": "103", "kind": "reply", "caption": "Text only", "files": []},
            "event": {"publishedAt": "2026-01-01T14:59:59Z",
                      "raw": {"replying_to": {"username": "bravo", "status": "99"}}},
        })

    def test_archive_groups_accounts_and_dates(self):
        self.ig()
        self.x()
        self.write(self.root, "tiktok/alice/live/20260102_040000_JST_9.mp4", b"recording")
        self.assertFalse(self.index.health()["ready"])
        self.assertTrue(self.index.refresh())
        health = self.index.health()
        self.assertTrue(health["ready"])
        self.assertEqual(health["skippedRecords"], 1)
        self.assertEqual(health["skippedAccounts"], 0)
        self.assertEqual(health["totalPosts"], 5)
        self.assertIsInstance(health["lastSuccess"], int)

        catalog = self.index.current
        account = catalog.account_results("ig")["items"][0]
        self.assertEqual(account["username"], "alice")
        self.assertEqual(account["countsByKind"], {"post": 1, "highlight": 1})
        self.assertEqual(account["officialCounts"], {"posts": 2, "followers": 0, "source": "profile_query"})
        self.assertEqual(account["latestPostAt"], "2026-01-01T15:00:00Z")
        result = catalog.search({"platform": ["ig"], "kind": ["highlight,post"], "sort": ["published_asc"], "limit": ["1"]})
        self.assertTrue(result["hasMore"])
        self.assertEqual(result["total"], 2)
        highlight = result["items"][0]
        self.assertEqual(highlight["meta"]["highlightId"], "highlight:991")
        self.assertEqual(highlight["meta"]["highlightTitle"], "山景")
        gallery = catalog.search({"platform": ["ig"], "mediaType": ["carousel"], "from": ["2026-01-02"],
                                  "to": ["2026-01-02"], "account": ["ALICE"], "q": ["garden"]})
        self.assertEqual(gallery["total"], 1)
        post = gallery["items"][0]
        self.assertEqual([media["filename"] for media in post["media"]], ["01.jpg", "02.jpg", "10.jpg"])
        self.assertEqual(catalog.by_id[post["id"]]["caption"], "Album garden")
        self.assertEqual(post["embedUrl"], "https://www.instagram.com/p/ABC777/embed/")

        result = catalog.search({"platform": ["x"], "hasAlt": ["1"], "q": ["山景"], "sort": ["file_desc"]})
        self.assertEqual(result["facets"]["kinds"], {"quote": 1})
        post = result["items"][0]
        self.assertEqual(post["sourceUrl"], "https://x.com/alice/status/101")
        self.assertEqual(post["meta"]["quotedPost"]["id"], "99")
        self.assertNotIn("test-hidden", json.dumps(post))
        text = catalog.search({"platform": ["x"], "mediaType": ["text"], "to": ["2026-01-01"]})["items"][0]
        self.assertEqual(text["meta"]["replyTo"]["author"], "bravo")
        self.assertEqual(catalog.search({"platform": ["x"], "offset": ["2"], "limit": ["1000"]})["limit"], 100)
        live = catalog.search({"platform": ["tt"], "kind": ["live"]})["items"][0]
        self.assertEqual(live["dateOrigin"], "recorded")
        self.assertEqual(live["publishedAt"], "2026-01-01T19:00:00Z")
        self.assertEqual(live["meta"]["recordedAtJST"], "20260102_040000")

    def test_invalid_query_parameters_are_rejected(self):
        self.assertTrue(self.index.refresh())
        for query in ({"platform": "text"}, {"kind": "not-a-kind"}, {"offset": "-1"}, {"limit": "0"},
                      {"sort": "random"}, {"mediaType": "bad"}, {"hasAlt": "other"}, {"account": "../unsafe"},
                      {"from": "2026-02-30"}, {"from": "2026-01-02", "to": "2026-01-01"}, {"to": "9999-12-31"}):
            with self.subTest(query=query), self.assertRaisesRegex(ValueError, "INVALID_"):
                self.index.current.search({key: [value] for key, value in query.items()})

    def test_post_sorts_cover_time_size_media_and_missing_values(self):
        small = self.write(self.root, "x/alice/media/201_01.jpg", b"12")
        large = self.write(self.root, "x/alice/media/202_01.mp4", b"x" * 100)
        album_a = self.write(self.root, "x/alice/media/203_01.jpg", b"a" * 10)
        album_b = self.write(self.root, "x/alice/media/203_02.jpg", b"b" * 10)
        album_c = self.write(self.root, "x/alice/media/203_03.jpg", b"c" * 10)
        os.utime(small, (1_700_000_300, 1_700_000_300))
        os.utime(large, (1_700_000_100, 1_700_000_100))
        for item in (album_a, album_b, album_c):
            os.utime(item, (1_700_000_200, 1_700_000_200))

        self.write(self.root, "x/alice/posts/201.json", {
            "result": {"contentId": "201", "kind": "post", "caption": "small-newest-file",
                       "files": [{"relativePath": "x/alice/media/201_01.jpg"}]},
            "event": {"publishedAt": "2026-01-02T00:00:00Z"},
        })
        self.write(self.root, "x/alice/posts/202.json", {
            "result": {"contentId": "202", "kind": "post", "caption": "large-oldest-published",
                       "files": [{"relativePath": "x/alice/media/202_01.mp4"}]},
            "event": {"publishedAt": "2026-01-01T00:00:00Z"},
        })
        self.write(self.root, "x/alice/posts/203.json", {
            "result": {"contentId": "203", "kind": "post", "caption": "carousel-newest-published",
                       "files": [{"relativePath": "x/alice/media/203_01.jpg"},
                                 {"relativePath": "x/alice/media/203_02.jpg"},
                                 {"relativePath": "x/alice/media/203_03.jpg"}]},
            "event": {"publishedAt": "2026-01-03T00:00:00Z"},
        })
        self.write(self.root, "x/alice/posts/204.json", {
            "result": {"contentId": "204", "kind": "post", "caption": "text-no-date-a", "files": []},
            "event": {},
        })
        self.write(self.root, "x/alice/posts/205.json", {
            "result": {"contentId": "205", "kind": "post", "caption": "text-no-date-b", "files": []},
            "event": {},
        })

        self.assertTrue(self.index.refresh())
        catalog = self.index.current

        def captions(sort):
            items = catalog.search({"platform": ["x"], "account": ["alice"], "sort": [sort]})["items"]
            return [item["caption"] for item in items]

        self.assertEqual(captions("published_desc")[:3], [
            "carousel-newest-published", "small-newest-file", "large-oldest-published",
        ])
        self.assertEqual(set(captions("published_desc")[3:]), {"text-no-date-a", "text-no-date-b"})
        self.assertEqual(captions("published_asc")[:3], [
            "large-oldest-published", "small-newest-file", "carousel-newest-published",
        ])
        self.assertEqual(set(captions("published_asc")[3:]), {"text-no-date-a", "text-no-date-b"})
        self.assertEqual(captions("file_desc")[:3], [
            "small-newest-file", "carousel-newest-published", "large-oldest-published",
        ])
        self.assertEqual(set(captions("file_desc")[3:]), {"text-no-date-a", "text-no-date-b"})
        self.assertEqual(captions("file_asc")[:3], [
            "large-oldest-published", "carousel-newest-published", "small-newest-file",
        ])
        self.assertEqual(set(captions("file_asc")[3:]), {"text-no-date-a", "text-no-date-b"})
        self.assertEqual(captions("size_desc")[:3], [
            "large-oldest-published", "carousel-newest-published", "small-newest-file",
        ])
        self.assertEqual(set(captions("size_desc")[3:]), {"text-no-date-a", "text-no-date-b"})
        self.assertEqual(captions("size_asc")[:3], [
            "small-newest-file", "carousel-newest-published", "large-oldest-published",
        ])
        self.assertEqual(set(captions("size_asc")[3:]), {"text-no-date-a", "text-no-date-b"})
        self.assertEqual(captions("media_desc")[:3], [
            "carousel-newest-published", "large-oldest-published", "small-newest-file",
        ])
        self.assertEqual(set(captions("media_desc")[3:]), {"text-no-date-a", "text-no-date-b"})
        self.assertEqual(set(captions("media_asc")[:2]), {"text-no-date-a", "text-no-date-b"})
        self.assertEqual(captions("media_asc")[2:], [
            "small-newest-file", "large-oldest-published", "carousel-newest-published",
        ])

    def test_refresh_failure_keeps_previous_catalog(self):
        self.assertTrue(self.index.refresh())
        prior = self.index.current
        last = self.index.health()["lastSuccess"]
        with patch("viewer.catalog_index.build_catalog", side_effect=OSError("test-hidden")):
            self.assertFalse(self.index.refresh())
        self.assertIs(self.index.current, prior)
        self.assertEqual(self.index.health()["lastSuccess"], last)
        self.assertTrue(self.index.health()["lastRefreshFailed"])
        self.assertNotIn("test-hidden", json.dumps(self.index.health()))
        self.assertTrue(self.index.refresh())
        self.assertFalse(self.index.health()["lastRefreshFailed"])

    def test_missing_required_catalog_keeps_last_usable_index(self):
        self.write(self.root, "tiktok/alice/live/20260102_040000_JST_9.mp4", b"recording")
        self.assertTrue(self.index.refresh())
        prior = self.index.current
        self.write(self.state, "tiktok/catalog/catalog.required", {"required": True})
        self.assertFalse(self.index.refresh())
        self.assertIs(self.index.current, prior)
        self.assertTrue(self.index.health()["lastRefreshFailed"])

    def test_excludes_symlinked_archive_media(self):
        outside = self.write(self.base, "outside.jpg", b"private")
        directory = self.root / "x/alice/media"
        directory.mkdir(parents=True)
        os.symlink(outside, directory / "101_01.jpg")
        self.assertTrue(self.index.refresh())
        self.assertEqual(self.index.current.media, {})
        with self.assertRaises(OSError):
            safe_open(self.root, "x/alice/media/101_01.jpg")
        with self.assertRaises(ValueError):
            safe_open(self.root, "../../outside.jpg")

    def test_x_avatars_populate_account_portrait_and_avatar_filter(self):
        self.x()
        older = "x/alice/avatar/00001_20260101_090000_JST_1001.jpg"
        newer = "x/alice/avatar/00002_20260103_090000_JST_2002.jpg"
        banner = "x/alice/header/00001_20260104_090000_JST_1690175171.jpg"
        self.write(self.root, older, b"\xff\xd8\xff\xe0" + b"a" * 16)
        self.write(self.root, newer, b"\xff\xd8\xff\xe0" + b"b" * 16)
        self.write(self.root, banner, b"\xff\xd8\xff\xe0" + b"c" * 16)
        self.write(self.root, "x/alice/avatar/history.json", {
            "version": 1,
            "platform": "x",
            "username": "alice",
            "currentVersion": "2002",
            "versions": [
                {"index": 1, "versionId": "1001", "relativePath": "avatar/00001_20260101_090000_JST_1001.jpg", "detectedAt": 1767225600000},
                {"index": 2, "versionId": "2002", "relativePath": "avatar/00002_20260103_090000_JST_2002.jpg", "detectedAt": 1767398400000},
            ],
            "history": [],
        })
        self.write(self.root, "x/alice/header/history.json", {
            "version": 1,
            "platform": "x",
            "kind": "header",
            "username": "alice",
            "currentVersion": "1690175171",
            "versions": [
                {"index": 1, "versionId": "1690175171", "relativePath": "header/00001_20260104_090000_JST_1690175171.jpg", "detectedAt": 1767484800000},
            ],
            "history": [],
        })
        self.assertTrue(self.index.refresh())
        catalog = self.index.current
        account = catalog.account_results("x")["items"][0]
        self.assertEqual(account["countsByKind"]["avatar"], 2)
        self.assertEqual(account["countsByKind"]["header"], 1)
        self.assertEqual(account["ownMediaPosts"], 1)
        self.assertEqual(account["latestPostAt"], "2026-01-02T15:00:00Z")
        avatars = catalog.search({"platform": ["x"], "account": ["alice"], "kind": ["avatar"], "sort": ["published_desc"]})
        self.assertEqual(avatars["total"], 2)
        self.assertEqual(avatars["items"][0]["sourceUrl"], "https://x.com/alice")
        self.assertIsNone(avatars["items"][0]["embedUrl"])
        self.assertEqual(account["avatarUrl"], avatars["items"][0]["media"][0]["url"])
        headers = catalog.search({"platform": ["x"], "account": ["alice"], "kind": ["header"], "sort": ["published_desc"]})
        self.assertEqual(headers["total"], 1)
        self.assertEqual(account["headerUrl"], headers["items"][0]["media"][0]["url"])

    def test_has_alt_zero_blank_params_and_account_bucket_index(self):
        self.x()
        self.ig()
        self.assertTrue(self.index.refresh())
        catalog = self.index.current

        # hasAlt=0 excludes posts with ALT text and keeps posts without ALT text.
        with_alt = catalog.search({"platform": ["x"], "account": ["alice"], "hasAlt": ["1"]})
        without_alt = catalog.search({"platform": ["x"], "account": ["alice"], "hasAlt": ["0"]})
        self.assertEqual(with_alt["total"], 1)
        self.assertEqual(with_alt["items"][0]["caption"], "Timeline")
        self.assertEqual(without_alt["total"], 1)
        self.assertEqual(without_alt["items"][0]["caption"], "Text only")

        # Blank query parameters fall back to defaults instead of raising 400.
        defaulted = catalog.search({
            "platform": ["x"], "account": ["alice"], "limit": [""], "offset": [""],
            "sort": [""], "mediaType": [""], "hasAlt": [""], "from": [""], "to": [""],
        })
        self.assertEqual(defaulted["total"], 2)
        self.assertEqual(defaulted["limit"], 30)
        self.assertEqual(defaulted["offset"], 0)

        # by_account bucket holds only posts for that (platform, account).
        self.assertIn(("x", "alice"), catalog.by_account)
        self.assertEqual(len(catalog.by_account[("x", "alice")]), 2)
        self.assertEqual(len(catalog.by_account[("ig", "alice")]), 2)

    def test_tiktok_catalog_sqlite_opened_once_for_multiple_accounts(self):
        db_file = self.state / "tiktok/catalog/catalog.sqlite"
        db_file.parent.mkdir(parents=True, exist_ok=True)
        for user, video_id in (("alice", "1001"), ("bravo", "2002"), ("carol", "3003")):
            rel = f"tiktok/{user}/posts/{video_id}.mp4"
            self.write(self.root, rel, b"video-bytes")
        with closing(sqlite3.connect(db_file)) as db:
            with db:
                db.execute("CREATE TABLE items (data TEXT NOT NULL)")
                for user, video_id in (("alice", "1001"), ("bravo", "2002"), ("carol", "3003")):
                    payload = {
                        "username": user, "folder": user, "kind": "post", "status": "ready",
                        "item": {"id": video_id, "caption": f"clip-{user}", "publishedAt": 1767225600},
                        "files": [f"tiktok/{user}/posts/{video_id}.mp4"],
                    }
                    db.execute("INSERT INTO items(data) VALUES (?)", (json.dumps(payload),))
        with patch("viewer.catalog_index.sqlite3.connect", wraps=sqlite3.connect) as connect:
            self.assertTrue(self.index.refresh())
        connect.assert_called_once()
        catalog = self.index.current
        self.assertEqual(len(catalog.account_results("tt")["items"]), 3)
        for user in ("alice", "bravo", "carol"):
            result = catalog.search({"platform": ["tt"], "account": [user]})
            self.assertEqual(result["total"], 1)
            self.assertEqual(result["items"][0]["caption"], f"clip-{user}")


if __name__ == "__main__":
    unittest.main()
