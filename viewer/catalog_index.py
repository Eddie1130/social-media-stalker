"""Build immutable-by-convention archive indexes from the existing export readers."""

from collections import Counter
from contextlib import closing, suppress
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
from threading import Lock
import time as clock
from urllib.parse import urlsplit

from export_service.snapshot import MEDIA, Snapshot, folder_name, public_url, read_json, safe_open, valid_name
from shared.relationship_archive import archive_path
from shared.relationship_export import list_targets

PLATFORMS = {"ig": "instagram", "x": "x", "tt": "tiktok"}
KINDS = {
    "ig": {"post", "reel", "story", "highlight", "avatar"},
    "x": {"post", "reply", "repost", "quote", "avatar", "header"},
    "tt": {"post", "repost", "story", "profile", "like", "live"},
}
FOLDER_KINDS = {"posts": "post", "reposts": "repost", "stories": "story", "likes": "like", "highlight": "highlight",
                "avatar": "avatar", "header": "header", "profile": "profile", "live": "live"}
JST = timezone(timedelta(hours=9))
VIDEO = {".mp4"}
AUDIO = {".m4a"}
IMAGES = MEDIA - VIDEO - AUDIO
READ_ERRORS = (OSError, ValueError, TypeError, AttributeError, KeyError, sqlite3.Error, RecursionError)
COUNTS = ("posts", "mediaPosts", "followers", "following", "likes", "observedAt")
ID = re.compile(r"[A-Za-z0-9_:-]{1,100}")
POST_HASH = re.compile(r"[a-f0-9]{64}")
STAMP_JST = re.compile(r"(\d{8}_\d{6})_JST")


def object_value(value):
    return value if isinstance(value, dict) else {}


def text_value(value, limit=65536):
    return value.strip()[:limit] if isinstance(value, str) else ""


def identifier(value):
    value = str(value) if type(value) is int else value
    return value if isinstance(value, str) and ID.fullmatch(value) else None


def username(platform, value):
    name = text_value(value, 256).lower().removeprefix("@")
    return name if valid_name(platform, name) else None


def safe_number(value):
    return value if type(value) is int and 0 <= value < 2**53 else None


def first_value(query, key, default=""):
    values = query.get(key)
    value = values[0] if values else ""
    return value if value != "" else default


def validate_platform(value):
    if value and value not in PLATFORMS:
        raise ValueError("INVALID_PLATFORM")
    return value


def normalized_source(value, platform):
    source = public_url(value, platform) if isinstance(value, str) else None
    if source:
        path = urlsplit(source).path
        if not re.search(r"[\x00-\x20\\]", path) and not re.search(r"%2[fFeE]|%5[cC]", path):
            return source
    return None


def embed_url(platform, source):
    if not source:
        return None
    path = urlsplit(source).path
    if platform == "ig":
        match = re.fullmatch(r"/(p|reel)/([A-Za-z0-9_-]{1,64})/?", path)
        if match:
            return f"https://www.instagram.com/{match[1]}/{match[2]}/embed/"
    elif platform == "x":
        match = re.fullmatch(r"/(?:[A-Za-z0-9_]{1,15}/status|i/web/status)/([1-9][0-9]{0,24})/?", path)
        if match:
            return f"https://platform.twitter.com/embed/Tweet.html?id={match[1]}&dnt=true"
    elif platform == "tt":
        match = re.fullmatch(r"/@[A-Za-z0-9_.]{1,24}/(?:video|photo)/([1-9][0-9]{0,24})/?", path)
        if match:
            return f"https://www.tiktok.com/player/v1/{match[1]}"
    return None


def ns_to_datetime(stamp):
    return datetime.fromtimestamp(stamp / 1e9, timezone.utc)


def post_date(record, file_stamp):
    value = record.get("publishedAt")
    try:
        if type(value) in (int, float) and value > 0:
            stamp = value / 1000 if value >= 1e12 else value
            return datetime.fromtimestamp(stamp, timezone.utc), "published"
        if isinstance(value, str) and value:
            when = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return when.replace(tzinfo=when.tzinfo or timezone.utc).astimezone(timezone.utc), "published"
    except (ValueError, OverflowError, OSError):
        pass
    for field, origin in (("publishedAtJST", "published"), ("recordedAtJST", "recorded")):
        with suppress(TypeError, ValueError, OverflowError):
            when = datetime.strptime(record.get(field), "%Y%m%d_%H%M%S").replace(tzinfo=JST)
            return when.astimezone(timezone.utc), origin
    return (ns_to_datetime(file_stamp), "file") if file_stamp is not None else (None, "unknown")


def timestamp(value):
    return value.isoformat().replace("+00:00", "Z") if value else None


def sqlite_guard(root, relative):
    # Preserve SQLite's original filename for WAL resolution. Validate the
    # database and any present sidecars before opening the read-only URI.
    with safe_open(root, relative):
        pass
    for suffix in ("-wal", "-shm"):
        with suppress(FileNotFoundError):
            with safe_open(root, relative + suffix):
                pass


def metadata_path(path):
    return any(part.casefold() == "@eadir" or part.upper().startswith("SYNOFILE_THUMB")
               for part in PurePosixPath(path).parts)


def x_reference(author=None, post_id=None, text=None, source=None):
    author = username("x", author)
    post_id = str(post_id) if type(post_id) is int else post_id
    post_id = post_id if isinstance(post_id, str) and re.fullmatch(r"[1-9][0-9]{0,24}", post_id) else None
    url = normalized_source(source, "x")
    if not url and post_id:
        url = f"https://x.com/{author or 'i/web'}/status/{post_id}"
    fields = {"author": author, "id": post_id, "text": text_value(text), "sourceUrl": url}
    return {key: value for key, value in fields.items() if value}


def x_metadata(event, account):
    raw = object_value(event.get("raw"))
    original = object_value(raw.get("raw_twscrape"))
    author = username("x", event.get("authorUsername") or object_value(raw.get("author")).get("screen_name")
                      or raw.get("username"))
    extra = {"author": author or account}
    if event.get("kind") == "repost":
        extra["repostedBy"] = username("x", object_value(raw.get("reposted_by")).get("screen_name")) or account
    reply = object_value(raw.get("replying_to"))
    raw_reply_user = object_value(original.get("inReplyToUser"))
    reply_to = x_reference(
        reply.get("screen_name") or reply.get("username") or raw.get("in_reply_to_username")
        or raw_reply_user.get("username"),
        reply.get("status") or raw.get("in_reply_to_tweet_id") or original.get("inReplyToTweetId"))
    if reply_to:
        extra["replyTo"] = reply_to
    quote = object_value(raw.get("quote") or raw.get("quoted_tweet") or raw.get("quotedTweet"))
    quoted_post = x_reference(
        object_value(quote.get("author")).get("screen_name") or quote.get("username"),
        quote.get("id_str") or quote.get("id"), quote.get("text") or object_value(quote.get("raw_text")).get("text"),
        quote.get("url"))
    if quoted_post:
        extra["quotedPost"] = quoted_post
    return extra


def load_tiktok_catalog(state):
    db_file = state / "tiktok/catalog/catalog.sqlite"
    if not db_file.exists():
        return {}
    grouped = {}
    with closing(sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True, timeout=15.0)) as db:
        db.execute("PRAGMA busy_timeout=15000")
        db.execute("PRAGMA temp_store=MEMORY")
        for row_id, owner, raw in db.execute(
            "SELECT rowid, json_extract(data, '$.username'), data FROM items"
        ):
            if isinstance(owner, str) and owner:
                grouped.setdefault(owner, []).append((row_id, raw))
    return grouped


def load_tiktok_active_jobs(root, state):
    grouped = {}
    prefixes = (str(root.resolve()) + "/", "/downloads/")
    for subdir in ("captures", "processing"):
        folder = state / "tiktok" / subdir
        if not folder.is_dir() or folder.is_symlink():
            continue
        for file in folder.glob("*.json"):
            with suppress(*READ_ERRORS):
                job = read_json(state, str(file.relative_to(state)))
                owner = job.get("username") if isinstance(job, dict) else None
                if not isinstance(owner, str) or not owner:
                    continue
                for key in ("source", "dest"):
                    value = job.get(key, "")
                    if not isinstance(value, str):
                        continue
                    for prefix in prefixes:
                        if value.startswith(prefix):
                            grouped.setdefault(owner, set()).add(value[len(prefix):])
    return grouped


class ViewerSnapshot(Snapshot):
    def __init__(self, root, state, platform, name, *, ig_id=None, ig_folder=None,
                 tiktok_rows=None, tiktok_active_jobs=None):
        super().__init__(root, state, platform, name)
        self.ig_id = ig_id
        self.ig_folder = ig_folder
        self._tiktok_rows = tiktok_rows
        self._tiktok_active_jobs = tiktok_active_jobs

    def walk(self, relative):
        if not metadata_path(relative):
            super().walk(relative)

    def add(self, relative, expected=False):
        if metadata_path(relative):
            return None
        if expected and relative in self.files:
            return relative
        return super().add(relative, expected)

    def instagram(self):
        base = "instagram/" + folder_name(self.ig_folder or self.name)
        self.account_roots = [base]
        for category in ("stories", "posts", "highlight", "avatar"):
            self.walk(base + "/" + category)
        if not self.ig_id:
            return
        archive = read_json(self.state, f"archive-{self.ig_id}.json", {})
        for story_id, record in object_value(archive.get("saved")).items():
            path = object_value(record).get("relativePath")
            if not isinstance(path, str):
                continue
            relative = base + "/" + path
            relative = self.add(relative, True) or relative
            stamp = STAMP_JST.search(path)
            self.records.append({
                "kind": "story", "id": story_id,
                "url": f"https://www.instagram.com/stories/{self.name}/{story_id.split('_')[0]}/",
                "publishedAtJST": stamp[1] if stamp else None, "files": [relative],
            })
        catalog = read_json(self.state, f"catalog-{self.ig_id}.json", {})
        for asset in object_value(catalog.get("assets")).values():
            asset = object_value(asset)
            path = asset.get("relativePath")
            if asset.get("archiveDone") is not True or not isinstance(path, str):
                continue
            relative = base + "/" + path
            relative = self.add(relative, True) or relative
            parent, code = identifier(asset.get("parent")), identifier(asset.get("code"))
            kind = "reel" if asset.get("isReel") is True else asset.get("kind")
            if not isinstance(kind, str) or kind not in KINDS["ig"]:
                continue
            source = None
            meta = {"parent": parent, "isReel": kind == "reel"}
            if kind == "highlight":
                meta.update(highlightId=parent, highlightTitle=text_value(asset.get("title"), 250) or None)
                if parent:
                    source = f"https://www.instagram.com/stories/highlights/{parent.removeprefix('highlight:')}/"
            elif kind == "avatar":
                source = f"https://www.instagram.com/{self.name}/"
            elif code:
                source = f"https://www.instagram.com/{'reel' if kind == 'reel' else 'p'}/{code}/"
            caption = object_value(object_value(catalog.get("captions")).get(parent)).get("text")
            self.records.append({
                "kind": kind, "id": identifier(asset.get("id")), "publishedAt": asset.get("takenAt") or asset.get("detectedAt"),
                "url": source, "caption": caption, "files": [relative], "meta": meta,
                "title": meta.get("highlightTitle"),
            })

    def twitter(self):
        super().twitter()
        base = "x/" + self.name
        known_ids = {identifier(record.get("id")) for record in self.records}
        for path in self.files:
            match = re.fullmatch(re.escape(base) + r"/posts/(\d+)\.txt", path)
            if match and match[1] not in known_ids:
                self.records.append({"kind": "post", "id": match[1], "textPath": path, "files": [],
                                     "url": f"https://x.com/{self.name}/status/{match[1]}"})

    def x_record(self, result, event, files):
        record = super().x_record(result, event, files)
        record["meta"] = x_metadata({"kind": record.get("kind"), **event}, self.name)
        return record

    def tiktok(self):
        if self._tiktok_rows is None:
            return super().tiktok()
        folders = {self.name}
        ready = []
        for row_id, raw in self._tiktok_rows:
            record = json.loads(raw)
            folders.add(folder_name(record["folder"]))
            if record.get("status") != "ready":
                continue
            item = record["item"]
            ready.append((row_id, {
                "kind": record["kind"], "id": item.get("id"),
                "caption": item.get("caption", ""), "publishedAt": item.get("publishedAt"),
                "url": public_url(item.get("url"), "tt") or f"https://www.tiktok.com/@{item.get('author', self.name)}/video/{item.get('id', '')}",
                "files": record.get("files", []),
            }))
        self.records.extend(record for _, record in sorted(ready, key=lambda row: row[0]))
        self.account_roots = ["tiktok/" + folder_name(folder) for folder in sorted(folders)]
        for base in self.account_roots:
            for category in ("posts", "reposts", "stories", "profile", "likes", "live"):
                self.walk(base + "/" + category)
        for record in self.records:
            originals = []
            for relative in record["files"]:
                parts = PurePosixPath(relative).parts
                if len(parts) >= 2 and parts[-2].endswith("_parts"):
                    original = str(PurePosixPath(*parts[:-2]) / (parts[-2][:-6] + ".mp4"))
                    self.add(original, True)
                    if original in self.files:
                        originals.append(original)
                        continue
                self.add(relative, True)
                originals.append(relative)
            record["files"] = list(dict.fromkeys(originals))
        for relative in self._tiktok_active_jobs or ():
            self.files.pop(relative, None)
        for relative in self.files:
            if "/live/" in relative:
                stamp = re.search(r"(\d{8}_\d{6})_JST", relative)
                self.records.append({"kind": "live", "url": f"https://www.tiktok.com/@{self.name}/live",
                                     "recordedAtJST": stamp[1] if stamp else None, "files": [relative]})

def health_rows(state):
    def optional(path):
        with suppress(*READ_ERRORS):
            return object_value(read_json(state, path, {}))
        return {}

    ig = optional("health.json")
    x = optional("x/health.json")
    tiktok = optional("tiktok/catalog/health.json")
    live = optional("tiktok/health.json")
    rows = {"ig": {}, "x": {}, "tt": {}}
    for platform, root in (("ig", ig), ("x", x)):
        targets = root.get("targets")
        for value in targets if isinstance(targets, list) else ():
            row = object_value(value)
            name = username(platform, row.get("username"))
            if name:
                rows[platform][name] = {**row, "heartbeat": safe_number(root.get("at"))}
    counts = object_value(tiktok.get("officialCounts"))
    for raw_name, streams in object_value(tiktok.get("targets")).items():
        name = username("tt", raw_name)
        if name:
            fields = list(map(object_value, object_value(streams).values()))
            rows["tt"][name] = {
                "officialCounts": counts.get(raw_name),
                "lastSuccess": max((safe_number(row.get("lastSuccess")) or 0 for row in fields), default=0) or None,
                "failures": max((safe_number(row.get("failures")) or 0 for row in fields), default=0),
                "heartbeat": safe_number(tiktok.get("at")),
            }
    for raw_name, stream in object_value(live.get("targets")).items():
        name = username("tt", raw_name)
        if not name or name == "processor":
            continue
        row = rows["tt"].setdefault(name, {})
        at = safe_number(live.get("at"))
        phase = object_value(stream).get("phase")
        if at and clock.time_ns() // 1_000_000 - at < 120_000 and live.get("phase") != "stopped":
            row["liveNow"] = phase == "錄影中"
            if row.get("heartbeat") is None:
                row["heartbeat"] = at
    return rows


def official_counts(row):
    coverage = object_value(row.get("coverage"))
    catalog = object_value(row.get("catalog"))
    data = object_value(row.get("officialCounts") or coverage.get("officialCounts")
                        or object_value(row.get("catalogCoverage")).get("officialCounts")
                        or object_value(catalog.get("coverage")).get("officialCounts"))
    counts = {key: data[key] for key in COUNTS if safe_number(data.get(key)) is not None}
    if data.get("source") in ("profile_query", "fxtwitter_timeline", "twscrape_profile"):
        counts["source"] = data["source"]
    extra = object_value(data.get("extra"))
    selected = {key: extra[key] for key in ("listed", "hearts") if safe_number(extra.get(key)) is not None}
    if type(extra.get("approximateFollowers")) is bool:
        selected["approximateFollowers"] = extra["approximateFollowers"]
    if selected:
        counts["extra"] = selected
    return counts


def account_health(platform, row):
    last = safe_number(row.get("lastSuccess")) or safe_number(row.get("lastSuccessAt"))
    failures = safe_number(row.get("failures"))
    at = row.get("heartbeat")
    failed = failures or any(row.get(flag) is False for flag in ("telegramOk", "archiveOk", "catalogOk"))
    state = "unknown"
    if at:
        threshold = 480_000 if platform == "ig" else 120_000
        state = "warning" if failed or clock.time_ns() // 1_000_000 - at >= threshold else "ok"
    elif failed:
        state = "warning"
    return {"state": state, "lastSuccess": last, "failures": failures}


def list_directories(root, platform, folder):
    path = root / folder
    if path.is_symlink():
        return {}
    try:
        return {name: entry.name for entry in sorted(path.iterdir())
                if (name := username(platform, entry.name))
                and not entry.is_symlink() and entry.is_dir() and not metadata_path(entry.name)}
    except FileNotFoundError:
        return {}


def read_text(root, path):
    if path:
        with suppress(OSError, ValueError):
            with safe_open(root, path) as file:
                return file.read(65536).decode("utf-8", errors="replace").strip()
    return ""


def archive_groups(snapshot):
    groups = {}
    referenced = set()
    ig_directories = {}
    for record in snapshot.records:
        paths = record.get("files", [])
        path = next(iter(paths), "")
        parent = object_value(record.get("meta")).get("parent")
        kind = record.get("kind")
        group_id = parent if kind in {"post", "reel", "highlight"} and parent else record.get("id") or record.get("url") or path
        if kind in {"live", "avatar", "header", "profile"}:
            group_id = path
        if not group_id:
            # Track unusable records separately so each contributes to diagnostics.
            group_id = len(groups)
        key = (kind, group_id)
        group = groups.setdefault(key, {**record, "files": [], "alt": {}})
        group["files"].extend(paths)
        group["alt"].update((item["file"], item["altText"]) for item in record.get("mediaAlt", []))
        referenced.update(paths)
        if snapshot.platform == "ig" and kind in {"post", "reel", "highlight"} and path:
            ig_directories[PurePosixPath(path).parent] = key
    for path in snapshot.files:
        if path in referenced or PurePosixPath(path).suffix.lower() not in MEDIA:
            continue
        _, _, category, *_ = PurePosixPath(path).parts
        kind = FOLDER_KINDS.get(category, "post")
        parent = PurePosixPath(path).parent
        group_id = str(parent) if snapshot.platform == "ig" and parent.parent.name in {"posts", "highlight"} else path
        key = ig_directories.get(parent, (kind, group_id))
        group = groups.setdefault(key, {"kind": kind, "files": [], "alt": {}})
        group["files"].append(path)
    return groups


def media_order(path):
    name = PurePosixPath(path).name
    match = re.match(r"(\d{1,9})(?:\.|_)", name)
    return int(match[1]) if match else 0, path


@dataclass(frozen=True)
class IndexedPost:
    value: dict
    published: datetime | None
    file_stamp: int | None
    media_types: set
    terms: str
    total_size: int = 0
    media_count: int = 0


def _published_ts(post):
    return post.published.timestamp() if post.published is not None else 0.0


POST_SORTS = {
    "published_desc": lambda post: (post.published is None, -_published_ts(post), -(post.file_stamp or 0), post.value["id"]),
    "published_asc": lambda post: (post.published is None, _published_ts(post), post.file_stamp or 0, post.value["id"]),
    "file_desc": lambda post: (post.file_stamp is None, -(post.file_stamp or 0), post.published is None, -_published_ts(post), post.value["id"]),
    "file_asc": lambda post: (post.file_stamp is None, post.file_stamp or 0, post.published is None, _published_ts(post), post.value["id"]),
    "size_desc": lambda post: (post.total_size == 0, -post.total_size, post.published is None, -_published_ts(post), post.value["id"]),
    "size_asc": lambda post: (post.total_size == 0, post.total_size, post.published is None, -_published_ts(post), post.value["id"]),
    "media_desc": lambda post: (-post.media_count, -post.total_size, post.published is None, -_published_ts(post), post.value["id"]),
    "media_asc": lambda post: (post.media_count, post.total_size, post.published is None, -_published_ts(post), post.value["id"]),
}


def account_posts(snapshot, stats):
    posts, media = [], {}
    for (kind, group_id), record in archive_groups(snapshot).items():
        if kind not in KINDS[snapshot.platform]:
            kind = "post"
        files = list(dict.fromkeys(path for path in record["files"]
                                  if path in snapshot.files and PurePosixPath(path).suffix.lower() in MEDIA))
        if snapshot.platform == "ig" and kind in {"post", "reel", "highlight"}:
            files.sort(key=media_order)
        caption = text_value(record.get("caption")) or read_text(snapshot.root, record.get("textPath"))
        if files and not caption and snapshot.platform == "ig":
            caption_path = str(PurePosixPath(files[0]).parent / "caption.txt")
            if caption_path in snapshot.files:
                caption = read_text(snapshot.root, caption_path)
        if not files and not (caption and snapshot.platform == "x"):
            stats["skippedRecords"] += 1
            continue
        attachments = []
        for index, path in enumerate(files, 1):
            token = sha256(path.encode()).hexdigest()
            media[token] = snapshot.files[path]
            file = PurePosixPath(path)
            suffix = file.suffix.lower()
            media_type = "image" if suffix in IMAGES else "audio" if suffix in AUDIO else "video"
            attachments.append({"hash": token, "url": "/media/" + token, "type": media_type, "index": index,
                                "filename": file.name, "alt": text_value(record["alt"].get(path)),
                                "size": snapshot.files[path]["size"]})
        file_stamp = max((snapshot.files[path]["mtime"] for path in files), default=None)
        if file_stamp is None and record.get("textPath") in snapshot.files:
            file_stamp = snapshot.files[record["textPath"]]["mtime"]
        when, origin = post_date(record, file_stamp)
        source = normalized_source(record.get("url"), snapshot.platform)
        meta = dict(object_value(record.get("meta")))
        if snapshot.platform == "ig":
            meta.setdefault("isReel", kind == "reel")
        elif snapshot.platform == "x":
            meta.setdefault("author", snapshot.name)
            meta["hasAlt"] = any(item["alt"] for item in attachments)
        elif snapshot.platform == "tt":
            author_path = urlsplit(source).path.split("/")[1:2] if source else []
            author = username("tt", author_path[0]) if author_path else None
            meta.update(recordedAtJST=record.get("recordedAtJST"), isLive=kind == "live", author=author or snapshot.name)
        title = text_value(record.get("title"), 250)
        if not title:
            title = caption.splitlines()[0][:100] if caption else "直播錄影" if kind == "live" else PurePosixPath(files[0]).stem
        post_id = sha256(f"{snapshot.platform}\0{snapshot.name}\0{kind}\0{group_id}".encode()).hexdigest()
        value = {"id": post_id, "platform": snapshot.platform, "account": snapshot.name, "kind": kind, "title": title,
                 "caption": caption, "publishedAt": timestamp(when), "dateOrigin": origin, "sourceUrl": source,
                 "embedUrl": embed_url(snapshot.platform, source), "media": attachments, "meta": meta}
        types = {item["type"] for item in attachments} or {"text"}
        if len(attachments) > 1:
            types.add("carousel")
        terms = " ".join([title, caption, snapshot.name, *(item["alt"] for item in attachments)]).casefold()
        total_size = sum(item["size"] for item in attachments)
        posts.append(IndexedPost(value, when, file_stamp, types, terms, total_size, len(attachments)))
    return posts, media


@dataclass(frozen=True)
class Catalog:
    posts: tuple
    accounts: tuple
    media: dict
    by_id: dict
    by_account: dict = field(default_factory=dict)
    by_platform: dict = field(default_factory=dict)

    def account_results(self, platform):
        summaries = {key: {"totalAccounts": 0, "totalPosts": 0, "countsByKind": {}} for key in PLATFORMS}
        for account in self.accounts:
            summary = summaries[account["platform"]]
            summary["totalAccounts"] += 1
            summary["totalPosts"] += account["totalArchived"]
            for kind, count in account["countsByKind"].items():
                summary["countsByKind"][kind] = summary["countsByKind"].get(kind, 0) + count
        return {"items": [account for account in self.accounts if not platform or account["platform"] == platform],
                "platforms": summaries}

    def search(self, query):
        platform = validate_platform(first_value(query, "platform"))
        account = first_value(query, "account").lower()
        if account and not any(valid_name(key, account) for key in ([platform] if platform else PLATFORMS)):
            raise ValueError("INVALID_ACCOUNT")
        kind = first_value(query, "kind")
        kinds = set(kind.split(",")) if kind else set()
        if kinds - (KINDS[platform] if platform else set.union(*KINDS.values())):
            raise ValueError("INVALID_KIND")
        media_type = first_value(query, "mediaType", "all")
        if media_type not in {"all", "image", "video", "audio", "carousel", "text", "visual"}:
            raise ValueError("INVALID_MEDIA_TYPE")
        alt = first_value(query, "hasAlt")
        if alt not in {"", "0", "1"}:
            raise ValueError("INVALID_ALT")
        terms = first_value(query, "q")[:300].casefold().split()
        start = date_bound(first_value(query, "from"))
        end = date_bound(first_value(query, "to"), inclusive_end=True)
        if start is not None and end is not None and start >= end:
            raise ValueError("INVALID_DATE_RANGE")
        sort = first_value(query, "sort", "published_desc")
        if sort not in POST_SORTS:
            raise ValueError("INVALID_SORT")
        offset = query_int(query, "offset", 0, 0, 2**31 - 1)
        limit = query_int(query, "limit", 30, 1, 100)
        needs_default_sort = False
        if platform and account and self.by_account:
            candidates = self.by_account.get((platform, account), ())
        elif platform and self.by_platform:
            candidates = self.by_platform.get(platform, ())
        elif account and self.by_account:
            buckets = [bucket for key in PLATFORMS if (bucket := self.by_account.get((key, account)))]
            if len(buckets) == 1:
                candidates = buckets[0]
            else:
                candidates = [post for bucket in buckets for post in bucket]
                needs_default_sort = len(buckets) > 1
        else:
            candidates = self.posts
        matched = []
        facet_kinds, facet_media = Counter(), Counter()
        for post in candidates:
            value = post.value
            if (platform and value["platform"] != platform) or (account and value["account"] != account):
                continue
            if alt == "1" and not value["meta"].get("hasAlt"):
                continue
            if alt == "0" and value["meta"].get("hasAlt"):
                continue
            if start is not None and (post.published is None or post.published < start):
                continue
            if end is not None and (post.published is None or post.published >= end):
                continue
            if terms and not all(term in post.terms for term in terms):
                continue
            in_kind = not kinds or value["kind"] in kinds
            in_media = (media_type == "all" or media_type in post.media_types
                        or media_type == "visual" and bool(post.media_types & {"image", "video"}))
            if in_media:
                facet_kinds[value["kind"]] += 1
            if in_kind:
                facet_media.update(post.media_types)
            if in_kind and in_media:
                matched.append(post)
        if sort != "published_desc":
            matched.sort(key=POST_SORTS[sort])
        elif needs_default_sort:
            matched.sort(key=POST_SORTS["published_desc"])
        return {"total": len(matched), "offset": offset, "limit": limit, "hasMore": offset + limit < len(matched),
                "facets": {"kinds": dict(facet_kinds), "mediaTypes": dict(facet_media)},
                "items": [post.value for post in matched[offset:offset + limit]]}


def date_bound(value, *, inclusive_end=False):
    if not value:
        return None
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("INVALID_DATE")
    try:
        day = date.fromisoformat(value)
        if inclusive_end:
            day += timedelta(days=1)
        return datetime.combine(day, time.min, JST)
    except (ValueError, OverflowError):
        raise ValueError("INVALID_DATE") from None


def query_int(query, key, default, lower, upper):
    value = first_value(query, key, str(default))
    if not re.fullmatch(r"[0-9]{1,10}", value) or int(value) < lower:
        raise ValueError("INVALID_" + key.upper())
    return min(int(value), upper)


def build_catalog(root, state, stats):
    with os.scandir(root), os.scandir(state):
        if root.is_symlink() or state.is_symlink():
            raise ValueError("VIEWER_ROOT_UNSAFE")
    accounts, posts, media = [], [], {}
    health = health_rows(state)
    ig_layout = object_value(read_json(state, "archive-layout.json", {}).get("accounts"))
    ig_active = {str(row.get("target")): name for name, row in health["ig"].items()
                 if str(row.get("target")).isdecimal()}
    tiktok_catalog_present = False
    try:
        sqlite_guard(state, "tiktok/catalog/catalog.sqlite")
        tiktok_catalog_present = True
    except FileNotFoundError:
        # The worker creates this marker once the catalog exists. A missing
        # required DB is a refresh failure rather than a fresh empty archive.
        try:
            with safe_open(state, "tiktok/catalog/catalog.required"):
                raise ValueError("VIEWER_TIKTOK_HISTORY_REQUIRED")
        except FileNotFoundError:
            pass
    tiktok_catalog = load_tiktok_catalog(state) if tiktok_catalog_present else {}
    tiktok_active_jobs = load_tiktok_active_jobs(root, state)
    for platform, folder in PLATFORMS.items():
        directories = list_directories(root, platform, folder)
        names = set(directories) | set(health[platform])
        target_ids = {}
        ig_folders = {}
        if platform == "ig":
            for uid, path in ig_layout.items():
                if not uid.isdecimal():
                    continue
                canonical = ig_active.get(uid) or username("ig", path)
                if canonical:
                    ig_folders[canonical] = path
                    target_ids[canonical] = uid
                    names.discard(username("ig", path))
                    names.add(canonical)
            target_ids.update({name: uid for uid, name in ig_active.items()})
            names = {name for name in names if not name.isdecimal() or name in target_ids}
        relationships = {}
        relative_db = archive_path(root, folder).relative_to(root).as_posix()
        try:
            sqlite_guard(root, relative_db)
            for target in list_targets(root / relative_db):
                name = username(platform, target.get("username"))
                if name:
                    target_id = identifier(target.get("id"))
                    relationships[name] = target_id
                    target_ids.setdefault(name, target_id)
                    names.add(name)
        except READ_ERRORS:
            # A missing or locked relationship DB does not hide available media.
            pass
        for name in sorted(names):
            row = object_value(health[platform].get(name))
            target_id = target_ids.get(name) or identifier(row.get("targetId"))
            try:
                snapshot = ViewerSnapshot(
                    root, state, platform, name,
                    ig_id=target_ids.get(name) if platform == "ig" and str(target_ids.get(name)).isdecimal() else None,
                    ig_folder=ig_folders.get(name) or directories.get(name),
                    tiktok_rows=tiktok_catalog.get(name, ()) if platform == "tt" else None,
                    tiktok_active_jobs=tiktok_active_jobs.get(name, ()) if platform == "tt" else None,
                )
                snapshot.collect()
                archived, attachments = account_posts(snapshot, stats)
            except READ_ERRORS as error:
                if platform == "tt" and (
                    isinstance(error, sqlite3.Error) or str(error) == "ARCHIVE_HISTORY_MISSING"
                ):
                    raise
                stats["skippedAccounts"] += 1
                archived, attachments = [], {}
            posts.extend(archived)
            media.update(attachments)
            counts = Counter(post.value["kind"] for post in archived)
            latest = max((post.published for post in archived if post.published is not None
                          and post.value["kind"] not in {"avatar", "header", "profile"}), default=None)
            portrait = max((post for post in archived if post.value["kind"] in {"avatar", "profile"}
                            and any(item["type"] == "image" for item in post.value["media"])),
                           key=lambda post: (post.published is not None, _published_ts(post)), default=None)
            avatar = next((item["url"] for item in portrait.value["media"] if item["type"] == "image"), None) if portrait else None
            banner_post = max((post for post in archived if post.value["kind"] == "header"
                               and any(item["type"] == "image" for item in post.value["media"])),
                              key=lambda post: (post.published is not None, _published_ts(post)), default=None)
            header_url = next((item["url"] for item in banner_post.value["media"] if item["type"] == "image"), None) if banner_post else None
            display_name = text_value(row.get("displayName") or row.get("nickname"), 250)
            if not display_name and platform == "tt" and portrait:
                caption = portrait.value["caption"]
                if caption.startswith("Username: "):
                    display_name = text_value(caption.splitlines()[0].removeprefix("Username: "), 250)
            accounts.append({
                "platform": platform, "username": name, "displayName": display_name or name,
                "targetId": target_id, "avatarUrl": avatar, "countsByKind": dict(counts), "totalArchived": len(archived),
                "officialCounts": official_counts(row), "latestPostAt": timestamp(latest),
                "hasRelationships": name in relationships, "health": account_health(platform, row),
                **({"headerUrl": header_url, "ownMediaPosts": sum(post.value["kind"] in {"post", "quote"}
                                         and bool(post.media_types & {"image", "video"}) for post in archived)}
                   if platform == "x" else {}),
                **({"liveNow": row.get("liveNow")} if platform == "tt" else {}),
            })
    posts.sort(key=POST_SORTS["published_desc"])
    by_account_lists = {}
    by_platform_lists = {}
    for post in posts:
        p = post.value["platform"]
        a = post.value["account"]
        by_account_lists.setdefault((p, a), []).append(post)
        by_platform_lists.setdefault(p, []).append(post)
    by_account = {key: tuple(bucket) for key, bucket in by_account_lists.items()}
    by_platform = {key: tuple(bucket) for key, bucket in by_platform_lists.items()}
    return Catalog(
        tuple(posts), tuple(accounts), media, {post.value["id"]: post.value for post in posts},
        by_account, by_platform,
    )


class CatalogIndex:
    def __init__(self, root, state):
        self.root, self.state = Path(root).absolute(), Path(state).absolute()
        self.current = None
        self._lock = Lock()
        self._health = {
            "live": True, "ready": False, "lastSuccess": None, "lastRefreshAt": None,
            "lastRefreshFailed": False, "skippedRecords": 0, "skippedAccounts": 0,
            "totalPosts": 0, "totalAccounts": 0,
        }

    def refresh(self):
        with self._lock:
            attempted = clock.time_ns() // 1_000_000
            self._health = {**self._health, "lastRefreshAt": attempted}
            stats = {"skippedRecords": 0, "skippedAccounts": 0}
            try:
                catalog = build_catalog(self.root, self.state, stats)
            except Exception as error:
                # Own the retry loop and keep the last usable catalog.
                self._health = {**self._health, "lastRefreshAt": attempted, "lastRefreshFailed": True,
                                "errorCode": "VIEWER_INDEX_REFRESH_FAILED"}
                detail = getattr(error, "sqlite_errorname", "")
                if isinstance(error, sqlite3.Error) and isinstance(detail, str) and re.fullmatch(r"SQLITE_[A-Z_0-9]+", detail):
                    print(f"VIEWER_INDEX_REFRESH_FAILED {detail}", flush=True)
                else:
                    print("VIEWER_INDEX_REFRESH_FAILED", flush=True)
                return False
            self.current = catalog
            self._health = {"live": True, "ready": True, "lastSuccess": clock.time_ns() // 1_000_000,
                            "lastRefreshAt": attempted, "lastRefreshFailed": False, **stats,
                            "totalPosts": len(catalog.posts), "totalAccounts": len(catalog.accounts)}
            return True

    def health(self):
        return dict(self._health)
