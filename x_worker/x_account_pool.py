#!/usr/bin/env python3
"""Safe twscrape account-pool cookie import preserving per-endpoint cooldown locks."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from urllib.parse import urlsplit
import uuid


ACCOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
ALLOWED_COOKIE_DOMAINS = {"x.com", "twitter.com"}
COOKIE_DOMAIN_PRIORITY = {"x.com": 2, "twitter.com": 1}
ALLOWED_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h"}
TWSCRAPE_DB_USER_VERSION = 4


def _open_temp_file(target: Path) -> tuple[Path, object]:
    tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        return tmp, os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise


def _parse_lock_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        until = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until


def _validate_proxy(proxy: str | None) -> tuple[bool, str | None]:
    """Validate an optional per-account proxy URL. Returns (should_update, value)."""
    if proxy is None:
        return False, None
    if not isinstance(proxy, str):
        raise ValueError("X_PROXY_INVALID")
    text = proxy.strip()
    if not text or text.lower() in {"none", "null", "off", "direct"}:
        return True, None
    if any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise ValueError("X_PROXY_INVALID")
    parsed = urlsplit(text)
    if parsed.scheme.lower() not in ALLOWED_PROXY_SCHEMES or not parsed.hostname:
        raise ValueError("X_PROXY_INVALID")
    try:
        _ = parsed.port
    except ValueError as error:
        raise ValueError("X_PROXY_INVALID") from error
    return True, text


def _validate_user_agent(user_agent: str | None) -> tuple[bool, str | None]:
    if user_agent is None:
        return False, None
    if not isinstance(user_agent, str):
        raise ValueError("X_USER_AGENT_INVALID")
    text = user_agent.strip()
    if not text or len(text) > 512 or any(ord(ch) < 32 for ch in text):
        raise ValueError("X_USER_AGENT_INVALID")
    return True, text


def _validate_path(path: Path | str, *, must_exist: bool = False) -> Path:
    target = Path(path).expanduser().absolute()
    if target.is_symlink():
        raise ValueError("X_UNSAFE_PATH")
    if must_exist and not target.is_file():
        raise ValueError("X_COOKIE_FILE_MISSING")
    return target


def _validate_account_name(username: str) -> str:
    if not isinstance(username, str) or not ACCOUNT_NAME_RE.fullmatch(username) or username in {".", ".."}:
        raise ValueError("X_INVALID_POOL_ACCOUNT")
    return username


def classify_error_msg(error_msg: object) -> str:
    """Classify twscrape error_msg into a safe fixed enum without exposing raw text."""
    if not isinstance(error_msg, str) or not error_msg.strip():
        return "none"
    lower = error_msg.lower()
    if any(tok in lower for tok in ("366", "arkose", "challenge", "captcha", "login_flow", "login failed", "subtask")):
        return "login_challenge_366"
    if any(tok in lower for tok in ("suspend", "locked", "bounc", "denied", "code 64", "code 326", "code 141", "(64)", "(326)", "403", "404")):
        return "suspended_or_locked"
    if any(tok in lower for tok in ("unauthorized", "auth", "token", "cookie", "expired", "401", "code 32", "(32)")):
        return "auth_expired"
    if any(tok in lower for tok in ("429", "rate", "limit", "code 88", "(88)")):
        return "rate_limited"
    return "other_error"


def parse_cookie_input(raw: str) -> dict[str, str]:
    """Parse JSON dict/list, Netscape cookie jar, or Cookie header string safely."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("X_COOKIES_INVALID")
    text = raw.strip()
    values: dict[str, str] = {}

    if text.startswith("{") or text.startswith("["):
        try:
            loaded = json.loads(text)
        except ValueError as error:
            raise ValueError("X_COOKIES_INVALID") from error
        if isinstance(loaded, dict):
            for key, value in loaded.items():
                if isinstance(key, str) and isinstance(value, str) and key.strip() and value.strip():
                    values[key.strip()] = value.strip()
        elif isinstance(loaded, list):
            priorities: dict[str, int] = {}
            for item in loaded:
                if not isinstance(item, dict):
                    continue
                name = item.get("name")
                value = item.get("value")
                if not isinstance(name, str) or not isinstance(value, str):
                    continue
                name, value = name.strip(), value.strip()
                if not name or not value:
                    continue
                raw_domain = item.get("domain")
                if isinstance(raw_domain, str) and raw_domain.strip():
                    domain = raw_domain.strip().lstrip(".").lower()
                    priority = COOKIE_DOMAIN_PRIORITY.get(domain, 0)
                else:
                    priority = 1
                if priority and priority >= priorities.get(name, 0):
                    values[name] = value
                    priorities[name] = priority
        else:
            raise ValueError("X_COOKIES_INVALID")
    elif "\t" in text or text.startswith("# Netscape HTTP Cookie File") or text.startswith("# HTTP Cookie File"):
        temp_path = None
        try:
            temp_target = Path(tempfile.gettempdir()) / f"x-cookies-{uuid.uuid4().hex}.txt"
            temp_path, stream = _open_temp_file(temp_target)
            with stream:
                if not text.startswith("#"):
                    stream.write("# Netscape HTTP Cookie File\n")
                stream.write(text)
                if not text.endswith("\n"):
                    stream.write("\n")
            jar = http.cookiejar.MozillaCookieJar(str(temp_path))
            jar.load(ignore_discard=True, ignore_expires=True)
            priorities: dict[str, int] = {}
            for cookie in jar:
                domain = cookie.domain.lstrip(".").lower()
                priority = COOKIE_DOMAIN_PRIORITY.get(domain, 0)
                if priority and cookie.name and cookie.value:
                    if priority >= priorities.get(cookie.name, 0):
                        values[cookie.name] = cookie.value
                        priorities[cookie.name] = priority
        except Exception as error:
            raise ValueError("X_COOKIES_INVALID") from error
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
    else:
        for chunk in re.split(r"[;\r\n]+", text):
            chunk = chunk.strip()
            if not chunk or "=" not in chunk:
                continue
            key, value = chunk.split("=", 1)
            key, value = key.strip(), value.strip()
            if key and value:
                values[key] = value

    if not values.get("auth_token") or not values.get("ct0"):
        raise ValueError("X_COOKIES_INVALID")
    return values


def _ensure_accounts_table(conn: sqlite3.Connection) -> set[str]:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS accounts (
            username TEXT PRIMARY KEY NOT NULL COLLATE NOCASE,
            password TEXT NOT NULL,
            email TEXT NOT NULL,
            email_password TEXT NOT NULL,
            user_agent TEXT NOT NULL,
            active BOOLEAN DEFAULT FALSE NOT NULL,
            locks TEXT DEFAULT '{}' NOT NULL,
            stats TEXT DEFAULT '{}' NOT NULL,
            headers TEXT DEFAULT '{}' NOT NULL,
            cookies TEXT DEFAULT '{}' NOT NULL,
            proxy TEXT DEFAULT NULL,
            mfa_code TEXT DEFAULT NULL,
            error_msg TEXT DEFAULT NULL,
            last_used TEXT DEFAULT NULL,
            _tx TEXT DEFAULT NULL
        )
        """
    )
    rows = conn.execute("PRAGMA table_info(accounts)").fetchall()
    columns = {row[1] for row in rows}
    if "inactive_reason" in columns:
        # twscrape Account.from_rs unpacks every column into Account(**doc); extra columns raise TypeError.
        conn.execute("ALTER TABLE accounts DROP COLUMN inactive_reason")
        columns.discard("inactive_reason")
    user_version_row = conn.execute("PRAGMA user_version").fetchone()
    if user_version_row and user_version_row[0] == 0:
        conn.execute(f"PRAGMA user_version = {TWSCRAPE_DB_USER_VERSION}")
    return columns


def _count_locks(locks_raw: str | None, now: datetime) -> tuple[int, int]:
    if not locks_raw:
        return 0, 0
    locks = json.loads(locks_raw)
    if not isinstance(locks, dict):
        raise ValueError("X_ACCOUNTS_DB_INVALID")
    total = len(locks)
    active = 0
    for value in locks.values():
        until = _parse_lock_time(value)
        if until is not None and until > now:
            active += 1
    return total, active


def upsert_account_cookies(
    db_path: Path | str,
    username: str,
    cookies: dict[str, str] | str,
    *,
    reactivate: bool = True,
    now: datetime | None = None,
    proxy: str | None = None,
    user_agent: str | None = None,
) -> dict:
    """Update account cookies while explicitly preserving existing endpoint locks."""
    account_name = _validate_account_name(username)
    parsed = parse_cookie_input(cookies) if isinstance(cookies, str) else dict(cookies)
    if not isinstance(parsed, dict) or not parsed.get("auth_token") or not parsed.get("ct0"):
        raise ValueError("X_COOKIES_INVALID")
    update_proxy, proxy_value = _validate_proxy(proxy)
    update_ua, ua_value = _validate_user_agent(user_agent)
    path = _validate_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = now or datetime.now(timezone.utc)

    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("BEGIN IMMEDIATE")
        columns = _ensure_accounts_table(conn)
        if not {"username", "active", "locks", "cookies"}.issubset(columns):
            raise ValueError("X_ACCOUNTS_DB_INVALID")

        select_cols = ["active", "locks"]
        if "proxy" in columns:
            select_cols.append("proxy")
        existing = conn.execute(
            f"SELECT {', '.join(select_cols)} FROM accounts WHERE username = ? COLLATE NOCASE",
            (account_name,),
        ).fetchone()
        serialized = json.dumps(parsed, sort_keys=True)

        if existing is not None:
            prev_active, locks_raw = existing[0], existing[1]
            prev_proxy = existing[2] if len(existing) > 2 else None
            preserved_locks, active_locks = _count_locks(locks_raw, now)
            updates = ["cookies = ?"]
            params: list[object] = [serialized]
            if "headers" in columns:
                updates.append("headers = '{}'")
            if reactivate:
                updates.append("active = 1")
            if "error_msg" in columns:
                updates.append("error_msg = NULL")
            if update_proxy and "proxy" in columns:
                updates.append("proxy = ?")
                params.append(proxy_value)
            if update_ua and "user_agent" in columns:
                updates.append("user_agent = ?")
                params.append(ua_value)
            params.append(account_name)
            # Never touch `locks` or `stats`: persisted endpoint rate-limit cooldowns remain authoritative.
            conn.execute(
                f"UPDATE accounts SET {', '.join(updates)} WHERE username = ? COLLATE NOCASE",
                params,
            )
            created = False
            final_active = True if reactivate else bool(prev_active)
            final_has_proxy = bool(proxy_value) if update_proxy else bool(prev_proxy)
        else:
            preserved_locks, active_locks = 0, 0
            insert_cols = ["username", "cookies", "active", "locks"]
            insert_vals: list[object] = [account_name, serialized, 1 if reactivate else 0, "{}"]
            defaults = {
                "password": "_",
                "email": "_",
                "email_password": "_",
                "user_agent": ua_value if update_ua else "@chrome",
                "stats": "{}",
                "headers": "{}",
                "proxy": proxy_value if update_proxy else None,
            }
            for col, default in defaults.items():
                if col in columns:
                    insert_cols.append(col)
                    insert_vals.append(default)
            placeholders = ",".join("?" for _ in insert_cols)
            conn.execute(
                f"INSERT INTO accounts ({', '.join(insert_cols)}) VALUES ({placeholders})",
                insert_vals,
            )
            created = True
            final_active = bool(reactivate)
            final_has_proxy = bool(proxy_value) if update_proxy else False

        conn.execute("COMMIT")
    except sqlite3.Error as error:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise ValueError("X_ACCOUNTS_DB_INVALID") from error
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()

    with_mode = 0o600
    try:
        os.chmod(path, with_mode)
    except OSError:
        pass

    return {
        "status": "ok",
        "created": created,
        "active": final_active,
        "preservedLocks": preserved_locks,
        "activeLocks": active_locks,
        "hasProxy": final_has_proxy,
    }


def _atomic_write_text(path: Path, text: str) -> None:
    if path.is_symlink():
        raise ValueError("X_UNSAFE_PATH")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = None
    try:
        tmp, stream = _open_temp_file(path)
        with stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _select_sync_account(db_path: Path, explicit: str | None) -> str | None:
    if explicit is not None:
        return _validate_account_name(explicit)
    if not db_path.exists():
        return "primary"
    conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        rows = [row[0] for row in conn.execute("SELECT username FROM accounts ORDER BY rowid").fetchall()]
    except sqlite3.Error as error:
        raise ValueError("X_ACCOUNTS_DB_INVALID") from error
    finally:
        conn.close()
    if not rows or any(name.lower() == "primary" for name in rows):
        return "primary"
    if len(rows) == 1:
        return rows[0]
    return None


def sync_cookie_file(
    db_path: Path | str,
    cookie_file: Path | str,
    *,
    username: str | None = None,
    marker_path: Path | str | None = None,
    now: datetime | None = None,
    force: bool = False,
    proxy: str | None = None,
    user_agent: str | None = None,
) -> dict:
    """Sync a cookie file into accounts.db only when explicitly updated.

    Uses a SHA-256 fingerprint of (cookies, mtime_ns) so worker restarts never
    reactivate an account that X previously marked inactive, while explicit
    re-imports update cookies and preserve existing endpoint cooldown locks.
    """
    db = _validate_path(db_path)
    source = _validate_path(cookie_file, must_exist=True)
    parsed = parse_cookie_input(source.read_text(encoding="utf-8"))
    target_account = _select_sync_account(db, username)
    if target_account is None:
        return {"status": "skipped", "reason": "multiple_accounts_require_explicit_name", "updated": False}

    marker = _validate_path(marker_path) if marker_path else _validate_path(db.parent / f".cookie-{target_account}.sha256")
    fingerprint = hashlib.sha256(
        json.dumps([parsed, source.stat().st_mtime_ns], sort_keys=True).encode("utf-8")
    ).hexdigest()

    account_exists = False
    if db.exists():
        conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute(
                "SELECT 1 FROM accounts WHERE username = ? COLLATE NOCASE",
                (target_account,),
            ).fetchone()
            account_exists = row is not None
        except sqlite3.Error as error:
            raise ValueError("X_ACCOUNTS_DB_INVALID") from error
        finally:
            conn.close()

    if not force and account_exists and marker.is_file() and marker.read_text(encoding="utf-8").strip() == fingerprint:
        return {"status": "unchanged", "updated": False}

    result = upsert_account_cookies(
        db,
        target_account,
        parsed,
        reactivate=True,
        now=now,
        proxy=proxy,
        user_agent=user_agent,
    )
    _atomic_write_text(marker, fingerprint)
    return {**result, "updated": True}
