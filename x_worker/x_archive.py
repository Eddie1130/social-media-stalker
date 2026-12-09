#!/usr/bin/env python3
"""
x_archive.py

Long-running X/Twitter account archiver using twscrape.

Goals:
- Include the target account's own posts AND its reply-posts.
- Keep text, reply/conversation relationships, image URLs, video URLs/variants,
  quote/retweet media, and the full parsed twscrape object.
- Work around the ~3200 user-timeline ceiling by combining timelines with
  date-windowed SearchTimeline passes.
- Let twscrape handle per-account/per-endpoint rate limits and account rotation.
- Resume safely after Ctrl-C/network failure using SQLite checkpoints.
- Deduplicate by tweet/post ID.
- Use multiple differently aligned/search-filtered passes in --mode deep to
  maximize coverage.

This does NOT fetch every other user's replies underneath each target post.
It archives posts/replies AUTHORED BY the target account.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import uuid
import random
import sqlite3
import sys
import time
import weakref
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from typing import Any, AsyncIterator

from urllib.parse import urlsplit

DEFAULT_RESOLVE_TIMEOUT = 60.0
DEFAULT_STREAM_STEP_TIMEOUT = 120.0
_RETAINED_ALT_BY_ID: dict[int, dict[tuple[str, tuple[str, str]], str]] = {}

try:
    from twscrape import API
    from twscrape import models as twscrape_models
except ImportError:
    API = None
    twscrape_models = None


def _open_temp_file(target: Path) -> tuple[Path, Any]:
    temporary = target.with_name(target.name + "." + uuid.uuid4().hex + ".tmp")
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        return temporary, os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        temporary.unlink(missing_ok=True)
        raise


def _env_timeout(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def write_progress(path: Path | str | None, payload: dict) -> None:
    """Only expose stable non-secret job fields to the Telegram controller."""
    if not path:
        return
    allowed = {"status", "stage", "username", "start", "end", "posts", "completedWindows",
               "partialWindows", "failedWindows", "reason", "at", "timelineFailures",
               "totalWindows", "remainingWindows", "passes", "currentPass",
               "windowStart", "windowEnd", "lastWorkStage", "official_counts", "coverage_breakdown"}
    record = {key: value for key, value in payload.items() if key in allowed}
    record["at"] = int(time.time() * 1000)
    target = Path(path).expanduser().absolute()
    if target.is_symlink():
        raise ValueError("X_UNSAFE_PATH")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        temporary, stream = _open_temp_file(target)
        with stream:
            json.dump(record, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def profile_official_counts(target: Any, previous: dict) -> dict:
    fields = {"posts": "statusesCount", "mediaPosts": "mediaCount", "followers": "followersCount",
              "following": "friendsCount", "likes": "favouritesCount", "listed": "listedCount"}
    values = {key: getattr(target, name, None) for key, name in fields.items()}
    values = {key: value for key, value in values.items() if type(value) is int and 0 <= value <= 2**53 - 1}
    if not values:
        return previous

    at = time.time_ns() // 1_000_000
    result = {**previous, "source": "twscrape_profile", "observedAt": at}
    field_times = dict(previous.get("fieldObservedAt", {}))
    for key, value in values.items():
        if key == "listed":
            result["extra"] = {**previous.get("extra", {}), "listed": value}
            field_times["extra.listed"] = at
        else:
            result[key] = value
            field_times[key] = at
    result["fieldObservedAt"] = field_times
    return result


def resolve_start(start: date | None, target: Any, end: date) -> date:
    if start is None:
        created = getattr(target, "created", None)
        if not isinstance(created, datetime) or created.tzinfo is None:
            raise ValueError("X_START_DATE_REQUIRED")
        start = created.astimezone(timezone.utc).date()
        if start < date(2006, 3, 21) or start > datetime.now(timezone.utc).date():
            raise ValueError("X_START_DATE_REQUIRED")
    if start >= end:
        raise ValueError("X_INVALID_DATE_RANGE")
    return start


def is_suspected_ban_error(error: BaseException) -> bool:
    """Detect upstream 404/XClIdGen/Cloudflare abort signals that indicate read-only bans or blocks."""
    name = type(error).__name__
    if name in ("AbortReqError", "XClIdParseError"):
        return True
    if isinstance(error, ValueError) and str(error) in (
        "X_ACCOUNT_SUSPECTED_BANNED",
        "X_SEARCH_CIRCUIT_OPEN",
        "X_UPSTREAM_BLOCKED",
    ):
        return True
    return False


def failure_reason(error: BaseException) -> str:
    name = type(error).__name__
    if name == "NoAccountError":
        return "X_NO_ACCOUNT_AVAILABLE"
    if name in ("AbortReqError", "XClIdParseError"):
        message = str(error)
        if "Blocked by Cloudflare" in message or "Blocked by HTML" in message:
            return "X_UPSTREAM_BLOCKED"
        return "X_ACCOUNT_SUSPECTED_BANNED"
    if isinstance(error, ValueError) and re.fullmatch(r"X_[A-Z_]+", str(error)):
        return str(error)
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
        return "X_HISTORY_TIMEOUT"
    if isinstance(error, ImportError):
        return "X_TWSCRAPE_NOT_INSTALLED"
    if isinstance(error, OSError):
        return "X_HISTORY_STORAGE_ERROR"
    return "X_HISTORY_FAILED"


# ------------------------- JSON / model helpers -------------------------


def _remember_photo_alts(tweet: Any, descriptions: dict[tuple[str, tuple[str, str]], str]) -> None:
    if tweet is None or not descriptions:
        return
    try:
        setattr(tweet, "_retained_photo_alts", descriptions)
    except Exception:
        pass
    try:
        tid = id(tweet)
        _RETAINED_ALT_BY_ID[tid] = descriptions
        weakref.finalize(tweet, _RETAINED_ALT_BY_ID.pop, tid, None)
    except TypeError:
        pass


def _lookup_photo_alts(tweet: Any) -> dict[tuple[str, tuple[str, str]], str]:
    if tweet is None:
        return {}
    stored = getattr(tweet, "_retained_photo_alts", None)
    if isinstance(stored, dict):
        return stored
    found = _RETAINED_ALT_BY_ID.get(id(tweet))
    return found if isinstance(found, dict) else {}


def _resolve_item_alt(
    item: Any,
    post_id: str,
    descriptions: dict[tuple[str, tuple[str, str]], str],
    *,
    fallback_urls: tuple[Any, ...] = (),
) -> str | None:
    existing = item.get("altText") if isinstance(item, dict) else getattr(item, "altText", None)
    if isinstance(existing, str) and existing.strip():
        return existing
    if not descriptions or not post_id:
        return None
    urls: list[Any] = []
    if isinstance(item, dict):
        urls.extend([item.get("url"), item.get("thumbnailUrl"), item.get("thumbnail_url"), item.get("videoUrl"), item.get("video_url")])
    elif item is not None:
        urls.extend([getattr(item, "url", None), getattr(item, "thumbnailUrl", None), getattr(item, "videoUrl", None)])
    urls.extend(fallback_urls)
    for url in urls:
        key = _url_path_key(url)
        if key and (post_id, key) in descriptions:
            return descriptions[(post_id, key)]
    return None


def _inject_tweet_alts(
    raw: Any,
    obj: Any,
    descriptions: dict[tuple[str, tuple[str, str]], str],
    *,
    seen: set[int] | None = None,
) -> None:
    if not isinstance(raw, dict):
        return
    raw.pop("_retained_photo_alts", None)
    if seen is None:
        seen = set()
    if obj is not None:
        if id(obj) in seen:
            return
        seen.add(id(obj))
    post_id = str((getattr(obj, "id", None) if obj is not None else None) or raw.get("id_str") or raw.get("id") or "")
    merged_descriptions = _lookup_photo_alts(obj) or descriptions
    raw_media = raw.get("media")
    obj_media = getattr(obj, "media", None) if obj is not None else None
    if isinstance(raw_media, dict):
        for group_name in ("photos", "videos", "animated"):
            raw_items = raw_media.get(group_name)
            if not isinstance(raw_items, list):
                continue
            obj_items = getattr(obj_media, group_name, None) if obj_media is not None else None
            for index, raw_item in enumerate(raw_items):
                if not isinstance(raw_item, dict):
                    continue
                existing = raw_item.get("altText")
                if isinstance(existing, str) and existing.strip():
                    continue
                src_item = obj_items[index] if isinstance(obj_items, list) and index < len(obj_items) else None
                alt = _resolve_item_alt(src_item, post_id, merged_descriptions) if src_item is not None else None
                if not alt:
                    alt = _resolve_item_alt(raw_item, post_id, merged_descriptions)
                if alt:
                    raw_item["altText"] = alt
    for field in ("quotedTweet", "retweetedTweet"):
        if isinstance(raw.get(field), dict):
            _inject_tweet_alts(
                raw[field],
                getattr(obj, field, None) if obj is not None else None,
                merged_descriptions,
                seen=seen,
            )


def json_default(obj: Any):
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if is_dataclass(obj):
        data = asdict(obj)
        _inject_tweet_alts(data, obj, _lookup_photo_alts(obj))
        return data
    if hasattr(obj, "dict"):
        data = obj.dict()
        if isinstance(data, dict):
            _inject_tweet_alts(data, obj, _lookup_photo_alts(obj))
        return data
    if hasattr(obj, "__dict__"):
        data = dict(obj.__dict__)
        data.pop("_retained_photo_alts", None)
        return data
    return str(obj)


def model_dict(obj: Any) -> dict:
    if obj is None:
        return {}
    result: dict | None = None
    try:
        value = obj.dict()
        if isinstance(value, dict):
            result = value
    except Exception:
        pass
    if result is None:
        if is_dataclass(obj):
            result = asdict(obj)
        else:
            result = dict(getattr(obj, "__dict__", {}))
    _inject_tweet_alts(result, obj, _lookup_photo_alts(obj))
    return result


def safe_username(user: Any) -> str | None:
    return getattr(user, "username", None) if user is not None else None


def _is_mp4_variant(url: str, content_type: str | None) -> bool:
    ctype = (content_type or "").lower()
    if "mp4" in ctype:
        return True
    return bool(re.search(r"\.mp4(?:\?|$)", url, re.IGNORECASE))


def _is_playlist_url(url: str) -> bool:
    return bool(re.search(r"\.m3u8(?:\?|$)", url, re.IGNORECASE))


def media_from_tweet(tweet: Any, descriptions: dict[tuple[str, tuple[str, str]], str] | None = None) -> dict:
    media = getattr(tweet, "media", None)
    if media is None:
        return {"images": [], "videos": [], "animated_gifs": []}

    post_id = str(getattr(tweet, "id", "") or "")
    alt_map = _lookup_photo_alts(tweet) or (descriptions or {})

    images: list[str] = []
    photo_alts: dict[str, str] = {}
    for p in getattr(media, "photos", []) or []:
        url = getattr(p, "url", None)
        if url:
            images.append(url)
            alt = _resolve_item_alt(p, post_id, alt_map, fallback_urls=(url,))
            if alt and url not in photo_alts:
                photo_alts[url] = alt

    deduped_images = list(dict.fromkeys(images))

    videos = []
    for v in getattr(media, "videos", []) or []:
        variants = []
        for x in getattr(v, "variants", []) or []:
            url = getattr(x, "url", None)
            if not url:
                continue
            variants.append(
                {
                    "url": url,
                    "bitrate": getattr(x, "bitrate", None),
                    "content_type": getattr(x, "contentType", None),
                }
            )

        variants.sort(
            key=lambda x: (
                not _is_playlist_url(x["url"]),
                _is_mp4_variant(x["url"], x["content_type"]),
                x["bitrate"] is not None,
                x["bitrate"] or -1,
            ),
            reverse=True,
        )

        best_url = next((x["url"] for x in variants if not _is_playlist_url(x["url"])), None)
        video_entry: dict[str, Any] = {
            "thumbnail_url": getattr(v, "thumbnailUrl", None),
            "duration_ms": getattr(v, "duration", None),
            "views": getattr(v, "views", None),
            "best_url": best_url,
            "variants": variants,
        }
        alt = _resolve_item_alt(v, post_id, alt_map)
        if alt:
            video_entry["altText"] = alt
        videos.append(video_entry)

    animated = []
    for g in getattr(media, "animated", []) or []:
        gif_entry: dict[str, Any] = {
            "thumbnail_url": getattr(g, "thumbnailUrl", None),
            "video_url": getattr(g, "videoUrl", None),
        }
        alt = _resolve_item_alt(g, post_id, alt_map)
        if alt:
            gif_entry["altText"] = alt
        animated.append(gif_entry)

    result: dict[str, Any] = {
        "images": deduped_images,
        "videos": videos,
        "animated_gifs": animated,
    }
    if photo_alts:
        result["photos"] = [
            {"url": url, **({"altText": photo_alts[url]} if url in photo_alts else {})}
            for url in deduped_images
        ]
    return result


def compact_embedded_tweet(
    tweet: Any,
    descriptions: dict[tuple[str, tuple[str, str]], str] | None = None,
) -> dict | None:
    if tweet is None:
        return None
    user = getattr(tweet, "user", None)
    return {
        "id": str(getattr(tweet, "id", "")),
        "url": getattr(tweet, "url", None),
        "date": getattr(tweet, "date", None).isoformat()
        if getattr(tweet, "date", None)
        else None,
        "username": safe_username(user),
        "text": getattr(tweet, "rawContent", None),
        "media": media_from_tweet(tweet, descriptions),
    }


def normalize_tweet(tweet: Any, source: str) -> dict:
    user = getattr(tweet, "user", None)
    reply_user = getattr(tweet, "inReplyToUser", None)
    descriptions = _lookup_photo_alts(tweet)
    media = media_from_tweet(tweet, descriptions)
    raw = model_dict(tweet)

    return {
        "id": str(getattr(tweet, "id", "")),
        "url": getattr(tweet, "url", None),
        "date": getattr(tweet, "date", None).isoformat()
        if getattr(tweet, "date", None)
        else None,
        "user_id": str(getattr(user, "id", "")) if user is not None else None,
        "username": safe_username(user),
        "text": getattr(tweet, "rawContent", ""),
        "lang": getattr(tweet, "lang", None),
        "is_reply": getattr(tweet, "inReplyToTweetId", None) is not None,
        "in_reply_to_tweet_id": (
            str(getattr(tweet, "inReplyToTweetId", ""))
            if getattr(tweet, "inReplyToTweetId", None) is not None
            else None
        ),
        "in_reply_to_username": (
            safe_username(reply_user)
            or getattr(tweet, "inReplyToScreenName", None)
        ),
        "conversation_id": (
            str(getattr(tweet, "conversationId", ""))
            if getattr(tweet, "conversationId", None) is not None
            else None
        ),
        "reply_count": getattr(tweet, "replyCount", None),
        "retweet_count": getattr(tweet, "retweetCount", None),
        "like_count": getattr(tweet, "likeCount", None),
        "quote_count": getattr(tweet, "quoteCount", None),
        "view_count": getattr(tweet, "viewCount", None),
        "hashtags": list(getattr(tweet, "hashtags", []) or []),
        "media": media,
        "quoted_tweet": compact_embedded_tweet(
            getattr(tweet, "quotedTweet", None),
            descriptions,
        ),
        "retweeted_tweet": compact_embedded_tweet(
            getattr(tweet, "retweetedTweet", None),
            descriptions,
        ),
        "source": source,
        "raw_twscrape": raw,
    }


# ------------------------- SQLite archive -------------------------


class ArchiveDB:
    def __init__(self, path: Path):
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.execute("PRAGMA busy_timeout=15000")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._pending = 0
        self.progress = None
        self.search_plan = None
        self.progress_context = {"stage": "resolve", "lastWorkStage": "resolve",
                                 "currentPass": None, "windowStart": None, "windowEnd": None}
        self.timeline_failures = []
        self.failure = None
        self.job_scoped = False
        self.consecutive_search_failures = 0
        self._window_states: dict[str, str] | None = None
        self._window_version = 0
        self._progress_cache: dict[tuple, dict] = {}
        self._init_schema()
        stored = self.conn.execute("SELECT value FROM meta WHERE key='official_counts'").fetchone()
        self.official_counts = json.loads(stored[0]) if stored else {}
        self.coverage_breakdown = None

    def _init_schema(self):
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tweets (
                id TEXT PRIMARY KEY,
                date TEXT,
                username TEXT,
                url TEXT,
                text TEXT,
                is_reply INTEGER NOT NULL DEFAULT 0,
                in_reply_to_tweet_id TEXT,
                in_reply_to_username TEXT,
                conversation_id TEXT,
                media_json TEXT NOT NULL,
                quoted_json TEXT,
                retweeted_json TEXT,
                raw_json TEXT NOT NULL,
                sources_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_tweets_date
                ON tweets(date);
            CREATE INDEX IF NOT EXISTS idx_tweets_reply
                ON tweets(is_reply);

            CREATE TABLE IF NOT EXISTS windows (
                window_key TEXT PRIMARY KEY,
                pass_name TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                query TEXT NOT NULL,
                status TEXT NOT NULL,
                fetched INTEGER NOT NULL DEFAULT 0,
                kept INTEGER NOT NULL DEFAULT 0,
                duplicates INTEGER NOT NULL DEFAULT 0,
                wrong_author INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                note TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def close(self):
        self.conn.commit()
        self.conn.close()

    def begin_job(self):
        # Checkpoints persist across jobs, but completion describes this invocation.
        self.conn.execute("CREATE TEMP TABLE IF NOT EXISTS job_windows (window_key TEXT PRIMARY KEY)")
        self.conn.execute("DELETE FROM job_windows")
        self.job_scoped = True

    def track_window(self, key: str):
        if self.job_scoped:
            self.conn.execute("INSERT OR IGNORE INTO job_windows(window_key) VALUES(?)", (key,))

    def window_counts(self) -> dict:
        join = " JOIN job_windows USING(window_key)" if self.job_scoped else ""
        return dict(self.conn.execute("SELECT status, COUNT(*) FROM windows" + join + " GROUP BY status").fetchall())

    def report_work(self, stage: str, pass_name: str | None = None,
                    start: date | None = None, end: date | None = None):
        self.progress_context.update({"stage": stage, "lastWorkStage": stage,
                                      "currentPass": pass_name,
                                      "windowStart": start.isoformat() if start else None,
                                      "windowEnd": end.isoformat() if end else None})
        if self.progress:
            self.progress()

    def set_meta(self, key: str, value: Any):
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, default=json_default)
        self.conn.execute(
            """
            INSERT INTO meta(key, value) VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, value),
        )
        self.conn.commit()

    def window_states(self) -> dict[str, str]:
        if self._window_states is None:
            self._window_states = dict(self.conn.execute("SELECT window_key, status FROM windows").fetchall())
        return self._window_states

    def window_status(self, key: str) -> str | None:
        if self._window_states is not None:
            return self._window_states.get(key)
        row = self.conn.execute(
            "SELECT status FROM windows WHERE window_key=?", (key,)
        ).fetchone()
        return row[0] if row else None

    def mark_window(
        self,
        key: str,
        pass_name: str,
        start: date,
        end: date,
        query: str,
        status: str,
        fetched: int = 0,
        kept: int = 0,
        duplicates: int = 0,
        wrong_author: int = 0,
        attempts: int = 0,
        note: str | None = None,
    ):
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """
            INSERT INTO windows(
                window_key, pass_name, start_date, end_date, query,
                status, fetched, kept, duplicates, wrong_author,
                attempts, note, updated_at
            )
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(window_key) DO UPDATE SET
                status=excluded.status,
                fetched=excluded.fetched,
                kept=excluded.kept,
                duplicates=excluded.duplicates,
                wrong_author=excluded.wrong_author,
                attempts=excluded.attempts,
                note=excluded.note,
                updated_at=excluded.updated_at
            """,
            (
                key,
                pass_name,
                start.isoformat(),
                end.isoformat(),
                query,
                status,
                fetched,
                kept,
                duplicates,
                wrong_author,
                attempts,
                note,
                now,
            ),
        )
        self.conn.commit()
        if self._window_states is not None:
            self._window_states[key] = status
        self._window_version += 1
        self._progress_cache.clear()
        if self.progress:
            self.progress()

    def upsert_tweet(self, record: dict, source: str) -> bool:
        tweet_id = record["id"]
        if not tweet_id:
            return False

        row = self.conn.execute(
            "SELECT sources_json FROM tweets WHERE id=?", (tweet_id,)
        ).fetchone()

        if row:
            try:
                sources = set(json.loads(row[0]))
            except Exception:
                sources = set()
            is_new = False
        else:
            sources = set()
            is_new = True

        sources.add(source)
        now = datetime.now(timezone.utc).isoformat()

        self.conn.execute(
            """
            INSERT INTO tweets(
                id, date, username, url, text, is_reply,
                in_reply_to_tweet_id, in_reply_to_username, conversation_id,
                media_json, quoted_json, retweeted_json, raw_json,
                sources_json, updated_at
            )
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                date=excluded.date,
                username=excluded.username,
                url=excluded.url,
                text=excluded.text,
                is_reply=excluded.is_reply,
                in_reply_to_tweet_id=excluded.in_reply_to_tweet_id,
                in_reply_to_username=excluded.in_reply_to_username,
                conversation_id=excluded.conversation_id,
                media_json=excluded.media_json,
                quoted_json=excluded.quoted_json,
                retweeted_json=excluded.retweeted_json,
                raw_json=excluded.raw_json,
                sources_json=excluded.sources_json,
                updated_at=excluded.updated_at
            """,
            (
                tweet_id,
                record["date"],
                record["username"],
                record["url"],
                record["text"],
                1 if record["is_reply"] else 0,
                record["in_reply_to_tweet_id"],
                record["in_reply_to_username"],
                record["conversation_id"],
                json.dumps(record["media"], ensure_ascii=False, default=json_default),
                json.dumps(
                    record["quoted_tweet"],
                    ensure_ascii=False,
                    default=json_default,
                )
                if record["quoted_tweet"] is not None
                else None,
                json.dumps(
                    record["retweeted_tweet"],
                    ensure_ascii=False,
                    default=json_default,
                )
                if record["retweeted_tweet"] is not None
                else None,
                json.dumps(
                    record["raw_twscrape"],
                    ensure_ascii=False,
                    default=json_default,
                ),
                json.dumps(sorted(sources), ensure_ascii=False),
                now,
            ),
        )

        self._pending += 1
        if self._pending >= 25:
            self.conn.commit()
            self._pending = 0

        return is_new

    def commit(self):
        self.conn.commit()
        self._pending = 0

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM tweets").fetchone()[0]

    def export(self, out_dir: Path, username: str):
        self.commit()

        jsonl_path = out_dir / f"{username}_posts.jsonl"
        summary_path = out_dir / f"{username}_summary.json"
        target_username = username.lower()

        total = 0
        replies = 0
        with_media = 0
        oldest = None
        newest = None
        coverage = {}

        rows = self.conn.execute(
            """
            SELECT
                id, date, username, url, text, is_reply,
                in_reply_to_tweet_id, in_reply_to_username, conversation_id,
                media_json, quoted_json, retweeted_json,
                raw_json, sources_json
            FROM tweets
            ORDER BY date ASC, id ASC
            """
        )

        jsonl_tmp = None
        try:
            jsonl_tmp, f = _open_temp_file(jsonl_path)
            with f:
                for row in rows:
                    (
                        tid,
                        dt,
                        uname,
                        url,
                        text,
                        is_reply,
                        reply_to_id,
                        reply_to_username,
                        conversation_id,
                        media_json,
                        quoted_json,
                        retweeted_json,
                        raw_json,
                        sources_json,
                    ) = row

                    media = json.loads(media_json)
                    quoted = json.loads(quoted_json) if quoted_json else None
                    retweeted = json.loads(retweeted_json) if retweeted_json else None

                    record = {
                        "id": tid,
                        "url": url,
                        "date": dt,
                        "username": uname,
                        "text": text,
                        "is_reply": bool(is_reply),
                        "in_reply_to_tweet_id": reply_to_id,
                        "in_reply_to_username": reply_to_username,
                        "conversation_id": conversation_id,
                        "media": media,
                        "quoted_tweet": quoted,
                        "retweeted_tweet": retweeted,
                        "sources": json.loads(sources_json),
                        "raw_twscrape": json.loads(raw_json),
                    }

                    f.write(
                        json.dumps(
                            record,
                            ensure_ascii=False,
                            default=json_default,
                        )
                        + "\n"
                    )

                    total += 1
                    replies += int(bool(is_reply))
                    own_media = any(media.get(key) for key in ("images", "videos", "animated_gifs", "all", "ordered"))
                    if own_media:
                        with_media += 1
                    status_id = (retweeted.get("id") or tid) if retweeted else tid
                    # Imported manifests share one status ID with an account's self-repost.
                    if not retweeted:
                        coverage[status_id] = (False, own_media)
                    elif (retweeted.get("username") or "").lower() == target_username:
                        original_media = retweeted.get("media") or {}
                        coverage.setdefault(status_id, (False, any(original_media.get(key) for key in ("images", "videos", "animated_gifs", "all", "ordered"))))
                    else:
                        coverage.setdefault(status_id, (True, False))

                    if dt:
                        oldest = dt if oldest is None else min(oldest, dt)
                        newest = dt if newest is None else max(newest, dt)

                f.flush()
                os.fsync(f.fileno())
            os.replace(jsonl_tmp, jsonl_path)
        finally:
            if jsonl_tmp is not None:
                jsonl_tmp.unlink(missing_ok=True)

        status_counts = self.window_counts()
        unfinished_plan = self.search_plan is not None and search_progress(self, *self.search_plan)["remainingWindows"] > 0
        reposts = sum(repost for repost, _ in coverage.values())
        self.coverage_breakdown = {
            "uniquePosts": len(coverage), "nonRepostPosts": len(coverage) - reposts,
            "reposts": reposts, "ownMediaPosts": sum(own_media for _, own_media in coverage.values()),
        }

        summary = {
            "username": username,
            "posts": total,
            "reply_posts": replies,
            "posts_with_own_media": with_media,
            "official_counts": self.official_counts,
            "coverage_breakdown": self.coverage_breakdown,
            "oldest_date": oldest,
            "newest_date": newest,
            "window_status_counts": status_counts,
            "timeline_failures": list(self.timeline_failures),
            "status": "failed" if self.failure else "partial" if self.timeline_failures or unfinished_plan or any(status_counts.get(state, 0) for state in ("partial", "failed", "working")) else "complete",
            "reason": self.failure,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "files": {
                "jsonl": str(jsonl_path),
                "sqlite": str(self.path),
            },
        }
        summary_tmp = None
        try:
            summary_tmp, sf = _open_temp_file(summary_path)
            with sf:
                json.dump(summary, sf, ensure_ascii=False, indent=2)
                sf.flush()
                os.fsync(sf.fileno())
            os.replace(summary_tmp, summary_path)
        finally:
            if summary_tmp is not None:
                summary_tmp.unlink(missing_ok=True)

        return jsonl_path, None, summary_path, summary


def _url_path_key(value: Any) -> tuple[str, str] | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = urlsplit(value)
        if parsed.netloc and parsed.path:
            return parsed.netloc.lower(), parsed.path
    except ValueError:
        return None
    return None


def extract_primary_tweet_ids(payload: Any) -> set[str]:
    """Collect only top-level TimelineTweet rest_ids, excluding embedded quotes/parents."""
    ids: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if value.get("itemType") == "TimelineTweet" or value.get("__typename") == "TimelineTweet":
                tweet_results = value.get("tweet_results")
                result = tweet_results.get("result") if isinstance(tweet_results, dict) else None
                if isinstance(result, dict):
                    inner = result.get("tweet")
                    if isinstance(inner, dict):
                        result = inner
                    rest_id = result.get("rest_id")
                    if rest_id is not None and str(rest_id).strip():
                        ids.add(str(rest_id))
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(payload)
    return ids


def extract_photo_alts(payload: Any) -> dict[tuple[str, tuple[str, str]], str]:
    """Extract per-media ext_alt_text keyed by (tweet_id, (host, path))."""
    descriptions: dict[tuple[str, tuple[str, str]], str] = {}

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if value.get("__typename") != "User":
                legacy = value.get("legacy") or {}
                rest_id = value.get("rest_id")
                if isinstance(legacy, dict) and rest_id is not None and str(rest_id).strip():
                    post_id = str(rest_id)
                    entities = value.get("extended_entities") or legacy.get("extended_entities") or {}
                    media_list = entities.get("media", []) if isinstance(entities, dict) else []
                    if isinstance(media_list, list):
                        for entry in media_list:
                            if not isinstance(entry, dict):
                                continue
                            alt = entry.get("ext_alt_text")
                            url = entry.get("media_url_https") or entry.get("media_url")
                            key = _url_path_key(url)
                            if key and isinstance(alt, str) and alt.strip():
                                descriptions[(post_id, key)] = alt.replace("\x00", "\ufffd")
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(payload)
    return descriptions


def retain_photo_alt(payload: Any, tweets: list[Any]) -> list[Any]:
    """Backfill missing photo altText on parsed tweets without overwriting valid existing values."""
    descriptions = extract_photo_alts(payload)
    if not descriptions:
        return tweets
    seen: set[int] = set()

    def attach(tweet: Any) -> None:
        if tweet is None or id(tweet) in seen:
            return
        seen.add(id(tweet))
        _remember_photo_alts(tweet, descriptions)
        post_id = str(getattr(tweet, "id", "") or "")
        media = getattr(tweet, "media", None)
        for group_name in ("photos", "videos", "animated"):
            for item in getattr(media, group_name, []) or []:
                existing = getattr(item, "altText", None)
                if isinstance(existing, str) and existing.strip():
                    continue
                for attr in ("url", "thumbnailUrl", "videoUrl"):
                    key = _url_path_key(getattr(item, attr, None))
                    if key and (post_id, key) in descriptions:
                        try:
                            setattr(item, "altText", descriptions[(post_id, key)])
                        except Exception:
                            pass
                        break
        attach(getattr(tweet, "quotedTweet", None))
        attach(getattr(tweet, "retweetedTweet", None))

    for tweet in tweets:
        attach(tweet)
    return tweets


def primary_tweets_from_response(response: Any, parse_tweets_fn=None) -> list[Any]:
    """Return only TimelineTweet primary models so embedded quotes/parents never pollute pagination."""
    payload = response.json()
    ids = extract_primary_tweet_ids(payload)
    parser = parse_tweets_fn
    if parser is None:
        if twscrape_models is None or not hasattr(twscrape_models, "parse_tweets"):
            raise ImportError("X_TWSCRAPE_NOT_INSTALLED")
        parser = twscrape_models.parse_tweets
    tweets = list(parser(response))
    if tweets and not ids:
        raise ValueError("X_UNSUPPORTED_TIMELINE_SCHEMA")
    primary = [tweet for tweet in tweets if str(getattr(tweet, "id", "")) in ids]
    return retain_photo_alt(payload, primary)


async def iter_primary_tweets(raw_stream: AsyncIterator, limit: int = -1, parse_tweets_fn=None) -> AsyncIterator:
    """Iterate raw twscrape responses, counting only primary TimelineTweet models against limit."""
    count = 0
    async with aclosing(raw_stream) as pages:
        async for response in pages:
            for tweet in primary_tweets_from_response(response, parse_tweets_fn=parse_tweets_fn):
                yield tweet
                count += 1
                if limit > 0 and count >= limit:
                    return


class PrimaryTweetAPI:
    """Thin wrapper that filters timeline/search pages to primary TimelineTweet entries."""

    def __init__(self, api: Any, parse_tweets_fn=None):
        self._api = api
        self._parse_tweets_fn = parse_tweets_fn

    def __getattr__(self, name: str) -> Any:
        return getattr(self._api, name)

    def search(self, q: str, limit: int = -1, kv: Any = None):
        if hasattr(self._api, "search_raw"):
            return iter_primary_tweets(
                self._api.search_raw(q, limit=-1, kv=kv),
                limit=limit,
                parse_tweets_fn=self._parse_tweets_fn,
            )
        return self._api.search(q, limit=limit, kv=kv) if kv is not None else self._api.search(q, limit=limit)

    def user_tweets_and_replies(self, uid: int, limit: int = -1, kv: Any = None):
        if hasattr(self._api, "user_tweets_and_replies_raw"):
            return iter_primary_tweets(
                self._api.user_tweets_and_replies_raw(uid, limit=-1, kv=kv),
                limit=limit,
                parse_tweets_fn=self._parse_tweets_fn,
            )
        return self._api.user_tweets_and_replies(uid, limit=limit, kv=kv) if kv is not None else self._api.user_tweets_and_replies(uid, limit=limit)

    def user_media(self, uid: int, limit: int = -1, kv: Any = None):
        if hasattr(self._api, "user_media_raw"):
            return iter_primary_tweets(
                self._api.user_media_raw(uid, limit=-1, kv=kv),
                limit=limit,
                parse_tweets_fn=self._parse_tweets_fn,
            )
        return self._api.user_media(uid, limit=limit, kv=kv) if kv is not None else self._api.user_media(uid, limit=limit)


def wrap_primary_api(api: Any, parse_tweets_fn=None) -> Any:
    if any(hasattr(api, name) for name in ("search_raw", "user_tweets_and_replies_raw", "user_media_raw")):
        return PrimaryTweetAPI(api, parse_tweets_fn=parse_tweets_fn)
    return api


# ------------------------- Scraping -------------------------


def window_key(pass_name: str, start: date, end: date) -> str:
    return f"{pass_name}:{start.isoformat()}:{end.isoformat()}"


def iter_windows(
    start: date,
    end: date,
    days: int,
    offset_days: int = 0,
):
    """
    end is exclusive.

    offset_days changes the grouping boundaries for a verification pass.
    Example: main pass uses 7-day windows starting Jan 1; verify can use
    7-day windows starting Jan 4 so the same posts are searched under
    differently aligned windows.
    """
    if start >= end:
        return

    cursor = start

    if offset_days > 0:
        head_end = min(start + timedelta(days=offset_days), end)
        if cursor < head_end:
            yield cursor, head_end
        cursor = head_end

    while cursor < end:
        nxt = min(cursor + timedelta(days=days), end)
        yield cursor, nxt
        cursor = nxt


def split_midpoint(start: date, end: date) -> date:
    span = (end - start).days
    return start + timedelta(days=max(1, span // 2))


def search_progress(db: ArchiveDB, start: date, end: date, mode: str = "deep",
                    window_days: int = 7, special_window_days: int = 28) -> dict:
    """Count planned root windows; recursive split work never changes the total.

    A root split is complete only when every deterministic descendant is done.
    Partial/failed counts describe roots, and remaining includes both categories.
    Only exact root keys for this range/mode participate, including on resume.
    """
    if mode not in {"fast", "balanced", "deep"} or window_days < 1 or special_window_days < 1:
        raise ValueError("X_INVALID_SEARCH_PLAN")
    cache = getattr(db, "_progress_cache", None)
    cache_key = (start, end, mode, window_days, special_window_days, getattr(db, "_window_version", 0))
    if isinstance(cache, dict) and cache_key in cache:
        cached = cache[cache_key]
        return {**cached, "passes": [dict(item) for item in cached["passes"]]}

    passes = [("search_main", window_days, 0)]
    if mode in {"balanced", "deep"}:
        passes.extend([("search_replies", special_window_days, 0),
                       ("search_media", special_window_days, 0)])
    if mode == "deep":
        passes.append(("search_verify", window_days, max(1, window_days // 2)))
    states = db.window_states() if hasattr(db, "window_states") else dict(
        db.conn.execute("SELECT window_key, status FROM windows").fetchall()
    )
    resolved = {}

    def root_state(name, left, right):
        key = window_key(name, left, right)
        if key in resolved:
            return resolved[key]
        state = states.get(key)
        if state == "split":
            if (right - left).days <= 1:
                state = "partial"
            else:
                mid = split_midpoint(left, right)
                children = (root_state(name, left, mid), root_state(name, mid, right))
                state = ("done" if all(child == "done" for child in children) else
                         "failed" if "failed" in children else
                         "partial" if "partial" in children else None)
        resolved[key] = state
        return state

    totals = []
    for name, days, offset in passes:
        roots = [root_state(name, left, right) for left, right in iter_windows(start, end, days, offset)]
        totals.append({"name": name, "total": len(roots), "completed": roots.count("done"),
                       "partial": roots.count("partial"), "failed": roots.count("failed")})
    total = sum(item["total"] for item in totals)
    completed = sum(item["completed"] for item in totals)
    snapshot = {"totalWindows": total, "completedWindows": completed,
                "remainingWindows": total - completed,
                "partialWindows": sum(item["partial"] for item in totals),
                "failedWindows": sum(item["failed"] for item in totals), "passes": totals}
    if isinstance(cache, dict):
        cache[cache_key] = {**snapshot, "passes": [dict(item) for item in totals]}
    return snapshot


@asynccontextmanager
async def activity_progress(db: ArchiveDB, interval: float = 5.0, min_interval: float = 1.0):
    """Publish bounded heartbeats while an upstream iterator is waiting on I/O."""
    last_report = monotonic()

    def pulse():
        nonlocal last_report
        now = monotonic()
        if db.progress and now - last_report >= min_interval:
            db.progress()
            last_report = now

    async def heartbeat():
        while True:
            await asyncio.sleep(interval)
            pulse()

    task = asyncio.create_task(heartbeat()) if db.progress else None
    try:
        yield pulse
    finally:
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


async def consume_timeline(
    gen: AsyncIterator,
    db: ArchiveDB,
    target_user_id: int,
    source: str,
    *,
    step_timeout: float | None = None,
) -> tuple[int, int]:
    fetched = 0
    new = 0
    timeout = step_timeout if step_timeout is not None else _env_timeout(
        "X_HISTORY_STREAM_TIMEOUT", DEFAULT_STREAM_STEP_TIMEOUT
    )

    async with activity_progress(db) as pulse, aclosing(gen) as stream:
        while (tw := await asyncio.wait_for(anext(stream, None), timeout=timeout)) is not None:
            fetched += 1
            user = getattr(tw, "user", None)
            if user is not None and int(getattr(user, "id", -1)) == int(target_user_id):
                rec = normalize_tweet(tw, source)
                if db.upsert_tweet(rec, source):
                    new += 1
            if fetched % 100 == 0:
                pulse()

    db.commit()
    return fetched, new


async def run_timeline_passes(
    api: API,
    db: ArchiveDB,
    target_user_id: int,
    timeline_limit: int,
):
    failures = []
    db.timeline_failures = failures
    db.report_work("timeline_posts")
    print("\n[1/5] Recent user_tweets_and_replies timeline")
    try:
        fetched, new = await consume_timeline(
            api.user_tweets_and_replies(target_user_id, limit=timeline_limit),
            db,
            target_user_id,
            "user_tweets_and_replies",
        )
        print(f"  fetched={fetched:,}  new={new:,}  archive={db.count():,}")
    except Exception as e:
        if type(e).__name__ == "NoAccountError" or is_suspected_ban_error(e):
            raise
        failures.append("user_tweets_and_replies")
        print(f"  timeline warning: {failure_reason(e)}", file=sys.stderr)

    db.report_work("timeline_media")
    print("\n[2/5] Recent user_media timeline")
    try:
        fetched, new = await consume_timeline(
            api.user_media(target_user_id, limit=timeline_limit),
            db,
            target_user_id,
            "user_media",
        )
        print(f"  fetched={fetched:,}  new={new:,}  archive={db.count():,}")
    except Exception as e:
        if type(e).__name__ == "NoAccountError" or is_suspected_ban_error(e):
            raise
        failures.append("user_media")
        print(f"  media timeline warning: {failure_reason(e)}", file=sys.stderr)
    return failures


async def search_window_once(
    api: API,
    db: ArchiveDB,
    username: str,
    target_user_id: int,
    pass_name: str,
    start: date,
    end: date,
    suffix: str,
    search_limit: int,
    *,
    step_timeout: float | None = None,
):
    parts = [
        f"from:{username}",
        f"since:{start.isoformat()}",
        f"until:{end.isoformat()}",
    ]
    if suffix.strip():
        parts.append(suffix.strip())
    query = " ".join(parts)

    local_ids: set[str] = set()
    fetched = 0
    kept = 0
    duplicates = 0
    wrong_author = 0
    outside_window = 0
    timeout = step_timeout if step_timeout is not None else _env_timeout(
        "X_HISTORY_STREAM_TIMEOUT", DEFAULT_STREAM_STEP_TIMEOUT
    )

    gen = api.search(query, limit=search_limit)

    async with activity_progress(db), aclosing(gen) as stream:
        while (tw := await asyncio.wait_for(anext(stream, None), timeout=timeout)) is not None:
            fetched += 1
            tid = str(getattr(tw, "id", ""))

            if tid in local_ids:
                duplicates += 1
                continue
            local_ids.add(tid)

            # SearchTimeline has had bugs where quoted tweets from another
            # author appear as top-level results. Never trust the query alone.
            user = getattr(tw, "user", None)
            uid = getattr(user, "id", None)
            if uid is None or int(uid) != int(target_user_id):
                wrong_author += 1
                continue

            tw_dt = getattr(tw, "date", None)
            if tw_dt is not None:
                d = tw_dt.astimezone(timezone.utc).date() if tw_dt.tzinfo is not None else tw_dt.date()
                if not (start <= d < end):
                    outside_window += 1
                    continue

            rec = normalize_tweet(tw, pass_name)
            db.upsert_tweet(rec, pass_name)
            kept += 1

    db.commit()

    suspicious = False
    reasons = []

    # Search pagination has historically repeated pages/cursors. Current
    # twscrape detects repeated cursors/pages too, but this is a second guard.
    if fetched >= 40 and duplicates / max(fetched, 1) >= 0.50:
        suspicious = True
        reasons.append(f"duplicate_ratio={duplicates/fetched:.2f}")

    if fetched >= int(search_limit * 0.90):
        suspicious = True
        reasons.append("near_search_limit")

    if wrong_author >= 20 and kept == 0:
        suspicious = True
        reasons.append("many_wrong_author_results")

    if outside_window:
        reasons.append(f"outside_window={outside_window}")

    return {
        "query": query,
        "fetched": fetched,
        "kept": kept,
        "duplicates": duplicates,
        "wrong_author": wrong_author,
        "suspicious": suspicious,
        "note": ", ".join(reasons) if reasons else None,
    }


async def process_search_window(
    api: API,
    db: ArchiveDB,
    username: str,
    target_user_id: int,
    pass_name: str,
    start: date,
    end: date,
    suffix: str,
    search_limit: int,
    max_retries: int,
    jitter_min: float,
    jitter_max: float,
    max_consecutive_failures: int = 3,
):
    key = window_key(pass_name, start, end)
    db.track_window(key)
    status = db.window_status(key)

    if status == "done":
        return

    db.report_work("search", pass_name, start, end)

    # If this parent was split on an earlier run, deterministically descend
    # again so failed/interrupted child windows are not lost.
    if status == "split":
        if (end - start).days <= 1:
            return
        mid = split_midpoint(start, end)
        await process_search_window(
            api, db, username, target_user_id, pass_name,
            start, mid, suffix, search_limit, max_retries,
            jitter_min, jitter_max, max_consecutive_failures,
        )
        await process_search_window(
            api, db, username, target_user_id, pass_name,
            mid, end, suffix, search_limit, max_retries,
            jitter_min, jitter_max, max_consecutive_failures,
        )
        return

    query = " ".join(
        x for x in [
            f"from:{username}",
            f"since:{start.isoformat()}",
            f"until:{end.isoformat()}",
            suffix.strip(),
        ] if x
    )

    for attempt in range(1, max_retries + 1):
        try:
            result = await search_window_once(
                api=api,
                db=db,
                username=username,
                target_user_id=target_user_id,
                pass_name=pass_name,
                start=start,
                end=end,
                suffix=suffix,
                search_limit=search_limit,
            )
            db.consecutive_search_failures = 0

            print(
                f"  {pass_name:<16} {start} -> {end}  "
                f"fetched={result['fetched']:<5} "
                f"kept={result['kept']:<5} "
                f"dup={result['duplicates']:<4} "
                f"wrong={result['wrong_author']:<4}"
                + (f"  [{result['note']}]" if result["note"] else "")
            )

            if result["suspicious"] and (end - start).days > 1:
                db.mark_window(
                    key, pass_name, start, end, result["query"],
                    "split",
                    result["fetched"],
                    result["kept"],
                    result["duplicates"],
                    result["wrong_author"],
                    attempt,
                    "Suspicious result; split into smaller date windows. "
                    + (result["note"] or ""),
                )
                mid = split_midpoint(start, end)
                await process_search_window(
                    api, db, username, target_user_id, pass_name,
                    start, mid, suffix, search_limit, max_retries,
                    jitter_min, jitter_max, max_consecutive_failures,
                )
                await process_search_window(
                    api, db, username, target_user_id, pass_name,
                    mid, end, suffix, search_limit, max_retries,
                    jitter_min, jitter_max, max_consecutive_failures,
                )
                return

            final_status = "partial" if result["suspicious"] else "done"
            db.mark_window(
                key, pass_name, start, end, result["query"],
                final_status,
                result["fetched"],
                result["kept"],
                result["duplicates"],
                result["wrong_author"],
                attempt,
                result["note"],
            )

            if jitter_max > 0:
                await asyncio.sleep(random.uniform(jitter_min, jitter_max))
            return

        except asyncio.CancelledError:
            raise
        except KeyboardInterrupt:
            raise
        except Exception as e:
            if type(e).__name__ == "NoAccountError" or is_suspected_ban_error(e):
                raise
            last_error = failure_reason(e)
            db.mark_window(
                key,
                pass_name,
                start,
                end,
                query,
                "failed",
                attempts=attempt,
                note=last_error,
            )
            print(
                f"  ERROR {pass_name} {start}->{end} "
                f"attempt {attempt}/{max_retries}: {last_error}",
                file=sys.stderr,
            )

            if attempt < max_retries:
                # Rate-limit waiting normally happens INSIDE twscrape.
                # This backoff is only for exceptions such as transient
                # network/GraphQL failures.
                await asyncio.sleep(min(60, 5 * (3 ** (attempt - 1))))

    # Never recursively split windows on upstream/transport errors: a silent 404 ban
    # would otherwise amplify one 28-day window into dozens of retry loops.
    db.consecutive_search_failures += 1
    if max_consecutive_failures > 0 and db.consecutive_search_failures >= max_consecutive_failures:
        raise ValueError("X_SEARCH_CIRCUIT_OPEN")


async def run_search_pass(
    api: API,
    db: ArchiveDB,
    username: str,
    target_user_id: int,
    pass_name: str,
    start: date,
    end: date,
    days: int,
    suffix: str,
    search_limit: int,
    max_retries: int,
    jitter_min: float,
    jitter_max: float,
    offset_days: int = 0,
    max_consecutive_failures: int = 3,
):
    print(
        f"\n[{pass_name}] days={days}, offset={offset_days}, "
        f"filter={suffix or '(none)'}"
    )

    for ws, we in iter_windows(start, end, days, offset_days=offset_days):
        await process_search_window(
            api=api,
            db=db,
            username=username,
            target_user_id=target_user_id,
            pass_name=pass_name,
            start=ws,
            end=we,
            suffix=suffix,
            search_limit=search_limit,
            max_retries=max_retries,
            jitter_min=jitter_min,
            jitter_max=jitter_max,
            max_consecutive_failures=max_consecutive_failures,
        )


# ------------------------- CLI / main -------------------------


def parse_iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(
            f"Invalid date {value!r}; expected YYYY-MM-DD"
        ) from e


def make_parser():
    p = argparse.ArgumentParser(
        description=(
            "Archive as many posts/replies/media URLs as possible from one "
            "X/Twitter account using twscrape."
        )
    )
    p.add_argument("username", help="X handle, with or without @")
    p.add_argument(
        "--start",
        type=parse_iso_date,
        default=None,
        help="Earliest date to search; defaults to the account creation date",
    )
    p.add_argument(
        "--end",
        type=parse_iso_date,
        default=None,
        help=(
            "Exclusive end date. Default: tomorrow in UTC, so today's posts "
            "are included."
        ),
    )
    p.add_argument(
        "--accounts-db",
        default="accounts.db",
        help="twscrape account DB (default: ./accounts.db)",
    )
    p.add_argument(
        "--out",
        default=None,
        help="Output directory (default: ./x_archive_<username>)",
    )
    p.add_argument(
        "--mode",
        choices=["fast", "balanced", "deep"],
        default="deep",
        help=(
            "deep = main + shifted verification + reply + media passes; "
            "balanced = main + reply + media; fast = main only. "
            "Default: deep."
        ),
    )
    p.add_argument(
        "--window-days",
        type=int,
        default=7,
        help="Main search window size (default: 7 days)",
    )
    p.add_argument(
        "--special-window-days",
        type=int,
        default=28,
        help="Reply/media supplement window size (default: 28 days)",
    )
    p.add_argument(
        "--timeline-limit",
        type=int,
        default=5000,
        help=(
            "Requested timeline limit. X itself caps user timelines around "
            "3200; default 5000 intentionally asks for the maximum available."
        ),
    )
    p.add_argument(
        "--search-limit",
        type=int,
        default=5000,
        help="Per-date-window search safety limit (default: 5000)",
    )
    p.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="Retries for thrown errors, not rate-limit waits (default: 3)",
    )
    p.add_argument(
        "--max-consecutive-failures",
        type=int,
        default=3,
        help="Abort search after N consecutive failed windows (0 disables; default: 3)",
    )
    p.add_argument(
        "--jitter-min",
        type=float,
        default=1.5,
        help="Minimum polite delay between completed search windows (default: 1.5s)",
    )
    p.add_argument(
        "--jitter-max",
        type=float,
        default=3.5,
        help="Maximum polite delay between completed search windows (default: 3.5s)",
    )
    p.add_argument(
        "--export-only",
        action="store_true",
        help="Do not scrape; export current SQLite archive to JSONL/text",
    )
    p.add_argument("--progress", help="Atomic, sanitized JSON progress file")
    return p


async def async_main(args):
    username = args.username.removeprefix("@").lower()
    if not re.fullmatch(r"[a-z0-9_]{1,15}", username):
        raise ValueError("X_INVALID_USERNAME")
    end = args.end or (datetime.now(timezone.utc).date() + timedelta(days=1))

    if args.start is not None and args.start >= end:
        raise ValueError("X_INVALID_DATE_RANGE")

    if args.window_days < 1 or args.special_window_days < 1:
        raise SystemExit("Window sizes must be >= 1 day")

    out_dir = Path(args.out or f"x_archive_{username}").expanduser().absolute()
    if out_dir.is_symlink():
        raise ValueError("X_UNSAFE_PATH")
    out_dir.mkdir(parents=True, exist_ok=True)
    for suffix in ("_archive.sqlite", "_archive.sqlite-wal", "_archive.sqlite-shm", "_posts.jsonl", "_summary.json"):
        if (out_dir / (username + suffix)).is_symlink():
            raise ValueError("X_UNSAFE_PATH")

    archive_db_path = out_dir / f"{username}_archive.sqlite"
    db = ArchiveDB(archive_db_path)

    def progress(status="working", stage=None, reason=None):
        if stage:
            db.progress_context["stage"] = stage
            if stage != "stopped":
                db.progress_context["lastWorkStage"] = stage
        snapshot = search_progress(db, *db.search_plan) if db.search_plan else {
            "totalWindows": 0, "completedWindows": 0, "remainingWindows": 0,
            "partialWindows": 0, "failedWindows": 0, "passes": [],
        }
        display_start = db.search_plan[0] if db.search_plan else args.start
        write_progress(getattr(args, "progress", None), {
            "username": username, "status": status, **db.progress_context, **snapshot,
            "start": display_start.isoformat() if display_start else None, "end": end.isoformat(),
            "posts": db.count(), "timelineFailures": len(db.timeline_failures), "reason": reason,
            "official_counts": db.official_counts, "coverage_breakdown": db.coverage_breakdown,
        })
    db.progress = progress
    try:
        if not args.export_only:
            # Restore a display-only plan before profile lookup can fail. Never
            # assign the cached date to args.start or use it for actual scraping.
            display_start = args.start
            if display_start is None:
                cached = db.conn.execute("SELECT value FROM meta WHERE key='requested_start'").fetchone()
                if cached:
                    try:
                        candidate = date.fromisoformat(cached[0])
                    except (TypeError, ValueError):
                        pass
                    else:
                        if candidate < end:
                            display_start = candidate
            if display_start is not None:
                db.search_plan = (display_start, end, args.mode, args.window_days, args.special_window_days)
        progress(stage="resolve")
        if args.export_only:
            _, _, _, summary = db.export(out_dir, username)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            progress(summary["status"], "export")
            return summary

        db.begin_job()

        print(f"Target: @{username}")
        print(f"Range : {args.start} -> {end} (end exclusive)")
        print(f"Mode  : {args.mode}")
        print(f"Data  : {archive_db_path}")
        print(f"Pool  : {Path(args.accounts_db).expanduser().resolve()}")

        # Bound pool waits so missing/locked sessions become observable failures.
        if API is None:
            raise ImportError("X_TWSCRAPE_NOT_INSTALLED")
        api = wrap_primary_api(
            API(
                str(Path(args.accounts_db).expanduser()),
                raise_when_no_account=True,
                wait_timeout=30,
                wait_interval=5.0,
            )
        )

        print("\nResolving target account...")
        target = await api.user_by_login(username)
        if target is None:
            raise RuntimeError(
                f"Could not resolve @{username}. Check the handle and your "
                "twscrape account sessions."
            )

        observed = profile_official_counts(target, db.official_counts)
        if observed is not db.official_counts:
            db.official_counts = observed
            db.set_meta("official_counts", observed)
        args.start = resolve_start(args.start, target, end)
        db.search_plan = (args.start, end, args.mode, args.window_days, args.special_window_days)
        progress(stage="timeline_posts")
        target_user_id = int(target.id)
        print(
            f"Resolved: @{target.username}  id={target_user_id}  "
            f"reported_statuses={getattr(target, 'statusesCount', 'unknown')}"
        )

        db.set_meta("username", username)
        db.set_meta("target_user_id", str(target_user_id))
        db.set_meta("requested_start", args.start.isoformat())
        db.set_meta("requested_end_exclusive", end.isoformat())
        db.set_meta("mode", args.mode)

        db.timeline_failures = await run_timeline_passes(
            api, db, target_user_id, args.timeline_limit
        )
        progress()

        max_consecutive_failures = getattr(args, "max_consecutive_failures", 3)

        # Main historical pass: includes authored replies in normal search.
        await run_search_pass(
            api, db, username, target_user_id,
            "search_main",
            args.start, end,
            args.window_days,
            "",
            args.search_limit,
            args.max_retries,
            args.jitter_min,
            args.jitter_max,
            max_consecutive_failures=max_consecutive_failures,
        )

        if args.mode in ("balanced", "deep"):
            # Dedicated reply pass: helps recover reply-posts that a general
            # SearchTimeline pass omitted.
            await run_search_pass(
                api, db, username, target_user_id,
                "search_replies",
                args.start, end,
                args.special_window_days,
                "filter:replies",
                args.search_limit,
                args.max_retries,
                args.jitter_min,
                args.jitter_max,
                max_consecutive_failures=max_consecutive_failures,
            )

            # Dedicated media pass: helps recover image/video posts omitted
            # by the general search.
            await run_search_pass(
                api, db, username, target_user_id,
                "search_media",
                args.start, end,
                args.special_window_days,
                "filter:media",
                args.search_limit,
                args.max_retries,
                args.jitter_min,
                args.jitter_max,
                max_consecutive_failures=max_consecutive_failures,
            )

        if args.mode == "deep":
            # Search the whole history again, but shift window boundaries by
            # roughly half a main window. This deliberately overlaps the
            # information source without using identical queries.
            offset = max(1, args.window_days // 2)
            await run_search_pass(
                api, db, username, target_user_id,
                "search_verify",
                args.start, end,
                args.window_days,
                "",
                args.search_limit,
                args.max_retries,
                args.jitter_min,
                args.jitter_max,
                offset_days=offset,
                max_consecutive_failures=max_consecutive_failures,
            )

        progress(stage="export")
        print("\nExporting...")
        jsonl_path, media_path, summary_path, summary = db.export(
            out_dir, username
        )

        print("\n" + summary["status"].upper())
        print(f"Unique posts/replies : {summary['posts']:,}")
        print(f"Reply-posts          : {summary['reply_posts']:,}")
        print(f"Posts with own media : {summary['posts_with_own_media']:,}")
        print(f"Oldest               : {summary['oldest_date']}")
        print(f"Newest               : {summary['newest_date']}")
        print(f"JSONL                : {jsonl_path}")
        if media_path:
            print(f"Media URL list       : {media_path}")
        print(f"Summary              : {summary_path}")
        print(f"SQLite/checkpoints   : {archive_db_path}")
        progress(summary["status"], "export")
        return summary

    except BaseException as error:
        if not isinstance(error, (KeyboardInterrupt, asyncio.CancelledError)):
            # Preserve everything collected before a pool/network failure.
            db.failure = failure_reason(error)
            db.export(out_dir, username)
            progress("needs_start" if db.failure == "X_START_DATE_REQUIRED" else "failed", "stopped", db.failure)
        else:
            progress("interrupted", "stopped", "X_HISTORY_INTERRUPTED")
        raise
    finally:
        db.close()


def main():
    parser = make_parser()
    args = parser.parse_args()

    if args.jitter_min < 0 or args.jitter_max < args.jitter_min:
        parser.error("Require 0 <= --jitter-min <= --jitter-max")

    try:
        summary = asyncio.run(async_main(args))
        if summary and summary.get("status") == "partial":
            raise SystemExit(2)
    except KeyboardInterrupt:
        print(
            "\nInterrupted. Progress is already checkpointed in SQLite. "
            "Run the same command again to resume.",
            file=sys.stderr,
        )
        raise SystemExit(130)


if __name__ == "__main__":
    main()
