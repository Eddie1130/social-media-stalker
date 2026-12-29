"""Isolated Chromium transport. Never open Story playback or allow write requests."""

import uuid
import os
import hashlib
import json
import time
from collections import deque
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

if __package__:
    from .catalog_relationship_trace import classify_dialog_text, is_relationship_trace
else:
    from catalog_relationship_trace import classify_dialog_text, is_relationship_trace


RELATIONSHIP_SCENES = {"followers": "67", "following": "21"}
RELATIONSHIP_LIST = ("https", "www.tiktok.com", "/api/user/list/")
RELATIONSHIP_DIALOG = '[role="dialog"]:visible'


def relationship_request_query(request, sec_uid, kind):
    parsed = urlparse(request.url)
    if (parsed.scheme, parsed.netloc, parsed.path) != RELATIONSHIP_LIST or request.method != "GET":
        return None
    query = parse_qs(parsed.query)
    if query.get("secUid") != [sec_uid] or query.get("scene") != [RELATIONSHIP_SCENES[kind]]:
        return None
    return query


def relationship_response_query(response, sec_uid, kind):
    return relationship_request_query(response.request, sec_uid, kind)


def scroll_relationship_dialog(dialog, page=None):
    target = dialog.evaluate_all("""dialogs => {
      const candidates = [];
      for (const dialog of dialogs) {
        for (const element of [dialog, ...dialog.querySelectorAll('*')]) {
          const overflow = getComputedStyle(element).overflowY;
          if ((overflow === 'auto' || overflow === 'scroll') &&
              element.clientHeight > 0 && element.scrollHeight > element.clientHeight &&
              element.querySelector('a[href^="/@"],a[href^="https://www.tiktok.com/@"]')) {
            candidates.push(element);
          }
        }
      }
      const area = candidates.length ? candidates[candidates.length - 1] : null;
      if (area) {
        if (area.scrollTop > 0) {
          area.scrollTop = Math.max(0, area.scrollTop - 240);
          area.dispatchEvent(new Event('scroll', {bubbles: true}));
        }
        const links = area.querySelectorAll('a[href^="/@"],a[href^="https://www.tiktok.com/@"]');
        if (links.length) {
          links[links.length - 1].scrollIntoView({block: 'end'});
        }
        area.scrollTop = area.scrollHeight;
        area.dispatchEvent(new Event('scroll', {bubbles: true}));
        const rect = area.getBoundingClientRect();
        return {cx: rect.x + rect.width / 2, cy: rect.y + rect.height / 2};
      }
      return null;
    }""")
    if isinstance(target, dict) and page is not None:
        mouse = getattr(page, "mouse", None)
        cx, cy = target.get("cx"), target.get("cy")
        if mouse is not None and isinstance(cx, (int, float)) and isinstance(cy, (int, float)):
            mouse.move(cx, cy)
            mouse.wheel(0, 1500)
    return bool(target)


def cookie_version(cookies):
    return hashlib.sha256(json.dumps(cookies, sort_keys=True).encode()).hexdigest()


class BrowserTransport:
    def __init__(self, name, cookies):
        self.lease = None
        self.engine = None
        self.context = None
        try:
            self.open(name, cookies)
        except BaseException:
            self.close()
            raise

    def open(self, name, cookies):
        from playwright.sync_api import sync_playwright

        self.engine = sync_playwright().start()
        profile = Path(os.getenv("TIKTOK_CATALOG_PROFILE", "/data/catalog-profile"))
        profile.mkdir(parents=True, exist_ok=True)
        profile.chmod(0o700)
        from catalog_profile import ProfileLease
        self.lease = ProfileLease(profile)
        self.context = self.engine.chromium.launch_persistent_context(
            str(profile),
            headless=True,
            service_workers="block",
            args=["--no-sandbox", "--disable-dev-shm-usage"],
            viewport={"width": 1280, "height": 800},
        )
        self.context.route("**/*", self.guard)
        # A routed socket stays disconnected unless connect_to_server() is called.
        # Do not synchronously close it inside this callback: that can stall the sync driver.
        self.context.route_web_socket("**/*", lambda socket: None)
        self.restore_cookies(profile, cookies)
        self.prepare_reader_page()
        self.profile_url = f"https://www.tiktok.com/@{name}"
        self.navigation = self.page.goto(
            self.profile_url, wait_until="domcontentloaded", timeout=60000
        )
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

    def _trace(self):
        trace = getattr(self, "relationship_trace", None)
        return trace if is_relationship_trace(trace) else None

    def _abort(self, route, reason):
        trace = self._trace()
        if trace is not None:
            with suppress(Exception):
                trace.blocked(route.request, reason)
        return route.abort()

    def _continue(self, route, **kwargs):
        trace = self._trace()
        if trace is not None:
            with suppress(Exception):
                trace.allowed(route.request)
        return route.continue_(**kwargs)

    def guard(self, route):
        request = route.request
        if getattr(self, "allow_relationship_assets", False):
            blocked_resources = ("media",)
        elif os.getenv("TIKTOK_CATALOG_BLOCK_STYLESHEET", "1") == "1":
            blocked_resources = ("image", "media", "font", "stylesheet")
        else:
            blocked_resources = ("image", "media", "font")
        resource_type = getattr(request, "resource_type", None)
        if resource_type in blocked_resources:
            return self._abort(route, f"resource:{resource_type}")
        parsed = urlparse(request.url)
        path = parsed.path
        if path == RELATIONSHIP_LIST[2]:
            scope = getattr(self, "relationship_scope", None)
            if scope is not None:
                if not relationship_request_query(request, *scope):
                    return self._abort(route, "user_list_scope")
            elif not (
                getattr(self, "allow_relationship_assets", False)
                and (parsed.scheme, parsed.netloc, path) == RELATIONSHIP_LIST
                and request.method == "GET"
            ):
                return self._abort(route, "user_list")
        api = path.startswith("/api/")
        allowed = (
            "/api/post/item_list/",
            "/api/repost/item_list/",
            "/api/story/item_list/",
            "/api/favorite/item_list/",
            "/api/user/detail/",
            "/api/user/list/",
        )
        if request.method != "GET":
            return self._abort(route, "method")
        if api and path not in allowed:
            return self._abort(route, "api")
        if any(
            word in path.lower()
            for word in ("/seen", "/view/", "/mark_read", "/digg", "/follow/")
        ):
            return self._abort(route, "word")
        return self._continue(route)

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
        if urlparse(url).path == RELATIONSHIP_LIST[2]:
            raise RuntimeError("TIKTOK_READ_GUARD_REJECTED")
        response = self.page.evaluate(
            """async url => {
          const controller = new AbortController(); const timer = setTimeout(() => controller.abort(), 25000);
          try {
            const r = await fetch(url, {credentials:'include', redirect:'error', signal:controller.signal});
            return {status:r.status, text:await r.text(),retryAfter:r.headers.get('Retry-After')};
          }
          finally {clearTimeout(timer);}
        }""",
            url,
        )
        return SimpleNamespace(
            status_code=response["status"], text=response["text"], url=url, history=[],headers={"Retry-After":response.get("retryAfter")}
        )

    def relationship_dialog_scan(self, kind, sec_uid, scan, *, max_pages=180, timeout=420):
        """Collect only the matching GET responses generated by a profile list dialog."""
        from playwright.sync_api import TimeoutError as BrowserTimeout

        if getattr(self, "anonymous", False):
            raise RuntimeError("TIKTOK_RELATIONSHIP_AUTH_CONTEXT_REQUIRED")
        dialog = self.page.locator(RELATIONSHIP_DIALOG)
        def dialog_reason(*, allow_privacy=True):
            count = dialog.count()
            if count > 0:
                target = dialog.first if count > 1 else dialog
                with suppress(BrowserTimeout):
                    return scan.dialog_reason(target.inner_text(timeout=1000), allow_privacy=allow_privacy)
            return None

        if dialog.count():
            reason = dialog_reason(allow_privacy=False)
            if reason:
                return reason
            self.page.keyboard.press("Escape")
            self.page.wait_for_timeout(500)
            if dialog.count():
                return dialog_reason(allow_privacy=False) or "dialog_busy"

        trace = self._trace()
        responses = deque(maxlen=16)
        saw_unmatched = False

        def observe(request):
            nonlocal saw_unmatched
            if urlparse(request.url).path != RELATIONSHIP_LIST[2]:
                return
            response = request.response()
            if response is None:
                return
            query = relationship_response_query(response, sec_uid, kind)
            if trace is not None:
                with suppress(Exception):
                    trace.user_list(response, matched=query is not None)
            if query is None:
                saw_unmatched = True
            else:
                responses.append((query, response))

        def observe_failed(request):
            if trace is not None:
                with suppress(Exception):
                    trace.failed(request)

        deadline = time.monotonic() + timeout
        self.page.on("requestfinished", observe)
        if trace is not None:
            self.page.on("requestfailed", observe_failed)
            with suppress(Exception):
                trace.cookies(self.context.cookies("https://www.tiktok.com/"), "start")
        self.relationship_scope = (sec_uid, kind)
        try:
            selector = self.page.locator(f'[data-e2e="{kind}-count"]').first
            selector.click(timeout=20000)
            if trace is not None:
                trace.mark("clicked")
            pages_collected = 0
            while pages_collected < max_pages:
                page_started = time.monotonic()
                page_deadline = min(deadline, page_started + 20)
                nudge_schedule = (page_started + 6, page_started + 13)
                nudged = 0
                while not responses and time.monotonic() < page_deadline:
                    self.page.wait_for_timeout(100)
                    if (
                        pages_collected > 0
                        and nudged < len(nudge_schedule)
                        and time.monotonic() >= nudge_schedule[nudged]
                        and not responses
                    ):
                        scroll_relationship_dialog(dialog, self.page)
                        nudged += 1
                if not responses:
                    reason = dialog_reason()
                    if reason:
                        return reason
                    return "request_mismatch" if saw_unmatched and pages_collected == 0 else "timeout"
                query, response = responses.popleft()
                reason = scan.add_response(query, response)
                if reason == "duplicate_request":
                    continue
                pages_collected += 1
                if reason:
                    if reason in ("response_rejected", "http_rejected", "empty_response"):
                        return dialog_reason() or reason
                    return reason
                if time.monotonic() >= deadline:
                    return "time_budget"
                if not responses:
                    if getattr(self, "relationship_scroll_pause_ms", 0) > 0:
                        self.page.wait_for_timeout(self.relationship_scroll_pause_ms)
                    scrolled = scroll_relationship_dialog(dialog, self.page)
                    if not scrolled and not responses and time.monotonic() < deadline:
                        self.page.wait_for_timeout(1000)
                        scroll_relationship_dialog(dialog, self.page)
            return "page_budget"
        except BrowserTimeout:
            return dialog_reason() or "timeout"
        finally:
            self.relationship_scope = None
            self.page.remove_listener("requestfinished", observe)
            if trace is not None:
                with suppress(Exception):
                    self.page.remove_listener("requestfailed", observe_failed)
                with suppress(Exception):
                    probe = self.page.evaluate("""() => {
                      const dialogs = [...document.querySelectorAll('[role="dialog"]')].filter(
                        el => el.offsetWidth > 0 || el.offsetHeight > 0 || el.getClientRects().length > 0
                      );
                      let links = 0;
                      for (const d of dialogs) {
                        links += d.querySelectorAll('a[href^="/@"],a[href^="https://www.tiktok.com/@"]').length;
                      }
                      const captcha = !!document.querySelector('[id*="captcha" i],[class*="captcha" i],iframe[src*="captcha"],iframe[src*="verify"]');
                      const login = !!document.querySelector('[data-e2e="login-modal"],[id*="login-modal" i]');
                      return {dialogs: dialogs.length, links, captcha, login};
                    }""")
                    if isinstance(probe, dict):
                        categories = []
                        if dialog.count() > 0:
                            with suppress(BrowserTimeout):
                                text = dialog.first.inner_text(timeout=1000)
                                categories = classify_dialog_text(text)
                        trace.dom = {
                            "dialogs": int(probe.get("dialogs", 0)),
                            "links": int(probe.get("links", 0)),
                            "captcha": bool(probe.get("captcha", False)),
                            "login": bool(probe.get("login", False)),
                            "textCategories": categories,
                        }
                with suppress(Exception):
                    trace.cookies(self.context.cookies("https://www.tiktok.com/"), "end")
            if dialog.count():
                self.page.keyboard.press("Escape")

    def post_response(self, url, *, headers=None):
        trace = {"id": uuid.uuid4().hex, "stage": "fetch"}
        value = self.page.evaluate("""async ({url, headers}) => {
          const controller = new AbortController();
          const timer = setTimeout(() => controller.abort(), 25000);
          const meta = {};
          try {
            const r = await fetch(url, {credentials:'include', redirect:'manual', signal:controller.signal, headers:headers || undefined});
            meta.status = r.status;
            if (r.type === 'opaqueredirect' || (r.status >= 300 && r.status < 400)) {
              return {meta, redirect:true};
            }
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
        if value.get("redirect"):
            raise RuntimeError("TIKTOK_REDIRECT_REJECTED")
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
