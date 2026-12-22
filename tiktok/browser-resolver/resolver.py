#!/usr/bin/env python3

import json
import os
import signal
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import (
    sync_playwright,
    TimeoutError as PlaywrightTimeoutError,
)


COOKIE_FILE = Path(
    os.environ.get(
        "TIKTOK_COOKIE_FILE",
        "/app/cookies.json",
    )
)

PROFILE_DIR = os.environ.get(
    "BROWSER_PROFILE_DIR",
    "/data/profile",
)

BIND = os.environ.get(
    "RESOLVER_BIND",
    "127.0.0.1",
)

PORT = int(
    os.environ.get(
        "RESOLVER_PORT",
        "8787",
    )
)

HEALTH_FILE = os.environ.get(
    "RESOLVER_HEALTH_FILE",
    "",
).strip()

HEALTH_INTERVAL_SECONDS = max(
    5,
    int(
        os.environ.get(
            "RESOLVER_HEALTH_INTERVAL_SECONDS",
            "30",
        )
    ),
)

RESOLVE_LOCK = threading.Lock()
RESOLVE_TIMEOUT_SECONDS = 180
_resolve_started = None


@contextmanager
def resolve_slot():
    global _resolve_started
    with RESOLVE_LOCK:
        _resolve_started = time.monotonic()
        try:
            yield
        finally:
            _resolve_started = None


def resolver_health():
    started = _resolve_started
    stuck = started is not None and time.monotonic() - started >= RESOLVE_TIMEOUT_SECONDS
    return {
        "at": int(time.time() * 1000),
        "phase": "stuck" if stuck else "running",
        "ok": not stuck,
        "service": "tiktok-browser-resolver",
    }


def write_health_atomic(health_file, payload):
    if not health_file:
        return False
    target = Path(health_file)
    tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
        return True
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def start_heartbeat(health_file, stop_event, interval=HEALTH_INTERVAL_SECONDS):
    if not health_file:
        return None

    def beat():
        while not stop_event.is_set():
            if not write_health_atomic(health_file, resolver_health()):
                print("[resolver] heartbeat write failed, will retry", flush=True)
            stop_event.wait(interval)

    thread = threading.Thread(target=beat, name="resolver-heartbeat", daemon=True)
    thread.start()
    return thread


def load_cookies():
    if not COOKIE_FILE.exists():
        raise RuntimeError("cookies.json not found")

    raw = json.loads(
        COOKIE_FILE.read_text()
    )

    cookies = []

    for name, value in raw.items():
        if isinstance(value, dict):
            value = value.get("value")

        if value is None:
            continue

        value = str(value)

        if not value:
            continue

        cookies.append({
            "name": str(name),
            "value": value,
            "domain": ".tiktok.com",
            "path": "/",
            "secure": True,
        })

    return cookies


def add_candidate(
    candidates,
    seen,
    url,
    quality,
):
    if not isinstance(url, str):
        return

    if not url.startswith(
        ("http://", "https://")
    ):
        return

    parsed = urlparse(url)

    if not parsed.hostname:
        return

    path = parsed.path.lower()

    if not path.endswith(
        (".flv", ".m3u8")
    ):
        return

    if url in seen:
        return

    seen.add(url)

    candidates.append({
        "url": url,
        "quality": quality,
    })


def extract_streams_from_room_enter(payload):
    candidates = []
    seen = set()

    if not isinstance(payload, dict):
        return candidates

    data = payload.get("data") or {}

    if not isinstance(data, dict):
        return candidates

    stream_url = (
        data.get("stream_url")
        or {}
    )

    if not isinstance(stream_url, dict):
        return candidates

    core = (
        stream_url
        .get("live_core_sdk_data")
        or {}
    )

    pull_data = (
        core.get("pull_data")
        or {}
    )

    raw_stream_data = (
        pull_data.get("stream_data")
    )

    stream_data = None

    if isinstance(raw_stream_data, str):
        try:
            stream_data = json.loads(
                raw_stream_data
            )
        except Exception:
            stream_data = None

    elif isinstance(
        raw_stream_data,
        dict,
    ):
        stream_data = raw_stream_data

    if isinstance(stream_data, dict):
        qualities = (
            stream_data.get("data")
            or {}
        )

        # Highest quality first.
        quality_order = (
            "origin",
            "uhd",
            "uhd_60",
            "full_hd",
            "hd",
            "hd_60",
            "sd",
            "ld",
        )

        handled = set()

        for quality in quality_order:
            entry = qualities.get(
                quality
            )

            if not isinstance(
                entry,
                dict,
            ):
                continue

            handled.add(quality)

            main = (
                entry.get("main")
                or {}
            )

            add_candidate(
                candidates,
                seen,
                main.get("flv"),
                quality,
            )

            add_candidate(
                candidates,
                seen,
                (
                    main.get("hls")
                    or main.get("m3u8")
                ),
                quality,
            )

        # Future/unknown quality names.
        for quality, entry in (
            qualities.items()
        ):
            if quality in handled:
                continue

            if not isinstance(
                entry,
                dict,
            ):
                continue

            main = (
                entry.get("main")
                or {}
            )

            add_candidate(
                candidates,
                seen,
                main.get("flv"),
                quality,
            )

            add_candidate(
                candidates,
                seen,
                (
                    main.get("hls")
                    or main.get("m3u8")
                ),
                quality,
            )

    # Legacy FLV URLs.
    flv_pull = (
        stream_url.get("flv_pull_url")
        or {}
    )

    if isinstance(flv_pull, dict):
        for quality in (
            "FULL_HD1",
            "HD1",
            "SD2",
            "SD1",
        ):
            add_candidate(
                candidates,
                seen,
                flv_pull.get(quality),
                quality,
            )

        for quality, url in (
            flv_pull.items()
        ):
            add_candidate(
                candidates,
                seen,
                url,
                quality,
            )

    add_candidate(
        candidates,
        seen,
        stream_url.get(
            "hls_pull_url"
        ),
        "hls",
    )

    return candidates


BLOCKED_RESOURCE_TYPES = frozenset({"image", "font", "media"})


def is_tiktok_stream_url(url):
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    return host.endswith(".tiktokcdn.com") and path.endswith((".flv", ".m3u8"))


def should_abort_request(resource_type, url):
    if resource_type in BLOCKED_RESOURCE_TYPES:
        return True
    try:
        path = (urlparse(url).path or "").lower()
    except Exception:
        return False
    return path.endswith((".flv", ".m3u8", ".ts", ".m4s"))


def clear_stale_singletons(profile_dir):
    profile = Path(profile_dir)
    if not profile.exists():
        return
    hostname = socket.gethostname()
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        link = profile / name
        if not link.is_symlink():
            continue
        try:
            target = os.readlink(link)
        except OSError:
            continue
        if name == "SingletonLock":
            host, sep, pid_text = target.rpartition("-")
            if sep and host == hostname and pid_text.isdigit():
                try:
                    os.kill(int(pid_text), 0)
                    continue
                except ProcessLookupError:
                    pass
                except PermissionError:
                    continue
        try:
            link.unlink()
        except FileNotFoundError:
            pass


def resolve_live(user):
    live_url = (
        f"https://www.tiktok.com/"
        f"@{user}/live"
    )

    with resolve_slot():
        clear_stale_singletons(PROFILE_DIR)
        with sync_playwright() as p:
            context = (
                p.chromium
                .launch_persistent_context(
                    PROFILE_DIR,
                    headless=True,
                    viewport={
                        "width": 1280,
                        "height": 720,
                    },
                    locale="ja-JP",
                    timezone_id="Asia/Tokyo",
                    args=[
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                    ],
                )
            )

            try:
                cookies = load_cookies()

                if cookies:
                    context.add_cookies(
                        cookies
                    )

                page = (
                    context.pages[0]
                    if context.pages
                    else context.new_page()
                )

                room_enter = []
                media_requests = []

                def record_media_url(url):
                    if is_tiktok_stream_url(url) and url not in media_requests:
                        media_requests.append(url)

                def handle_route(route):
                    request = route.request
                    url = request.url
                    record_media_url(url)
                    if should_abort_request(request.resource_type, url):
                        route.abort()
                        return
                    route.continue_()

                page.route("**/*", handle_route)

                def response_seen(response):
                    try:
                        if (
                            "/webcast/room/enter/"
                            in response.url
                            and
                            response.request.method
                            == "POST"
                        ):
                            room_enter.append(
                                response
                            )
                    except Exception:
                        pass

                def request_seen(request):
                    try:
                        record_media_url(request.url)
                    except Exception:
                        pass

                page.on(
                    "response",
                    response_seen,
                )

                page.on(
                    "request",
                    request_seen,
                )

                try:
                    page.goto(
                        live_url,
                        wait_until=(
                            "domcontentloaded"
                        ),
                        timeout=35000,
                    )
                except PlaywrightTimeoutError:
                    # TikTok can keep the page
                    # loading while LIVE networking
                    # already works.
                    pass

                deadline = (
                    time.monotonic()
                    + 30
                )

                while (
                    time.monotonic()
                    < deadline
                ):
                    if room_enter:
                        break

                    if media_requests:
                        break

                    page.wait_for_timeout(
                        500
                    )

                candidates = []
                source = None
                room_enter_status = None

                if room_enter:
                    response = (
                        room_enter[-1]
                    )

                    room_enter_status = (
                        response.status
                    )

                    try:
                        payload = (
                            response.json()
                        )

                        candidates = (
                            extract_streams_from_room_enter(
                                payload
                            )
                        )

                        if candidates:
                            source = (
                                "room_enter"
                            )
                    except Exception:
                        pass

                # If structured room/enter
                # parsing failed, let the
                # player itself request media
                # and capture that URL.
                if not candidates:
                    extra_deadline = (
                        time.monotonic()
                        + 12
                    )

                    while (
                        time.monotonic()
                        < extra_deadline
                        and
                        not media_requests
                    ):
                        page.wait_for_timeout(
                            500
                        )

                    seen = set()

                    for url in media_requests:
                        add_candidate(
                            candidates,
                            seen,
                            url,
                            "browser-selected",
                        )

                    if candidates:
                        source = (
                            "network_request"
                        )

                try:
                    user_agent = (
                        page.evaluate(
                            "navigator.userAgent"
                        )
                    )
                except Exception:
                    user_agent = ""

                return {
                    "ok": bool(candidates),
                    "user": user,
                    "source": source,
                    "room_enter_seen": (
                        bool(room_enter)
                    ),
                    "room_enter_status": (
                        room_enter_status
                    ),
                    "count": len(
                        candidates
                    ),
                    "urls": candidates,
                    "headers": {
                        "User-Agent":
                            user_agent,
                        "Referer":
                            "https://www.tiktok.com/",
                    },
                }

            finally:
                context.close()


class Handler(BaseHTTPRequestHandler):
    def log_message(
        self,
        format,
        *args,
    ):
        # Disable default HTTP log so
        # query parameters never leak.
        return

    def send_json(
        self,
        status,
        payload,
    ):
        raw = json.dumps(
            payload,
            separators=(",", ":"),
        ).encode()

        self.send_response(status)

        self.send_header(
            "Content-Type",
            "application/json",
        )

        self.send_header(
            "Content-Length",
            str(len(raw)),
        )

        self.send_header(
            "Cache-Control",
            "no-store",
        )

        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parsed = urlparse(
            self.path
        )

        if parsed.path == "/health":
            health = resolver_health()
            self.send_json(200 if health["ok"] else 503, health)
            return

        if parsed.path != "/resolve":
            self.send_json(
                404,
                {
                    "ok": False,
                    "error": "not_found",
                },
            )
            return

        query = parse_qs(
            parsed.query
        )

        user = (
            query.get("user", [""])[0]
            .strip()
            .lstrip("@")
        )

        if (
            not user
            or len(user) > 64
            or not all(
                c.isalnum()
                or c in "._"
                for c in user
            )
        ):
            self.send_json(
                400,
                {
                    "ok": False,
                    "error":
                        "invalid_username",
                },
            )
            return

        print(
            "[resolver] Resolving live stream...",
            flush=True,
        )

        try:
            result = resolve_live(
                user
            )

            if not result["ok"]:
                print(
                    f"[resolver] no stream URL found; "
                    f"room_enter_seen="
                    f"{result['room_enter_seen']}, "
                    f"room_enter_status="
                    f"{result['room_enter_status']}",
                    flush=True,
                )

                self.send_json(
                    502,
                    result,
                )

                return

            print(
                f"[resolver] found "
                f"{result['count']} "
                f"stream candidate(s) "
                f"via "
                f"{result['source']}.",
                flush=True,
            )

            self.send_json(
                200,
                result,
            )

        except Exception as error:
            print(
                f"[resolver] resolve failed "
                f"({type(error).__name__})",
                flush=True,
            )

            self.send_json(
                502,
                {
                    "ok": False,
                    "user": user,
                    "error":
                        type(error).__name__,
                },
            )


if __name__ == "__main__":
    clear_stale_singletons(PROFILE_DIR)
    stop_event = threading.Event()
    heartbeat = start_heartbeat(HEALTH_FILE, stop_event)
    print(
        f"[resolver] Listening on "
        f"{BIND}:{PORT}",
        flush=True,
    )

    server = ThreadingHTTPServer(
        (BIND, PORT),
        Handler,
    )

    def handle_stop(_signum, _frame):
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)

    try:
        server.serve_forever()
    finally:
        stop_event.set()
        if heartbeat is not None:
            heartbeat.join()
            write_health_atomic(
                HEALTH_FILE,
                {
                    "at": int(time.time() * 1000),
                    "phase": "stopped",
                    "ok": False,
                    "service": "tiktok-browser-resolver",
                },
            )
        server.server_close()
