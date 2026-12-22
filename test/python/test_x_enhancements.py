"""Offline tests for X primary tweet filtering, cookie cooldown preservation, and non-regressive ALT backfill."""
import asyncio
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "x_worker"))
sys.path.insert(0, str(ROOT))
if "twscrape" not in sys.modules and importlib.util.find_spec("twscrape") is None:
    _twscrape = types.ModuleType("twscrape")
    _twscrape.__spec__ = importlib.machinery.ModuleSpec("twscrape", None)
    _twscrape.API = object
    _twscrape.models = types.SimpleNamespace()
    sys.modules["twscrape"] = _twscrape

import x_account_pool as pool_mod
import x_alt_backfill as alt_mod
import x_archive as archive
import x_history_worker as worker


def make_tweet(tweet_id, *, photos=None, quoted=None, retweeted=None):
    photo_objs = photos or []
    return types.SimpleNamespace(
        id=int(tweet_id),
        user=types.SimpleNamespace(id=42, username="alice"),
        rawContent=f"tweet {tweet_id}",
        date=datetime(2026, 11, 1, tzinfo=timezone.utc),
        media=types.SimpleNamespace(photos=photo_objs, videos=[], animated=[]),
        quotedTweet=quoted,
        retweetedTweet=retweeted,
    )


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class PrimaryTweetFilterTests(unittest.TestCase):
    def test_embedded_quotes_and_parents_are_excluded_from_primary_results(self):
        payload = {
            "data": {
                "instructions": [
                    {
                        "entries": [
                            {
                                "content": {
                                    "itemContent": {
                                        "itemType": "TimelineTweet",
                                        "tweet_results": {
                                            "result": {
                                                "rest_id": "900",
                                                "legacy": {
                                                    "extended_entities": {
                                                        "media": [
                                                            {
                                                                "type": "photo",
                                                                "media_url_https": "https://pbs.twimg.com/media/p900.jpg",
                                                                "ext_alt_text": "primary alt text",
                                                            }
                                                        ]
                                                    }
                                                },
                                                "quoted_status_result": {
                                                    "result": {"rest_id": "10"}
                                                },
                                            }
                                        },
                                    }
                                }
                            },
                            {
                                "content": {
                                    "itemContent": {
                                        "__typename": "TimelineTweet",
                                        "tweet_results": {
                                            "result": {
                                                "tweet": {"rest_id": "899"}
                                            }
                                        },
                                    }
                                }
                            },
                        ]
                    }
                ]
            }
        }
        photo = types.SimpleNamespace(url="https://pbs.twimg.com/media/p900.jpg", altText=None)
        parsed = [make_tweet(900, photos=[photo], quoted=make_tweet(10)), make_tweet(10), make_tweet(899)]
        filtered = archive.primary_tweets_from_response(FakeResponse(payload), parse_tweets_fn=lambda _: parsed)
        self.assertEqual([t.id for t in filtered], [900, 899])
        self.assertEqual(filtered[0].media.photos[0].altText, "primary alt text")

    def test_missing_timeline_tweet_ids_fails_closed(self):
        payload = {"data": {"unexpected_shape": []}}
        with self.assertRaisesRegex(ValueError, "X_UNSUPPORTED_TIMELINE_SCHEMA"):
            archive.primary_tweets_from_response(FakeResponse(payload), parse_tweets_fn=lambda _: [make_tweet(900)])

    def test_limit_counts_only_primary_tweets_across_pages(self):
        page1 = FakeResponse({
            "entries": [
                {"itemType": "TimelineTweet", "tweet_results": {"result": {"rest_id": "100"}}},
            ]
        })
        page2 = FakeResponse({
            "entries": [
                {"itemType": "TimelineTweet", "tweet_results": {"result": {"rest_id": "99"}}},
                {"itemType": "TimelineTweet", "tweet_results": {"result": {"rest_id": "98"}}},
            ]
        })

        def parse_fn(resp):
            if resp is page1:
                return [make_tweet(100), make_tweet(1), make_tweet(2)]  # 2 embedded quotes
            return [make_tweet(99), make_tweet(3), make_tweet(98)]

        async def raw_pages(*_args, **_kwargs):
            yield page1
            yield page2

        raw_api = types.SimpleNamespace(search_raw=raw_pages)
        wrapped = archive.wrap_primary_api(raw_api, parse_tweets_fn=parse_fn)

        async def collect():
            return [t.id async for t in wrapped.search("from:alice", limit=2)]

        self.assertEqual(asyncio.run(collect()), [100, 99])

    def test_retain_photo_alt_preserves_alt_through_dataclass_normalize_tweet(self):
        @dataclass
        class RealPhoto:
            url: str

        @dataclass
        class RealMedia:
            photos: list[RealPhoto] = field(default_factory=list)
            videos: list = field(default_factory=list)
            animated: list = field(default_factory=list)

        @dataclass
        class RealUser:
            id: int
            username: str

        @dataclass
        class RealTweet:
            id: int
            user: RealUser
            rawContent: str
            date: datetime
            media: RealMedia
            quotedTweet: "RealTweet | None" = None
            retweetedTweet: "RealTweet | None" = None

        payload = {
            "data": {
                "instructions": [
                    {
                        "entries": [
                            {
                                "content": {
                                    "itemContent": {
                                        "itemType": "TimelineTweet",
                                        "tweet_results": {
                                            "result": {
                                                "rest_id": "901",
                                                "legacy": {
                                                    "extended_entities": {
                                                        "media": [
                                                            {
                                                                "type": "photo",
                                                                "media_url_https": "https://pbs.twimg.com/media/dc1.jpg",
                                                                "ext_alt_text": "Dataclass primary alt",
                                                            }
                                                        ]
                                                    }
                                                },
                                                "quoted_status_result": {
                                                    "result": {
                                                        "rest_id": "902",
                                                        "legacy": {
                                                            "extended_entities": {
                                                                "media": [
                                                                    {
                                                                        "type": "photo",
                                                                        "media_url_https": "https://pbs.twimg.com/media/dc2.jpg",
                                                                        "ext_alt_text": "Dataclass quoted alt",
                                                                    }
                                                                ]
                                                            }
                                                        },
                                                    }
                                                },
                                            }
                                        },
                                    }
                                }
                            }
                        ]
                    }
                ]
            }
        }
        quoted = RealTweet(
            id=902,
            user=RealUser(id=99, username="bob"),
            rawContent="quoted",
            date=datetime(2026, 11, 1, tzinfo=timezone.utc),
            media=RealMedia(photos=[RealPhoto(url="https://pbs.twimg.com/media/dc2.jpg")]),
        )
        primary = RealTweet(
            id=901,
            user=RealUser(id=42, username="alice"),
            rawContent="primary",
            date=datetime(2026, 11, 2, tzinfo=timezone.utc),
            media=RealMedia(photos=[RealPhoto(url="https://pbs.twimg.com/media/dc1.jpg")]),
            quotedTweet=quoted,
        )
        retained = archive.retain_photo_alt(payload, [primary])
        normalized = archive.normalize_tweet(retained[0], "user_tweets_and_replies")
        self.assertEqual(normalized["media"]["photos"][0]["altText"], "Dataclass primary alt")
        self.assertEqual(normalized["raw_twscrape"]["media"]["photos"][0]["altText"], "Dataclass primary alt")
        self.assertEqual(normalized["quoted_tweet"]["media"]["photos"][0]["altText"], "Dataclass quoted alt")
        self.assertEqual(
            normalized["raw_twscrape"]["quotedTweet"]["media"]["photos"][0]["altText"],
            "Dataclass quoted alt",
        )


class AccountPoolCooldownTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "accounts.db"

    def tearDown(self):
        self.temp.cleanup()

    def test_corrupt_inactive_locks_are_isolated_but_active_corruption_fails_closed(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.executescript("""
                CREATE TABLE accounts(active INTEGER, locks TEXT);
                INSERT INTO accounts VALUES (1, '{}'), (0, 'broken');
            """)
            self.assertEqual(worker.pool_status(self.db)["available"], 1)
            detail = worker.pool_status(self.db, detail=True)
            self.assertEqual(detail["inactive"], 1)
            self.assertTrue(detail["slots"][1]["invalidLocks"])
            conn.execute("UPDATE accounts SET active=1")
            conn.commit()
            with self.assertRaisesRegex(ValueError, "X_ACCOUNTS_DB_INVALID"):
                worker.pool_status(self.db)

    def test_pool_helper_restores_running_service_once_on_interruption(self):
        import subprocess

        script = self.root / "scripts" / "x-pool.sh"
        script.parent.mkdir()
        script.write_bytes((ROOT / "scripts" / "x-pool.sh").read_bytes())
        ctl = self.root / "igctl"
        ctl.write_text("""#!/bin/sh
echo "$1" >> calls
case "$1" in
    ps) echo running ;;
    run) kill -"$SIGNAL" "$PPID" ;;
esac
""", encoding="utf-8")
        ctl.chmod(0o700)
        for signal, code in (("HUP", 129), ("INT", 130), ("TERM", 143)):
            with self.subTest(signal=signal):
                (self.root / "calls").write_text("")
                result = subprocess.run(
                    ["sh", str(script), "add-cookie", "--account", "archive01"],
                    input="", text=True, cwd=self.root, env={**os.environ, "SIGNAL": signal},
                    capture_output=True, timeout=5,
                )
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual((self.root / "calls").read_text().splitlines(), ["ps", "stop", "run", "up"])

    def test_reimporting_cookies_preserves_existing_endpoint_locks_and_supports_formats(self):
        future = (datetime.now(timezone.utc) + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
        locks = json.dumps({"SearchTimeline": future, "UserTweetsAndReplies": future})
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            pool_mod._ensure_accounts_table(conn)
            conn.execute(
                "INSERT INTO accounts(username, password, email, email_password, user_agent, active, locks, cookies, error_msg) VALUES(?,?,?,?,?,?,?,?,?)",
                ("archive01", "_", "_", "_", "@chrome", 0, locks, '{"auth_token":"old","ct0":"old"}', "session expired"),
            )
            conn.commit()

        # Re-import with Netscape cookie format (x.com takes precedence over legacy twitter.com)
        netscape = "\n".join([
            "# Netscape HTTP Cookie File",
            ".x.com\tTRUE\t/\tTRUE\t0\tauth_token\tnew-token-secret",
            ".x.com\tTRUE\t/\tTRUE\t0\tct0\tnew-ct0-secret",
            ".twitter.com\tTRUE\t/\tTRUE\t0\tauth_token\tstale-twitter-token",
            ".twitter.com\tTRUE\t/\tTRUE\t0\tct0\tstale-twitter-ct0",
            ".example.com\tTRUE\t/\tTRUE\t0\tignored\tbad",
        ])
        res = pool_mod.upsert_account_cookies(self.db, "archive01", netscape)
        self.assertEqual(res["status"], "ok")
        self.assertFalse(res["created"])
        self.assertTrue(res["active"])
        self.assertEqual(res["preservedLocks"], 2)
        self.assertEqual(res["activeLocks"], 2)
        self.assertNotIn("secret", json.dumps(res))

        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            active, saved_locks, saved_cookies, error_msg = conn.execute(
                "SELECT active, locks, cookies, error_msg FROM accounts WHERE username='archive01'"
            ).fetchone()
        self.assertEqual(active, 1)
        self.assertEqual(json.loads(saved_locks), json.loads(locks))
        self.assertEqual(json.loads(saved_cookies), {"auth_token": "new-token-secret", "ct0": "new-ct0-secret"})
        self.assertIsNone(error_msg)

        # pool_status still sees account as locked until cooldown finishes
        status = worker.pool_status(self.db)
        self.assertEqual(status["active"], 1)
        self.assertEqual(status["locked"], 1)
        self.assertEqual(status["available"], 0)
        self.assertIsNotNone(status["nextAvailableAt"])

    def test_sync_cookie_file_survives_restart_without_reactivating_rejected_login_or_clearing_locks(self):
        cookie_file = self.root / "cookies.txt"
        cookie_file.write_text("auth_token=tok1; ct0=ct1\n", encoding="utf-8")

        first = pool_mod.sync_cookie_file(self.db, cookie_file, username="archive01")
        self.assertTrue(first["updated"])

        future = (datetime.now(timezone.utc) + timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S")
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute(
                "UPDATE accounts SET active = 0, locks = ? WHERE username = 'archive01'",
                (json.dumps({"SearchTimeline": future}),),
            )
            conn.commit()

        # Simulated child restart with identical cookie file: must not reactivate or unlock
        second = pool_mod.sync_cookie_file(self.db, cookie_file, username="archive01")
        self.assertEqual(second["status"], "unchanged")
        self.assertFalse(second["updated"])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            active, saved_locks = conn.execute("SELECT active, locks FROM accounts WHERE username='archive01'").fetchone()
        self.assertEqual(active, 0)
        self.assertIn("SearchTimeline", json.loads(saved_locks))

        # Explicit re-import (touch mtime_ns even with same cookie): reactivates while preserving lock
        stamp = cookie_file.stat().st_mtime_ns + 2_000_000_000
        os.utime(cookie_file, ns=(stamp, stamp))
        third = pool_mod.sync_cookie_file(self.db, cookie_file, username="archive01")
        self.assertTrue(third["updated"])
        self.assertEqual(third["activeLocks"], 1)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            active, saved_locks = conn.execute("SELECT active, locks FROM accounts WHERE username='archive01'").fetchone()
        self.assertEqual(active, 1)
        self.assertEqual(json.loads(saved_locks)["SearchTimeline"], future)

    def test_import_cookie_cli_reads_stdin_and_rejects_incomplete_cookies(self):
        with patch.object(sys, "argv", ["x_history_worker.py", "import-cookie", "--accounts-db", str(self.db), "--account", "archive01"]), \
             patch.object(sys, "stdin", io.StringIO("auth_token=a1; ct0=c1")), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            code = worker.main()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "ok")
        self.assertNotIn("a1", out.getvalue())

        with patch.object(sys, "argv", ["x_history_worker.py", "import-cookie", "--accounts-db", str(self.db), "--account", "archive01"]), \
             patch.object(sys, "stdin", io.StringIO("auth_token=only-one")), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            code = worker.main()
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["reason"], "X_COOKIES_INVALID")

    def test_import_cookie_cli_rejects_symlink_and_updates_marker(self):
        real_cookie = self.root / "real_cookies.txt"
        real_cookie.write_text("auth_token=tok1; ct0=ct1\n", encoding="utf-8")
        link_cookie = self.root / "link_cookies.txt"
        link_cookie.symlink_to(real_cookie)
        with patch.object(
            sys,
            "argv",
            ["x_history_worker.py", "import-cookie", "--accounts-db", str(self.db), "--account", "archive01", "--cookie-file", str(link_cookie), "--proxy", "none"],
        ), contextlib.redirect_stdout(io.StringIO()) as out:
            code = worker.main()
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["reason"], "X_UNSAFE_PATH")

        with patch.object(
            sys,
            "argv",
            ["x_history_worker.py", "import-cookie", "--accounts-db", str(self.db), "--account", "archive01", "--cookie-file", str(real_cookie), "--proxy", "none"],
        ), contextlib.redirect_stdout(io.StringIO()) as out:
            code = worker.main()
        self.assertEqual(code, 0)
        self.assertTrue((self.db.parent / ".cookie-archive01.sha256").is_file())

    def test_add_cookie_alias_parses_browser_json_array_and_x_pool_script_stays_secret_free(self):
        import subprocess
        # Browser cookie-editor JSON array format (x.com takes precedence over twitter.com, ignores other domains)
        browser_export = json.dumps([
            {"domain": ".twitter.com", "name": "auth_token", "value": "STALE_TW_TOKEN"},
            {"domain": ".x.com", "name": "auth_token", "value": "FRESH_X_TOKEN_SECRET"},
            {"domain": ".x.com", "name": "ct0", "value": "FRESH_X_CT0_SECRET"},
            {"domain": ".example.com", "name": "auth_token", "value": "WRONG_DOMAIN"},
        ])
        with patch.object(
            sys,
            "argv",
            ["x_history_worker.py", "add-cookie", "--accounts-db", str(self.db), "--account", "archive04"],
        ), patch.object(sys, "stdin", io.StringIO(browser_export)), contextlib.redirect_stdout(io.StringIO()) as out:
            code = worker.main()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["active"], True)
        self.assertNotIn("FRESH_X_TOKEN_SECRET", out.getvalue())
        self.assertNotIn("FRESH_X_CT0_SECRET", out.getvalue())
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            saved = json.loads(conn.execute("SELECT cookies FROM accounts WHERE username='archive04'").fetchone()[0])
        self.assertEqual(saved, {"auth_token": "FRESH_X_TOKEN_SECRET", "ct0": "FRESH_X_CT0_SECRET"})

        # Test scripts/x-pool.sh end-to-end with --local-db: status, add-cookie via file, symlink rejection, positional rejection
        script = str(ROOT / "scripts" / "x-pool.sh")
        cookie_file = self.root / "browser_cookies.json"
        cookie_file.write_text(browser_export, encoding="utf-8")
        proc_add = subprocess.run(
            [script, "add-cookie", "--account", "archive05", "--cookie-file", str(cookie_file), "--local-db", str(self.db)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc_add.returncode, 0, proc_add.stderr)
        combined = proc_add.stdout + proc_add.stderr
        self.assertNotIn("FRESH_X_TOKEN_SECRET", combined)
        self.assertNotIn("FRESH_X_CT0_SECRET", combined)
        self.assertNotIn("archive05", combined)
        lines = [json.loads(line) for line in proc_add.stdout.strip().splitlines()]
        self.assertEqual(lines[0]["status"], "ok")
        self.assertEqual(lines[1]["active"], 2)
        self.assertEqual(len(lines[1]["slots"]), 2)

        # Positional cookie argument must be rejected
        proc_bad = subprocess.run(
            [script, "add-cookie", "--account", "archive06", "auth_token=BAD; ct0=BAD", "--local-db", str(self.db)],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(proc_bad.returncode, 0)

        # Symlink cookie file must be rejected
        sym = self.root / "sym.json"
        sym.symlink_to(cookie_file)
        proc_sym = subprocess.run(
            [script, "add-cookie", "--account", "archive06", "--cookie-file", str(sym), "--local-db", str(self.db)],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(proc_sym.returncode, 0)


class AltBackfillTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.posts = self.root / "x" / "alice" / "posts"
        self.media = self.root / "x" / "alice" / "media"
        self.posts.mkdir(parents=True)
        self.media.mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def write_post(self, status_id, *, img_bytes=b"\xff\xd8\xff\xe0" + b"0" * 20, img_url="https://pbs.twimg.com/media/abc1.jpg?name=orig", alt_on_media=None, author="alice"):
        rel_img = f"x/alice/media/{status_id}_01.jpg"
        img_path = self.root / rel_img
        img_path.write_bytes(img_bytes)
        media_item = {"url": img_url, "mediaType": 1, "sourceId": status_id, "index": 1}
        if alt_on_media is not None:
            media_item["altText"] = alt_on_media
        manifest = {
            "version": 1,
            "event": {
                "targetUsername": "alice",
                "statusId": status_id,
                "authorUsername": author,
                "kind": "post",
                "text": "hello",
                "url": f"https://x.com/{author}/status/{status_id}",
                "publishedAt": 1760544000000,
                "media": [media_item],
                "raw": {"id": status_id},
            },
            "result": {
                "username": "alice",
                "kind": "post",
                "contentId": status_id,
                "url": f"https://x.com/{author}/status/{status_id}",
                "caption": "hello",
                "files": [{"relativePath": rel_img, "bytes": len(img_bytes), "mediaType": 1}],
                "errors": [],
            },
        }
        post_file = self.posts / f"{status_id}.json"
        post_file.write_text(json.dumps(manifest), encoding="utf-8")
        return post_file, img_path

    def details_response(self, status_id, *, author="alice", media_url="https://pbs.twimg.com/media/abc1.jpg", alt="A sunlit bridge"):
        return FakeResponse({
            "data": {
                "threaded_conversation_with_injections_v2": {
                    "instructions": [
                        {
                            "entries": [
                                {
                                    "content": {
                                        "itemContent": {
                                            "tweet_results": {
                                                "result": {
                                                    "rest_id": status_id,
                                                    "core": {"user_results": {"result": {"legacy": {"screen_name": author}}}},
                                                    "legacy": {
                                                        "extended_entities": {
                                                            "media": [
                                                                {
                                                                    "type": "photo",
                                                                    "media_url_https": media_url,
                                                                    "ext_alt_text": alt,
                                                                }
                                                            ]
                                                        }
                                                    },
                                                }
                                            }
                                        }
                                    }
                                }
                            ]
                        }
                    ]
                }
            }
        })

    def test_backfills_missing_alt_without_touching_image_and_preserves_existing_alt_on_omission(self):
        post_file, img_path = self.write_post("1001")
        before_img_stat = img_path.stat()
        calls = []

        async def tweet_details_raw(twid):
            calls.append(twid)
            return self.details_response(str(twid), alt="Verified ALT description")

        api = types.SimpleNamespace(tweet_details_raw=tweet_details_raw)
        state = self.root / "alt-state.json"
        summary = asyncio.run(alt_mod.backfill_account_alt(root=self.root, username="alice", api=api, state_file=state))
        self.assertEqual(summary["status"], "complete")
        self.assertEqual(summary["updatedPosts"], 1)
        self.assertEqual(summary["updatedImages"], 1)
        self.assertEqual(calls, [1001])

        # Image file was never touched or re-downloaded
        after_img_stat = img_path.stat()
        self.assertEqual((before_img_stat.st_ino, before_img_stat.st_mtime_ns), (after_img_stat.st_ino, after_img_stat.st_mtime_ns))

        saved = json.loads(post_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["event"]["media"][0]["altText"], "Verified ALT description")
        self.assertEqual(saved["event"]["altBackfill"]["localVerified"], True)
        self.assertEqual(saved["event"]["altBackfill"]["media"][0]["altText"], "Verified ALT description")
        self.assertEqual(len(saved["event"]["altBackfill"]["media"][0]["sha256"]), 64)

        # Force re-check where upstream omits ALT: must NEVER erase earlier valid ALT
        async def omitted_details(twid):
            return self.details_response(str(twid), alt=None)

        summary2 = asyncio.run(
            alt_mod.backfill_account_alt(
                root=self.root,
                username="alice",
                api=types.SimpleNamespace(tweet_details_raw=omitted_details),
                state_file=state,
                force=True,
            )
        )
        self.assertEqual(summary2["updatedPosts"], 0)
        self.assertEqual(summary2["preservedExisting"], 1)
        saved2 = json.loads(post_file.read_text(encoding="utf-8"))
        self.assertEqual(saved2["event"]["media"][0]["altText"], "Verified ALT description")
        self.assertEqual(saved2["event"]["altBackfill"]["media"][0]["altText"], "Verified ALT description")

    def test_rejects_corrupt_local_image_author_mismatch_and_media_layout_mismatch(self):
        # 1. Corrupt local image magic bytes
        f_bad_img, _ = self.write_post("2001", img_bytes=b"NOT A JPEG AT ALL!!!!")
        # 2. Author mismatch on upstream
        f_bad_author, _ = self.write_post("2002")
        # 3. Media URL layout mismatch on upstream
        f_bad_media, _ = self.write_post("2003")
        # 4. Deleted / unavailable upstream
        f_deleted, _ = self.write_post("2004")

        orig = {p.name: p.read_text(encoding="utf-8") for p in [f_bad_img, f_bad_author, f_bad_media, f_deleted]}

        async def tweet_details_raw(twid):
            sid = str(twid)
            if sid == "2002":
                return self.details_response(sid, author="bob", alt="wrong author")
            if sid == "2003":
                return self.details_response(sid, media_url="https://pbs.twimg.com/media/different.jpg", alt="wrong media")
            if sid == "2004":
                return None
            return self.details_response(sid)

        summary = asyncio.run(
            alt_mod.backfill_account_alt(
                root=self.root,
                username="alice",
                api=types.SimpleNamespace(tweet_details_raw=tweet_details_raw),
            )
        )
        self.assertEqual(summary["updatedPosts"], 0)
        self.assertEqual(summary["skippedIntegrity"], 1)
        self.assertEqual(summary["skippedMismatch"], 2)
        self.assertEqual(summary["unavailable"], 1)
        for p in [f_bad_img, f_bad_author, f_bad_media, f_deleted]:
            self.assertEqual(p.read_text(encoding="utf-8"), orig[p.name])

    def test_alt_backfill_skips_user_node_rest_id_collision_reads_ext_alt_text_and_isolates_corrupt_post(self):
        # User node with same rest_id as target tweet must not shadow the Tweet node
        payload = {
            "data": {
                "user": {"__typename": "User", "rest_id": "3001", "legacy": {"screen_name": "alice"}},
                "tweet": {
                    "__typename": "Tweet",
                    "rest_id": "3001",
                    "core": {"user_results": {"result": {"legacy": {"screen_name": "alice"}}}},
                    "legacy": {
                        "extended_entities": {
                            "media": [
                                {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/abc1.jpg", "ext_alt_text": "Tweet alt"}
                            ]
                        }
                    },
                },
            }
        }
        extracted = alt_mod.extract_tweet_details_metadata(payload, "3001")
        self.assertIsNotNone(extracted)
        self.assertEqual(extracted["photos"][("pbs.twimg.com", "/media/abc1.jpg")], "Tweet alt")

        # existing_media_alts recognizes ext_alt_text
        existing = alt_mod.existing_media_alts({
            "media": [{"sourceId": "3001", "index": 1, "url": "https://pbs.twimg.com/media/abc1.jpg", "ext_alt_text": "Legacy ext alt"}]
        })
        self.assertEqual(existing[("3001", 1)], "Legacy ext alt")

        # Corrupt post JSON is isolated without aborting remaining posts
        (self.posts / "3000.json").write_text("{broken json", encoding="utf-8")
        good_file, _ = self.write_post("3001")
        state = self.root / "state.json"

        async def tweet_details_raw(twid):
            return self.details_response(str(twid), alt="Recovered alt")

        summary = asyncio.run(
            alt_mod.backfill_account_alt(
                root=self.root,
                username="alice",
                api=types.SimpleNamespace(tweet_details_raw=tweet_details_raw),
                state_file=state,
            )
        )
        self.assertEqual(summary["skippedIntegrity"], 1)
        self.assertEqual(summary["updatedPosts"], 1)
        self.assertEqual(json.loads(good_file.read_text(encoding="utf-8"))["event"]["media"][0]["altText"], "Recovered alt")
        self.assertIn("3001", json.loads(state.read_text(encoding="utf-8"))["checked"])


class AntiBanCircuitBreakerAndProxyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db_path = self.root / "accounts.db"

    def tearDown(self):
        self.temp.cleanup()

    def test_abort_req_error_triggers_suspected_ban_without_retrying_or_splitting(self):
        class AbortReqError(Exception):
            pass

        calls = 0

        async def failing_search(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            raise AbortReqError("Failed to get XClIdGen")
            yield  # pragma: no cover

        api = types.SimpleNamespace(search=failing_search)
        archive_db = archive.ArchiveDB(self.root / "alice_archive.sqlite")
        try:
            with self.assertRaises(AbortReqError) as ctx:
                asyncio.run(
                    archive.process_search_window(
                        api=api,
                        db=archive_db,
                        username="alice",
                        target_user_id=42,
                        pass_name="search_media",
                        start=datetime(2026, 6, 1, tzinfo=timezone.utc).date(),
                        end=datetime(2026, 6, 29, tzinfo=timezone.utc).date(),
                        suffix="filter:media",
                        search_limit=5000,
                        max_retries=3,
                        jitter_min=0.0,
                        jitter_max=0.0,
                    )
                )
            self.assertEqual(archive.failure_reason(ctx.exception), "X_ACCOUNT_SUSPECTED_BANNED")
            self.assertEqual(calls, 1)
            self.assertEqual(archive_db.conn.execute("SELECT COUNT(*) FROM windows").fetchone()[0], 0)
        finally:
            archive_db.close()

    def test_consecutive_window_errors_open_circuit_without_recursive_splitting(self):
        calls = 0

        async def broken_search(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            raise RuntimeError("upstream 500")
            yield  # pragma: no cover

        api = types.SimpleNamespace(search=broken_search)
        archive_db = archive.ArchiveDB(self.root / "alice_archive.sqlite")
        try:
            with self.assertRaisesRegex(ValueError, "X_SEARCH_CIRCUIT_OPEN"):
                asyncio.run(
                    archive.run_search_pass(
                        api=api,
                        db=archive_db,
                        username="alice",
                        target_user_id=42,
                        pass_name="search_media",
                        start=datetime(2026, 1, 1, tzinfo=timezone.utc).date(),
                        end=datetime(2026, 5, 1, tzinfo=timezone.utc).date(),
                        days=28,
                        suffix="filter:media",
                        search_limit=5000,
                        max_retries=1,
                        jitter_min=0.0,
                        jitter_max=0.0,
                        max_consecutive_failures=3,
                    )
                )
            # Only 3 root windows attempted; zero recursive split children created
            self.assertEqual(calls, 3)
            statuses = archive_db.conn.execute("SELECT status, COUNT(*) FROM windows GROUP BY status").fetchall()
            self.assertEqual(statuses, [("failed", 3)])
        finally:
            archive_db.close()

    def test_import_cookie_supports_proxy_and_user_agent_without_leaking_credentials(self):
        proxy_url = "http://proxyuser:secretpass@198.51.100.10:8080"
        ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/142.0.0.0"
        with patch.object(
            sys,
            "argv",
            [
                "x_history_worker.py",
                "import-cookie",
                "--accounts-db",
                str(self.db_path),
                "--account",
                "archive01",
                "--proxy",
                proxy_url,
                "--user-agent",
                ua,
            ],
        ), patch.object(sys, "stdin", io.StringIO("auth_token=tok; ct0=ct")), contextlib.redirect_stdout(io.StringIO()) as out:
            code = worker.main()
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["hasProxy"])
        self.assertNotIn("secretpass", out.getvalue())

        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            saved_proxy, saved_ua = conn.execute("SELECT proxy, user_agent FROM accounts WHERE username='archive01'").fetchone()
        self.assertEqual(saved_proxy, proxy_url)
        self.assertEqual(saved_ua, ua)

        # Clearing proxy with 'none' removes proxy while rejecting invalid schemes
        cleared = pool_mod.upsert_account_cookies(self.db_path, "archive01", "auth_token=tok; ct0=ct", proxy="none")
        self.assertFalse(cleared["hasProxy"])
        with self.assertRaisesRegex(ValueError, "X_PROXY_INVALID"):
            pool_mod.upsert_account_cookies(self.db_path, "archive01", "auth_token=tok; ct0=ct", proxy="ftp://invalid.example:21")

    def test_fresh_and_migrated_accounts_db_omit_unsupported_inactive_reason_column(self):
        pool_mod.upsert_account_cookies(self.db_path, "archive01", "auth_token=tok; ct0=ct")
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertNotIn("inactive_reason", cols)
        self.assertEqual(version, 4)

        legacy_db = self.root / "legacy_accounts.db"
        with contextlib.closing(sqlite3.connect(legacy_db)) as conn:
            conn.execute(
                "CREATE TABLE accounts (username TEXT PRIMARY KEY, password TEXT, email TEXT, "
                "email_password TEXT, user_agent TEXT, active BOOLEAN, locks TEXT, stats TEXT, "
                "headers TEXT, cookies TEXT, proxy TEXT, mfa_code TEXT, inactive_reason TEXT, "
                "error_msg TEXT, last_used TEXT, _tx TEXT)"
            )
            conn.commit()
        pool_mod.upsert_account_cookies(legacy_db, "archive01", "auth_token=tok; ct0=ct")
        with contextlib.closing(sqlite3.connect(legacy_db)) as conn:
            cols_after = {r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
        self.assertNotIn("inactive_reason", cols_after)


if __name__ == "__main__":
    unittest.main()
