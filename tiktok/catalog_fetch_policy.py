"""Transport selection for one sequential catalog session, without credentials."""

from collections import Counter
from dataclasses import dataclass
import math
import os
import re
import time
from typing import Callable
from urllib.parse import urlparse

if __package__:
    from .catalog_errors import classify_failure
    from .catalog_provider import checked_cursor, identifier, media_url
else:
    from catalog_errors import classify_failure
    from catalog_provider import checked_cursor, identifier, media_url


KINDS = ("post", "story", "repost", "profile")
MODES = ("browser", "http", "auto")
# Failure.retryable also includes empty responses and storage contention.
TRANSPORT_ERRORS = frozenset({
    "TIKTOK_NETWORK_FAILED", "TIKTOK_PROVIDER_TIMEOUT", "TIKTOK_POST_FETCH_FAILED",
})
CHALLENGES = frozenset({
    "TIKTOK_WAF_CHALLENGE", "TIKTOK_CHECKPOINT_REQUIRED", "TIKTOK_2FA_REQUIRED",
    "TIKTOK_CAPTCHA_REQUIRED", "TIKTOK_LOGIN_REQUIRED", "TIKTOK_AUTH_REQUIRED",
})
ERROR_CATEGORIES = (
    "storage_busy", "database", "storage", "parse_contract", "network", "challenge",
    "rate_limit", "empty_response", "transport", "http", "stopping", "unknown",
)
COUNTER_NAMES = frozenset({
    "http_requests", "fallbacks",
    *(mode + "_jobs" for mode in MODES),
    *(route + suffix for route in ("http", "browser")
      for suffix in ("_attempts", "_successes", "_elapsed_ms")),
    *("errors_" + category for category in ERROR_CATEGORIES),
})


def validated_snapshot(snapshot):
    """Copy only bounded integer counters across the private worker IPC."""
    if not isinstance(snapshot, dict) or len(snapshot) > len(KINDS):
        raise ValueError("TIKTOK_INVALID_FETCH_METRICS")
    result = {}
    for kind, counts in snapshot.items():
        if (kind not in KINDS or not isinstance(counts, dict)
                or len(counts) > len(COUNTER_NAMES)
                or any(key not in COUNTER_NAMES or type(value) is not int
                       or not 0 <= value <= 2**53 - 1 for key, value in counts.items())):
            raise ValueError("TIKTOK_INVALID_FETCH_METRICS")
        result[kind] = dict(counts)
    return result


@dataclass(frozen=True)
class Attempt:
    """Bind both adapters to the identity selected before opening either transport."""

    anonymous: bool
    _debit: Callable[[], None]

    def check_identity(self, actual_anonymous):
        if actual_anonymous is not self.anonymous:
            raise RuntimeError("TIKTOK_FETCH_IDENTITY_INVALID")

    def before_request(self, actual_anonymous):
        self.check_identity(actual_anonymous)
        self._debit()


def _validate_profile(result):
    """Check the fields used for profile hashing and avatar delivery."""
    profile = result.get("profile")
    if (not isinstance(profile, dict) or result["items"] or result["hasMore"]
            or result["cursor"] != "0"
            or not isinstance(profile.get("nickname"), str)
            or not isinstance(profile.get("bio"), str)):
        raise RuntimeError("TIKTOK_PROVIDER_PROFILE_INVALID")
    username = profile.get("username")
    if (not isinstance(username, str) or not username.isascii()
            or username.lower() != result["username"]
            or profile.get("id") != result["userId"]):
        raise RuntimeError("TIKTOK_PROVIDER_IDENTITY_INVALID")
    avatar = result.get("avatar")
    if not isinstance(avatar, str):
        raise RuntimeError("TIKTOK_MEDIA_URL_MISSING")
    path = urlparse(media_url(avatar)).path
    if not path.strip("/") or profile.get("avatarKey") != path:
        raise RuntimeError("TIKTOK_PROFILE_AVATAR_INVALID")


def _validate(kind, name, result, cursor, item_id):
    """Reject incomplete normalized pages before reporting HTTP success."""
    if not isinstance(result, dict) or "error" in result:
        raise RuntimeError("TIKTOK_PROVIDER_RESPONSE_INVALID")
    items = result.get("items")
    if (type(result.get("version")) is not int or result["version"] != 1
            or not isinstance(items, list)):
        raise RuntimeError("TIKTOK_PROVIDER_PAGE_INVALID")
    for item in items:
        if not isinstance(item, dict):
            raise RuntimeError("TIKTOK_PROVIDER_PAGE_INVALID")
        identifier(item.get("id"))
    if item_id is not None:
        if len(items) != 1 or items[0]["id"] != item_id:
            raise RuntimeError("TIKTOK_ITEM_IDENTITY_INVALID")
        return
    more = result.get("hasMore")
    identifier(result.get("userId"))
    if (result.get("kind") != kind or not result.get("username")
            or (name is not None and result["username"] != name)
            or type(more) is not bool or "cursor" not in result):
        raise RuntimeError("TIKTOK_PROVIDER_PAGE_INVALID")
    if kind == "profile":
        _validate_profile(result)
    if more and (not items or checked_cursor(result["cursor"]) == checked_cursor(cursor)):
        raise RuntimeError("TIKTOK_PAGINATION_STALLED")


class FetchPolicy:
    """Keep one instance per sequential session. Recreate after manual login."""

    def __init__(self, modes=None, *, test_target=None, cooldown_seconds=300, clock=time.monotonic):
        self._modes = dict(modes) if modes is not None else {}
        if any(k not in KINDS or v not in MODES for k, v in self._modes.items()):
            raise ValueError("TIKTOK_INVALID_FETCH_MODE")
        if type(cooldown_seconds) is not int or not 1 <= cooldown_seconds <= 86400:
            raise ValueError("TIKTOK_INVALID_FETCH_COOLDOWN")
        if any(mode != "browser" for mode in self._modes.values()) and (
            not isinstance(test_target, str)
            or not re.fullmatch(r"[a-z0-9_][a-z0-9_.]{0,23}", test_target)
            or test_target.endswith(".")
        ):
            raise ValueError("TIKTOK_INVALID_HTTP_TEST_TARGET")
        self._target = test_target
        self._clock = clock
        self._cooldown = cooldown_seconds
        self._next_fallback = {}
        self._rate_until = {}
        self._manual = set()
        self._counts = {kind: Counter() for kind in KINDS}

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        modes = {kind: env.get(f"TIKTOK_CATALOG_{kind.upper()}_FETCH_MODE", "browser")
                 for kind in KINDS}
        cooldown = env.get("TIKTOK_CATALOG_FALLBACK_COOLDOWN_SECONDS", "300")
        if not re.fullmatch("[0-9]{1,5}", cooldown):
            raise ValueError("TIKTOK_INVALID_FETCH_COOLDOWN")
        return cls(modes, test_target=env.get("TIKTOK_CATALOG_HTTP_TEST_TARGET"),
                   cooldown_seconds=int(cooldown))

    def mode_for(self, kind, name=None):
        if not self._target or name != self._target:
            return "browser"
        return self._modes.get(kind, "browser")

    def snapshot(self):
        """Fixed labels only. Never include targets, URLs or raw exception strings."""
        return {kind: dict(counts) for kind, counts in self._counts.items() if counts}

    def _failure(self, error, anonymous):
        category = classify_failure(error).category
        if str(error) in CHALLENGES or category in ("captcha", "auth"):
            self._manual.add(anonymous)
            return "challenge"
        if category == "rate_limit":
            seconds = getattr(error, "retry_after", None)
            if type(seconds) not in (float, int) or not 0 < seconds <= 604800:
                seconds = 60
            self._rate_until[anonymous] = self._clock() + seconds
        if str(error) in TRANSPORT_ERRORS:
            return "network"
        return category if category in ERROR_CATEGORIES else "unknown"

    def run(self, kind, *, anonymous, http, browser, name=None, cursor="0",
            item_id=None, request_budget=2):
        """Invoke one adapter, with one optional pre-send fallback in auto only.

        HTTP must debit each send via before_request without underlying retries.
        Browser checks its identity before opening the existing guarded transport.
        The scheduler owns pacing and all state commits.
        """
        if kind not in KINDS or type(anonymous) is not bool or (anonymous and kind != "post"):
            raise ValueError("TIKTOK_REQUEST_INVALID")
        if kind == "profile" and (item_id is not None or cursor != "0"):
            raise ValueError("TIKTOK_REQUEST_INVALID")
        if type(request_budget) is not int or not 1 <= request_budget <= 2:
            raise ValueError("TIKTOK_FETCH_BUDGET_INVALID")
        if anonymous in self._manual:
            raise RuntimeError("TIKTOK_CAPTCHA_REQUIRED")
        remaining = self._rate_until.get(anonymous, 0) - self._clock()
        if remaining > 0:
            error = RuntimeError("TIKTOK_RATE_LIMITED")
            error.retry_after = math.ceil(remaining)
            raise error

        mode = self.mode_for(kind, name)
        counts = self._counts[kind]
        counts[mode + "_jobs"] += 1
        key = (kind, anonymous)
        sent = 0
        limit = 1 if item_id is not None or kind == "profile" else request_budget

        def debit():
            nonlocal sent
            if sent >= limit:
                raise RuntimeError("TIKTOK_FETCH_BUDGET_EXHAUSTED")
            sent += 1
            counts["http_requests"] += 1

        attempt = Attempt(anonymous, debit)

        def invoke(route, fetch):
            started = self._clock()
            counts[route + "_attempts"] += 1
            try:
                result = fetch(attempt)
                if route == "http" and not sent:
                    raise RuntimeError("TIKTOK_FETCH_UNMETERED")
                _validate(kind, name, result, cursor, item_id)
                counts[route + "_successes"] += 1
                return result
            except Exception as error:
                counts["errors_" + self._failure(error, anonymous)] += 1
                raise
            finally:
                counts[route + "_elapsed_ms"] += round((self._clock() - started) * 1000)

        if mode == "browser":
            return invoke("browser", browser)
        try:
            return invoke("http", http)
        except Exception as error:
            if (mode != "auto" or sent or str(error) not in TRANSPORT_ERRORS
                    or self._clock() < self._next_fallback.get(key, 0)):
                raise
        self._next_fallback[key] = self._clock() + self._cooldown
        counts["fallbacks"] += 1
        return invoke("browser", browser)
