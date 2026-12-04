"""Portable archive data for the HTTP and browser integration tests."""

import base64
import json
import os
from pathlib import Path
import time

from shared.relationship_archive import save


PIXEL = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jH1sAAAAASUVORK5CYII="
)


def create_archive(root):
    root = Path(root)
    for directory in ("downloads", "watch", "control", "watchdog-state", "exports", "cache"):
        (root / directory).mkdir(parents=True, exist_ok=True)

    def write(relative, data):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode("utf-8"))

    at = int(time.time() * 1000)
    write("watch/archive-layout.json", {"accounts": {"123": "alice"}})
    write("watch/health.json", {"at": at, "phase": "running", "targets": [
        {"username": "alice", "target": "123", "officialCounts": {"posts": 1}},
    ]})
    write("watch/catalog-123.json", {"assets": {"post:501:501": {
        "archiveDone": True, "relativePath": "posts/501/01.png", "kind": "post",
        "parent": "501", "id": "501", "code": "ABC501", "takenAt": 1796284800,
    }}, "captions": {"501": {"text": "archive garden"}}})
    write("downloads/instagram/alice/posts/501/01.png", PIXEL)
    write("downloads/x/alice/media/101_01.png", PIXEL)
    write("downloads/x/alice/posts/101.json", {
        "event": {"targetUsername": "alice", "statusId": "101", "kind": "post", "publishedAt": 1796284800000},
        "result": {"contentId": "101", "kind": "post", "caption": "archive timeline",
                   "files": [{"relativePath": "x/alice/media/101_01.png", "mediaType": 1}]},
    })
    write("downloads/tiktok/alice/live/20261203_180000_JST_123.mp4", b"recording")
    write("watch/x/health.json", {"at": at, "phase": "running", "targets": [{"username": "alice"}]})
    write("control/health.json", {"at": at, "pollOk": True, "lastPollAt": at})
    for platform in ("instagram", "x", "tiktok"):
        save(root / "downloads", platform, "alice", "followers", "123", 2,
             {"456": "bravo", "789": "charlie"}, complete=True,
             profiles={"456": {"display_name": "Bravo", "bio": "Museum notes", "followers": 0}})
        save(root / "downloads", platform, "alice", "following", "123", 1,
             {"456": "bravo"}, complete=True)

    return {
        "ARCHIVE_VIEWER_DOWNLOAD_ROOT": str(root / "downloads"),
        "ARCHIVE_VIEWER_WATCH_ROOT": str(root / "watch"),
        "ARCHIVE_VIEWER_CONTROL_ROOT": str(root / "control"),
        "ARCHIVE_VIEWER_WATCHDOG_ROOT": str(root / "watchdog-state"),
        "ARCHIVE_VIEWER_EXPORT_ROOT": str(root / "exports"),
        "ARCHIVE_VIEWER_CACHE_ROOT": str(root / "cache"),
    }


def serve_fixture(root):
    from viewer.server import main

    os.environ.update(create_archive(root))
    os.environ.update(ARCHIVE_VIEWER_BIND="127.0.0.1", ARCHIVE_VIEWER_PORT="0", ARCHIVE_VIEWER_DEV_BYPASS="1")
    main()
