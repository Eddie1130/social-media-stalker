"""Validated platform avatars with bounded downloads and disk retention."""

from collections import OrderedDict
import hashlib
import os
from pathlib import Path
import stat
import tempfile
from threading import BoundedSemaphore, Event, Lock, RLock, Thread
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from export_service.snapshot import safe_open
from shared.relationship_archive import account_id, valid_avatar


MAX_BYTES = 2 * 1024 * 1024
DAY = 86400
HOSTS = {
    "instagram": ("cdninstagram.com", "fbcdn.net"),
    "x": ("pbs.twimg.com",),
    "tiktok": ("tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com",
               "ibytedtos.com", "muscdn.com"),
}
TYPES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}


def allowed_url(platform, value):
    if platform not in HOSTS or not valid_avatar(value):
        return False
    try:
        parsed = urlsplit(value)
        if parsed.port not in (None, 443) or "\\" in value or any(ord(c) < 32 for c in value):
            return False
        return any(parsed.hostname == host or (platform != "x" and parsed.hostname.endswith("." + host))
                   for host in HOSTS[platform])
    except ValueError:
        return False


def image_type(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    return None


class AvatarRedirect(HTTPRedirectHandler):
    max_redirections = 3

    def __init__(self, platform):
        self.platform = platform

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed_url(self.platform, newurl):
            raise URLError("AVATAR_REDIRECT_DENIED")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(platform, url):
    if not allowed_url(platform, url):
        return None, False
    opener = build_opener(ProxyHandler({}), AvatarRedirect(platform))
    try:
        request = Request(url, headers={"Accept": "image/jpeg,image/png,image/webp,image/gif",
                                        "Accept-Encoding": "identity", "User-Agent": "ArchiveViewer/2"})
        with opener.open(request, timeout=5) as response:
            size = response.headers.get("Content-Length")
            if size and (not size.isdecimal() or int(size) > MAX_BYTES):
                return None, False
            chunks = []
            remaining = MAX_BYTES + 1
            deadline = time.monotonic() + 6
            while remaining:
                chunk = response.read1(min(65536, remaining))
                if not chunk:
                    break
                if time.monotonic() > deadline:
                    return None, False
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
        suffix = image_type(data)
        if len(data) <= MAX_BYTES and suffix:
            return (data, suffix), False
    except HTTPError as error:
        with error:
            return None, error.code in (403, 404, 410)
    except (OSError, ValueError):
        pass
    return None, False


def positive_env(name, default):
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


class AvatarCache:
    def __init__(self, root, *, ttl=None, max_bytes=None, max_files=None, background=True):
        self.root = Path(root)
        self.ttl = ttl if ttl is not None else positive_env("AVATAR_CACHE_TTL_DAYS", 30) * DAY
        self.max_bytes = max_bytes if max_bytes is not None else positive_env("AVATAR_CACHE_MAX_MB", 500) * 1024**2
        self.max_files = max_files if max_files is not None else positive_env("AVATAR_CACHE_MAX_FILES", 50000)
        self.lock = RLock()
        self._prune_lock = Lock()
        self.gate = BoundedSemaphore(4)
        self.stop = Event()
        self.prune_requested = Event()
        self.inflight = set()
        self.negative = OrderedDict()
        self.summary = {"files": 0, "bytes": 0, "lastPruneAt": None}
        self.thread = Thread(target=self._run, name="avatar-prune", daemon=True) if background else None
        if self.thread:
            self.thread.start()

    def close(self):
        self.stop.set()
        self.prune_requested.set()
        if self.thread:
            self.thread.join(timeout=1)

    def health(self):
        # Read the atomically replaced summary snapshot without blocking /health on prune I/O.
        return dict(self.summary)

    def _run(self):
        while not self.stop.is_set():
            self.prune_requested.clear()
            try:
                self.prune()
            except OSError:
                pass
            if not self.stop.is_set():
                self.prune_requested.wait(DAY)

    def _directory(self, platform, identifier):
        if platform not in HOSTS:
            raise ValueError("AVATAR_PLATFORM_INVALID")
        identifier = account_id(identifier)
        prefix = hashlib.sha256(identifier.encode("ascii")).hexdigest()[:2]
        return self.root / platform / prefix

    def _existing(self, directory, identifier):
        for suffix in TYPES:
            path = directory / f"{identifier}.{suffix}"
            try:
                with safe_open(self.root, path.relative_to(self.root).as_posix()) as stream:
                    info = os.fstat(stream.fileno())
                    data = stream.read(MAX_BYTES + 1)
                    if len(data) <= MAX_BYTES and image_type(data) == suffix:
                        now = time.time()
                        if now - info.st_mtime > 3600:
                            if os.utime in os.supports_fd:
                                try:
                                    os.utime(stream.fileno(), (now, now))
                                except NotImplementedError:
                                    os.utime(path, (now, now), follow_symlinks=False)
                            else:
                                os.utime(path, (now, now), follow_symlinks=False)
                        return data, suffix
            except (OSError, ValueError):
                continue
        return None

    def _store(self, directory, identifier, data, suffix):
        self.root.mkdir(parents=True, exist_ok=True)
        for path in (self.root, directory.parent, directory):
            path.mkdir(exist_ok=True)
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise OSError("AVATAR_DIRECTORY_INVALID")
        path = directory / f"{identifier}.{suffix}"
        old_size = None
        try:
            old_info = path.lstat()
            if stat.S_ISREG(old_info.st_mode):
                old_size = old_info.st_size
        except FileNotFoundError:
            pass
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".avatar-", delete=False) as stream:
            temp = Path(stream.name)
            try:
                stream.write(data)
                stream.close()
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
        delta_files = 0 if old_size is not None else 1
        delta_bytes = len(data) - (old_size or 0)
        for other_suffix in TYPES:
            if other_suffix == suffix:
                continue
            other = directory / f"{identifier}.{other_suffix}"
            try:
                other_info = other.lstat()
                if not stat.S_ISREG(other_info.st_mode):
                    continue
                other.unlink()
                delta_files -= 1
                delta_bytes -= other_info.st_size
            except FileNotFoundError:
                continue
        current = self.summary
        files = max(0, current["files"] + delta_files)
        total_bytes = max(0, current["bytes"] + delta_bytes)
        self.summary = {"files": files, "bytes": total_bytes, "lastPruneAt": current["lastPruneAt"]}
        if total_bytes > self.max_bytes or files > self.max_files:
            if self.thread:
                self.prune_requested.set()
            else:
                return True
        return False

    def get(self, platform, identifier, source, refresh):
        directory = self._directory(platform, identifier)
        key = (platform, identifier)
        with self.lock:
            result = self._existing(directory, identifier)
            if result:
                return result
            expiry = self.negative.get(key, 0)
            if expiry > time.monotonic() or key in self.inflight or not self.gate.acquire(blocking=False):
                return None
            self.negative.pop(key, None)
            self.inflight.add(key)
        need_prune = False
        try:
            result, expired = download(platform, source())
            if expired:
                result, _ = download(platform, refresh())
            with self.lock:
                if result:
                    try:
                        need_prune = self._store(directory, identifier, *result)
                    except OSError:
                        pass
                else:
                    self.negative[key] = time.monotonic() + 60
                    if len(self.negative) > 4096:
                        self.negative.popitem(last=False)
            if need_prune:
                try:
                    self.prune()
                except OSError:
                    pass
            return result
        finally:
            with self.lock:
                self.inflight.discard(key)
                self.gate.release()

    def prune(self, now=None):
        now = time.time() if now is None else now
        with self._prune_lock:
            files = []
            if self.root.is_dir() and not self.root.is_symlink():
                for platform in HOSTS:
                    platform_path = self.root / platform
                    if platform_path.is_symlink() or not platform_path.is_dir():
                        continue
                    for directory in platform_path.iterdir():
                        if directory.is_symlink() or not directory.is_dir():
                            continue
                        for path in directory.iterdir():
                            try:
                                info = path.lstat()
                                if not stat.S_ISREG(info.st_mode):
                                    continue
                                if path.suffix[1:] not in TYPES and not path.name.startswith(".avatar-"):
                                    continue
                                if now - info.st_mtime > self.ttl:
                                    path.unlink(missing_ok=True)
                                else:
                                    files.append((info.st_mtime, info.st_size, path))
                            except FileNotFoundError:
                                continue
            count, size = len(files), sum(item[1] for item in files)
            if count > self.max_files or size > self.max_bytes:
                for _, length, path in sorted(files):
                    if count < self.max_files * 0.85 and size < self.max_bytes * 0.85:
                        break
                    path.unlink(missing_ok=True)
                    count -= 1
                    size -= length
            self.summary = {"files": count, "bytes": size, "lastPruneAt": int(now * 1000)}
