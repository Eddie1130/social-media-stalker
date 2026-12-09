from io import BytesIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import URLError
from urllib.request import Request

from viewer.avatar_cache import AvatarCache, AvatarRedirect, MAX_BYTES, allowed_url, download, image_type


JPEG = b"\xff\xd8\xffbody"
SOURCE = "https://pbs.twimg.com/profile"


class AvatarResponse(BytesIO):
    def __init__(self, body, **headers):
        super().__init__(body)
        self.headers = headers


class ViewerAvatarCacheTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cache = AvatarCache(self.root / "cache", ttl=10000, max_files=2, background=False)
        self.addCleanup(self.cache.close)

    def test_strict_url_and_redirect_validation(self):
        self.assertTrue(allowed_url("instagram", "https://example.cdninstagram.com/profile"))
        self.assertTrue(allowed_url("tiktok", "https://example.tiktokcdn-eu.com/profile"))
        self.assertTrue(allowed_url("x", SOURCE))
        for unsafe in ("https://pbs.twimg.com.example.com/profile", "http://pbs.twimg.com/profile",
                       "https://other.pbs.twimg.com/profile", "https://pbs.twimg.com:444/profile",
                       "https://member@pbs.twimg.com/profile", "https://example.com\\@pbs.twimg.com/profile"):
            self.assertFalse(allowed_url("x", unsafe), unsafe)
        with self.assertRaises(URLError):
            AvatarRedirect("x").redirect_request(Request(SOURCE), None, 301, "moved", {},
                                                 "https://example.com/profile")

    def test_magic_and_download_size_limit(self):
        self.assertEqual(image_type(JPEG), "jpg")
        self.assertEqual(image_type(b"GIF89a"), "gif")
        self.assertEqual(image_type(b"RIFF\x00\x00\x00\x00WEBP"), "webp")
        self.assertEqual(image_type(b"\x89PNG\r\n\x1a\n"), "png")
        self.assertIsNone(image_type(b"<svg/>"))
        for data, expected in ((JPEG, (JPEG, "jpg")), (b"<svg/>", None),
                               (JPEG + bytes(MAX_BYTES), None)):
            with self.subTest(size=len(data)), patch("viewer.avatar_cache.build_opener") as opener:
                opener.return_value.open.return_value = AvatarResponse(data)
                self.assertEqual(download("x", SOURCE), (expected, False))
                request = opener.return_value.open.call_args.args[0]
                self.assertIsNone(request.get_header("Cookie"))
        with patch("viewer.avatar_cache.build_opener") as opener:
            opener.return_value.open.return_value = AvatarResponse(JPEG, **{"Content-Length": str(MAX_BYTES + 1)})
            self.assertEqual(download("x", SOURCE), (None, False))

    def test_refresh_hit_and_throttled_access_time(self):
        refresh = Mock(return_value=SOURCE + "2")
        with patch("viewer.avatar_cache.download", side_effect=[(None, True), ((JPEG, "jpg"), False)]) as fetch:
            self.assertEqual(self.cache.get("x", "1", lambda: SOURCE, refresh), (JPEG, "jpg"))
            self.assertEqual(fetch.call_count, 2)
        refresh.assert_called_once()
        path, = self.root.glob("cache/x/*/*.jpg")
        now = time()
        os.utime(path, (now - 3601, now - 3601))
        with patch("viewer.avatar_cache.download") as fetch:
            self.assertEqual(self.cache.get("x", "1", lambda: SOURCE, refresh), (JPEG, "jpg"))
            accessed = path.stat().st_mtime
            self.assertGreater(accessed, now - 10)
            self.assertEqual(self.cache.get("x", "1", lambda: SOURCE, refresh), (JPEG, "jpg"))
            self.assertEqual(path.stat().st_mtime, accessed)
            fetch.assert_not_called()

    def test_prune_ttl_lru_and_rebuild(self):
        with patch("viewer.avatar_cache.download", return_value=((JPEG, "jpg"), False)) as fetch:
            for identifier in ("1", "2"):
                self.cache.get("x", identifier, lambda: SOURCE, lambda: None)
            first, = self.root.glob("cache/x/*/1.jpg")
            now = time()
            os.utime(first, (now - 500, now - 500))
            self.cache.get("x", "3", lambda: SOURCE, lambda: None)
            self.assertFalse(first.exists())
            self.assertLess(self.cache.health()["files"], 2 * .85)
            last, = self.root.glob("cache/x/*/3.jpg")
            os.utime(last, (now - 10001, now - 10001))
            self.cache.prune(now)
            self.assertFalse(last.exists())
            self.assertEqual(self.cache.health()["bytes"], 0)
            self.assertEqual(self.cache.get("x", "1", lambda: SOURCE, lambda: None), (JPEG, "jpg"))
            self.assertEqual(fetch.call_count, 4)

    def test_health_is_lock_free_and_store_replaces_other_suffixes(self):
        import threading

        png = b"\x89PNG\r\n\x1a\nlonger-png-body"
        directory = self.cache._directory("x", "99")
        self.cache._store(directory, "99", JPEG, "jpg")
        self.assertEqual(self.cache.health()["files"], 1)
        self.assertEqual(self.cache.health()["bytes"], len(JPEG))

        # Overwriting the same suffix updates byte delta without incrementing file count.
        bigger_jpg = JPEG + b"extra"
        self.cache._store(directory, "99", bigger_jpg, "jpg")
        self.assertEqual(self.cache.health()["files"], 1)
        self.assertEqual(self.cache.health()["bytes"], len(bigger_jpg))

        # Replacing with another suffix removes the stale file and reconciles counts.
        self.cache._store(directory, "99", png, "png")
        self.assertFalse((directory / "99.jpg").exists())
        self.assertTrue((directory / "99.png").exists())
        self.assertEqual(self.cache.health()["files"], 1)
        self.assertEqual(self.cache.health()["bytes"], len(png))

        locked = threading.Event()
        release = threading.Event()

        def hold_locks():
            with self.cache.lock, self.cache._prune_lock:
                locked.set()
                release.wait(timeout=5)

        holder = threading.Thread(target=hold_locks, daemon=True)
        holder.start()
        self.assertTrue(locked.wait(timeout=2))
        try:
            self.assertEqual(self.cache.health()["files"], 1)
        finally:
            release.set()
            holder.join(timeout=2)
