"""Export only completed media and explicitly selected public metadata."""
from contextlib import closing
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import time
import unicodedata
from urllib.parse import urlsplit

MAPS = {"ig": "targets", "x": "xTargets", "tt": "tiktokTargets"}
MEDIA = {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".gif", ".m4a"}


# items_counts is keyed by status, stored username, then kind. Enumerate its
# status keys so every historical status contributes folders, including NULL.
TIKTOK_ACCOUNT_ROWS = """
    SELECT items.rowid, items.data
    FROM (SELECT DISTINCT json_extract(data, '$.status') AS status FROM items) AS statuses
    CROSS JOIN items
    WHERE json_extract(items.data, '$.status') IS statuses.status
      AND json_extract(items.data, '$.username') = ?
"""


def valid_name(platform, name):
    patterns = {"ig": r"[a-z0-9_.]{1,30}", "x": r"[a-z0-9_]{1,15}", "tt": r"[a-z0-9_][a-z0-9_.]{0,23}"}
    return isinstance(name, str) and name not in {".", "..", "manual"} and bool(re.fullmatch(patterns.get(platform, r"(?!)"), name))


def generation(settings, uid, platform, name):
    if not valid_name(platform, name) or uid not in settings["allowedIds"]:
        return None
    if uid == settings["ownerId"]:
        return "owner"
    return settings["users"].get(uid, {}).get(MAPS[platform], {}).get(name, {}).get("generation")


def safe_open(root, relative):
    """Walk directory descriptors: symlinks, including replaced parents, cannot escape."""
    parts = PurePosixPath(relative).parts
    if not parts or relative.startswith("/") or "\\" in relative or any(p in {".", ".."} for p in parts) or "\0" in relative:
        raise ValueError("UNSAFE_PATH")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = new
        result = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    finally:
        os.close(fd)
    try:
        if not stat.S_ISREG(os.fstat(result).st_mode):
            raise ValueError("UNSAFE_PATH")
        return os.fdopen(result, "rb")
    except BaseException:
        os.close(result)
        raise


def read_json(root, relative, fallback=None):
    try:
        with safe_open(root, relative) as stream:
            return json.load(stream)
    except FileNotFoundError:
        if (Path(root) / (relative + ".required")).exists():
            raise ValueError("ARCHIVE_HISTORY_MISSING") from None
        if fallback is not None:
            return fallback
        raise


def public_url(value, platform):
    try:
        parsed = urlsplit(value)
        hosts = {"ig": {"instagram.com", "www.instagram.com"}, "x": {"x.com", "www.x.com", "twitter.com"}, "tt": {"www.tiktok.com", "tiktok.com"}}
        if parsed.scheme == "https" and parsed.hostname in hosts[platform] and not parsed.username and not parsed.password and not parsed.port:
            return f"https://{parsed.hostname}{parsed.path}"
    except (TypeError, ValueError):
        pass
    return None


def folder_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.]{1,80}", value) or value in {".", "..", "manual"}:
        raise ValueError("UNSAFE_ACCOUNT_FOLDER")
    return value


def x_media_alt(event, files):
    """Match public ALT to archived media by source tweet, URL and file identity."""
    def url_key(value):
        if isinstance(value, str):
            try:
                parsed = urlsplit(value)
                return parsed.netloc, parsed.path
            except ValueError:
                pass
        return None

    descriptions = {}

    def collect(post):
        if not isinstance(post, dict):
            return
        source = str(post.get("id_str") or post.get("id") or "")
        media = post.get("media")
        if isinstance(media, dict):
            for group in ("all", "photos", "videos", "animated"):
                items = media.get(group)
                if not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    text = item.get("altText")
                    if not isinstance(text, str) or not text.strip():
                        continue
                    urls = [item.get("url"), item.get("videoUrl")]
                    variants = item.get("variants")
                    if isinstance(variants, list):
                        urls.extend(v.get("url") for v in variants if isinstance(v, dict))
                    for url in urls:
                        key = url_key(url)
                        if key:
                            descriptions[(source, key)] = text
        for key in ("quote", "quotedTweet", "retweetedTweet"):
            collect(post.get(key))

    raw = event.get("raw")
    if isinstance(raw, dict):
        collect(raw.get("raw_twscrape", raw))
    backfill_alts = {}
    backfill = event.get("altBackfill")
    if isinstance(backfill, dict) and isinstance(backfill.get("media"), list):
        for entry in backfill["media"]:
            if not isinstance(entry, dict):
                continue
            sid, idx, alt = str(entry.get("sourceId", "")), entry.get("index"), entry.get("altText")
            if sid and isinstance(idx, int) and isinstance(alt, str) and alt.strip():
                backfill_alts[(sid, idx)] = alt
    identities = {}
    for file in files:
        match = re.fullmatch(r"(\d+)_(\d{2,4})\.(?:jpg|jpeg|png|webp|mp4|gif)", PurePosixPath(file).name)
        if match:
            identities[(match[1], int(match[2]))] = file
    output, seen = [], set()
    for item in event.get("media") or []:
        if not isinstance(item, dict):
            continue
        source, index = str(item.get("sourceId", "")), item.get("index")
        if not isinstance(index, int):
            continue
        file = identities.get((source, index))
        direct = item.get("altText") if isinstance(item.get("altText"), str) and item.get("altText").strip() else None
        text = direct or backfill_alts.get((source, index)) or descriptions.get((source, url_key(item.get("url"))))
        if file and file not in seen and text:
            output.append({"file": file, "altText": text})
            seen.add(file)
    return output


class Snapshot:
    def __init__(self, root, state, platform, name):
        if not valid_name(platform, name):
            raise ValueError("INVALID_ACCOUNT")
        self.root, self.state = Path(root).resolve(strict=True), Path(state).resolve(strict=True)
        self.platform, self.name = platform, name
        self.cutoff = time.time_ns()
        self.files, self.missing, self.records = {}, [], []
        self._noncanonical_paths = {}
        self.account_roots = []

    def add(self, relative, expected=False):
        relative = str(relative)
        if expected and relative in self.files:
            return relative
        normalized = unicodedata.normalize("NFC", relative)
        if expected:
            matches = [name for name in self._noncanonical_paths.get(normalized, ()) if name in self.files]
            if normalized in self.files:
                matches.append(normalized)
            if len(matches) == 1:
                return matches[0]
        if not any(relative.startswith(prefix + "/") for prefix in self.account_roots):
            raise ValueError("UNSAFE_ACCOUNT_PATH")
        if (
            Path(relative).suffix.lower() not in MEDIA
            and Path(relative).name != "caption.txt"
            and not (self.platform in {"ig", "x"} and relative.endswith("/avatar/history.json"))
            and not (self.platform == "x" and relative.endswith("/header/history.json"))
            and not (self.platform == "x" and re.search(r"/posts/\d+\.txt$", relative))
        ):
            return
        if any(
            part.startswith(".")
            or part == "@eaDir"
            or part.startswith("SYNOFILE_THUMB")
            or ".part" in part
            or part in {"manual", "media"} and self.platform == "tt"
            for part in PurePosixPath(relative).parts
        ):
            return
        try:
            with safe_open(self.root, relative) as stream:
                info = os.fstat(stream.fileno())
            if not info.st_size and Path(relative).name != "caption.txt":
                raise ValueError("EMPTY_FILE")
            if max(info.st_mtime_ns, info.st_ctime_ns) > self.cutoff:
                return  # Completed/updated after this snapshot began.
            self.files[relative] = {"path": relative, "size": info.st_size, "dev": info.st_dev, "ino": info.st_ino, "mtime": info.st_mtime_ns}
            if normalized != relative:
                self._noncanonical_paths.setdefault(normalized, set()).add(relative)
            return relative
        except (OSError, ValueError):
            if expected or relative not in self.missing:
                self.missing.append(relative)

    def walk(self, relative):
        folder = self.root / relative
        try:
            if folder.is_symlink():
                raise ValueError("UNSAFE_DIRECTORY")
            # Resolve every parent before listing; final file opens are descriptor based.
            if folder.resolve() != folder.absolute():
                raise ValueError("UNSAFE_DIRECTORY")
            for entry in sorted(folder.iterdir()):
                if (
                    entry.name.startswith(".")
                    or entry.name == "@eaDir"
                    or entry.name.startswith("SYNOFILE_THUMB")
                    or ".part" in entry.name
                    or entry.name.endswith("_parts")
                    or entry.name.endswith("_flv.mp4")
                ):
                    continue
                if entry.is_symlink():
                    self.missing.append(str(entry.relative_to(self.root)))
                elif entry.is_dir():
                    self.walk(str(entry.relative_to(self.root)))
                elif entry.is_file():
                    self.add(str(entry.relative_to(self.root)))
        except FileNotFoundError:
            return

    def instagram(self):
        layout = read_json(self.state, "archive-layout.json", {})
        health = read_json(self.state, "health.json", {})
        ids = [str(t["target"]) for t in health.get("targets", []) if t.get("username") == self.name and str(t.get("target", "")).isdigit()]
        if not ids:
            ids = [uid for uid, folder in layout.get("accounts", {}).items() if folder == self.name]
        if len(set(ids)) != 1:
            raise ValueError("ACCOUNT_NOT_RESOLVED")
        uid = ids[0]
        base = "instagram/" + folder_name(layout.get("accounts", {}).get(uid, self.name))
        self.account_roots = [base]
        for category in ("stories", "posts", "highlight", "avatar"):
            self.walk(base + "/" + category)
        archive = read_json(self.state, f"archive-{uid}.json", {})
        for iid, record in archive.get("saved", {}).items():
            relative = record.get("relativePath")
            if relative:
                self.add(base + "/" + relative, True)
                # Original Story timestamps survive in the archive filename.
                stamp = re.search(r"(\d{8}_\d{6})_JST", relative)
                self.records.append({"kind": "story", "id": iid, "url": f"https://www.instagram.com/stories/{self.name}/{iid.split('_')[0]}/", "publishedAtJST": stamp[1] if stamp else None, "files": [base + "/" + relative]})
        catalog = read_json(self.state, f"catalog-{uid}.json", {})
        for asset in catalog.get("assets", {}).values():
            if asset.get("archiveDone") and asset.get("relativePath"):
                relative = base + "/" + asset["relativePath"]
                relative = self.add(relative, True) or relative
                code = asset.get("code")
                if asset.get("kind") == "highlight":
                    parent = str(asset.get("parent") or "")
                    highlight_id = parent.removeprefix("highlight:")
                    url = f"https://www.instagram.com/stories/highlights/{highlight_id}/" if re.fullmatch(r"[A-Za-z0-9_-]+", highlight_id) else None
                elif asset.get("kind") == "avatar":
                    url = f"https://www.instagram.com/{self.name}/"
                elif code and re.fullmatch(r"[A-Za-z0-9_-]+", code):
                    url = f"https://www.instagram.com/{'reel' if asset.get('isReel') else 'p'}/{code}/"
                else:
                    url = None
                self.records.append({"kind": "reel" if asset.get("isReel") else asset.get("kind"), "id": asset.get("id"), "publishedAt": asset.get("takenAt") or asset.get("detectedAt"), "url": url, "caption": catalog.get("captions", {}).get(asset.get("parent"), {}).get("text", ""), "files": [relative]})

    def twitter(self):
        base = "x/" + self.name
        self.account_roots = [base]
        self.walk(base + "/media")
        self.walk(base + "/posts")
        for kind in ("avatar", "header"):
            self.walk(base + "/" + kind)
            history_file = self.root / base / kind / "history.json"
            if not history_file.exists():
                continue
            history_rel = f"{base}/{kind}/history.json"
            try:
                with safe_open(self.root, history_rel) as stream:
                    info = os.fstat(stream.fileno())
                    data = json.load(stream) if max(info.st_mtime_ns, info.st_ctime_ns) <= self.cutoff else None
                if isinstance(data, dict) and isinstance(data.get("versions"), list):
                    for item in data["versions"]:
                        if not isinstance(item, dict):
                            continue
                        rel = item.get("relativePath")
                        if not isinstance(rel, str) or not rel:
                            continue
                        relative = rel if rel.startswith(base + "/") else f"{base}/{rel}"
                        resolved = self.add(relative, True) or relative
                        self.records.append({
                            "kind": kind,
                            "id": item.get("versionId"),
                            "publishedAt": item.get("detectedAt"),
                            "url": f"https://x.com/{self.name}",
                            "caption": "",
                            "files": [resolved],
                        })
            except (OSError, ValueError, KeyError):
                self.missing.append(history_rel)
        posts = self.root / base / "posts"
        if not posts.exists():
            return
        for file in sorted(posts.glob("*.json")):
            if not re.fullmatch(r"\d+\.json", file.name):
                continue
            try:
                with safe_open(self.root, str(file.relative_to(self.root))) as stream:
                    info = os.fstat(stream.fileno())
                    if max(info.st_mtime_ns, info.st_ctime_ns) > self.cutoff:
                        continue
                    data = json.load(stream)
                result, event = data.get("result", {}), data.get("event", {})
                files = [f["relativePath"] for f in result.get("files", [])]
                for relative in files:
                    self.add(relative, True)
                for index, _ in enumerate(result.get("errors", []), 1):
                    self.missing.append(f"{base}/posts/{file.stem}:media-error-{index}")
                self.records.append(self.x_record(result, event, files))
            except (OSError, ValueError, KeyError):
                self.missing.append(str(file.relative_to(self.root)))

    def x_record(self, result, event, files):
        return {"id": result.get("contentId"), "kind": result.get("kind"), "caption": result.get("caption", ""),
                "url": public_url(result.get("url"), "x"), "publishedAt": event.get("publishedAt"),
                "files": files, "mediaAlt": x_media_alt(event, files)}

    def tiktok(self):
        folders = {self.name}
        db_file = self.state / "tiktok/catalog/catalog.sqlite"
        for candidate in (
            self.state / "tiktok",
            self.state / "tiktok/catalog",
            db_file,
            db_file.with_name(db_file.name + "-wal"),
            db_file.with_name(db_file.name + "-shm"),
        ):
            if candidate.is_symlink():
                raise ValueError("UNSAFE_PATH")
        if not db_file.exists() and db_file.with_suffix(".required").exists():
            raise ValueError("ARCHIVE_HISTORY_MISSING")
        if db_file.exists():
            if db_file.resolve() != db_file.absolute() or not db_file.is_file():
                raise ValueError("UNSAFE_PATH")
            ready = []
            with closing(sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True, timeout=15.0)) as db:
                db.execute("PRAGMA busy_timeout=15000")
                db.execute("PRAGMA temp_store=MEMORY")
                rows = db.execute(TIKTOK_ACCOUNT_ROWS, (self.name,)).fetchall()
            for row_id, raw in rows:
                record = json.loads(raw)
                folders.add(folder_name(record["folder"]))
                if record.get("status") != "ready":
                    continue
                item = record["item"]
                ready.append((row_id, {"kind": record["kind"], "id": item.get("id"),
                                       "caption": item.get("caption", ""), "publishedAt": item.get("publishedAt"),
                                       "url": public_url(item.get("url"), "tt") or f"https://www.tiktok.com/@{item.get('author', self.name)}/video/{item.get('id', '')}",
                                       "files": record.get("files", [])}))
            # Preserve insertion order without sorting the raw JSON in SQLite.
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
        # A final MP4 can exist while finalization/splitting is still in progress.
        for subdir in ("captures", "processing"):
            folder = self.state / "tiktok" / subdir
            if not folder.is_dir() or folder.is_symlink():
                continue
            for file in folder.glob("*.json"):
                try:
                    job = read_json(self.state, str(file.relative_to(self.state)))
                except FileNotFoundError:
                    continue
                if job.get("username") == self.name:
                    for key in ("source", "dest"):
                        value = job.get(key, "")
                        for prefix in (str(self.root) + "/", "/downloads/"):
                            if value.startswith(prefix):
                                self.files.pop(value[len(prefix):], None)
        for relative in self.files:
            if "/live/" in relative:
                stamp = re.search(r"(\d{8}_\d{6})_JST", relative)
                self.records.append({"kind": "live", "url": f"https://www.tiktok.com/@{self.name}/live", "recordedAtJST": stamp[1] if stamp else None, "files": [relative]})

    def collect(self):
        {"ig": self.instagram, "x": self.twitter, "tt": self.tiktok}[self.platform]()
        selected = set(self.files) | set(self.missing)
        records = []
        for record in self.records:
            files = record.get("files", [])
            if files:
                chosen = [file for file in files if file in selected]
                if not chosen:
                    continue
                record = {**record, "files": chosen}
                if "mediaAlt" in record:
                    record["mediaAlt"] = [item for item in record["mediaAlt"] if item["file"] in chosen]
            records.append(record)
        self.records = records
        return {"files": list(self.files.values()), "missing": sorted(set(self.missing)), "records": self.records, "bytes": sum(f["size"] for f in self.files.values())}
