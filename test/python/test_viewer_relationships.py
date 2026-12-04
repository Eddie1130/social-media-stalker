import codecs
import csv
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from shared.relationship_archive import PLATFORMS, save
from viewer.relationships_api import RelationshipsAPI


class ViewerRelationshipsTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.api = RelationshipsAPI(self.root / "archives", self.root / "cache", self.root / "watch")
        self.addCleanup(self.api.close)

    def observe(self, platform, direction, members, expected=None, target="100", username="alice", **extra):
        save(self.root / "archives", platform, username, direction, target,
             len(members) if expected is None else expected, members,
             scan_status=extra.pop("scan_status", "exhausted"), **extra)

    def call(self, section, platform="x", target="100", **kwargs):
        path = "/api/profiles" if section == "profiles" else f"/api/relationships/{section}"
        return self.api.dispatch(path, {key: [str(value)] for key, value in {
            "platform": platform, "target": target, **kwargs,
        }.items()})

    def as_json(self, section, **kwargs):
        status, _, body = self.call(section, **kwargs)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_targets_members_intersection_and_empty_archive(self):
        self.assertEqual(self.as_json("targets")["targets"], [])
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                self.observe(platform, "followers", {"1": "first", "2": "mutual"})
                self.observe(platform, "following", {"2": "mutual", "3": "third"})
                targets = self.as_json("targets", platform=platform)["targets"]
                self.assertEqual(targets[0]["username"], "alice")
                self.assertEqual(targets[0]["snapshots"]["followers"]["archived"], 2)
                for tab, identifiers in (("all", {"1", "2", "3"}), ("followers", {"1", "2"}),
                                         ("following", {"2", "3"}), ("mutual", {"2"})):
                    data = self.as_json("members", platform=platform, target="ALICE", tab=tab)
                    self.assertEqual(data["counts"], {"all": 3, "followers": 2, "following": 2, "mutual": 1})
                    self.assertEqual({item["id"] for item in data["items"]}, identifiers)
                    mutual = next(item for item in data["items"] if item["id"] == "2")
                    self.assertEqual(mutual["relationship"], "mutual")
                    self.assertEqual(mutual["avatarProxyUrl"], f"/api/avatar/{platform}/2")

    def test_search_sort_coverage_pagination_and_profile_scope(self):
        self.observe("x", "followers", {"1": "alice1", "2": "member2", "3": "member3"}, profiles={
            "1": {"name": "Alice", "followers": 0, "verified": False, "avatar": "https://pbs.twimg.com/signed"},
            "2": {"name": "Member", "followers": 3, "bio": "Straße"},
        })
        self.observe("x", "followers", {"4": "member4"}, target="200", username="other")
        for order, expected in (("asc", ["1", "2", "3"]), ("desc", ["2", "1", "3"])):
            response = self.as_json("members", sort="followers", order=order)
            self.assertEqual([item["id"] for item in response["items"]], expected)
            self.assertEqual(response["sortCoverage"], {"present": 2, "total": 3})
        filtered = self.as_json("members", q="STRASSE")
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(filtered["items"][0]["id"], "2")
        page = self.as_json("members", limit=1)
        self.assertTrue(page["hasMore"])
        self.assertNotEqual(page["items"][0]["id"], self.as_json("members", limit=1, offset=1)["items"][0]["id"])
        with patch.object(self.api.lookup, "fetch", return_value={"verified": True, "followers": 999,
                                                                 "posts": 0}) as lookup:
            known = self.as_json("profiles", ids="1", fields="followers,verified")["profiles"]["1"]
            self.assertEqual(known["followers"], 0)
            self.assertIs(known["verified"], False)
            lookup.assert_not_called()
            filled = self.as_json("profiles", ids="1", fields="followers,verified,posts")["profiles"]["1"]
            self.assertEqual(filled["posts"], 0)
            self.assertEqual(filled["followers"], 0)
            self.assertIs(filled["verified"], False)
            self.assertNotIn("avatar", filled)
            lookup.assert_called_once_with("x", "1", "alice1")
        self.assertEqual(self.call("profiles", ids="1,4")[0], 404)
        self.assertEqual(self.call("profiles", ids="1", fields="cookies")[0], 400)
        self.assertEqual(self.call("members", sort="1 DROP TABLE")[0], 400)

    def test_baseline_privacy_caps_changes_and_csv(self):
        self.observe("tiktok", "followers", {"1": "before", "2": "second"})
        self.observe("tiktok", "followers", {"1": "after", "3": "third"}, profiles={
            "1": {"bio": "=FORMULA", "avatar": "https://cdn.tiktokcdn.com/profile?signature=secret", "has_avatar": True},
        })
        self.observe("tiktok", "followers", {"1": "partial"}, expected=2, scan_status="partial",
                     diagnostics={"reason": "rate_limited", "raw": "secret"})
        self.observe("tiktok", "following", {"1": "after"}, expected=20, scan_status="capped")
        summary = self.as_json("members", platform="tiktok")
        self.assertEqual(summary["snapshots"]["followers"]["completeness"], "exact")
        self.assertEqual(summary["snapshots"]["followers"]["latest_observation"]["reason"], "rate_limited")
        self.assertNotIn("secret", json.dumps(summary))
        self.assertEqual(summary["snapshots"]["following"]["completeness"], "capped")
        data = self.as_json("changes", platform="tiktok", kind="followers", action="renamed", limit=1)
        self.assertEqual(data["counts"], {"added": 1, "removed": 1, "renamed": 1})
        self.assertEqual(len(data["changes"]), 1)
        self.assertEqual(data["changes"][0]["previous_username"], "before")
        self.assertEqual(data["changes"][0]["confidence"], "high")
        status, headers, body = self.call("export.csv", platform="tiktok", kind="followers")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="alice_followers.csv"')
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertTrue(body.startswith(codecs.BOM_UTF8))
        first, *_ = csv.DictReader(io.StringIO(body.decode("utf-8-sig")))
        self.assertEqual(first["bio"], "'=FORMULA")
        self.assertEqual(first["profile_image_url"], "/api/avatar/tiktok/1")
        self.assertEqual(first["relationship"], "mutual")
        self.assertNotIn(b"secret", body)
        self.observe("tiktok", "followers", {}, expected=2, scan_status="privacy_restricted")
        private = self.as_json("members", platform="tiktok")
        self.assertEqual(private["snapshots"]["followers"]["completeness"], "privacy_restricted")
        self.assertEqual(private["counts"]["followers"], 0)
