"""De-identified network and DOM trace for TikTok relationship dialog scans."""

from collections import Counter, deque
import hashlib
import json
import re
import time
from urllib.parse import parse_qs, urlparse


ALLOWED_DOMAINS = (
    "tiktok.com",
    "tiktokw.us",
    "tiktokv.com",
    "tiktokv.us",
    "tiktokcdn.com",
    "tiktokcdn-us.com",
    "ttwstatic.com",
    "byteoversea.com",
    "ibytedtos.com",
    "bytedance.com",
    "akamaized.net",
)
TRACKED_COOKIES = (
    "msToken",
    "ttwid",
    "s_v_web_id",
    "_waftokenid",
    "bm_s",
    "bm_lso",
    "odin_tt",
    "sessionid",
)
MAX_SUMMARY_BYTES = 4096
TEXT_CATEGORIES = (
    ("something_went_wrong", re.compile(r"something went wrong", re.IGNORECASE)),
    ("try_again_later", re.compile(r"try again(?: later)?", re.IGNORECASE)),
    ("load_failed", re.compile(r"(?:couldn'?t|unable to|failed to) load", re.IGNORECASE)),
    ("no_users", re.compile(r"no (?:followers|following|users)(?: yet)?", re.IGNORECASE)),
    ("refresh", re.compile(r"\b(?:refresh|reload|retry)\b", re.IGNORECASE)),
)
_SCRUB_TOKEN = re.compile(r"[A-Za-z0-9+/_-]{24,}")
_SAFE_KEBAB = re.compile(r"[a-z0-9-]{1,40}")
_SAFE_NET_ERROR = re.compile(r"net::[A-Z_]{1,40}")
_SAFE_SERVER = re.compile(r"[A-Za-z0-9 ._/-]{1,40}")
_SAFE_QUERY_KEY = re.compile(r"[A-Za-z0-9_.-]{1,40}")


def is_relationship_trace(obj):
    return getattr(obj, "_is_relationship_trace", False) is True


def normalize_host(host):
    if not isinstance(host, str) or not host:
        return "other"
    lowered = host.strip().lower().split(":", 1)[0]
    if any(lowered == domain or lowered.endswith("." + domain) for domain in ALLOWED_DOMAINS):
        return lowered[:80]
    return "other"


def normalize_path(path):
    if not isinstance(path, str) or not path:
        return "/"
    clean = path.split("?", 1)[0].split("#", 1)[0]
    parts = [segment for segment in clean.split("/") if segment]
    normalized = []
    for segment in parts[:4]:
        if segment.startswith("@"):
            normalized.append("@{user}")
            continue
        if len(segment) > 40 or re.fullmatch(r"[A-Za-z0-9_-]{24,}", segment):
            normalized.append("{x}")
            continue
        normalized.append(re.sub(r"\d{4,}", "{n}", segment))
    result = "/" + "/".join(normalized)
    return result[:80]


def classify_content_type(header_value):
    if not isinstance(header_value, str) or not header_value.strip():
        return "none"
    mime = header_value.split(";", 1)[0].strip().lower()
    if not mime:
        return "none"
    if mime == "application/json" or mime.endswith("+json"):
        return "json"
    if mime == "text/html":
        return "html"
    if mime == "text/plain":
        return "text"
    return "other"


def classify_dialog_text(text):
    if not isinstance(text, str) or not text.strip():
        return []
    found = []
    for label, pattern in TEXT_CATEGORIES:
        if pattern.search(text):
            found.append(label)
    return found


def _safe_headers_dict(obj):
    raw = getattr(obj, "headers", None)
    if isinstance(raw, dict):
        return {str(k).lower(): str(v) for k, v in raw.items()}
    return {}


def _scrub_string(value, *, allow_header_name=False, allow_net_error=False):
    if "?" in value or "=" in value or "secUid" in value:
        return "{x}"
    if allow_header_name and _SAFE_KEBAB.fullmatch(value):
        return value
    if allow_net_error and _SAFE_NET_ERROR.fullmatch(value):
        return value
    if _SCRUB_TOKEN.search(value):
        return "{x}"
    return value


def _scrub_value(obj, field=None):
    if isinstance(obj, str):
        return _scrub_string(
            obj,
            allow_header_name=field in ("respHeaders", "reqXHeaders"),
            allow_net_error=field == "errorText",
        )
    if isinstance(obj, list):
        return [_scrub_value(item, field=field) for item in obj]
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            key_str = _scrub_string(str(k))
            cleaned[key_str] = _scrub_value(v, field=k)
        return cleaned
    return obj


class RelationshipTrace:
    _is_relationship_trace = True

    def __init__(self, *, fresh_browser: bool, browser_age_s: int, scan_index: int):
        self.started = time.monotonic()
        self.fresh_browser = bool(fresh_browser)
        self.browser_age_s = max(0, int(browser_age_s))
        self.scan_index = max(0, int(scan_index))
        self._blocked = Counter()
        self._blocked_other_keys = 0
        self._allowed = Counter()
        self._user_list_head = []
        self._user_list_tail = deque(maxlen=6)
        self._user_list_total = 0
        self._last_matched_entry = None
        self._failed = []
        self._cookies = {}
        self._ms_token_hashes = {}
        self._marks = {}
        self.dom = None

    def _elapsed_ms(self):
        return max(0, int((time.monotonic() - self.started) * 1000))

    def mark(self, name):
        if isinstance(name, str) and name:
            self._marks[name[:32]] = self._elapsed_ms()

    def blocked(self, request, reason):
        method = str(getattr(request, "method", "GET") or "GET").upper()[:10]
        if not method.isalpha():
            method = "OTHER"
        parsed = urlparse(str(getattr(request, "url", "") or ""))
        host = normalize_host(parsed.hostname or "")
        path = normalize_path(parsed.path or "/")
        safe_reason = str(reason or "other")[:24]
        key = f"{safe_reason} {method} {host} {path}"
        if key not in self._blocked and len(self._blocked) >= 30:
            self._blocked_other_keys += 1
            return
        self._blocked[key] += 1

    def allowed(self, request):
        method = str(getattr(request, "method", "GET") or "GET").upper()[:10]
        if not method.isalpha():
            method = "OTHER"
        parsed = urlparse(str(getattr(request, "url", "") or ""))
        host = normalize_host(parsed.hostname or "")
        key = f"{method} {host}"
        if key not in self._allowed and len(self._allowed) >= 20:
            return
        self._allowed[key] += 1

    def user_list(self, response, matched):
        parsed = urlparse(str(getattr(response, "url", "") or ""))
        query = parse_qs(parsed.query, keep_blank_values=True)
        resp_headers = _safe_headers_dict(response)
        req_headers = _safe_headers_dict(getattr(response, "request", None))

        scene_vals = query.get("scene")
        scene = scene_vals[0] if scene_vals and re.fullmatch(r"\d{1,4}", scene_vals[0]) else None

        cl_raw = resp_headers.get("content-length")
        content_length = int(cl_raw) if isinstance(cl_raw, str) and re.fullmatch(r"\d{1,12}", cl_raw.strip()) else None

        server_raw = resp_headers.get("server", "").strip()
        server = server_raw if _SAFE_SERVER.fullmatch(server_raw) else None

        resp_names = sorted(
            name for name in resp_headers if _SAFE_KEBAB.fullmatch(name)
        )[:30]
        query_keys = sorted(
            key for key in query if _SAFE_QUERY_KEY.fullmatch(key)
        )[:40]
        req_x_headers = sorted(
            name for name in req_headers if name.startswith("x-") and _SAFE_KEBAB.fullmatch(name)
        )[:15]
        verify_signal = any(
            "bdturing" in name or "verify" in name
            for name in (*resp_headers.keys(), *req_headers.keys())
        )

        status_raw = getattr(response, "status", None)
        status = int(status_raw) if isinstance(status_raw, int) else None

        entry = {
            "t": self._elapsed_ms(),
            "matched": bool(matched),
            "status": status,
            "scene": scene,
            "contentLength": content_length,
            "contentType": classify_content_type(resp_headers.get("content-type")),
            "server": server,
            "respHeaders": resp_names,
            "queryKeys": query_keys,
            "reqXHeaders": req_x_headers,
            "verifySignal": verify_signal,
        }
        self._user_list_total += 1
        if len(self._user_list_head) < 6:
            self._user_list_head.append(entry)
        else:
            self._user_list_tail.append(entry)
        if matched:
            self._last_matched_entry = entry

    def set_bytes(self, n):
        if self._last_matched_entry is not None and isinstance(n, int) and n >= 0:
            self._last_matched_entry["bytes"] = n

    def failed(self, request):
        if len(self._failed) >= 6:
            return
        parsed = urlparse(str(getattr(request, "url", "") or ""))
        if parsed.path != "/api/user/list/":
            return
        raw = getattr(request, "failure", None)
        if callable(raw):
            raw = raw()
        if isinstance(raw, dict):
            raw = raw.get("errorText")
        error_text = raw if isinstance(raw, str) and _SAFE_NET_ERROR.fullmatch(raw) else "other"
        self._failed.append({"t": self._elapsed_ms(), "errorText": error_text})

    def cookies(self, cookie_list, phase):
        if phase not in ("start", "end") or not isinstance(cookie_list, list):
            return
        now = time.time()
        by_name = {}
        ms_values = []
        for cookie in cookie_list:
            if not isinstance(cookie, dict):
                continue
            name = cookie.get("name")
            if name not in TRACKED_COOKIES:
                continue
            if name == "msToken" and cookie.get("value"):
                ms_values.append((str(cookie.get("domain", "")), str(cookie.get("value"))))
            existing = by_name.get(name)
            expires = cookie.get("expires")
            exp_num = float(expires) if isinstance(expires, (int, float)) else -1.0
            if existing is None or exp_num > existing[0]:
                by_name[name] = (exp_num, cookie)

        phase_map = {}
        for name in TRACKED_COOKIES:
            item = by_name.get(name)
            if item is None:
                phase_map[name] = {"present": False}
                continue
            exp_num, _ = item
            if name == "sessionid":
                phase_map[name] = {"present": True}
            else:
                ttl = int(exp_num - now) if exp_num > 0 else None
                phase_map[name] = {"present": True, "ttlS": ttl}
        self._cookies[phase] = phase_map

        digest_input = "|".join(f"{dom}:{val}" for dom, val in sorted(ms_values))
        self._ms_token_hashes[phase] = (
            hashlib.sha256(digest_input.encode("utf-8")).hexdigest() if ms_values else ""
        )

    def _user_list_entries(self):
        return list(self._user_list_head) + list(self._user_list_tail)

    def summary(self):
        cookies_out = dict(self._cookies)
        if "start" in self._ms_token_hashes and "end" in self._ms_token_hashes:
            cookies_out["msTokenChanged"] = (
                self._ms_token_hashes["start"] != self._ms_token_hashes["end"]
            )

        data = {
            "freshBrowser": self.fresh_browser,
            "browserAgeS": self.browser_age_s,
            "scanIndex": self.scan_index,
            "marks": dict(self._marks),
            "allowed": dict(self._allowed.most_common()),
            "blocked": dict(self._blocked.most_common()),
            "userList": self._user_list_entries(),
            "cookies": cookies_out,
        }
        if self._blocked_other_keys:
            data["blockedOtherKeys"] = self._blocked_other_keys
        if self._user_list_total > 12:
            data["userListDropped"] = self._user_list_total - 12
        if self._failed:
            data["failed"] = list(self._failed)
        if self.dom is not None:
            data["dom"] = dict(self.dom)

        data = _scrub_value(data)

        def encoded_len(payload):
            return len(json.dumps(payload).encode("utf-8"))

        if encoded_len(data) <= MAX_SUMMARY_BYTES:
            return data

        # Trim in priority order: allowed -> blocked -> userList middle.
        for field in ("allowed", "blocked"):
            mapping = data.get(field)
            while isinstance(mapping, dict) and mapping and encoded_len(data) > MAX_SUMMARY_BYTES:
                last_key = next(reversed(mapping))
                del mapping[last_key]

        ul = data.get("userList")
        while isinstance(ul, list) and len(ul) > 2 and encoded_len(data) > MAX_SUMMARY_BYTES:
            ul.pop(len(ul) // 2)

        while isinstance(ul, list) and ul and encoded_len(data) > MAX_SUMMARY_BYTES:
            ul.pop()

        if encoded_len(data) > MAX_SUMMARY_BYTES:
            for key in ("failed", "cookies", "dom"):
                if key in data and encoded_len(data) > MAX_SUMMARY_BYTES:
                    del data[key]

        return data
