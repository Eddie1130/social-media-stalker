"""Bounded, read-only profile enrichment through existing local workers."""

import json
import re
import socket
import stat
from threading import Lock, BoundedSemaphore
from pathlib import Path
from time import monotonic

from shared.relationship_archive import PLATFORMS, account_id, normalize_profile


CARD_FIELDS = frozenset({"avatar", "followers", "following", "posts", "created_at",
                         "name", "bio", "verified", "is_private"})
MAX_BATCH = 12
ALIASES = {
    "name": ("display_name",), "bio": ("description", "biography"),
    "avatar": ("profile_image_url", "profile_picture_url"),
    "followers": ("followers_count",), "following": ("following_count", "follows_count"),
    "posts": ("tweet_count", "media_count", "posts_count"), "listed": ("listed_count",),
}


def profile_fields(record):
    if not isinstance(record, dict):
        return {}
    metrics = record.get("public_metrics")
    result = dict(metrics) if isinstance(metrics, dict) else {}
    result.update(record)
    for field, alternatives in ALIASES.items():
        if result.get(field) is None or result[field] == "":
            for alias in alternatives:
                if result.get(alias) is not None and result[alias] != "":
                    result[field] = result[alias]
                    break
    return normalize_profile(result)


def merge_details(primary, extra):
    result = dict(primary)
    for key, value in extra.items():
        if result.get(key) is None or result[key] == "":
            result[key] = value
    return result


class ProfileLookup:
    def __init__(self, watch_root):
        self.root = Path(watch_root)
        self._gate = BoundedSemaphore(2)
        self._lock = Lock()
        self._next = {}
        self._inflight = set()
        self._cache = {}

    def _path(self, platform):
        if platform not in PLATFORMS:
            raise ValueError("RELATIONSHIP_INVALID_PLATFORM")
        return self.root / f"viewer-{platform}.sock"

    def available(self, platform):
        try:
            return stat.S_ISSOCK(self._path(platform).lstat().st_mode)
        except OSError:
            return False

    def fetch(self, platform, identifier, handle, *, refresh=False):
        identifier = account_id(identifier)
        if not isinstance(handle, str) or not re.fullmatch(r"[A-Za-z0-9_.]{1,30}", handle):
            return {}
        key = (platform, identifier, handle.casefold())
        now = monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if not refresh and cached and cached[0] > now:
                return cached[1]
            if (platform in self._inflight or self._next.get(platform, 0) > now
                    or not self._gate.acquire(blocking=False)):
                return {}
            self._inflight.add(platform)
        try:
            if not self.available(platform):
                return {}
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(10)
                connection.connect(str(self._path(platform)))
                connection.sendall(f"{identifier} {handle}\n".encode("ascii"))
                with connection.makefile("rb") as response:
                    line = response.readline(64 * 1024 + 1)
            if not line.endswith(b"\n") or len(line) > 64 * 1024:
                raise ValueError("PROFILE_RESPONSE_INVALID")
            fields = profile_fields(json.loads(line))
            if fields:
                with self._lock:
                    if len(self._cache) >= 2048:
                        self._cache.pop(next(iter(self._cache)))
                    self._cache[key] = (now + 300, fields)
            return fields
        except (OSError, ValueError):
            with self._lock:
                self._next[platform] = monotonic() + 15
            return {}
        finally:
            with self._lock:
                self._inflight.remove(platform)
                self._next[platform] = max(self._next.get(platform, 0), monotonic() + 1)
                self._gate.release()
