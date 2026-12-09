#!/usr/bin/env python3
"""Metadata-only image ALT backfill for archived X posts (non-regressive, no media re-download)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import time
from typing import Any
from urllib.parse import urlsplit
import uuid

import x_archive

USERNAME_RE = re.compile(r"^[a-z0-9_]{1,15}$")
STATUS_ID_RE = re.compile(r"^[1-9]\d{0,24}$")
MEDIA_FILENAME_RE = re.compile(r"^([1-9]\d{0,24})_(\d{2,4})\.(jpg|jpeg|png|webp)$")
CHECKPOINT_FLUSH_BATCH = 20
CHECKPOINT_FLUSH_SECONDS = 5.0


def _url_key(value: Any) -> tuple[str, str] | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = urlsplit(value)
        if parsed.netloc and parsed.path:
            return parsed.netloc.lower(), parsed.path
    except ValueError:
        return None
    return None


def _safe_open_ro(root: Path, relative: str):
    parts = PurePosixPath(relative).parts
    if not parts or relative.startswith("/") or "\\" in relative or "\0" in relative or any(p in {".", ".."} for p in parts):
        raise ValueError("X_UNSAFE_PATH")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        result = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
    finally:
        os.close(fd)
    info = os.fstat(result)
    if not stat.S_ISREG(info.st_mode):
        os.close(result)
        raise ValueError("X_UNSAFE_PATH")
    return os.fdopen(result, "rb"), info


def _image_magic_matches(prefix: bytes, ext: str) -> bool:
    ext = ext.lower()
    if ext in {".jpg", ".jpeg"}:
        return len(prefix) >= 3 and prefix[:3] == b"\xff\xd8\xff"
    if ext == ".png":
        return len(prefix) >= 8 and prefix[:8] == b"\x89PNG\r\n\x1a\n"
    if ext == ".webp":
        return len(prefix) >= 12 and prefix[:4] == b"RIFF" and prefix[8:12] == b"WEBP"
    return False


def _atomic_write_json(path: Path, payload: dict) -> None:
    if path.is_symlink():
        raise ValueError("X_UNSAFE_PATH")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    fd: int | None = None
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        stream = os.fdopen(fd, "w", encoding="utf-8")
        fd = None
        with stream:
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if fd is not None:
            os.close(fd)
        tmp.unlink(missing_ok=True)


def _item_alt_text(item: dict) -> str | None:
    for field in ("altText", "ext_alt_text"):
        value = item.get(field)
        if isinstance(value, str) and value.strip():
            return value
    return None


def existing_media_alts(event: dict) -> dict[tuple[str, int], str]:
    """Collect all currently persisted non-empty ALT texts by (sourceId, index)."""
    result: dict[tuple[str, int], str] = {}

    raw_by_url: dict[tuple[str, tuple[str, str]], str] = {}

    def record_raw_items(source: str, items: Any) -> None:
        if not source or not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            text = _item_alt_text(item)
            if not text:
                continue
            key = _url_key(item.get("url") or item.get("media_url_https") or item.get("media_url"))
            if key:
                raw_by_url[(source, key)] = text

    def collect_raw(post: Any) -> None:
        if not isinstance(post, dict):
            return
        source = str(post.get("id_str") or post.get("rest_id") or post.get("id") or "")
        media = post.get("media")
        if isinstance(media, dict):
            for group in ("all", "photos", "videos", "animated"):
                record_raw_items(source, media.get(group))
        for entities in (
            post.get("extended_entities"),
            (post.get("legacy") or {}).get("extended_entities") if isinstance(post.get("legacy"), dict) else None,
        ):
            if isinstance(entities, dict):
                record_raw_items(source, entities.get("media"))
        for key in ("quote", "quotedTweet", "retweetedTweet"):
            collect_raw(post.get(key))

    raw = event.get("raw")
    if isinstance(raw, dict):
        collect_raw(raw.get("raw_twscrape", raw))

    backfill = event.get("altBackfill")
    if isinstance(backfill, dict) and isinstance(backfill.get("media"), list):
        for entry in backfill["media"]:
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("sourceId") or "")
            idx = entry.get("index")
            alt = _item_alt_text(entry)
            if STATUS_ID_RE.fullmatch(sid) and isinstance(idx, int) and alt:
                result[(sid, idx)] = alt

    for item in event.get("media") or []:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("sourceId") or "")
        idx = item.get("index")
        if not STATUS_ID_RE.fullmatch(sid) or not isinstance(idx, int):
            continue
        direct = _item_alt_text(item)
        if direct:
            result[(sid, idx)] = direct
            continue
        url_key = _url_key(item.get("url"))
        if url_key and (sid, url_key) in raw_by_url and (sid, idx) not in result:
            result[(sid, idx)] = raw_by_url[(sid, url_key)]

    return result


def verify_local_images(root: Path, username: str, event: dict, result_block: dict) -> list[dict]:
    """Verify every archived photo for this post exists locally with matching size, magic bytes, and SHA-256."""
    files_by_id: dict[tuple[str, int], dict] = {}
    prefix = f"x/{username}/media/"
    for file_entry in result_block.get("files") or []:
        if not isinstance(file_entry, dict):
            continue
        rel = file_entry.get("relativePath")
        if not isinstance(rel, str) or not rel.startswith(prefix):
            continue
        match = MEDIA_FILENAME_RE.fullmatch(PurePosixPath(rel).name)
        if match:
            files_by_id[(match[1], int(match[2]))] = file_entry

    verified: list[dict] = []
    for item in event.get("media") or []:
        if not isinstance(item, dict) or item.get("mediaType") != 1:
            continue
        sid = str(item.get("sourceId") or "")
        idx = item.get("index")
        url_key = _url_key(item.get("url"))
        if not STATUS_ID_RE.fullmatch(sid) or not isinstance(idx, int) or url_key is None:
            raise ValueError("X_ALT_INVALID_MEDIA_RECORD")
        file_entry = files_by_id.get((sid, idx))
        if not file_entry:
            raise ValueError("X_ALT_LOCAL_FILE_MISSING")
        expected_bytes = file_entry.get("bytes")
        rel = file_entry["relativePath"]
        if not isinstance(expected_bytes, int) or expected_bytes < 12:
            raise ValueError("X_ALT_LOCAL_FILE_INVALID")
        stream, info = _safe_open_ro(root, rel)
        try:
            if info.st_size != expected_bytes:
                raise ValueError("X_ALT_LOCAL_SIZE_MISMATCH")
            digest = hashlib.sha256()
            prefix_bytes = b""
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                if len(prefix_bytes) < 32:
                    prefix_bytes += chunk[: 32 - len(prefix_bytes)]
                digest.update(chunk)
            if not _image_magic_matches(prefix_bytes, PurePosixPath(rel).suffix):
                raise ValueError("X_ALT_LOCAL_MAGIC_MISMATCH")
        finally:
            stream.close()
        verified.append(
            {
                "sourceId": sid,
                "index": idx,
                "urlKey": url_key,
                "relativePath": rel,
                "bytes": expected_bytes,
                "sha256": digest.hexdigest(),
            }
        )
    return verified


def _is_user_node(value: dict) -> bool:
    typename = value.get("__typename")
    if typename in {"User", "UserUnavailable"}:
        return True
    if typename in {"Tweet", "TweetWithVisibilityResults"}:
        return False
    legacy = value.get("legacy")
    if isinstance(legacy, dict) and "screen_name" in legacy and not any(
        key in legacy for key in ("extended_entities", "full_text", "conversation_id_str")
    ) and not isinstance(value.get("extended_entities"), dict):
        return True
    return False


def extract_tweet_details_metadata(payload: Any, source_id: str) -> dict | None:
    """Locate the exact tweet node by rest_id and extract its author and photo metadata."""
    found: dict | None = None

    def walk(value: Any) -> None:
        nonlocal found
        if found is not None:
            return
        if isinstance(value, dict):
            rest_id = value.get("rest_id")
            if rest_id is not None and str(rest_id) == source_id and not _is_user_node(value):
                legacy = value.get("legacy")
                if isinstance(legacy, dict) or isinstance(value.get("extended_entities"), dict):
                    found = value
                    return
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(payload)
    if found is None:
        return None

    legacy = found.get("legacy") or {}
    core = found.get("core") or {}
    user_result = ((core.get("user_results") or {}).get("result") or {}) if isinstance(core, dict) else {}
    author = (
        ((user_result.get("core") or {}).get("screen_name"))
        or ((user_result.get("legacy") or {}).get("screen_name"))
    )
    entities = found.get("extended_entities") or (legacy.get("extended_entities") if isinstance(legacy, dict) else None) or {}
    media_entries = entities.get("media", []) if isinstance(entities, dict) else []
    if not isinstance(media_entries, list):
        media_entries = []

    photos: dict[tuple[str, str], str | None] = {}
    for entry in media_entries:
        if not isinstance(entry, dict) or entry.get("type") != "photo":
            continue
        key = _url_key(entry.get("media_url_https") or entry.get("media_url"))
        if key is None:
            continue
        alt = entry.get("ext_alt_text")
        if alt is not None and not isinstance(alt, str):
            raise ValueError("X_ALT_INVALID_UPSTREAM_SCHEMA")
        photos[key] = alt.replace("\x00", "\ufffd") if isinstance(alt, str) and alt.strip() else None

    return {
        "sourceId": source_id,
        "author": author.lower() if isinstance(author, str) and author else None,
        "photos": photos,
    }


def merge_non_regressive_alts(
    event: dict,
    verified_images: list[dict],
    fetched_by_source: dict[str, dict],
    *,
    checked_at: str,
) -> tuple[dict, int, int]:
    """Merge verified upstream ALT metadata into event without ever erasing existing valid ALT."""
    prior = existing_media_alts(event)
    status_id = str(event.get("statusId") or "")
    author_username = str(event.get("authorUsername") or "").lower()

    resolved_entries: list[dict] = []
    added_or_updated = 0
    preserved_existing = 0

    for image in verified_images:
        sid = image["sourceId"]
        idx = image["index"]
        url_key = image["urlKey"]
        upstream = fetched_by_source.get(sid)
        if upstream is None:
            raise ValueError("X_ALT_UPSTREAM_TWEET_MISSING")
        if sid == status_id and upstream.get("author") and author_username and upstream["author"] != author_username:
            raise ValueError("X_ALT_AUTHOR_MISMATCH")
        photos = upstream["photos"]
        if url_key not in photos:
            raise ValueError("X_ALT_MEDIA_LAYOUT_MISMATCH")

        fetched_alt = photos[url_key]
        old_alt = prior.get((sid, idx))
        if isinstance(fetched_alt, str) and fetched_alt.strip():
            final_alt = fetched_alt
            if final_alt != old_alt:
                added_or_updated += 1
        elif isinstance(old_alt, str) and old_alt.strip():
            # Non-regression invariant: never erase an earlier valid ALT when API omits it.
            final_alt = old_alt
            preserved_existing += 1
        else:
            final_alt = None

        resolved_entries.append(
            {
                "sourceId": sid,
                "index": idx,
                "relativePath": image["relativePath"],
                "bytes": image["bytes"],
                "sha256": image["sha256"],
                "altText": final_alt,
            }
        )

    alt_by_id = {(entry["sourceId"], entry["index"]): entry["altText"] for entry in resolved_entries}
    updated_event = json.loads(json.dumps(event))
    for item in updated_event.get("media") or []:
        if not isinstance(item, dict) or item.get("mediaType") != 1:
            continue
        key = (str(item.get("sourceId") or ""), item.get("index"))
        alt = alt_by_id.get(key)
        if isinstance(alt, str) and alt.strip():
            item["altText"] = alt

    updated_event["altBackfill"] = {
        "version": 1,
        "checkedAt": checked_at,
        "source": "x_api",
        "mapping": "tweet-id-url-path-local-verified-v1",
        "localVerified": True,
        "media": resolved_entries,
    }
    return updated_event, added_or_updated, preserved_existing


async def fetch_source_details(api: Any, source_id: str) -> dict | None:
    if hasattr(api, "tweet_details_raw"):
        response = await api.tweet_details_raw(int(source_id))
        if response is None:
            return None
        return extract_tweet_details_metadata(response.json(), source_id)
    raise ImportError("X_TWSCRAPE_TWEET_DETAILS_UNAVAILABLE")


def _load_checkpoint(state_file: Path | None) -> dict:
    if state_file is None or not state_file.exists():
        return {"version": 1, "checked": {}}
    if state_file.is_symlink():
        raise ValueError("X_UNSAFE_PATH")
    data = json.loads(state_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("checked"), dict):
        raise ValueError("X_ALT_STATE_INVALID")
    return data


async def backfill_account_alt(
    *,
    root: Path | str,
    username: str,
    accounts_db: Path | str | None = None,
    api: Any = None,
    state_file: Path | str | None = None,
    post_ids: list[str] | None = None,
    limit: int = 0,
    force: bool = False,
    dry_run: bool = False,
) -> dict:
    name = username.removeprefix("@").lower()
    if not USERNAME_RE.fullmatch(name):
        raise ValueError("X_INVALID_USERNAME")
    base_root = Path(root).expanduser().absolute()
    if base_root.is_symlink() or not base_root.is_dir():
        raise ValueError("X_UNSAFE_PATH")

    posts_dir = base_root / "x" / name / "posts"
    if posts_dir.is_symlink():
        raise ValueError("X_UNSAFE_PATH")
    if not posts_dir.is_dir():
        return {
            "status": "complete",
            "username": name,
            "scanned": 0,
            "checked": 0,
            "updatedPosts": 0,
            "updatedImages": 0,
            "preservedExisting": 0,
            "unavailable": 0,
            "skippedIntegrity": 0,
            "skippedMismatch": 0,
            "skippedConcurrent": 0,
        }

    checkpoint_path = Path(state_file).expanduser().absolute() if state_file else None
    checkpoint = _load_checkpoint(checkpoint_path)

    selected_filter = None
    if post_ids:
        selected_filter = set()
        for pid in post_ids:
            if not STATUS_ID_RE.fullmatch(str(pid)):
                raise ValueError("X_INVALID_STATUS_ID")
            selected_filter.add(str(pid))

    if api is None:
        if x_archive.API is None:
            raise ImportError("X_TWSCRAPE_NOT_INSTALLED")
        if not accounts_db:
            raise ValueError("X_NO_ACCOUNT_AVAILABLE")
        api = x_archive.API(
            str(Path(accounts_db).expanduser()),
            raise_when_no_account=True,
            wait_timeout=30,
            wait_interval=5.0,
        )

    summary = {
        "status": "complete",
        "username": name,
        "scanned": 0,
        "checked": 0,
        "updatedPosts": 0,
        "updatedImages": 0,
        "preservedExisting": 0,
        "unavailable": 0,
        "skippedIntegrity": 0,
        "skippedMismatch": 0,
        "skippedConcurrent": 0,
    }
    cache: dict[str, dict | None] = {}
    checkpoint_dirty = 0
    last_checkpoint_flush = time.monotonic()

    def flush_checkpoint(*, force_flush: bool = False) -> None:
        nonlocal checkpoint_dirty, last_checkpoint_flush
        if not checkpoint_path or dry_run or checkpoint_dirty <= 0:
            return
        now_mono = time.monotonic()
        if force_flush or checkpoint_dirty >= CHECKPOINT_FLUSH_BATCH or now_mono - last_checkpoint_flush >= CHECKPOINT_FLUSH_SECONDS:
            _atomic_write_json(checkpoint_path, checkpoint)
            checkpoint_dirty = 0
            last_checkpoint_flush = now_mono

    try:
        for entry in sorted(posts_dir.iterdir()):
            if not re.fullmatch(r"[1-9]\d{0,24}\.json", entry.name):
                continue
            post_id = entry.stem
            if selected_filter is not None and post_id not in selected_filter:
                continue
            if not force and post_id in checkpoint["checked"]:
                continue

            rel_manifest = f"x/{name}/posts/{entry.name}"
            try:
                stream, before_stat = _safe_open_ro(base_root, rel_manifest)
                try:
                    record = json.load(stream)
                finally:
                    stream.close()
            except (OSError, ValueError):
                summary["skippedIntegrity"] += 1
                continue

            event = record.get("event") if isinstance(record, dict) else None
            result_block = record.get("result") if isinstance(record, dict) else None
            if not isinstance(event, dict) or not isinstance(result_block, dict):
                continue
            if str(event.get("statusId") or "") != post_id or str(event.get("targetUsername") or "").lower() != name:
                summary["skippedMismatch"] += 1
                continue

            photo_items = [item for item in (event.get("media") or []) if isinstance(item, dict) and item.get("mediaType") == 1]
            if not photo_items:
                continue

            summary["scanned"] += 1
            prior = existing_media_alts(event)
            missing_alt = any(
                not prior.get((str(item.get("sourceId") or ""), item.get("index")))
                for item in photo_items
            )
            if not force and not missing_alt:
                continue

            if limit > 0 and summary["checked"] >= limit:
                summary["status"] = "partial"
                break

            try:
                verified_images = verify_local_images(base_root, name, event, result_block)
            except (OSError, ValueError):
                summary["skippedIntegrity"] += 1
                continue

            source_ids = list(dict.fromkeys(img["sourceId"] for img in verified_images))
            fetched_by_source: dict[str, dict] = {}
            unavailable = False
            try:
                for sid in source_ids:
                    if sid not in cache:
                        cache[sid] = await fetch_source_details(api, sid)
                    if cache[sid] is None:
                        unavailable = True
                        break
                    fetched_by_source[sid] = cache[sid]
            except Exception as error:
                if type(error).__name__ == "NoAccountError":
                    summary["status"] = "partial"
                    summary["reason"] = "X_NO_ACCOUNT_AVAILABLE"
                    break
                raise

            summary["checked"] += 1
            checked_at = datetime.now(timezone.utc).isoformat()
            if unavailable:
                summary["unavailable"] += 1
                checkpoint["checked"][post_id] = {"status": "unavailable", "at": checked_at}
                checkpoint_dirty += 1
                flush_checkpoint()
                continue

            try:
                updated_event, added_count, preserved_count = merge_non_regressive_alts(
                    event, verified_images, fetched_by_source, checked_at=checked_at
                )
            except ValueError:
                summary["skippedMismatch"] += 1
                continue

            summary["preservedExisting"] += preserved_count
            if not dry_run:
                # Guard against concurrent writer updates before committing metadata.
                try:
                    current_stream, current_stat = _safe_open_ro(base_root, rel_manifest)
                    current_stream.close()
                except (OSError, ValueError):
                    summary["skippedIntegrity"] += 1
                    continue
                if (
                    current_stat.st_dev,
                    current_stat.st_ino,
                    current_stat.st_size,
                    current_stat.st_mtime_ns,
                ) != (
                    before_stat.st_dev,
                    before_stat.st_ino,
                    before_stat.st_size,
                    before_stat.st_mtime_ns,
                ):
                    summary["skippedConcurrent"] += 1
                    continue
                updated_record = {**record, "event": updated_event}
                _atomic_write_json(entry, updated_record)

            if added_count > 0:
                summary["updatedPosts"] += 1
                summary["updatedImages"] += added_count

            checkpoint["checked"][post_id] = {
                "status": "updated" if added_count > 0 else "checked",
                "at": checked_at,
                "altImages": sum(1 for m in updated_event["altBackfill"]["media"] if m.get("altText")),
            }
            checkpoint_dirty += 1
            flush_checkpoint()
    finally:
        flush_checkpoint(force_flush=True)

    return summary
