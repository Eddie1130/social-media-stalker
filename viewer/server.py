"""Authenticated, read-only HTTP origin for the Archive Viewer."""

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
from threading import Event, Thread
from urllib.parse import parse_qs, unquote, urlsplit

from export_service.server import byte_range
from export_service.snapshot import safe_open

from .access import access_from_environment, control_gate_from_environment
from .catalog_index import CatalogIndex, POST_HASH, first_value, validate_platform

WEB_ROOT = Path(__file__).parent / "web"
DISABLED_CHECK_INTERVAL = 30
INITIAL_RETRY_INTERVAL = 15
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
        "img-src 'self' data:; media-src 'self'; connect-src 'self'; "
        "frame-src https://www.instagram.com https://platform.twitter.com https://www.tiktok.com; "
        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
ASSET_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
               ".svg": "image/svg+xml", ".png": "image/png", ".woff2": "font/woff2"}
ASSET_PATH = re.compile(r"(?:/[A-Za-z0-9_-]+)*/[A-Za-z0-9_-]+\.[A-Za-z0-9]+")
ERROR_CODE = re.compile(r"INVALID_[A-Z0-9_]+")
DISABLED_HTML = (
    "<!doctype html><html lang=\"zh-Hant\"><head><meta charset=\"utf-8\">"
    "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
    "<title>Archive Viewer 已關閉</title></head><body><main>"
    "<h1>Archive Viewer 目前已關閉</h1>"
    "<p>請由管理員於 Telegram Bot 輸入 <code>/viewer</code> 開啟後再重新整理。</p>"
    "</main></body></html>"
).encode("utf-8")


def _etag_matches(header_value, etag):
    if not header_value:
        return False
    target = etag.removeprefix("W/")
    for candidate in header_value.split(","):
        token = candidate.strip()
        if token == "*" or token.removeprefix("W/") == target:
            return True
    return False


class ViewerHandler(BaseHTTPRequestHandler):
    server_version = "ArchiveViewer"
    sys_version = ""

    def log_message(self, fmt, *args):
        # Paths may include account names and searches. Do not record them.
        pass

    def end_headers(self):
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        super().end_headers()

    def do_GET(self):
        self._handle(head=False)

    def do_HEAD(self):
        self._handle(head=True)

    def _handle(self, head):
        try:
            self._dispatch(head)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def _dispatch(self, head):
        try:
            if not self.path.startswith("/") or self.path.startswith("//") or len(self.path) > 8192:
                raise ValueError
            parsed = urlsplit(self.path)
            path = unquote(parsed.path, errors="strict")
        except ValueError:
            self._error(400, "INVALID_REQUEST", head)
            return

        if path == "/health":
            health = self.server.health()
            self._json(200 if health["ready"] else 503, health, head)
            return

        hosts = self.headers.get_all("Host", [])
        tokens = self.headers.get_all("Cf-Access-Jwt-Assertion", [])
        if len(hosts) != 1 or len(tokens) > 1:
            self._error(403, "ACCESS_DENIED", head)
            return
        denied = self.server.access.authorize(hosts[0], tokens[0] if tokens else None)
        if denied is not None:
            self._error(denied, "ACCESS_REQUIRED" if denied == 401 else "ACCESS_DENIED", head)
            return

        if not self.server.is_viewer_enabled():
            self._serve_disabled(path, head)
            return

        if "\\" in path or "\0" in path or any(part in {".", ".."} for part in path.split("/")):
            self._error(404, "NOT_FOUND", head)
            return
        if path == "/api" or path.startswith("/api/"):
            self._serve_api(path, parsed.query, head)
        elif path.startswith("/media/"):
            self._serve_media(path.removeprefix("/media/"), head)
        elif path == "/media":
            self._error(404, "NOT_FOUND", head)
        else:
            self._serve_page(path, head)

    def _serve_api(self, path, raw_query, head):
        try:
            query = parse_qs(raw_query, keep_blank_values=True, max_num_fields=32, errors="strict")
            if path == "/api/status" and self.server.status is not None:
                platform = validate_platform(first_value(query, "platform"))
                self._json(200, self.server.status.collect(platform or None), head)
                return
            if self.server.relationships is not None:
                result = self.server.relationships.dispatch(path, query)
                if result is not None:
                    self._respond(*result, head=head)
                    return

            is_detail = path.startswith("/api/posts/")
            if path not in {"/api/accounts", "/api/posts"} and not is_detail:
                self._error(404, "NOT_FOUND", head)
                return
            catalog = self.server.index.current
            if catalog is None:
                self._error(503, "INDEX_NOT_READY", head)
            elif path == "/api/accounts":
                platform = validate_platform(first_value(query, "platform"))
                self._json(200, catalog.account_results(platform), head)
            elif path == "/api/posts":
                self._json(200, catalog.search(query), head)
            else:
                found = catalog.by_id.get(path.removeprefix("/api/posts/"))
                if found is None:
                    self._error(404, "POST_NOT_FOUND", head)
                else:
                    self._json(200, found, head)
        except ValueError as error:
            code = str(error)
            self._error(400, code if ERROR_CODE.fullmatch(code) else "INVALID_REQUEST", head)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            raise
        except Exception:
            print("VIEWER_API_REQUEST_FAILED", flush=True)
            self._error(503, "API_UNAVAILABLE", head)

    def _serve_media(self, token, head):
        catalog = self.server.index.current
        if not POST_HASH.fullmatch(token) or catalog is None:
            self._error(404, "MEDIA_NOT_FOUND", head)
            return
        item = catalog.media.get(token)
        if item is None:
            self._error(404, "MEDIA_NOT_FOUND", head)
            return
        try:
            stream = safe_open(self.server.index.root, item["path"])
        except (OSError, ValueError):
            self._error(404, "MEDIA_NOT_FOUND", head)
            return
        with stream:
            info = os.fstat(stream.fileno())
            if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != (
                item["dev"], item["ino"], item["size"], item["mtime"]
            ):
                self._error(404, "MEDIA_NOT_FOUND", head)
                return
            ranges = self.headers.get_all("Range", [])
            try:
                if len(ranges) > 1 or (ranges and len(ranges[0]) > 64):
                    raise ValueError
                start, end, partial_content = byte_range(ranges[0] if ranges else None, info.st_size)
            except ValueError:
                self._respond(416, {"Content-Range": f"bytes */{info.st_size}", "Accept-Ranges": "bytes"}, b"", head)
                return
            size = end - start + 1
            headers = {
                "Content-Type": mimetypes.guess_type(item["path"])[0] or "application/octet-stream",
                "Content-Length": str(size), "Accept-Ranges": "bytes", "Cache-Control": "private, max-age=3600",
            }
            if partial_content:
                headers["Content-Range"] = f"bytes {start}-{end}/{info.st_size}"
            self._headers(206 if partial_content else 200, headers)
            if not head:
                stream.seek(start)
                while size and (chunk := stream.read(min(size, 256 * 1024))):
                    self.wfile.write(chunk)
                    size -= len(chunk)
                if size:
                    self.close_connection = True

    def _serve_disabled(self, path, head):
        first_segment = path.split("/")[1] if "/" in path else ""
        is_non_page = (
            path == "/api"
            or path.startswith("/api/")
            or path == "/media"
            or path.startswith("/media/")
            or first_segment in {"lib", "styles", "components", "pages", "assets"}
            or (path.count("/") == 1 and path != "/index.html" and "." in path)
        )
        if is_non_page:
            self._error(503, "VIEWER_DISABLED", head)
            return
        self._respond(503, {"Content-Type": "text/html; charset=utf-8"}, DISABLED_HTML, head)

    def _serve_page(self, path, head):
        static_directory = path.split("/")[1] in {"lib", "styles", "components", "pages", "assets"}
        if static_directory or (path.count("/") == 1 and path != "/index.html" and "." in path
                                and ASSET_PATH.fullmatch(path)):
            content_type = ASSET_TYPES.get(Path(path).suffix)
            if not content_type or not ASSET_PATH.fullmatch(path):
                self._error(404, "NOT_FOUND", head)
                return
            relative = path.removeprefix("/")
        else:
            relative = "index.html"
            content_type = "text/html; charset=utf-8"
        try:
            with safe_open(self.server.web_root, relative) as stream:
                info = os.fstat(stream.fileno())
                etag = f'W/"{info.st_mtime_ns:x}-{info.st_size:x}"'
                if _etag_matches(self.headers.get("If-None-Match"), etag):
                    self._headers(304, {"Cache-Control": "private, no-cache", "ETag": etag})
                    return
                body = stream.read()
        except (OSError, ValueError):
            self._error(404, "NOT_FOUND", head)
            return
        self._respond(200, {"Content-Type": content_type, "Cache-Control": "private, no-cache", "ETag": etag}, body, head)

    def _headers(self, status, headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()

    def _respond(self, status, headers, body, head):
        self._headers(status, {"Cache-Control": "no-store", **headers, "Content-Length": str(len(body))})
        if not head:
            self.wfile.write(body)

    def _json(self, status, value, head):
        body = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        self._respond(status, {"Content-Type": "application/json; charset=utf-8"}, body, head)

    def _error(self, status, code, head):
        self._json(status, {"error": code}, head)


class ViewerServer(ThreadingHTTPServer):
    request_queue_size = 32
    max_workers = 16

    def __init__(self, address, access, index, web_root, interval, status=None, relationships=None, control_gate=None):
        self.access, self.index, self.web_root = access, index, web_root
        self.status, self.relationships = status, relationships
        self.control_gate = control_gate
        self.interval = interval
        self._stop_index = Event()
        self._index_worker = None
        self._executor = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="viewer-http")
        super().__init__(address, ViewerHandler)

    def process_request(self, request, client_address):
        try:
            self._executor.submit(self.process_request_thread, request, client_address)
        except RuntimeError:
            self.shutdown_request(request)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(30)
        return connection, address

    def handle_error(self, request, client_address):
        print("VIEWER_HTTP_REQUEST_FAILED", flush=True)

    def is_viewer_enabled(self):
        return True if self.control_gate is None else self.control_gate.is_enabled()

    def health(self):
        health = self.index.health()
        health["viewerEnabled"] = self.is_viewer_enabled()
        if self.relationships is not None:
            cache = self.relationships.health()
            health["avatarCache"] = {name: cache.get(name) for name in ("files", "bytes", "lastPruneAt")}
            if cache.get("mode") == "sqlite":
                health["avatarArchive"] = {"mode": "sqlite", "byPlatform": cache.get("byPlatform", {})}
        return health

    def start_index(self):
        if self._index_worker is None:
            self._index_worker = Thread(target=self._refresh, name="viewer-index", daemon=True)
            self._index_worker.start()

    def _refresh(self):
        while not self._stop_index.is_set():
            if self.index.current is not None and not self.is_viewer_enabled():
                self._stop_index.wait(min(self.interval, DISABLED_CHECK_INTERVAL))
                continue
            ok = self.index.refresh()
            # Retry quickly while initial startup index is not yet ready so Docker healthchecks recover promptly.
            wait_seconds = self.interval if (ok or self.index.current is not None) else min(self.interval, INITIAL_RETRY_INTERVAL)
            self._stop_index.wait(wait_seconds)

    def server_close(self):
        self._stop_index.set()
        if self._index_worker is not None and self._index_worker.is_alive():
            self._index_worker.join(timeout=5)
        super().server_close()
        self._executor.shutdown(wait=True)
        if self.relationships is not None:
            self.relationships.close()


def build_server(env=None, address=None, *, web_root=WEB_ROOT, attach_extensions=True):
    env = os.environ if env is None else env
    bind = address[0] if address else env.get("ARCHIVE_VIEWER_BIND") or "127.0.0.1"
    port = address[1] if address else int(env.get("ARCHIVE_VIEWER_PORT") or "8080")
    interval = int(env.get("ARCHIVE_VIEWER_INDEX_INTERVAL_SECONDS") or "900")
    if not 0 <= port <= 65535 or interval < 1:
        raise ValueError("VIEWER_INVALID_SERVER_CONFIG")
    access = access_from_environment(bind, env)

    def root(key, default):
        return Path(env.get("ARCHIVE_VIEWER_" + key + "_ROOT") or default).absolute()

    control_root = root("CONTROL", "/control")
    control_gate = control_gate_from_environment(control_root, env)
    index = CatalogIndex(root("DOWNLOAD", "/downloads"), root("WATCH", "/watch"))
    status = relationships = None
    if attach_extensions:
        from .relationships_api import RelationshipsAPI
        from .status_collector import StatusCollector

        relationships = RelationshipsAPI(index.root, root("CACHE", "/cache"), index.state, env=env)
        status = StatusCollector(index.state, control_root, root("WATCHDOG", "/watchdog-state"),
                                 root("EXPORT", "/exports"), index.root, index.health, relationships.health)
    try:
        return ViewerServer((bind, port), access, index, Path(web_root).absolute(), interval, status, relationships,
                            control_gate=control_gate)
    except OSError:
        if relationships is not None:
            relationships.close()
        raise


def main():
    try:
        with build_server() as server:
            server.start_index()
            address, port = server.server_address
            print(f"Archive Viewer listening on {address}:{port}", flush=True)
            server.serve_forever()
    except (ImportError, ValueError, OSError):
        raise SystemExit("VIEWER_STARTUP_FAILED") from None
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
