"""Single-writer export queue with independent, bounded HTTP download threads."""
from contextlib import contextmanager
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import threading
import time
from urllib.parse import urlsplit
import zipfile

from .snapshot import Snapshot, generation, read_json, safe_open

TTL = 24 * 3600
RETENTION = 7 * TTL
RESERVE = 1024**3
ACTIVE = {"queued", "building"}
TERMINAL = {"expired", "cancelled", "failed"}
HEARTBEAT_INTERVAL = 30
PROGRESS_INTERVAL = 10
MAX_RANGE_HEADER = 128
REQUEST_TIMEOUT = 30
X_ALT_VERSION = 1


def fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(file, value, *, sync=True):
    temporary = file.with_name(file.name + ".tmp")
    with open(temporary, "w", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        if sync:
            os.fsync(stream.fileno())
    os.replace(temporary, file)
    if sync:
        fsync_dir(file.parent)


def byte_range(value, size):
    if value is None:
        return 0, size - 1, False
    if not isinstance(value, str) or len(value) > MAX_RANGE_HEADER or "," in value or size <= 0:
        raise ValueError("INVALID_RANGE")
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", value)
    if not match or not any(match.groups()):
        raise ValueError("INVALID_RANGE")
    left, right = match.groups()
    if left:
        start, end = int(left), min(int(right), size - 1) if right else size - 1
    else:
        count = int(right)
        if count <= 0:
            raise ValueError("INVALID_RANGE")
        start, end = max(0, size - count), size - 1
    if start > end or start >= size:
        raise ValueError("INVALID_RANGE")
    return start, end, True


class ExportService:
    def __init__(self, root, watch, control, directory, base_url, clock=time.time):
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.port not in (None, 443) or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("EXPORT_HTTPS_ORIGIN_REQUIRED")
        self.root, self.watch, self.control = Path(root).absolute(), Path(watch).absolute(), Path(control).absolute()
        self.dir, self.base_url, self.clock = Path(directory).absolute(), base_url.rstrip("/"), clock
        if not self.root.is_dir() or self.root.is_symlink():
            raise ValueError("EXPORT_DOWNLOAD_MOUNT_MISSING")
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.dir.is_symlink() or self.dir == self.root or self.root in self.dir.parents:
            raise ValueError("EXPORT_UNSAFE_OUTPUT_DIRECTORY")
        os.chmod(self.dir, 0o700)
        self.guard = threading.RLock()
        self.downloads = {}
        self.stop = threading.Event()
        self.worker = None
        self._persisted = {}
        self._last_heartbeat = None
        self._settings_cache = None
        self._cleaned_zips = set()
        file = self.dir / "state.json"
        if (self.dir / "state.required").exists() and not file.exists():
            raise ValueError("EXPORT_HISTORY_MISSING")
        self.state = read_json(self.dir, "state.json", {"version": 1, "jobs": {}, "previews": {}, "processed": {}, "reports": {}})
        if self.state.get("version") != 1 or any(not isinstance(self.state.get(key), dict) for key in ("jobs", "previews", "processed", "reports")):
            raise ValueError("EXPORT_INVALID_STATE")
        for job in self.state["jobs"].values():
            if job["status"] == "building":
                job["status"] = "queued"
            if not re.fullmatch(r"[a-f0-9]{24}", job["id"]):
                raise ValueError("EXPORT_INVALID_JOB")
        for temporary in self.dir.glob("*.part"):
            if re.fullmatch(r"[a-f0-9]{24}\.part", temporary.name):
                temporary.unlink()
        self.persist()
        (self.dir / "state.required").touch(mode=0o600, exist_ok=True)

    def settings(self):
        path = self.control / "settings.json"
        try:
            info = os.lstat(path)
        except OSError:
            info = None
        if info is not None and stat.S_ISREG(info.st_mode):
            stamp = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
            with self.guard:
                cached = self._settings_cache
                if cached is not None and cached[0] == stamp:
                    return cached[1]
        try:
            with safe_open(self.control, "settings.json") as stream:
                finfo = os.fstat(stream.fileno())
                value = json.load(stream)
        except FileNotFoundError:
            with self.guard:
                self._settings_cache = None
            if (self.control / "settings.json.required").exists():
                raise ValueError("ARCHIVE_HISTORY_MISSING") from None
            raise
        except Exception:
            with self.guard:
                self._settings_cache = None
            raise
        if value.get("version") != 1 or value.get("ownerId") not in value.get("allowedIds", []) or not isinstance(value.get("users"), dict):
            with self.guard:
                self._settings_cache = None
            raise ValueError("EXPORT_SETTINGS_INVALID")
        stamp = (finfo.st_dev, finfo.st_ino, finfo.st_mtime_ns, finfo.st_ctime_ns, finfo.st_size)
        with self.guard:
            self._settings_cache = (stamp, value)
        return value

    def persist(self):
        with self.guard:
            # Cache immutable content only after each durable write succeeds. State
            # and reports can fail independently and must retry independently.
            for name, value in (("state.json", self.state), ("reports.json", self.state["reports"])):
                content = json.dumps(value, ensure_ascii=False, sort_keys=True)
                file = self.dir / name
                if self._persisted.get(name) == content and file.is_file():
                    continue
                atomic(file, value)
                self._persisted[name] = content

    def report(self, uid, text, rows=None, request=None, grant=None, message_id=None, progress=False):
        identity = secrets.token_hex(12)
        self.state["reports"][identity] = {"userId": uid, "text": text, "rows": rows or [], "requestId": request, "grant": grant, "messageId": message_id, "progress": progress}

    @staticmethod
    def buttons(platform, name):
        return [[{"text": "🔄 匯出狀態", "callback_data": f"ex:status:{platform}:{name}"}, {"text": "取消匯出", "callback_data": f"ex:cancel:{platform}:{name}"}]]

    def has_waiters(self, job, settings):
        return any(generation(settings, uid, job["platform"], job["name"]) == waiter["generation"] for uid, waiter in job["waiters"].items())

    def ready(self, job, uid, request=None):
        token = secrets.token_urlsafe(32)
        waiter = job["waiters"][uid]
        waiter.setdefault("hashes", []).append(hashlib.sha256(token.encode()).hexdigest())
        missing = job.get("missing", 0)
        text = f"{'⚠️ 封存不完整' if missing else '✅ 封存匯出完成'}：{job['platform'].upper()} @{job['name']}\n快照：{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(job['snapshotAt']))}\nZIP：{job['bytes'] / 1024**3:.2f} GiB；缺失 {missing} 項\n到期：{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(job['expires']))}\n持有連結即可下載，請審慎轉傳。\n{self.base_url}/files/{token}"
        grant = {"platform": job["platform"], "name": job["name"], "generation": waiter["generation"], "expires": job["expires"]}
        self.report(uid, text, self.buttons(job["platform"], job["name"]), request, grant, waiter.get("messageId"))

    def preview(self, command, settings, snapshot=None):
        uid, platform, name = command["userId"], command["platform"], command["name"]
        gen = generation(settings, uid, platform, name)
        if snapshot is None:
            snapshot = Snapshot(self.root, self.watch, platform, name).collect()
        identity = secrets.token_hex(8)
        self.state["previews"][identity] = {"userId": uid, "platform": platform, "name": name, "generation": gen, "expires": self.clock() + 600}
        text = f"匯出 {platform.upper()} @{name} 的全部自動封存\n目前可讀檔案：{len(snapshot['files'])}；估算 {snapshot['bytes'] / 1024**3:.2f} GiB\n已知缺失：{len(snapshot['missing'])} 項\n包含已有說明、來源清單；TikTok 包含已完成 LIVE。\n實際快照於開始打包時建立；有效 ZIP 會重用且不延長期限。\n確認後排隊，完成後下載連結有效 24 小時。"
        rows = [[{"text": "確認匯出", "callback_data": "ex:confirm:" + identity}, {"text": "取消", "callback_data": "menu"}]]
        self.report(uid, text, rows, command["id"])

    def confirm(self, command, settings):
        preview = self.state["previews"].get(command.get("preview"))
        uid = command["userId"]
        if not preview or preview["userId"] != uid or preview["expires"] <= self.clock() or generation(settings, uid, preview["platform"], preview["name"]) != preview["generation"]:
            raise ValueError("PREVIEW_EXPIRED")
        platform, name = preview["platform"], preview["name"]
        jobs = self.state["jobs"]
        # Repeated confirmation of the same target is harmless.
        existing = next((job for job in jobs.values() if job["platform"] == platform and job["name"] == name and (job["status"] in ACTIVE or job["status"] == "ready" and job["expires"] > self.clock() and (platform != "x" or job.get("xAltVersion") == X_ALT_VERSION))), None)
        if any(uid in job["waiters"] and job["status"] in ACTIVE and job is not existing for job in jobs.values()):
            raise ValueError("ONE_PENDING_REQUEST")
        if not existing:
            identity = secrets.token_hex(12)
            existing = {"id": identity, "platform": platform, "name": name, "status": "queued", "waiters": {}, "at": self.clock(), "done": 0}
            jobs[identity] = existing
        waiter = existing["waiters"].setdefault(uid, {"generation": preview["generation"]})
        if command.get("messageId"):
            waiter["messageId"] = command["messageId"]
            waiter.pop("progressText", None)
        if existing["status"] == "ready":
            self.ready(existing, uid, command["id"])
        else:
            text = self.progress_text(existing)
            waiter["progressText"] = text
            self.report(uid, text, self.buttons(platform, name), command["id"])

    def progress_text(self, job):
        text = f"{job['platform'].upper()} @{job['name']}"
        if job["status"] == "queued":
            ahead = sum(other["status"] == "building" or other["status"] == "queued" and other["at"] < job["at"]
                        for other in self.state["jobs"].values())
            return f"{text}：排隊中（前面有 {ahead} 項工作）\n預計剩餘時間：開始打包後估算"
        if "totalBytes" not in job or "total" not in job:
            return f"{text}：正在準備打包\n預計剩餘時間：估算中"
        done, total = job["done"], job["total"]
        processed = job.get("processedBytes", 0)
        remaining = job["totalBytes"] - processed
        elapsed = self.clock() - job["buildStartedAt"]
        estimate = "估算中"
        if remaining <= 0:
            estimate = "正在完成 ZIP"
        elif processed > 0 and elapsed >= 1:
            seconds = elapsed * remaining / processed
            estimate = "少於 1 分鐘" if seconds < 60 else f"約 {math.ceil(seconds / 60)} 分鐘"
        return f"{text}：打包中（已處理 {done}/{total} 個檔案）\n預計剩餘時間：{estimate}"

    def publish_progress(self, job):
        if job["status"] not in ACTIVE:
            return
        now = self.clock()
        text = self.progress_text(job)
        for uid, waiter in job["waiters"].items():
            if not waiter.get("messageId") or waiter.get("progressText") == text or now - waiter.get("progressAt", 0) < PROGRESS_INTERVAL:
                continue
            grant = {"platform": job["platform"], "name": job["name"], "generation": waiter["generation"], "expires": now + 120}
            self.report(uid, text, self.buttons(job["platform"], job["name"]), grant=grant, message_id=waiter["messageId"], progress=True)
            waiter.update(progressAt=now, progressText=text)

    def command(self, command, settings):
        uid, action = command["userId"], command["action"]
        if uid not in settings["allowedIds"]:
            return
        if action == "confirm":
            self.confirm(command, settings)
            return
        platform, name = command["platform"], command["name"]
        if not generation(settings, uid, platform, name):
            raise ValueError("FORBIDDEN")
        if action == "preview":
            self.preview(command, settings)
            return
        found = [job for job in self.state["jobs"].values() if job["platform"] == platform and job["name"] == name and uid in job["waiters"]]
        job = max(found, key=lambda j: j["at"]) if found else None
        if action == "cancel":
            for item in found:
                item["waiters"].pop(uid, None)
            # Preserve request acknowledgements even when its download is revoked.
            for report in self.state["reports"].values():
                grant = report.get("grant") or {}
                if report["userId"] == uid and grant.get("name") == name and grant.get("platform") == platform:
                    report.update(text="此下載連結已撤銷。", grant=None, rows=[])
            self.report(uid, "已取消你的申請並撤銷下載連結；其他申請者不受影響。", request=command["id"])
        elif action == "status":
            if job and job["status"] == "ready" and job["expires"] > self.clock():
                self.ready(job, uid, command["id"])
            else:
                labels = {"queued": "排隊中", "building": "打包中", "failed": "失敗", "cancelled": "已取消", "expired": "已到期"}
                text = labels.get(job["status"], "尚無申請") if job else "尚無申請"
                text = self.progress_text(job) if job and job["status"] in ACTIVE else f"{platform.upper()} @{name}：{text}"
                self.report(uid, text, self.buttons(platform, name), command["id"])

    def tick(self):
        settings = self.settings()  # Fail closed if settings cannot be read.
        pending = []
        with self.guard:
            now = self.clock()
            for key in settings.get("exportReceipts", {}):
                self.state["reports"].pop(key, None)
            for job_id, job in list(self.state["jobs"].items()):
                job["waiters"] = {uid: waiter for uid, waiter in job["waiters"].items() if generation(settings, uid, job["platform"], job["name"]) == waiter["generation"]}
                if job["status"] == "queued" and not job["waiters"]:
                    job["status"] = "cancelled"
                if job["status"] == "ready" and job["expires"] <= now:
                    job["status"] = "expired"
                if job["status"] in TERMINAL and not self.downloads.get(job_id):
                    if job_id not in self._cleaned_zips:
                        (self.dir / (job_id + ".zip")).unlink(missing_ok=True)
                        self._cleaned_zips.add(job_id)
                    if now - job.get("expires", job.get("at", now)) > RETENTION:
                        self.state["jobs"].pop(job_id, None)
                        self._cleaned_zips.discard(job_id)
            for command in settings.get("exportRequests", {}).values():
                identity = command.get("id", "")
                if identity in self.state["processed"]:
                    continue
                if not re.fullmatch(r"\d{1,20}-\d{1,16}", identity) or not identity.startswith(str(command.get("userId")) + "-"):
                    raise ValueError("EXPORT_INVALID_COMMAND")
                pending.append((identity, command))
        for identity, command in pending:
            snapshot = None
            preflight_error = None
            if command.get("action") == "preview":
                uid = command.get("userId")
                if uid in settings["allowedIds"]:
                    try:
                        platform, name = command["platform"], command["name"]
                        if not generation(settings, uid, platform, name):
                            raise ValueError("FORBIDDEN")
                        snapshot = Snapshot(self.root, self.watch, platform, name).collect()
                    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
                        preflight_error = error
            with self.guard:
                if identity in self.state["processed"]:
                    continue
                try:
                    if preflight_error is not None:
                        raise preflight_error
                    if command.get("action") == "preview" and snapshot is not None:
                        self.preview(command, settings, snapshot=snapshot)
                    else:
                        self.command(command, settings)
                except (OSError, ValueError, KeyError, sqlite3.Error) as error:
                    reasons = {"FORBIDDEN": "目前沒有此帳號的匯出權限。", "PREVIEW_EXPIRED": "確認畫面已過期或權限已變更，請重新開啟匯出。", "ONE_PENDING_REQUEST": "每人最多一個未完成申請，請先等待或取消原本的匯出。", "ACCOUNT_NOT_RESOLVED": "帳號尚未解析，請等待監控完成首次初始化。"}
                    self.report(command["userId"], reasons.get(str(error), "無法讀取完整封存資料，請稍後再試或聯絡管理員。"), request=identity)
                self.state["processed"][identity] = True
        with self.guard:
            self.state["processed"] = {key: True for key in self.state["processed"] if key in settings.get("exportRequests", {})}
            self.state["previews"] = {key: value for key, value in self.state["previews"].items() if value["expires"] > self.clock()}
            for job in self.state["jobs"].values():
                self.publish_progress(job)
            self.persist()
            if not self.stop.is_set() and (not self.worker or not self.worker.is_alive()):
                job = next((job for job in self.state["jobs"].values() if job["status"] == "queued"), None)
                if job:
                    job["status"] = "building"
                    job.pop("total", None)
                    self.persist()
                    self.worker = threading.Thread(target=self.build, args=(job,), name="archive-builder", daemon=True)
                    self.worker.start()
        now = self.clock()
        if self._last_heartbeat is None or now < self._last_heartbeat or now - self._last_heartbeat >= HEARTBEAT_INTERVAL:
            atomic(self.dir / "health.json", {"at": int(now * 1000)}, sync=False)
            self._last_heartbeat = now

    def build(self, job):
        temporary = self.dir / (job["id"] + ".part")
        try:
            snapshot_at = self.clock()
            snapshot = Snapshot(self.root, self.watch, job["platform"], job["name"]).collect()
            if not snapshot["files"] and not snapshot["records"]:
                raise ValueError("NO_ARCHIVED_FILES")
            # ZIP_STORED avoids recompressing media; reserve directory/manifest overhead.
            needed = snapshot["bytes"] + len(snapshot["files"]) * 1024 + len(json.dumps(snapshot).encode()) + RESERVE
            if shutil.disk_usage(self.dir).free < needed:
                raise ValueError("INSUFFICIENT_SPACE")
            with self.guard:
                job.update(snapshotAt=snapshot_at, total=len(snapshot["files"]), done=0,
                           totalBytes=snapshot["bytes"], processedBytes=0, buildStartedAt=self.clock())
                self.persist()
            missing = list(snapshot["missing"])
            saved = []
            processed = 0
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
                os.chmod(temporary, 0o600)
                for item in snapshot["files"]:
                    self.check_build(job)
                    relative = item["path"]
                    try:
                        source = safe_open(self.root, relative)
                    except (OSError, ValueError):
                        missing.append(relative)
                        processed += item["size"]
                        with self.guard:
                            job.update(done=job["done"] + 1, processedBytes=processed)
                        continue
                    with source:
                        info = os.fstat(source.fileno())
                        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != (item["dev"], item["ino"], item["size"], item["mtime"]):
                            missing.append(relative)
                            processed += item["size"]
                            with self.guard:
                                job.update(done=job["done"] + 1, processedBytes=processed)
                            continue
                        with archive.open(relative, "w", force_zip64=True) as output:
                            remaining = item["size"]
                            last_check = 0
                            while remaining:
                                if time.monotonic() - last_check > 1:
                                    self.check_build(job)
                                    if shutil.disk_usage(self.dir).free < RESERVE:
                                        raise ValueError("INSUFFICIENT_SPACE")
                                    with self.guard:
                                        job["processedBytes"] = processed
                                    last_check = time.monotonic()
                                chunk = source.read(min(1024**2, remaining))
                                if not chunk:
                                    raise ValueError("SOURCE_CHANGED_DURING_EXPORT")
                                output.write(chunk)
                                remaining -= len(chunk)
                                processed += len(chunk)
                        if os.fstat(source.fileno()).st_mtime_ns != item["mtime"]:
                            missing.append(relative)
                        else:
                            saved.append(relative)
                    with self.guard:
                        job.update(done=job["done"] + 1, processedBytes=processed)
                manifest = {"platform": job["platform"], "account": job["name"], "snapshotAt": snapshot_at, "files": saved, "missing": sorted(set(missing)), "records": snapshot["records"]}
                archive.writestr("export-manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
                if job["platform"] == "x":
                    lines = ["X 媒體 ALT 替代文字", "只列出封存中已保存的 ALT；未列出不代表原文一定沒有 ALT。", ""]
                    for record in manifest["records"]:
                        for item in record.get("mediaAlt", []):
                            lines.extend([record.get("url") or "", "檔案：" + item["file"], "ALT：", item["altText"], ""])
                    if not any(record.get("mediaAlt") for record in manifest["records"]):
                        lines.append("沒有已保存的 ALT。")
                    archive.writestr("X-ALT.txt", "\n".join(lines))
                archive.writestr("缺失清單.txt", "\n".join(manifest["missing"]) or "沒有已知缺失。")
            with open(temporary, "rb") as stream:
                os.fsync(stream.fileno())
            self.check_build(job)
            with self.guard:
                zip_path = self.dir / (job["id"] + ".zip")
                os.replace(temporary, zip_path)
                fsync_dir(self.dir)
                self._cleaned_zips.discard(job["id"])
                job.update(status="ready", expires=self.clock() + TTL, bytes=zip_path.stat().st_size, missing=len(set(missing)))
                if job["platform"] == "x":
                    job["xAltVersion"] = X_ALT_VERSION
                settings = self.settings()
                for uid, waiter in list(job["waiters"].items()):
                    if generation(settings, uid, job["platform"], job["name"]) == waiter["generation"]:
                        self.ready(job, uid)
                self.persist()
        except Exception as error:
            temporary.unlink(missing_ok=True)
            with self.guard:
                if self.stop.is_set():
                    job["status"] = "queued"
                else:
                    job["status"] = "cancelled" if str(error) == "EXPORT_CANCELLED" else "failed"
                    text = {"INSUFFICIENT_SPACE": "磁碟空間不足，已停止匯出；原始封存與其他有效 ZIP 均保留。", "NO_ARCHIVED_FILES": "尚無可匯出的已完成封存。"}.get(str(error), "匯出未完成，請重新申請或聯絡管理員；原始封存仍保留。")
                    for uid, waiter in job["waiters"].items():
                        self.report(uid, text, message_id=waiter.get("messageId"))
                self.persist()
        finally:
            temporary.unlink(missing_ok=True)

    def check_build(self, job):
        with self.guard:
            if self.stop.is_set() or not self.has_waiters(job, self.settings()):
                raise ValueError("EXPORT_CANCELLED")

    @contextmanager
    def download(self, token):
        digest = hashlib.sha256(token.encode()).hexdigest()
        job = None
        stream = None
        with self.guard:
            settings = self.settings()
            for candidate in self.state["jobs"].values():
                if candidate["status"] != "ready" or candidate["expires"] <= self.clock():
                    continue
                for uid, waiter in candidate["waiters"].items():
                    if any(secrets.compare_digest(value, digest) for value in waiter.get("hashes", [])) and generation(settings, uid, candidate["platform"], candidate["name"]) == waiter["generation"]:
                        job = candidate
                        break
                if job:
                    break
            if job:
                try:
                    stream = safe_open(self.dir, job["id"] + ".zip")
                except FileNotFoundError:
                    job = None
                else:
                    self.downloads[job["id"]] = self.downloads.get(job["id"], 0) + 1
        try:
            yield job, stream
        finally:
            if stream:
                stream.close()
                with self.guard:
                    remaining = self.downloads.get(job["id"], 0) - 1
                    if remaining > 0:
                        self.downloads[job["id"]] = remaining
                    else:
                        self.downloads.pop(job["id"], None)


class DownloadServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, service):
        self.service = service
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(address, Handler)

    def get_request(self):
        request, client_address = super().get_request()
        request.settimeout(REQUEST_TIMEOUT)
        return request, client_address

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, *_):
        pass  # Never log a request URL/token.


class Handler(BaseHTTPRequestHandler):
    server_version = "ArchiveDownload"
    sys_version = ""

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.transfer(False)

    def do_HEAD(self):
        self.transfer(True)

    def transfer(self, head):
        self.connection.settimeout(60)
        match = re.fullmatch(r"/files/([A-Za-z0-9_-]{43})", self.path)
        if not match:
            self.send_error(404)
            return
        try:
            with self.server.service.download(match[1]) as (job, stream):
                if not job:
                    self.send_error(404)
                    return
                size = os.fstat(stream.fileno()).st_size
                # A stable validator allows download managers to resume one snapshot.
                etag = '"' + job["id"] + '"'
                range_headers = self.headers.get_all("Range") or []
                if len(range_headers) > 1:
                    requested_range = ",".join(range_headers)
                else:
                    requested_range = range_headers[0] if range_headers and self.headers.get("If-Range", etag) == etag else None
                try:
                    start, end, partial = byte_range(requested_range, size)
                except ValueError:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(206 if partial else 200)
                for key, value in {"Content-Type": "application/zip", "Content-Disposition": f'attachment; filename="{job["platform"]}_{job["name"]}_archive.zip"', "Content-Length": str(end - start + 1), "Accept-Ranges": "bytes", "ETag": etag, "Cache-Control": "private, no-store, no-transform", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'"}.items():
                    self.send_header(key, value)
                if partial:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                if head:
                    return
                stream.seek(start)
                remaining = end - start + 1
                while remaining:
                    chunk = stream.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionError, TimeoutError):
            pass
        except (OSError, ValueError, KeyError):
            self.close_connection = True
            # Settings or storage failures never grant access.


def main():
    directory = Path(os.getenv("EXPORT_DIR", "/exports"))
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(directory / ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        service = ExportService(os.getenv("IG_ARCHIVE_DIR", "/downloads"), os.getenv("IG_STATE_DIR", "/watch"), os.getenv("IG_CONTROL_DIR", "/control"), directory, os.environ["ARCHIVE_EXPORT_BASE_URL"])
        server = DownloadServer((os.getenv("EXPORT_BIND", "127.0.0.1"), int(os.getenv("EXPORT_PORT", "8090"))), service)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: service.stop.set())
        try:
            while not service.stop.is_set():
                try:
                    service.tick()
                except (OSError, ValueError, KeyError):
                    print("EXPORT_STATE_OR_IO_ERROR", flush=True)
                service.stop.wait(1)
        finally:
            service.stop.set()
            if service.worker:
                service.worker.join(30)
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
