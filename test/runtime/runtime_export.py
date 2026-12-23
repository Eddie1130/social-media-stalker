from contextlib import closing
import copy
import http.client
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from export_service.server import DownloadServer, ExportService, MAX_RANGE_HEADER, REQUEST_TIMEOUT, RETENTION, TTL, atomic, byte_range
from export_service.snapshot import Snapshot, safe_open


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root, self.watch, self.control, self.out = [self.base / name for name in ("downloads", "watch", "control", "exports")]
        for path in (self.root, self.watch, self.control, self.out):
            path.mkdir()
        self.now = 1800000000
        sub = {"generation": "generation-1"}
        self.settings = {"version": 1, "ownerId": "1", "allowedIds": ["1", "2", "3"], "users": {"1": {}, "2": {"xTargets": {"alice": sub}}, "3": {"xTargets": {"alice": copy.deepcopy(sub)}}}, "exportRequests": {}}
        self.save_settings()
        self.write("x/alice/media/101_01.mp4", b"video data" * 10)
        self.write("x/alice/posts/101.txt", b"caption")
        self.write("x/alice/posts/101.json", json.dumps({"result": {"contentId": "101", "caption": "hello", "url": "https://x.com/alice/status/101?secret=hidden", "files": [{"relativePath": "x/alice/media/101_01.mp4"}], "kind": "post"}, "event": {"publishedAt": 1700000000, "media": [{"url": "https://cdn.invalid/secret"}]}}).encode())
        self.service = ExportService(self.root, self.watch, self.control, self.out, "https://downloads.example.com", clock=lambda: self.now)
        self.counter = 0

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def save_settings(self):
        atomic(self.control / "settings.json", self.settings)

    def command(self, action, uid="2", **kwargs):
        self.counter += 1
        command = {"id": f"{uid}-{self.counter}", "userId": uid, "action": action, "platform": "x", "name": "alice", **kwargs}
        self.settings["exportRequests"][command["id"]] = command
        self.save_settings()
        self.service.tick()
        if self.service.worker:
            self.service.worker.join(10)
            self.assertFalse(self.service.worker.is_alive())
        return command

    def ready(self, uid="2"):
        self.command("preview", uid)
        preview = next(key for key, value in self.service.state["previews"].items() if value["userId"] == uid)
        self.command("confirm", uid, preview=preview)
        job = next(j for j in self.service.state["jobs"].values() if uid in j["waiters"])
        self.assertEqual(job["status"], "ready")
        return job, self.token(uid)

    def token(self, uid):
        reports = [r for r in self.service.state["reports"].values() if r["userId"] == uid and r.get("grant")]
        return reports[-1]["text"].split("/files/")[-1]

    def test_progress_and_download_target_confirmation_message(self):
        self.command("preview", messageId=42)
        preview = next(iter(self.service.state["previews"]))
        self.service.confirm({"userId": "2", "preview": preview, "id": "2-2", "messageId": 42}, self.settings)
        job = next(iter(self.service.state["jobs"].values()))
        self.service.publish_progress(job)
        self.assertIn("開始打包後估算", list(self.service.state["reports"].values())[-1]["text"])
        job.update(status="building", done=1, total=4, totalBytes=400, processedBytes=100, buildStartedAt=self.now)
        self.now += 30
        self.service.publish_progress(job)
        progress = list(self.service.state["reports"].values())[-1]
        self.assertEqual(progress["messageId"], 42)
        self.assertIn("已處理 1/4 個檔案", progress["text"])
        self.assertIn("約 2 分鐘", progress["text"])
        self.service.build(job)
        final = list(self.service.state["reports"].values())[-1]
        self.assertEqual(final["messageId"], 42)
        self.assertIn("封存匯出完成", final["text"])

    def test_tiktok_export_preserves_historical_names_statuses_and_row_order(self):
        path = self.watch / "tiktok/catalog/catalog.sqlite"
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE items(target TEXT, kind TEXT, id TEXT, data TEXT)")
            for uid, username, status, folder, iid in [
                ("1", "alice", "ready", "old", "90"),
                ("1", "renamed", "ready", "private", "91"),
                ("2", "alice", None, "pending_folder", "92"),
                ("2", "alice", "ready", "new", "10"),
            ]:
                data = dict(username=username, folder=folder, kind="post", item={"id": iid})
                if status:
                    data["status"] = status
                db.execute("INSERT INTO items VALUES(?,?,?,?)", (uid, "post", iid, json.dumps(data)))
        snapshot = Snapshot(self.root, self.watch, "tt", "alice")
        snapshot.tiktok()
        self.assertEqual([row["id"] for row in snapshot.records], ["90", "10"])
        self.assertEqual(snapshot.account_roots, ["tiktok/alice", "tiktok/new", "tiktok/old", "tiktok/pending_folder"])

    def test_idle_ticks_skip_unchanged_state_and_throttle_heartbeat(self):
        with patch("export_service.server.atomic", wraps=atomic) as write:
            for second in range(60):
                self.now = 1800000000 + second
                self.service.tick()
        names = [call.args[0].name for call in write.call_args_list]
        self.assertEqual(names.count("state.json"), 0)
        self.assertEqual(names.count("reports.json"), 0)
        self.assertEqual(names.count("health.json"), 2)
        self.assertTrue(all(call.kwargs.get("sync") is False for call in write.call_args_list if call.args[0].name == "health.json"))

    def test_changed_state_is_durable_immediately_and_reports_are_independent(self):
        with patch("export_service.server.atomic", wraps=atomic) as write:
            self.service.state["processed"]["2-1"] = True
            self.service.persist()
            self.service.persist()
            self.assertEqual([call.args[0].name for call in write.call_args_list], ["state.json"])
        self.assertTrue(json.loads((self.out / "state.json").read_text())["processed"]["2-1"])
        self.service.report("2", "new report")
        self.service.persist()
        key = next(iter(self.service.state["reports"]))
        self.service.state["reports"][key]["text"] = "edited report"
        self.service.persist()
        self.assertEqual(json.loads((self.out / "reports.json").read_text())[key]["text"], "edited report")

    def test_failed_report_write_is_retried_without_rewriting_committed_state(self):
        self.service.report("2", "report")
        def fail_reports(file, value):
            if file.name == "reports.json":
                raise OSError("disk failure")
            atomic(file, value)
        with patch("export_service.server.atomic", side_effect=fail_reports):
            with self.assertRaises(OSError):
                self.service.persist()
        with patch("export_service.server.atomic", wraps=atomic) as write:
            self.service.persist()
        self.assertEqual([call.args[0].name for call in write.call_args_list], ["reports.json"])
        self.assertEqual(json.loads((self.out / "reports.json").read_text()), self.service.state["reports"])

    def test_failed_heartbeat_is_retried_before_next_interval(self):
        self.service.tick()
        self.now += 30
        with patch("export_service.server.atomic", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.service.tick()
        self.service.tick()
        self.assertEqual(json.loads((self.out / "health.json").read_text())["at"], self.now * 1000)

    def test_heartbeat_recovers_after_clock_moves_backwards(self):
        self.service.tick()
        self.now -= 10
        self.service.tick()
        self.assertEqual(json.loads((self.out / "health.json").read_text())["at"], self.now * 1000)

    def test_invalid_settings_do_not_refresh_heartbeat(self):
        self.service.tick()
        original = (self.out / "health.json").read_bytes()
        self.now += 20
        self.settings["version"] = 0
        self.save_settings()
        with self.assertRaisesRegex(ValueError, "EXPORT_SETTINGS_INVALID"):
            self.service.tick()
        self.assertEqual((self.out / "health.json").read_bytes(), original)

    def test_deleted_report_file_is_recreated(self):
        (self.out / "reports.json").unlink()
        self.service.persist()
        self.assertEqual(json.loads((self.out / "reports.json").read_text()), {})

    def test_zip_manifest_and_private_cache_exclusion(self):
        self.write("x/manual/alice/media/999.mp4", b"private")
        self.write("x/alice/accounts.db", b"private")
        self.write("x/alice/media/unfinished.part.mp4", b"partial")
        job, _ = self.ready()
        with zipfile.ZipFile(self.out / (job["id"] + ".zip")) as archive:
            self.assertIsNone(archive.testzip())
            names = archive.namelist()
            self.assertIn("x/alice/media/101_01.mp4", names)
            self.assertFalse(any("manual" in n or "part.mp4" in n or n.endswith(".db") for n in names))
            manifest = archive.read("export-manifest.json").decode()
            self.assertNotIn("cdn.invalid", manifest)
            self.assertNotIn("secret=", manifest)
            self.assertIn("hello", manifest)
            self.assertEqual(archive.getinfo("x/alice/media/101_01.mp4").extract_version, 45)

    def test_shared_zip_individual_revocation_and_generation(self):
        job, first = self.ready("2")
        expires = job["expires"]
        self.now += 60
        second, token = self.ready("3")
        self.assertEqual(second["id"], job["id"])
        self.assertEqual(second["expires"], expires)
        with self.service.download(first) as (found, stream):
            self.assertIsNotNone(found)
            self.assertTrue(stream.read(4))
        self.settings["users"]["2"]["xTargets"] = {}
        self.save_settings()
        with self.service.download(first) as (found, _):
            self.assertIsNone(found)

        with self.service.download(token) as (found, _):
            self.assertIsNotNone(found)
        self.settings["users"]["2"]["xTargets"]["alice"] = {"generation": "new-generation"}
        self.save_settings()
        with self.service.download(first) as (found, _):
            self.assertIsNone(found)

    def test_x_export_preserves_historical_photo_quote_repost_and_gif_alt(self):
        photo = "https://pbs.twimg.com/media/shared.jpg"
        gif = "https://video.twimg.com/animated.mp4?private=signed"
        files = ["x/alice/media/101_01.jpg", "x/alice/media/202_01.jpg", "x/alice/media/202_1001.mp4"]
        for file in files:
            self.write(file, b"archived media")
        self.write("x/alice/posts/101.json", json.dumps({
            "result": {"contentId": "101", "caption": "caption", "url": "https://x.com/alice/status/101", "files": [{"relativePath": f} for f in files]},
            "event": {"media": [
                {"sourceId": "101", "index": 1, "url": photo + "?name=orig"},
                {"sourceId": "202", "index": 1, "url": photo + "?name=orig"},
                {"sourceId": "202", "index": 1001, "url": gif}],
                "raw": {"raw_twscrape": {"id": 303, "retweetedTweet": {
                    "id": 101, "media": {"photos": [{"url": photo, "altText": "原圖\n說明 🌸"}]},
                    "quotedTweet": {"id": 202, "media": {
                        "photos": [{"url": photo, "altText": "引用圖說"}],
                        "animated": [{"videoUrl": gif, "altText": "動畫說明"}]}}}}}}}).encode())
        job, _ = self.ready()
        with zipfile.ZipFile(self.out / (job["id"] + ".zip")) as archive:
            manifest = json.loads(archive.read("export-manifest.json"))
            record = next(r for r in manifest["records"] if r["id"] == "101")
            self.assertEqual(record["mediaAlt"], [
                {"file": files[0], "altText": "原圖\n說明 🌸"},
                {"file": files[1], "altText": "引用圖說"},
                {"file": files[2], "altText": "動畫說明"}])
            text = archive.read("X-ALT.txt").decode()
            for value in files + ["原圖\n說明 🌸", "引用圖說", "動畫說明"]:
                self.assertIn(value, text)
            self.assertNotIn("private=signed", text)
            self.assertNotIn("pbs.twimg.com", json.dumps(manifest))
            self.assertNotIn("x/alice/posts/101.json", archive.namelist())

    def test_x_export_preserves_fx_alt_without_duplicate_or_unrelated_media(self):
        url = "https://pbs.twimg.com/media/photo.jpg?name=orig"
        file = "x/alice/media/101_01.jpg"
        self.write(file, b"image")
        self.write("x/alice/posts/101.json", json.dumps({
            "result": {"contentId": "101", "url": "https://x.com/alice/status/101", "files": [{"relativePath": file}]},
            "event": {"media": [{"sourceId": "101", "index": 1, "url": url}], "raw": {
                "id": "101", "media": {"all": [
                    {"url": url, "type": "photo", "altText": "説明 <img>"},
                    {"url": "https://pbs.twimg.com/media/other.jpg", "altText": "unselected"},
                    {"url": url, "altText": {"secret": "malformed"}}],
                    "photos": [{"url": url, "altText": "説明 <img>"}]}}}}).encode())
        job, _ = self.ready()
        with zipfile.ZipFile(self.out / (job["id"] + ".zip")) as archive:
            manifest = json.loads(archive.read("export-manifest.json"))
            record = next(r for r in manifest["records"] if r["id"] == "101")
            self.assertEqual(record["mediaAlt"], [{"file": file, "altText": "説明 <img>"}])
            text = archive.read("X-ALT.txt").decode()
            self.assertEqual(text.count("説明 <img>"), 1)
            self.assertNotIn("unselected", text)
            self.assertNotIn("malformed", text)

    def test_x_export_without_alt_has_readable_explanation(self):
        job, _ = self.ready()
        with zipfile.ZipFile(self.out / (job["id"] + ".zip")) as archive:
            self.assertIn("沒有已保存的 ALT", archive.read("X-ALT.txt").decode())

    def test_x_export_rebuilds_legacy_zip_and_preserves_existing_download(self):
        old, token = self.ready("2")
        old.pop("xAltVersion", None)
        new, _ = self.ready("3")
        self.assertNotEqual(old["id"], new["id"])
        with self.service.download(token) as (found, _):
            self.assertIsNotNone(found)

    def test_expiry_allows_active_transfer_and_defers_deletion(self):
        job, token = self.ready()
        path = self.out / (job["id"] + ".zip")
        with self.service.download(token) as (_, stream):
            self.now += TTL + 1
            self.service.tick()
            self.assertTrue(path.exists())
            self.assertTrue(stream.read())
            with self.service.download(token) as (found, _):
                self.assertIsNone(found)
        self.service.tick()
        self.assertFalse(path.exists())
        self.assertTrue((self.root / "x/alice/media/101_01.mp4").exists())

    def test_cancel_revokes_only_own_link(self):
        _, token = self.ready("2")
        _, other = self.ready("3")
        self.command("cancel")
        with self.service.download(token) as (found, _):
            self.assertIsNone(found)
        with self.service.download(other) as (found, _):
            self.assertIsNotNone(found)

    def test_status_keeps_old_links_valid_and_cancel_preserves_request_acks(self):
        _, original = self.ready()
        command = self.command("status")
        with self.service.download(original) as (found, _):
            self.assertIsNotNone(found)
        self.command("cancel")
        replies = [r for r in self.service.state["reports"].values() if r.get("requestId") == command["id"]]
        self.assertEqual(len(replies), 1)
        self.assertIsNone(replies[0]["grant"])
        self.assertNotIn("/files/", replies[0]["text"])

    def test_unsubscribed_and_forged_confirmation_cannot_export(self):
        self.command("preview")
        preview = next(iter(self.service.state["previews"]))
        self.command("confirm", "3", preview=preview)
        self.assertFalse(self.service.state["jobs"])
        self.settings["users"]["2"]["xTargets"] = {}
        self.save_settings()
        self.command("confirm", preview=preview)
        self.assertFalse(self.service.state["jobs"])

    def test_only_one_pending_per_user_and_shared_work_is_retained(self):
        with patch.object(self.service, "build"):
            self.command("preview")
            preview = next(iter(self.service.state["previews"]))
            self.command("confirm", preview=preview)
            job = next(iter(self.service.state["jobs"].values()))
            self.command("preview", "3")
            other = next(key for key, value in self.service.state["previews"].items() if value["userId"] == "3")
            self.command("confirm", "3", preview=other)
            self.assertEqual(len(self.service.state["jobs"]), 1)
            self.command("cancel")
            self.assertEqual(set(job["waiters"]), {"3"})
            job["status"] = "queued"
            self.assertTrue(self.service.has_waiters(job, self.settings))
            self.settings["users"]["3"]["xTargets"]["bob"] = {"generation": "gen-bob"}
            self.command("preview", "3", name="bob")
            last = list(self.service.state["previews"])[-1]
            self.command("confirm", "3", preview=last)
            self.assertEqual(len(self.service.state["jobs"]), 1)

    def test_missing_file_is_reported_and_symlinks_cannot_escape(self):
        (self.root / "x/alice/media/101_01.mp4").unlink()
        secret = self.base / "secret.mp4"
        secret.write_bytes(b"secret")
        (self.root / "x/alice/media/secret.mp4").symlink_to(secret)
        job, _ = self.ready()
        self.assertGreater(job["missing"], 0)
        with zipfile.ZipFile(self.out / (job["id"] + ".zip")) as archive:
            self.assertNotIn("x/alice/media/secret.mp4", archive.namelist())
            self.assertIn("101_01.mp4", archive.read("缺失清單.txt").decode())
        with self.assertRaises((OSError, ValueError)):
            safe_open(self.root, "../secret.mp4")

    def test_x_media_download_failures_are_incomplete(self):
        self.write("x/alice/posts/102.json", json.dumps({"result": {"files": [], "errors": [{"reason": "X_HTTP_404"}], "contentId": "102"}}).encode())
        snapshot = Snapshot(self.root, self.watch, "x", "alice").collect()
        self.assertTrue(any("102:media-error" in item for item in snapshot["missing"]))

    def test_snapshot_excludes_media_and_metadata_created_after_start(self):
        snapshot = Snapshot(self.root, self.watch, "x", "alice")
        self.write("x/alice/media/102_01.mp4", b"new video")
        self.write("x/alice/posts/102.txt", b"new caption")
        self.write("x/alice/posts/102.json", json.dumps({"result": {"contentId": "102", "files": [{"relativePath": "x/alice/media/102_01.mp4"}]}}).encode())
        result = snapshot.collect()
        self.assertFalse(any("102" in f["path"] for f in result["files"]))
        self.assertFalse(any(record["id"] == "102" for record in result["records"]))

    def test_disk_space_failure_preserves_archives(self):
        self.command("preview")
        preview = next(iter(self.service.state["previews"]))
        with patch("export_service.server.shutil.disk_usage", return_value=type("Usage", (), {"free": 1})()):
            self.command("confirm", preview=preview)
        job = next(iter(self.service.state["jobs"].values()))
        self.assertEqual(job["status"], "failed")
        self.assertTrue((self.root / "x/alice/media/101_01.mp4").exists())
        self.assertFalse(list(self.out.glob("*.part")))

    def test_restart_requeues_and_keeps_ready_links(self):
        job, token = self.ready()
        pending = copy.deepcopy(job)
        pending.update(id="a" * 24, status="building", waiters={"3": {"generation": "generation-1"}})
        self.service.state["jobs"][pending["id"]] = pending
        self.service.persist()
        restarted = ExportService(self.root, self.watch, self.control, self.out, self.service.base_url, clock=lambda: self.now)
        self.assertEqual(restarted.state["jobs"][pending["id"]]["status"], "queued")
        with restarted.download(token) as (found, _):
            self.assertEqual(found["id"], job["id"])

    def test_http_ranges_head_and_no_public_directory(self):
        job, token = self.ready()
        server = DownloadServer(("127.0.0.1", 0), self.service)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        connection = http.client.HTTPConnection(*server.server_address)
        self.addCleanup(connection.close)
        connection.request("GET", "/files/" + token, headers={"Range": "bytes=0-3"})
        response = connection.getresponse()
        self.assertEqual(response.status, 206)
        self.assertEqual(response.read(), b"PK\x03\x04")
        self.assertIn("no-store", response.headers["Cache-Control"])
        connection.request("HEAD", "/files/" + token)
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(int(response.headers["Content-Length"]), job["bytes"])
        response.read()
        for path in ("/files/", "/state.json", "/files/../../settings.json", "/files/" + "a" * 43):
            connection.request("GET", path)
            response = connection.getresponse()
            self.assertEqual(response.status, 404)
            response.read()
        with self.assertRaises(ValueError):
            byte_range("bytes=0-1,3-4", 100)

    def test_instagram_and_tiktok_snapshots(self):
        atomic(self.watch / "archive-layout.json", {"accounts": {"123": "alice"}})
        atomic(self.watch / "archive-123.json", {"saved": {"789": {"relativePath": "stories/20260101_120000_JST_789.mp4"}}})
        self.write("instagram/alice/stories/20260101_120000_JST_789.mp4", b"story")
        self.write("instagram/manual/alice/999.mp4", b"manual")
        snap = Snapshot(self.root, self.watch, "ig", "alice").collect()
        self.assertEqual(len(snap["files"]), 1)
        self.assertEqual(snap["records"][0]["publishedAtJST"], "20260101_120000")
        self.write("tiktok/alice/live/final.mp4", b"recording")
        self.write("tiktok/alice/live/active_flv.mp4", b"unfinished")
        self.write("tiktok/alice/live/working.mp4", b"working")
        (self.watch / "tiktok/processing").mkdir(parents=True)
        atomic(self.watch / "tiktok/processing/active.json", {"username": "alice", "dest": "/downloads/tiktok/alice/live/working.mp4"})
        snap = Snapshot(self.root, self.watch, "tt", "alice").collect()
        self.assertEqual([f["path"] for f in snap["files"]], ["tiktok/alice/live/final.mp4"])

    def test_settings_cache_downloads_cleanup_and_missing_zip_http_404(self):
        self.assertFalse(hasattr(self.service, "accounts"))
        with patch("export_service.server.safe_open", wraps=safe_open) as open_spy:
            self.service.settings()
            self.service.settings()
            self.service.settings()
            self.assertEqual(open_spy.call_count, 1)
            self.settings["users"]["2"]["xTargets"] = {}
            self.save_settings()
            updated = self.service.settings()
            self.assertEqual(updated["users"]["2"]["xTargets"], {})
            self.assertEqual(open_spy.call_count, 2)
        self.settings["users"]["2"]["xTargets"] = {"alice": {"generation": "generation-1"}}
        self.save_settings()

        job, token = self.ready()
        with self.service.download(token) as (found, _):
            self.assertIsNotNone(found)
            self.assertEqual(self.service.downloads.get(job["id"]), 1)
        self.assertNotIn(job["id"], self.service.downloads)

        server = DownloadServer(("127.0.0.1", 0), self.service)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        connection = http.client.HTTPConnection(*server.server_address)
        self.addCleanup(connection.close)
        connection.request("GET", "/files/" + token, headers={"Range": "bytes=" + "0" * MAX_RANGE_HEADER + "-1"})
        response = connection.getresponse()
        self.assertEqual(response.status, 416)
        response.read()
        with self.assertRaises(ValueError):
            byte_range("bytes=" + "0" * MAX_RANGE_HEADER + "-1", 100)

        # Multiple Range headers must be rejected with 416.
        connection.putrequest("GET", "/files/" + token)
        connection.putheader("Range", "bytes=0-1")
        connection.putheader("Range", "bytes=2-3")
        connection.endheaders()
        response = connection.getresponse()
        self.assertEqual(response.status, 416)
        response.read()

        # Deleted ready zip returns 404 instead of dropping the connection.
        (self.out / (job["id"] + ".zip")).unlink()
        connection.request("GET", "/files/" + token)
        response = connection.getresponse()
        self.assertEqual(response.status, 404)
        response.read()

    def test_download_server_sets_request_timeout_and_build_unlinks_part_before_persist(self):
        class FakeSocket:
            def __init__(self):
                self.timeout = None

            def settimeout(self, value):
                self.timeout = value

        fake = FakeSocket()
        server = DownloadServer(("127.0.0.1", 0), self.service)
        self.addCleanup(server.server_close)
        with patch.object(DownloadServer.__mro__[1], "get_request", return_value=(fake, ("127.0.0.1", 12345))):
            sock, _ = server.get_request()
        self.assertIs(sock, fake)
        self.assertEqual(fake.timeout, REQUEST_TIMEOUT)

        job = {"id": "b" * 24, "platform": "x", "name": "alice", "status": "building", "waiters": {"2": {"generation": "generation-1"}}, "at": self.now, "done": 0}
        self.service.state["jobs"][job["id"]] = job
        part = self.out / (job["id"] + ".part")
        observed_part_exists = []
        original_persist = self.service.persist

        def fail_disk_usage(_):
            part.write_bytes(b"partial")
            raise OSError("ENOSPC")

        def spy_persist():
            observed_part_exists.append(part.exists())
            return original_persist()

        with patch("export_service.server.shutil.disk_usage", side_effect=fail_disk_usage), \
                patch.object(self.service, "persist", side_effect=spy_persist):
            self.service.build(job)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(observed_part_exists, [False])
        self.assertFalse(part.exists())

    def test_tick_runs_preview_outside_guard_and_prunes_old_terminal_jobs(self):
        job, token = self.ready()
        entered = threading.Event()
        release = threading.Event()
        original_collect = Snapshot.collect

        def slow_collect(snap_self):
            entered.set()
            release.wait(5)
            return original_collect(snap_self)

        self.counter += 1
        cmd = {"id": f"2-{self.counter}", "userId": "2", "action": "preview", "platform": "x", "name": "alice"}
        self.settings["exportRequests"][cmd["id"]] = cmd
        self.save_settings()
        with patch.object(Snapshot, "collect", slow_collect):
            tick_thread = threading.Thread(target=self.service.tick)
            tick_thread.start()
            self.assertTrue(entered.wait(5))
            # Download must not block while preview scans disk.
            with self.service.download(token) as (found, _):
                self.assertEqual(found["id"], job["id"])
            release.set()
            tick_thread.join(5)
            self.assertFalse(tick_thread.is_alive())

        # Expired job zip is unlinked once, and job is pruned after retention.
        self.now += TTL + 1
        original_unlink = Path.unlink
        unlinks = []

        def spy_unlink(path_self, *args, **kwargs):
            if path_self.name == job["id"] + ".zip":
                unlinks.append(path_self.name)
            return original_unlink(path_self, *args, **kwargs)

        with patch.object(Path, "unlink", spy_unlink):
            self.service.tick()
            self.service.tick()
            self.service.tick()
        self.assertEqual(len(unlinks), 1)
        self.assertIn(job["id"], self.service.state["jobs"])
        self.now += RETENTION + 1
        self.service.tick()
        self.assertNotIn(job["id"], self.service.state["jobs"])


class ExportFalseMissingTest(unittest.TestCase):
    def test_unicode_catalog_paths_and_empty_captions(self):
        import unicodedata
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "downloads"
            state = Path(tmp) / "state"
            state.mkdir()
            folder = root / "instagram/alice/highlight" / unicodedata.normalize("NFD", "01_イベント")
            folder.mkdir(parents=True)
            (folder / "001.jpg").write_bytes(b"image")
            caption = root / "instagram/alice/posts/1/caption.txt"
            caption.parent.mkdir(parents=True)
            caption.write_bytes(b"")
            atomic(state / "health.json", {"targets": [{"username": "alice", "target": "123"}]})
            atomic(state / "catalog-123.json", {"assets": {"1": {
                "archiveDone": True, "relativePath": "highlight/01_イベント/001.jpg",
                "kind": "highlight", "parent": "456",
            }}})
            result = Snapshot(root, state, "ig", "alice").collect()
            self.assertEqual(result["missing"], [])
            self.assertEqual(len(result["files"]), 2)
            self.assertIn(result["records"][0]["files"][0], {f["path"] for f in result["files"]})
            with safe_open(root, result["records"][0]["files"][0]) as stream:
                self.assertEqual(stream.read(), b"image")
            (folder / "002.jpg").write_bytes(b"")
            self.assertTrue(Snapshot(root, state, "ig", "alice").collect()["missing"])

    def test_instagram_avatar_reels_and_x_backfilled_alt_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "downloads"
            state = Path(tmp) / "state"
            state.mkdir()
            avatar_dir = root / "instagram/alice/avatar"
            avatar_dir.mkdir(parents=True)
            (avatar_dir / "00001_20261203_220000_JST_777.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 16)
            (avatar_dir / "history.json").write_text(json.dumps({"version": 1, "versions": []}), encoding="utf-8")
            reel_dir = root / "instagram/alice/posts/00001_20261203_220000_JST"
            reel_dir.mkdir(parents=True)
            (reel_dir / "01.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 16)
            atomic(state / "health.json", {"targets": [{"username": "alice", "target": "123"}]})
            atomic(state / "catalog-123.json", {
                "assets": {
                    "post:501:501": {
                        "archiveDone": True, "relativePath": "posts/00001_20261203_220000_JST/01.mp4",
                        "kind": "post", "isReel": True, "parent": "501", "id": "501", "code": "REELCODE", "takenAt": 1792080000,
                    },
                    "avatar:123:777": {
                        "archiveDone": True, "relativePath": "avatar/00001_20261203_220000_JST_777.jpg",
                        "kind": "avatar", "parent": "123", "id": "777", "detectedAt": 1792080000000,
                    },
                },
                "captions": {"501": {"text": "reel caption"}},
            })
            ig_snap = Snapshot(root, state, "ig", "alice").collect()
            ig_paths = {f["path"] for f in ig_snap["files"]}
            self.assertIn("instagram/alice/avatar/00001_20261203_220000_JST_777.jpg", ig_paths)
            self.assertIn("instagram/alice/avatar/history.json", ig_paths)
            self.assertIn("instagram/alice/posts/00001_20261203_220000_JST/01.mp4", ig_paths)
            reel_rec = next(r for r in ig_snap["records"] if r["kind"] == "reel")
            self.assertEqual(reel_rec["url"], "https://www.instagram.com/reel/REELCODE/")
            avatar_rec = next(r for r in ig_snap["records"] if r["kind"] == "avatar")
            self.assertEqual(avatar_rec["url"], "https://www.instagram.com/alice/")

            x_posts = root / "x/alice/posts"
            x_media = root / "x/alice/media"
            x_avatar = root / "x/alice/avatar"
            x_header = root / "x/alice/header"
            x_posts.mkdir(parents=True)
            x_media.mkdir(parents=True)
            x_avatar.mkdir(parents=True)
            x_header.mkdir(parents=True)
            (x_media / "1001_01.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 16)
            (x_avatar / "00001_20261205_150000_JST_1955359038532653056.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"1" * 16)
            (x_avatar / "history.json").write_text(json.dumps({
                "version": 1,
                "platform": "x",
                "username": "alice",
                "currentVersion": "1955359038532653056",
                "versions": [{
                    "index": 1,
                    "versionId": "1955359038532653056",
                    "relativePath": "avatar/00001_20261205_150000_JST_1955359038532653056.jpg",
                    "detectedAt": 1796450400000,
                }],
                "history": [],
            }), encoding="utf-8")
            (x_header / "00001_20261205_150100_JST_1690175171.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"2" * 16)
            (x_header / "history.json").write_text(json.dumps({
                "version": 1,
                "platform": "x",
                "kind": "header",
                "username": "alice",
                "currentVersion": "1690175171",
                "versions": [{
                    "index": 1,
                    "versionId": "1690175171",
                    "relativePath": "header/00001_20261205_150100_JST_1690175171.jpg",
                    "detectedAt": 1796450460000,
                }],
                "history": [],
            }), encoding="utf-8")
            (x_posts / "1001.json").write_text(json.dumps({
                "version": 1,
                "event": {
                    "targetUsername": "alice", "statusId": "1001", "authorUsername": "alice",
                    "kind": "post", "text": "old post", "url": "https://x.com/alice/status/1001",
                    "publishedAt": 1760544000000,
                    "media": [{"url": "https://pbs.twimg.com/media/a.jpg?name=orig", "mediaType": 1, "sourceId": "1001", "index": 1, "altText": "Backfilled ALT"}],
                    "raw": {"id": "1001"},
                },
                "result": {
                    "username": "alice", "kind": "post", "contentId": "1001",
                    "url": "https://x.com/alice/status/1001", "caption": "old post",
                    "files": [{"relativePath": "x/alice/media/1001_01.jpg", "bytes": 20, "mediaType": 1}],
                    "errors": [],
                },
            }), encoding="utf-8")
            x_snap = Snapshot(root, state, "x", "alice").collect()
            x_paths = {f["path"] for f in x_snap["files"]}
            self.assertIn("x/alice/avatar/00001_20261205_150000_JST_1955359038532653056.jpg", x_paths)
            self.assertIn("x/alice/avatar/history.json", x_paths)
            self.assertIn("x/alice/header/00001_20261205_150100_JST_1690175171.jpg", x_paths)
            self.assertIn("x/alice/header/history.json", x_paths)
            post_rec = next(r for r in x_snap["records"] if r["kind"] == "post")
            self.assertEqual(post_rec["mediaAlt"], [{"file": "x/alice/media/1001_01.jpg", "altText": "Backfilled ALT"}])
            x_avatar_rec = next(r for r in x_snap["records"] if r["kind"] == "avatar")
            self.assertEqual(x_avatar_rec["url"], "https://x.com/alice")
            self.assertEqual(x_avatar_rec["files"], ["x/alice/avatar/00001_20261205_150000_JST_1955359038532653056.jpg"])
            x_header_rec = next(r for r in x_snap["records"] if r["kind"] == "header")
            self.assertEqual(x_header_rec["url"], "https://x.com/alice")
            self.assertEqual(x_header_rec["files"], ["x/alice/header/00001_20261205_150100_JST_1690175171.jpg"])

            # Zero-post X account with archived avatar still exports cleanly.
            zero_avatar = root / "x/bob/avatar"
            zero_avatar.mkdir(parents=True)
            (zero_avatar / "00001_20261205_150500_JST_777.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"2" * 16)
            (zero_avatar / "history.json").write_text(json.dumps({
                "version": 1,
                "platform": "x",
                "username": "bob",
                "versions": [{"index": 1, "versionId": "777", "relativePath": "avatar/00001_20261205_150500_JST_777.png", "detectedAt": 1796450700000}],
            }), encoding="utf-8")
            bob_snap = Snapshot(root, state, "x", "bob").collect()
            self.assertEqual(bob_snap["missing"], [])
            self.assertEqual(len(bob_snap["records"]), 1)
            self.assertEqual(bob_snap["records"][0]["kind"], "avatar")

    def test_synology_exclusion_highlight_prefix_fast_path_and_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "downloads"
            state = Path(tmp) / "state"
            state.mkdir()
            hl_dir = root / "instagram/alice/highlight/01_trip"
            hl_dir.mkdir(parents=True)
            (hl_dir / "001.jpg").write_bytes(b"img1")
            (hl_dir / "002.jpg").write_bytes(b"img2")
            (hl_dir / "@eaDir").mkdir()
            (hl_dir / "@eaDir/SYNOFILE_THUMB_M.jpg").write_bytes(b"thumb")
            (hl_dir / "SYNOFILE_THUMB_S.jpg").write_bytes(b"thumb2")
            atomic(state / "health.json", {"targets": [{"username": "alice", "target": "123"}]})
            atomic(state / "catalog-123.json", {"assets": {
                "1": {"archiveDone": True, "relativePath": "highlight/01_trip/001.jpg", "kind": "highlight", "parent": "highlight:17890001"},
                "2": {"archiveDone": True, "relativePath": "highlight/01_trip/002.jpg", "kind": "highlight"},
            }})
            snap = Snapshot(root, state, "ig", "alice")
            result = snap.collect()
            paths = {f["path"] for f in result["files"]}
            self.assertEqual(paths, {"instagram/alice/highlight/01_trip/001.jpg", "instagram/alice/highlight/01_trip/002.jpg"})
            self.assertEqual(result["missing"], [])
            urls = {r["files"][0]: r["url"] for r in result["records"]}
            self.assertEqual(urls["instagram/alice/highlight/01_trip/001.jpg"], "https://www.instagram.com/stories/highlights/17890001/")
            self.assertIsNone(urls["instagram/alice/highlight/01_trip/002.jpg"])

            # Expected hit in self.files short-circuits without calling safe_open.
            with patch("export_service.snapshot.safe_open", side_effect=AssertionError("should not reopen")):
                self.assertEqual(snap.add("instagram/alice/highlight/01_trip/001.jpg", True), "instagram/alice/highlight/01_trip/001.jpg")

            # safe_open closes fd if fstat fails.
            closed = []
            real_close = os.close

            def track_close(fd):
                closed.append(fd)
                return real_close(fd)

            with patch("export_service.snapshot.os.fstat", side_effect=OSError("stat failed")), \
                    patch("export_service.snapshot.os.close", side_effect=track_close):
                with self.assertRaises(OSError):
                    safe_open(root, "instagram/alice/highlight/01_trip/001.jpg")
            self.assertGreaterEqual(len(closed), 2)

            # TikTok catalog symlink rejection & processing TOCTOU resilience.
            tt_dir = state / "tiktok/catalog"
            tt_dir.mkdir(parents=True)
            outside = Path(tmp) / "outside.sqlite"
            outside.write_bytes(b"")
            (tt_dir / "catalog.sqlite").symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "UNSAFE_PATH"):
                Snapshot(root, state, "tt", "alice").collect()
            (tt_dir / "catalog.sqlite").unlink()
            (tt_dir / "catalog.sqlite").write_bytes(b"")
            (tt_dir / "catalog.sqlite-wal").symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "UNSAFE_PATH"):
                Snapshot(root, state, "tt", "alice").collect()
            (tt_dir / "catalog.sqlite-wal").unlink()
            (tt_dir / "catalog.sqlite").unlink()

            live = root / "tiktok/alice/live/final.mp4"
            live.parent.mkdir(parents=True)
            live.write_bytes(b"video")
            proc = state / "tiktok/processing"
            proc.mkdir(parents=True)
            vanishing = proc / "job.json"
            vanishing.write_text("{}", encoding="utf-8")
            with patch("export_service.snapshot.read_json", side_effect=FileNotFoundError("gone")):
                tt_snap = Snapshot(root, state, "tt", "alice").collect()
            self.assertEqual([f["path"] for f in tt_snap["files"]], ["tiktok/alice/live/final.mp4"])


if __name__ == "__main__":
    unittest.main()
