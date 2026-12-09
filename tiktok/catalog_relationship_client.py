"""Read-only anonymous TikTok relationship client with cross-session cursor resume.

Never loads or reads authenticated TikTok cookies or the persistent browser profile.
Only contacts www.tiktok.com on an explicit read-only allowlist (plus anonymous ttwid
device registration) and preserves all completeness/anti-false-removal invariants.
"""

from contextlib import suppress
import json
import os
import random
import re
import time
from urllib.parse import urlencode, urlparse

if __package__:
    from .catalog_provider import ProviderError, identifier, official_counts
    from .catalog_relationships import KINDS, RelationshipScan
    from .catalog_tiktok_signer import DEFAULT_SCM_VERSION, DEFAULT_SDK_VERSION, sign_request
else:
    from catalog_provider import ProviderError, identifier, official_counts
    from catalog_relationships import KINDS, RelationshipScan
    from catalog_tiktok_signer import DEFAULT_SCM_VERSION, DEFAULT_SDK_VERSION, sign_request

from relationship_archive import account_id


ORIGIN = "https://www.tiktok.com"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_APP_ID = 1988
DEFAULT_APP_NAME = "tiktok_web"
DEFAULT_DEVICE_PLATFORM = "web_pc"
DEFAULT_LANGUAGE = "en"
DEFAULT_BROWSER_LANGUAGE = "en-US"
DEFAULT_REGION = "US"
DEFAULT_TIMEZONE = "Asia/Tokyo"

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 30
DEFAULT_PAGE_DELAY_SECONDS = 1.5
DEFAULT_ROTATE_DELAY_SECONDS = 1.0
DEFAULT_MAX_PAGES = 550
DEFAULT_MAX_SESSION_ROTATIONS = 40
DEFAULT_SCAN_TIMEOUT_SECONDS = 1800
DEFAULT_REQUEST_TIMEOUT_SECONDS = 25

RELATIONSHIP_SCENES = {"followers": "67", "following": "21"}
ALLOWED_GET_PATHS = frozenset({
    "/explore",
    "/",
    "/foryou",
    "/api/recommend/item_list/",
    "/api/user/detail/",
    "/api/user/list/",
})
ALLOWED_POST_PATHS = frozenset({"/ttwid/union/register/"})
DROP_REQUEST_HEADERS = frozenset({"host", "content-length", "connection", "accept-encoding"})
BOOKKEEPING_KEYS = frozenset({"status_code", "statusCode", "log_pb"})
REHYDRATION_RE = re.compile(
    r'<script[^>]+id=["\']__UNIVERSAL_DATA_FOR_REHYDRATION__["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
WAF_CHALLENGE_RE = re.compile(r"wafchallengeid|_wafchallengeid|please wait", re.IGNORECASE)
USERNAME_RE = re.compile(r"[a-z0-9_][a-z0-9_.]{0,23}")


def _clamp_int(raw, default, low, high):
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _clamp_float(raw, default, low, high):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def check_allowed_request(method, url):
    parsed = urlparse(url)
    method = str(method or "").upper()
    if (
        parsed.scheme != "https"
        or parsed.hostname != "www.tiktok.com"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
    ):
        raise RuntimeError("TIKTOK_READ_GUARD_REJECTED")
    if method == "GET" and parsed.path in ALLOWED_GET_PATHS:
        return
    if method == "POST" and parsed.path in ALLOWED_POST_PATHS:
        return
    raise RuntimeError("TIKTOK_READ_GUARD_REJECTED")


def _truncated_app_version(user_agent):
    match = re.search(r"Mozilla/([\d.]+) \(([^;)]+)", user_agent)
    if not match:
        return user_agent
    platform = match.group(2).strip().split()[0]
    return f"{match.group(1)} ({platform})"


def parse_app_context(html):
    if not isinstance(html, str) or not html:
        return None
    match = REHYDRATION_RE.search(html)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(1))
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    scope = parsed.get("__DEFAULT_SCOPE__")
    if not isinstance(scope, dict):
        return None
    context = scope.get("webapp.app-context")
    if not isinstance(context, dict):
        return None

    def _str(value):
        return value.strip() if isinstance(value, str) and value.strip() else None

    ab = context.get("abTestVersion")
    ab_version = _str(ab.get("versionName")) if isinstance(ab, dict) else None
    return {
        "region": _str(context.get("region")),
        "wid": _str(context.get("wid")),
        "odinId": _str(context.get("odinId")),
        "csrfToken": _str(context.get("csrfToken")),
        "abTestVersions": ab_version,
    }


def parse_set_cookie_headers(entries):
    out = []
    for entry in entries or ():
        if not isinstance(entry, str):
            continue
        first = entry.split(";", 1)[0]
        if "=" not in first:
            continue
        name, value = first.split("=", 1)
        name, value = name.strip(), value.strip()
        if name and value:
            out.append((name, value))
    return out


def is_envelope_only(payload):
    return isinstance(payload, dict) and bool(payload) and set(payload.keys()).issubset(BOOKKEEPING_KEYS)


def is_waf_challenge(raw_bytes, headers):
    content_type = (headers.get("content-type") or "").lower()
    text = raw_bytes.decode("utf-8", errors="replace")
    stripped = text.lstrip()
    if "json" in content_type or stripped.startswith("{") or stripped.startswith("["):
        return False
    return bool(WAF_CHALLENGE_RE.search(text))


class HttpResponse:
    """Minimal response wrapper compatible with RelationshipScan.add_response()."""

    def __init__(self, status, headers, raw_body, set_cookies=None):
        self.status = int(status)
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self._body = bytes(raw_body or b"")
        self.set_cookies = list(set_cookies or ())

    def body(self):
        return self._body


class CurlCffiSession:
    """Isolated anonymous HTTP session with Chrome TLS impersonation."""

    def __init__(self, impersonate="chrome"):
        try:
            from curl_cffi import requests as cffi_requests
        except ImportError as error:
            raise RuntimeError("TIKTOK_TLS_CLIENT_UNAVAILABLE") from error
        self._session = cffi_requests.Session(impersonate=impersonate)

    def request(self, method, url, *, headers=None, body=None, timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS):
        check_allowed_request(method, url)
        filtered = {
            k: v for k, v in (headers or {}).items()
            if str(k).lower() not in DROP_REQUEST_HEADERS
        }
        response = self._session.request(
            method=method,
            url=url,
            headers=filtered,
            data=body,
            timeout=timeout,
            allow_redirects=False,
        )
        raw_headers = {}
        set_cookies = []
        resp_headers = response.headers
        if hasattr(resp_headers, "get_list"):
            set_cookies.extend(resp_headers.get_list("set-cookie"))
        elif hasattr(resp_headers, "multi_items"):
            for key, value in resp_headers.multi_items():
                if str(key).lower() == "set-cookie":
                    set_cookies.append(value)
        for key, value in resp_headers.items():
            lowered = str(key).lower()
            raw_headers[lowered] = str(value)
            if lowered == "set-cookie" and not set_cookies:
                set_cookies.append(str(value))
        parsed_cookies = parse_set_cookie_headers(set_cookies)
        seen_names = {name for name, _ in parsed_cookies}
        with suppress(Exception):
            for name, value in response.cookies.items():
                if name and value and name not in seen_names:
                    parsed_cookies.append((str(name), str(value)))
        return HttpResponse(response.status_code, raw_headers, response.content, parsed_cookies)

    def close(self):
        if self._session is not None:
            with suppress(Exception):
                self._session.close()
            self._session = None


def _generate_web_id():
    return "7" + "".join(str(random.randint(0, 9)) for _ in range(18))


class AnonymousSession:
    """Fresh unauthenticated TikTok web session for signed read-only API calls."""

    def __init__(
        self,
        transport,
        *,
        cookies,
        web_id,
        region,
        user_agent=DEFAULT_USER_AGENT,
        csrf_token=None,
        identity_from_page=False,
        sdk_version=DEFAULT_SDK_VERSION,
        scm_version=DEFAULT_SCM_VERSION,
        timezone_name=DEFAULT_TIMEZONE,
    ):
        self.transport = transport
        self.cookies = dict(cookies)
        self.web_id = web_id
        self.region = region or DEFAULT_REGION
        self.user_agent = user_agent
        self.csrf_token = csrf_token
        self.identity_from_page = bool(identity_from_page)
        self.sdk_version = sdk_version
        self.scm_version = scm_version
        self.timezone_name = timezone_name
        self.sequence = 0
        self.created_at = time.monotonic()

    @property
    def ms_token(self):
        return self.cookies.get("msToken", "")

    def cookie_header(self):
        return "; ".join(f"{k}={v}" for k, v in self.cookies.items() if v)

    def update_cookies(self, pairs):
        for name, value in pairs or ():
            if name and value:
                self.cookies[name] = value
        if not self.csrf_token and self.cookies.get("tt_csrf_token"):
            self.csrf_token = self.cookies["tt_csrf_token"]

    def common_params(self):
        return [
            ("aid", str(DEFAULT_APP_ID)),
            ("app_name", DEFAULT_APP_NAME),
            ("app_language", DEFAULT_LANGUAGE),
            ("device_platform", DEFAULT_DEVICE_PLATFORM),
            ("device_id", self.web_id),
            ("region", self.region),
            ("priority_region", self.region),
            ("language", DEFAULT_LANGUAGE),
            ("WebIdLastTime", str(int(time.time()))),
            ("channel", "tiktok_web"),
            ("cookie_enabled", "true"),
            ("os", "mac"),
            ("browser_language", DEFAULT_BROWSER_LANGUAGE),
            ("browser_name", "Mozilla"),
            ("browser_online", "true"),
            ("browser_platform", "MacIntel"),
            ("browser_version", _truncated_app_version(self.user_agent)),
            ("focus_state", "true"),
            ("is_fullscreen", "false"),
            ("is_page_visible", "true"),
            ("history_len", "3"),
            ("screen_height", "1117"),
            ("screen_width", "1728"),
            ("tz_name", self.timezone_name),
            ("webcast_language", DEFAULT_LANGUAGE),
            ("referer", ""),
            ("root_referer", f"{ORIGIN}/"),
        ]

    def signed_get(
        self,
        path,
        query_params,
        *,
        referer=None,
        keep_empty=(),
        timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ):
        pairs = list(self.common_params())
        keep_set = set(keep_empty)
        for key, value in query_params.items():
            if value is None:
                continue
            text = str(value)
            if text == "" and key not in keep_set:
                continue
            pairs.append((str(key), text))
        self.sequence += 1
        signed = sign_request(
            pairs,
            user_agent=self.user_agent,
            ms_token=self.ms_token,
            sequence=self.sequence,
            sdk_version=self.sdk_version,
            scm_version=self.scm_version,
        )
        url = f"{ORIGIN}{path}?{signed['query']}"
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": f"{DEFAULT_LANGUAGE}-{self.region},{DEFAULT_LANGUAGE};q=0.9",
            "Referer": referer or f"{ORIGIN}/",
            "Origin": ORIGIN,
            "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24", "Google Chrome";v="131"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"macOS"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "priority": "u=1, i",
        }
        cookie_str = self.cookie_header()
        if cookie_str:
            headers["Cookie"] = cookie_str
        if self.csrf_token:
            headers["x-secsdk-csrf-token"] = self.csrf_token
        response = self.transport.request("GET", url, headers=headers, timeout=timeout)
        self.update_cookies(response.set_cookies)
        return response

    def close(self):
        if self.transport is not None:
            self.transport.close()
            self.transport = None


def bootstrap_anonymous_session(
    transport_factory=CurlCffiSession,
    *,
    region=DEFAULT_REGION,
    user_agent=DEFAULT_USER_AGENT,
    timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS,
    stop_event=None,
):
    transport = transport_factory()
    cookies = {}
    try:
        if stop_event and stop_event.is_set():
            raise RuntimeError("TIKTOK_STOPPING")
        # Step 1: Anonymous device registration for initial ttwid (best-effort).
        with suppress(Exception):
            reg_body = json.dumps({
                "region": region,
                "aid": DEFAULT_APP_ID,
                "needFid": False,
                "service": "www.tiktok.com",
                "migrate_info": {"ticket": "", "source": "node"},
                "cbUrlProtocol": "https",
                "union": True,
            }).encode("utf-8")
            reg_resp = transport.request(
                "POST",
                f"{ORIGIN}/ttwid/union/register/",
                headers={
                    "User-Agent": user_agent,
                    "Content-Type": "application/json",
                    "Accept": "*/*",
                },
                body=reg_body,
                timeout=timeout,
            )
            for name, value in reg_resp.set_cookies:
                cookies[name] = value

        # Step 2: Load public page for app-context (wid/region/csrfToken) and ttwid.
        app_context = None
        for path in ("/explore", "/", "/foryou"):
            if stop_event and stop_event.is_set():
                raise RuntimeError("TIKTOK_STOPPING")
            headers = {
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": f"{DEFAULT_LANGUAGE}-{region},{DEFAULT_LANGUAGE};q=0.9",
                "Referer": f"{ORIGIN}/",
            }
            if cookies:
                headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items() if v)
            try:
                resp = transport.request("GET", f"{ORIGIN}{path}", headers=headers, timeout=timeout)
            except Exception:
                continue
            if resp.status >= 400:
                continue
            for name, value in resp.set_cookies:
                cookies[name] = value
            html = resp.body().decode("utf-8", errors="replace")
            parsed_ctx = parse_app_context(html)
            if parsed_ctx and parsed_ctx.get("wid"):
                app_context = parsed_ctx
                break

        if not cookies.get("ttwid"):
            raise RuntimeError("TIKTOK_ANON_SESSION_BOOTSTRAP_FAILED")

        resolved_region = (app_context or {}).get("region") or region
        web_id = (app_context or {}).get("wid") or _generate_web_id()

        # Step 3: Bootstrap msToken from public recommendation endpoint.
        if stop_event and stop_event.is_set():
            raise RuntimeError("TIKTOK_STOPPING")
        boot_query = urlencode({
            "aid": str(DEFAULT_APP_ID),
            "count": "10",
            "app_name": DEFAULT_APP_NAME,
            "device_platform": DEFAULT_DEVICE_PLATFORM,
            "device_id": web_id,
            "region": resolved_region,
            "priority_region": resolved_region,
        })
        boot_headers = {
            "User-Agent": user_agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": f"{DEFAULT_LANGUAGE}-{resolved_region},{DEFAULT_LANGUAGE};q=0.9",
            "Referer": f"{ORIGIN}/",
            "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items() if v),
        }
        with suppress(Exception):
            boot_resp = transport.request(
                "GET",
                f"{ORIGIN}/api/recommend/item_list/?{boot_query}",
                headers=boot_headers,
                timeout=timeout,
            )
            if boot_resp.status < 400:
                for name, value in boot_resp.set_cookies:
                    cookies[name] = value

        return AnonymousSession(
            transport,
            cookies=cookies,
            web_id=web_id,
            region=resolved_region,
            user_agent=user_agent,
            csrf_token=(app_context or {}).get("csrfToken") or cookies.get("tt_csrf_token"),
            identity_from_page=bool((app_context or {}).get("wid")),
        )
    except Exception:
        transport.close()
        raise


class AnonymousRelationshipClient:
    """Collect public TikTok followers/following via anonymous signed requests and cursor resume."""

    def __init__(
        self,
        *,
        transport_factory=CurlCffiSession,
        page_size=None,
        page_delay=None,
        rotate_delay=None,
        max_pages=None,
        max_rotations=None,
        timeout=None,
        request_timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS,
        region=None,
        stop_event=None,
        sleep_fn=None,
        clock_fn=time.monotonic,
        jitter_fn=None,
    ):
        self.transport_factory = transport_factory
        self.page_size = _clamp_int(
            os.getenv("TIKTOK_RELATIONSHIP_PAGE_SIZE") if page_size is None else page_size,
            DEFAULT_PAGE_SIZE,
            1,
            MAX_PAGE_SIZE,
        )
        self.page_delay = _clamp_float(
            os.getenv("TIKTOK_RELATIONSHIP_PAGE_DELAY_SECONDS") if page_delay is None else page_delay,
            DEFAULT_PAGE_DELAY_SECONDS,
            0.0 if page_delay is not None else 0.5,
            30.0,
        )
        self.rotate_delay = _clamp_float(
            os.getenv("TIKTOK_RELATIONSHIP_ROTATE_DELAY_SECONDS") if rotate_delay is None else rotate_delay,
            DEFAULT_ROTATE_DELAY_SECONDS,
            0.0,
            30.0,
        )
        self.max_pages = _clamp_int(
            os.getenv("TIKTOK_RELATIONSHIP_MAX_PAGES") if max_pages is None else max_pages,
            DEFAULT_MAX_PAGES,
            1,
            1000,
        )
        self.max_rotations = _clamp_int(
            os.getenv("TIKTOK_RELATIONSHIP_MAX_SESSION_ROTATIONS") if max_rotations is None else max_rotations,
            DEFAULT_MAX_SESSION_ROTATIONS,
            0,
            100,
        )
        self.timeout = _clamp_float(
            os.getenv("TIKTOK_RELATIONSHIP_SCAN_TIMEOUT_SECONDS") if timeout is None else timeout,
            DEFAULT_SCAN_TIMEOUT_SECONDS,
            1.0 if timeout is not None else 60.0,
            7200.0,
        )
        self.request_timeout = max(5.0, float(request_timeout))
        self.region = (
            (os.getenv("TIKTOK_RELATIONSHIP_REGION") or DEFAULT_REGION).strip().upper()
            if region is None
            else str(region).strip().upper()
        ) or DEFAULT_REGION
        self.stop_event = stop_event
        self._sleep_fn = sleep_fn
        self._clock = clock_fn
        self._jitter_fn = jitter_fn if jitter_fn is not None else (lambda: random.uniform(0.0, 0.5))

    def _check_stop(self):
        if self.stop_event and self.stop_event.is_set():
            raise RuntimeError("TIKTOK_STOPPING")

    def _sleep(self, seconds):
        if seconds <= 0:
            return
        if self._sleep_fn is not None:
            self._sleep_fn(seconds)
            self._check_stop()
            return
        if self.stop_event is not None:
            if self.stop_event.wait(seconds):
                raise RuntimeError("TIKTOK_STOPPING")
            return
        time.sleep(seconds)

    def _new_session(self):
        return bootstrap_anonymous_session(
            self.transport_factory,
            region=self.region,
            timeout=self.request_timeout,
            stop_event=self.stop_event,
        )

    def _fetch_user_detail(self, session, username):
        """Fetch target userInfo with at most one fresh-session retry on empty/soft-block."""
        rotations = 0
        current = session
        try:
            for attempt in range(2):
                self._check_stop()
                response = current.signed_get(
                    "/api/user/detail/",
                    {"secUid": "", "uniqueId": username, "from_page": "user"},
                    referer=f"{ORIGIN}/@{username}",
                    keep_empty=("secUid", "uniqueId"),
                    timeout=self.request_timeout,
                )
                if response.status == 429:
                    error = RuntimeError("TIKTOK_RATE_LIMITED")
                    retry_raw = response.headers.get("retry-after")
                    try:
                        error.retry_after = max(1, min(604800, int(float(retry_raw or 60))))
                    except (TypeError, ValueError):
                        error.retry_after = 60
                    raise error
                raw = response.body()
                if response.status in (200, 403, 503) and is_waf_challenge(raw, response.headers):
                    raise RuntimeError("TIKTOK_WAF_CHALLENGE")
                if response.status != 200:
                    raise RuntimeError(f"TIKTOK_USER_DETAIL_HTTP_{response.status}")
                soft_blocked = not raw.strip()
                data = None
                if not soft_blocked:
                    try:
                        data = json.loads(raw)
                    except ValueError as error:
                        raise RuntimeError("TIKTOK_USER_DETAIL_INVALID") from error
                    if not isinstance(data, dict):
                        raise RuntimeError("TIKTOK_USER_DETAIL_INVALID")
                    user_info = data.get("userInfo")
                    if isinstance(user_info, dict) and isinstance(user_info.get("user"), dict) and not user_info["user"]:
                        soft_blocked = True
                    elif is_envelope_only(data):
                        soft_blocked = True
                if soft_blocked:
                    if attempt == 0 and self.max_rotations > 0:
                        current.close()
                        current = None
                        self._sleep(self.rotate_delay)
                        current = self._new_session()
                        rotations += 1
                        continue
                    raise RuntimeError("TIKTOK_EMPTY_RESPONSE")
                status_val = data.get("statusCode")
                if status_val is None:
                    status_val = data.get("status_code")
                if str(status_val) != "0":
                    raise RuntimeError("TIKTOK_USER_DETAIL_REJECTED")
                user_info = data.get("userInfo")
                if not isinstance(user_info, dict) or not isinstance(user_info.get("user"), dict):
                    raise RuntimeError("TIKTOK_USER_DETAIL_INVALID")
                profile = user_info["user"]
                if str(profile.get("uniqueId", "")).lower() != username:
                    raise RuntimeError("TIKTOK_RELATIONSHIP_TARGET_CHANGED")
                sec_uid = profile.get("secUid")
                if not isinstance(sec_uid, str) or not sec_uid:
                    raise RuntimeError("TIKTOK_SECUID_MISSING")
                try:
                    identifier(profile.get("id"))
                except ProviderError as error:
                    raise RuntimeError(str(error)) from error
                return current, profile, user_info, rotations
            raise RuntimeError("TIKTOK_EMPTY_RESPONSE")
        except Exception:
            if current is not None and current is not session:
                current.close()
            raise

    def __call__(self, username, kind):
        return self.fetch(username, kind)

    def fetch(self, username, kind):
        if (
            not isinstance(username, str)
            or not USERNAME_RE.fullmatch(username)
            or username.endswith(".")
            or kind not in KINDS
        ):
            raise ValueError("TIKTOK_RELATIONSHIP_INVALID_REQUEST")
        started = self._clock()
        deadline = started + self.timeout
        session = self._new_session()
        sessions_used = 1
        session_rotations = 0
        empty_recoveries = 0
        try:
            session, profile, user_info, detail_rotations = self._fetch_user_detail(session, username)
            sessions_used += detail_rotations
            session_rotations += detail_rotations
            counts = official_counts(user_info) or {}
            expected = counts.get(kind)
            if expected is None:
                raise ValueError("TIKTOK_RELATIONSHIP_COUNT_UNKNOWN")
            target = account_id(profile.get("id"))
            sec_uid = profile["secUid"]

            scan = RelationshipScan(kind)
            min_cursor = "0"
            max_cursor = "0"
            consecutive_empty = 0
            pending_recovery = False
            pages_collected = 0
            reason = None

            while pages_collected < self.max_pages:
                self._check_stop()
                if self._clock() >= deadline:
                    reason = "time_budget"
                    break
                if pages_collected > 0 and not pending_recovery:
                    delay = self.page_delay + max(0.0, float(self._jitter_fn()))
                    remaining = deadline - self._clock()
                    if remaining <= 0:
                        reason = "time_budget"
                        break
                    self._sleep(min(delay, remaining))

                req_query = {"minCursor": [min_cursor], "maxCursor": [max_cursor]}
                try:
                    response = session.signed_get(
                        "/api/user/list/",
                        {
                            "secUid": sec_uid,
                            "count": str(self.page_size),
                            "minCursor": min_cursor,
                            "maxCursor": max_cursor,
                            "scene": RELATIONSHIP_SCENES[kind],
                        },
                        referer=f"{ORIGIN}/@{username}",
                        timeout=self.request_timeout,
                    )
                except RuntimeError as error:
                    if str(error) in ("TIKTOK_STOPPING", "TIKTOK_READ_GUARD_REJECTED"):
                        raise
                    reason = "network_error"
                    break
                except TimeoutError:
                    reason = "timeout"
                    break
                except Exception as error:
                    name = type(error).__name__.lower()
                    reason = "timeout" if "timeout" in name else "network_error"
                    break

                # Real upstream HTTP 429: stop immediately without session rotation.
                if response.status == 429:
                    reason = scan.add_response(req_query, response)
                    break

                raw = response.body()
                if response.status in (200, 403, 503) and is_waf_challenge(raw, response.headers):
                    scan.http_status = response.status
                    scan.response_bytes = len(raw)
                    reason = "waf_challenge"
                    break

                is_empty_or_soft_block = False
                if response.status == 200 and not raw.strip():
                    is_empty_or_soft_block = True
                elif response.status == 200:
                    with suppress(ValueError):
                        parsed_body = json.loads(raw)
                        if is_envelope_only(parsed_body):
                            status_val = parsed_body.get("statusCode")
                            if status_val is None:
                                status_val = parsed_body.get("status_code")
                            if status_val in (0, "0", None):
                                is_empty_or_soft_block = True

                if is_empty_or_soft_block:
                    consecutive_empty += 1
                    if (
                        consecutive_empty == 1
                        and session_rotations < self.max_rotations
                        and self._clock() < deadline
                    ):
                        session.close()
                        session = None
                        remaining = deadline - self._clock()
                        if remaining > 0 and self.rotate_delay > 0:
                            self._sleep(min(self.rotate_delay, remaining))
                        self._check_stop()
                        try:
                            session = self._new_session()
                        except RuntimeError as error:
                            if str(error) == "TIKTOK_STOPPING":
                                raise
                            reason = "session_bootstrap_failed"
                            break
                        except Exception:
                            reason = "session_bootstrap_failed"
                            break
                        session_rotations += 1
                        sessions_used += 1
                        pending_recovery = True
                        continue
                    reason = scan.add_response(req_query, response)
                    if reason != "empty_response":
                        reason = "empty_response"
                    break

                page_reason = scan.add_response(req_query, response)
                if page_reason == "duplicate_request":
                    reason = "duplicate_request"
                    break
                if page_reason is not None:
                    if page_reason == "end_of_list" and pending_recovery:
                        empty_recoveries += 1
                    reason = page_reason
                    break
                pages_collected += 1
                consecutive_empty = 0
                if pending_recovery:
                    empty_recoveries += 1
                    pending_recovery = False
                next_min, next_max = scan.previous_cursors
                if next_min != "0":
                    min_cursor, max_cursor = next_min, "0"
                else:
                    min_cursor, max_cursor = "0", next_max
            else:
                reason = "page_budget"

            result = scan.result(target, expected, reason)
            if kind == "followers" and counts.get("extra", {}).get("approximateFollowers"):
                result["diagnostics"]["expectedApproximate"] = True
            result["diagnostics"].update(
                mode="anonymous",
                pageSize=self.page_size,
                sessionsUsed=sessions_used,
                sessionRotations=session_rotations,
                emptyRecoveries=empty_recoveries,
                durationMs=max(0, int((self._clock() - started) * 1000)),
            )
            return result
        finally:
            if session is not None:
                session.close()
