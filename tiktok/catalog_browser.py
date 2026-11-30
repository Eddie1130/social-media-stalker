"""Isolated Chromium transport. Never open Story playback or allow write requests."""

import uuid
import os
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse


def cookie_version(cookies):
    return hashlib.sha256(json.dumps(cookies, sort_keys=True).encode()).hexdigest()


class BrowserTransport:
    def __init__(self, name, cookies, manual=False):
        self.lease = None
        self.engine = None
        self.context = None
        try:
            self.open(name, cookies, manual)
        except Exception:
            self.close()
            raise

    def open(self, name, cookies, manual):
        from playwright.sync_api import sync_playwright

        self.engine = sync_playwright().start()
        profile = Path(os.getenv("TIKTOK_CATALOG_PROFILE", "/data/catalog-profile"))
        profile.mkdir(parents=True, exist_ok=True)
        profile.chmod(0o700)
        from catalog_profile import ProfileLease
        self.lease = ProfileLease(profile)
        self.context = self.engine.chromium.launch_persistent_context(
            str(profile),
            headless=not manual,
            service_workers="allow" if manual else "block",
            args=["--no-sandbox", "--disable-dev-shm-usage"],
            viewport={"width": 1280, "height": 800},
        )
        if not manual:
            self.context.route("**/*", self.guard)
            # A routed socket stays disconnected unless connect_to_server() is called.
            # Do not synchronously close it inside this callback: that can stall the sync driver.
            self.context.route_web_socket("**/*", lambda socket: None)
        self.restore_cookies(profile, cookies)
        if manual:
            self.page = self.context.new_page()
        else:
            self.prepare_reader_page()
        self.profile_url = (
            "https://www.tiktok.com/login"
            if manual
            else f"https://www.tiktok.com/@{name}"
        )
        try:
            self.navigation = self.page.goto(
                self.profile_url, wait_until="domcontentloaded", timeout=60000
            )
        except Exception:
            if not manual:
                raise
            self.navigation = None
        self.page.wait_for_timeout(5000)

    def restore_cookies(self, profile, cookies):
        marker = profile / ".cookie-version"
        version = cookie_version(cookies)
        unchanged = marker.exists() and marker.read_text() == version
        values = cookies
        if unchanged:
            current = self.context.cookies("https://www.tiktok.com/")
            # A manual login may belong to a newer session than the import file.
            # Never mix its authentication cookies with an older imported login.
            login_names = ("sessionid", "sessionid_ss", "sid_tt", "sid_ucp_v1", "ssid_ucp_v1")
            if any(c["name"] in login_names and c["value"] for c in current):
                return
            present = {c["name"] for c in current}
            values = {k: v for k, v in cookies.items() if k not in present}
        if values:
            self.context.add_cookies([
                {"name": k, "value": v, "domain": ".tiktok.com", "path": "/", "secure": True}
                for k, v in values.items()
            ])
        if not unchanged:
            marker.write_text(version)
            marker.chmod(0o600)

    def prepare_reader_page(self):
        self.page = None
        self.page = self.context.new_page()
        # Persistent profiles may restore tabs after a crash or manual login.
        # The reader needs exactly one page; restored pages otherwise run forever.
        for page in list(self.context.pages):
            if page != self.page:
                page.close()
        if not hasattr(self, "_reader_contexts"):
            self._reader_contexts = set()
        if self.context not in self._reader_contexts:
            self.context.on("page", lambda page: page.close() if self.page is not None and page != self.page else None)
            self._reader_contexts.add(self.context)

    @staticmethod
    def guard(route):
        request = route.request
        if getattr(request, "resource_type", None) in ("image", "media", "font"):
            return route.abort()
        parsed = urlparse(request.url)
        path = parsed.path
        if path == "/api/user/list/" and (parsed.scheme != "https" or parsed.netloc != "www.tiktok.com"):
            return route.abort()
        api = path.startswith("/api/")
        allowed = (
            "/api/post/item_list/",
            "/api/repost/item_list/",
            "/api/story/item_list/",
            "/api/favorite/item_list/",
            "/api/user/detail/",
            "/api/user/list/",
        )
        if request.method != "GET" or api and path not in allowed:
            return route.abort()
        if any(
            word in path.lower()
            for word in ("/seen", "/view/", "/mark_read", "/digg", "/follow/")
        ):
            return route.abort()
        return route.continue_()

    def request(self, url):
        if url == self.profile_url:
            body = self.page.locator("body").inner_text(timeout=5000).lower()
            if any(
                text in body
                for text in (
                    "verify to continue",
                    "complete the puzzle",
                    "verify you are human",
                    "drag the slider",
                )
            ):
                raise RuntimeError("TIKTOK_CAPTCHA_REQUIRED")
            if self.navigation and self.navigation.status != 200:
                raise RuntimeError("TIKTOK_BROWSER_HTTP_" + str(self.navigation.status))
            return SimpleNamespace(
                status_code=200, text=self.page.content(), url=url, history=[]
            )
        if urlparse(url).path == "/api/post/item_list/":
            return self.post_response(url)
        response = self.page.evaluate(
            """async url => {
          const controller = new AbortController(); const timer = setTimeout(() => controller.abort(), 25000);
          try {
            const target = new URL(url);
            if (target.origin === location.origin && target.pathname === '/api/user/list/') {
              const token = document.cookie.match(/(?:^|; )msToken=([^;]+)/)?.[1];
              if (token) target.searchParams.set('msToken', token);
            }
            const r = await fetch(target.toString(), {credentials:'include', redirect:'error', signal:controller.signal});
            return {status:r.status, text:await r.text(),retryAfter:r.headers.get('Retry-After')};
          }
          finally {clearTimeout(timer);}
        }""",
            url,
        )
        return SimpleNamespace(
            status_code=response["status"], text=response["text"], url=url, history=[],headers={"Retry-After":response.get("retryAfter")}
        )

    def relationship_dialog_response(self, url):
        """Ask the normal profile dialog for its initial read-only list page."""
        params = parse_qs(urlparse(url).query)
        if params.get("minCursor") != ["0"] or params.get("scene") not in (["67"], ["21"]):
            return None
        kind = "followers" if params["scene"] == ["67"] else "following"

        def matches(response):
            parsed = urlparse(response.url)
            if (parsed.scheme, parsed.netloc, parsed.path) != ("https", "www.tiktok.com", "/api/user/list/"):
                return False
            query = parse_qs(parsed.query)
            return (response.request.method == "GET"
                    and query.get("secUid") == params.get("secUid")
                    and query.get("scene") == params["scene"]
                    and query.get("minCursor", ["0"]) == ["0"])

        from playwright.sync_api import TimeoutError as BrowserTimeout
        dialog = self.page.locator('[role="dialog"]')
        if dialog.count():
            return None
        try:
            selector = self.page.locator(f'[data-e2e="{kind}-count"]').first
            with self.page.expect_response(matches, timeout=8000) as pending:
                selector.click(timeout=3000)
            response = pending.value
            return SimpleNamespace(status_code=response.status, text=response.text(), url=url,
                                   history=[], headers={"Retry-After": response.headers.get("retry-after")})
        except BrowserTimeout:
            return None
        finally:
            # Close only a profile list dialog. It contains no media playback.
            try:
                if dialog.count() == 1:
                    dialog.press("Escape", timeout=1000)
            except BrowserTimeout:
                pass

    def post_response(self, url, *, headers=None):
        trace = {"id": uuid.uuid4().hex, "stage": "fetch"}
        value = self.page.evaluate("""async ({url, headers}) => {
          const controller = new AbortController();
          const timer = setTimeout(() => controller.abort(), 25000);
          const meta = {};
          try {
            const r = await fetch(url, {credentials:'include', signal:controller.signal, headers:headers || undefined});
            meta.status = r.status;
            const length = r.headers.get('Content-Length');
            meta.declaredBytes = length !== null && /^\\d{1,15}$/.test(length) ? Number(length) : null;
            const mime = (r.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
            meta.contentType = ['application/json','text/html','text/plain'].includes(mime)
              ? mime : (mime ? 'other' : null);
            const bytes = await r.arrayBuffer();
            meta.readBytes = bytes.byteLength;
            return {meta, text:new TextDecoder().decode(bytes), retryAfter:r.headers.get('Retry-After')};
          } catch (e) {
            const name = ['AbortError','TimeoutError','TypeError'].includes(e.name) ? e.name : 'Error';
            return {meta, error:name};
          } finally { clearTimeout(timer); }
        }""", {"url": url, "headers": headers})
        trace.update(value["meta"])
        if "error" in value:
            trace.update(stage="read" if "status" in trace else "fetch", readError=value["error"])
            error = (TimeoutError("TIKTOK_POST_TIMEOUT") if value["error"] in ("TimeoutError", "AbortError")
                     else RuntimeError("TIKTOK_POST_FETCH_FAILED"))
            error.post_trace = trace
            raise error
        trace["stage"] = "read_complete"
        return SimpleNamespace(status_code=trace["status"], text=value["text"], url=url,
                               history=[], headers={"Retry-After": value.get("retryAfter")},
                               post_trace=trace)

    def close(self):
        try:
            if self.context:
                self.context.close()
        finally:
            try:
                if self.engine:
                    self.engine.stop()
            finally:
                self.context = self.engine = None
                if self.lease:
                    self.lease.close()
                    self.lease = None
