#!/usr/bin/env python3
"""Render extract.md from an x_archive.py JSONL export and media_manifest.json.

This script is strictly render-only: media downloads are owned by the Node
worker (`src/x/x-archive.mjs`). JSONL records are streamed without loading the
full archive into memory, and `extract.md` is written atomically via a temporary
file and `os.replace()`.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
import uuid


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Render extract.md from archived X JSONL and media_manifest.json"
    )
    p.add_argument("archive_dir", help="e.g. x_archive_someuser")
    p.add_argument(
        "--jsonl",
        help="Input *_posts.jsonl; auto-detected when omitted",
    )
    p.add_argument(
        "--render-only",
        action="store_true",
        help="Kept for CLI compatibility; rendering never performs network downloads",
    )
    return p.parse_args()


def detect_jsonl(archive_dir: Path) -> Path:
    files = sorted(archive_dir.glob("*_posts.jsonl"))
    if not files:
        raise SystemExit(f"No *_posts.jsonl found in {archive_dir}")
    if len(files) > 1:
        names = "\n".join(f"  {x}" for x in files)
        raise SystemExit(
            "Multiple *_posts.jsonl files found; use --jsonl:\n" + names
        )
    return files[0]


def iter_jsonl(path: Path) -> Iterator[dict]:
    with path.open("r", encoding="utf-8") as stream:
        for line_no, line in enumerate(stream, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as error:
                print(f"WARN line {line_no}: invalid JSON: {error}", file=sys.stderr)
                continue
            if isinstance(obj, dict):
                yield obj


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _is_playlist_url(url: str) -> bool:
    return bool(re.search(r"\.m3u8(?:\?|$)", url, re.IGNORECASE))


def _is_mp4_variant(url: str, content_type: str | None) -> bool:
    ctype = (content_type or "").lower()
    if "mp4" in ctype:
        return True
    return bool(re.search(r"\.mp4(?:\?|$)", url, re.IGNORECASE))


def choose_video_url(video: dict) -> str | None:
    """Prefer highest-bitrate MP4 variants and never fall back to HLS playlists."""
    mp4_variants: list[tuple[int, str]] = []
    other_variants: list[tuple[int, str]] = []
    for variant in video.get("variants") or []:
        if not isinstance(variant, dict):
            continue
        raw_url = variant.get("url")
        if not isinstance(raw_url, str) or not raw_url or _is_playlist_url(raw_url):
            continue
        ctype = variant.get("content_type") or variant.get("contentType")
        bitrate = variant.get("bitrate")
        score = bitrate if isinstance(bitrate, int) else -1
        if _is_mp4_variant(raw_url, str(ctype or "")):
            mp4_variants.append((score, raw_url))
        else:
            other_variants.append((score, raw_url))

    if mp4_variants:
        mp4_variants.sort(key=lambda item: item[0], reverse=True)
        return mp4_variants[0][1]

    for field in ("best_url", "video_url", "url"):
        candidate = video.get(field)
        if isinstance(candidate, str) and candidate and not _is_playlist_url(candidate):
            if _is_mp4_variant(candidate, None) or not other_variants:
                return candidate

    if other_variants:
        other_variants.sort(key=lambda item: item[0], reverse=True)
        return other_variants[0][1]
    return None


def collect_media_block(media: Any, origin: str, out: list[dict], seen: set[str]) -> None:
    if not isinstance(media, dict):
        return

    for url in media.get("images") or []:
        if url and url not in seen:
            seen.add(url)
            out.append({"url": str(url), "kind": "image", "origin": origin})

    for video in media.get("videos") or []:
        if not isinstance(video, dict):
            continue
        url = choose_video_url(video)
        if url and url not in seen:
            seen.add(url)
            out.append({"url": url, "kind": "video", "origin": origin})

    for gif in media.get("animated_gifs") or []:
        if not isinstance(gif, dict):
            continue
        url = gif.get("video_url")
        if url and not _is_playlist_url(str(url)) and url not in seen:
            seen.add(url)
            out.append({"url": str(url), "kind": "gif", "origin": origin})


def collect_post_media(post: dict) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()

    collect_media_block(post.get("media"), "post", out, seen)

    quoted = post.get("quoted_tweet")
    if isinstance(quoted, dict):
        collect_media_block(quoted.get("media"), "quoted", out, seen)

    retweeted = post.get("retweeted_tweet")
    if isinstance(retweeted, dict):
        collect_media_block(retweeted.get("media"), "retweeted", out, seen)

    return out


def rel_link(path: Path, archive_dir: Path) -> str:
    return os.path.relpath(path, archive_dir).replace(os.sep, "/")


def quote_text(lines: list[str], text: str) -> None:
    if not text:
        return
    for line in text.splitlines() or [""]:
        lines.append("> " + line)


def render_embedded(lines: list[str], title: str, item: dict) -> None:
    lines.append(f"### {title}")
    lines.append("")
    user = item.get("username") or "?"
    tid = item.get("id") or "?"
    lines.append(f"@{user} — `{tid}`")
    if item.get("url"):
        lines.append("")
        lines.append(f"<{item['url']}>")
    if item.get("text"):
        lines.append("")
        quote_text(lines, str(item["text"]))
    lines.append("")


def _resolve_manifest_items(
    post: dict,
    entries: dict[str, Any],
    root: Path,
    path_cache: dict[str, str | None],
) -> list[dict]:
    items: list[dict] = []
    for item in collect_post_media(post):
        saved = entries.get(item["url"])
        if not isinstance(saved, dict):
            saved = {}
        raw_local = saved.get("path")
        local: str | None = None
        if isinstance(raw_local, str) and raw_local:
            if raw_local not in path_cache:
                candidate = Path(raw_local)
                candidate = candidate if candidate.is_absolute() else root / candidate
                resolved = candidate.resolve()
                path_cache[raw_local] = (
                    str(resolved) if resolved.is_relative_to(root) and resolved.is_file() else None
                )
            local = path_cache[raw_local]
        items.append(
            {
                **item,
                "path": local,
                "error": saved.get("error") or (None if local else "X_MEDIA_NOT_DOWNLOADED"),
            }
        )
    return items


def _render_post_lines(post: dict, items: list[dict], archive_dir: Path) -> list[str]:
    lines: list[str] = []
    pid = str(post.get("id") or "")
    dt = parse_dt(post.get("date"))
    shown_dt = dt.isoformat(sep=" ", timespec="seconds") if dt else str(post.get("date") or "Unknown date")
    user = post.get("username") or "?"
    post_type = "Reply" if post.get("is_reply") else "Post"

    lines.append(f"## {shown_dt} — @{user} — {post_type} — `{pid}`")
    lines.append("")

    if post.get("url"):
        lines.append(f"**Post URL:** <{post['url']}>")
        lines.append("")

    if post.get("is_reply"):
        target = []
        if post.get("in_reply_to_username"):
            target.append("@" + str(post["in_reply_to_username"]))
        if post.get("in_reply_to_tweet_id"):
            target.append("post `" + str(post["in_reply_to_tweet_id"]) + "`")
        lines.append("**Reply to:** " + (" / ".join(target) if target else "unknown"))
        if post.get("conversation_id"):
            lines.append(f"**Conversation ID:** `{post['conversation_id']}`")
        lines.append("")

    text = str(post.get("text") or "")
    if text:
        lines.append("### Content")
        lines.append("")
        quote_text(lines, text)
        lines.append("")

    quoted = post.get("quoted_tweet")
    if isinstance(quoted, dict):
        render_embedded(lines, "Quoted post", quoted)

    retweeted = post.get("retweeted_tweet")
    if isinstance(retweeted, dict):
        render_embedded(lines, "Retweeted post", retweeted)

    if items:
        lines.append("### Media")
        lines.append("")
        for item in items:
            local = item.get("path")
            label = f"{item['kind']} ({item['origin']})"
            if local:
                local_path = Path(local)
                rel = rel_link(local_path, archive_dir)
                if item["kind"] == "image":
                    lines.append(f"![{label}]({rel})")
                else:
                    lines.append(f"[{label}: {local_path.name}]({rel})")
                lines.append("")
                lines.append(f"Source: <{item['url']}>")
            else:
                lines.append(f"- **Download failed** — {label}: <{item['url']}>")
                if item.get("error"):
                    lines.append(f"  - `{item['error']}`")
            lines.append("")

    if post.get("sources"):
        sources = ", ".join(f"`{x}`" for x in post["sources"])
        lines.append(f"**Archive sources:** {sources}")
        lines.append("")

    lines.extend(["---", ""])
    return lines


def _open_temp_file(target: Path) -> tuple[Path, Any]:
    tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        return tmp, os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise


def render_existing(archive_dir: Path, jsonl: Path) -> None:
    """Stream-render extract.md using media downloaded by the Node worker."""
    root = archive_dir.resolve()
    manifest_path = root / "media_manifest.json"
    if manifest_path.is_symlink():
        raise ValueError("X_UNSAFE_PATH")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {"media": {}}
    entries = manifest.get("media") if isinstance(manifest, dict) else None
    if not isinstance(entries, dict):
        raise ValueError("X_MEDIA_MANIFEST_INVALID")

    output = root / "extract.md"
    if output.is_symlink():
        raise ValueError("X_UNSAFE_PATH")

    path_cache: dict[str, str | None] = {}
    post_count = 0
    downloaded = 0
    failed = 0
    for post in iter_jsonl(jsonl):
        post_count += 1
        for item in _resolve_manifest_items(post, entries, root, path_cache):
            if item.get("path"):
                downloaded += 1
            else:
                failed += 1

    header = [
        "# X Archive Extract",
        "",
        f"- Posts/replies: **{post_count:,}**",
        f"- Downloaded media references: **{downloaded:,}**",
        f"- Failed media references: **{failed:,}**",
        "",
        "---",
        "",
    ]

    tmp: Path | None = None
    try:
        tmp, stream = _open_temp_file(output)
        with stream:
            stream.write("\n".join(header))
            for post in iter_jsonl(jsonl):
                items = _resolve_manifest_items(post, entries, root, path_cache)
                stream.write("\n" + "\n".join(_render_post_lines(post, items, root)))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, output)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def main() -> None:
    args = parse_args()
    archive_dir = Path(args.archive_dir).expanduser().resolve()
    if not archive_dir.is_dir():
        raise SystemExit(f"Archive directory not found: {archive_dir}")

    jsonl = Path(args.jsonl).expanduser().resolve() if args.jsonl else detect_jsonl(archive_dir)
    if not jsonl.is_file():
        raise SystemExit(f"JSONL not found: {jsonl}")

    render_existing(archive_dir, jsonl)


if __name__ == "__main__":
    main()
