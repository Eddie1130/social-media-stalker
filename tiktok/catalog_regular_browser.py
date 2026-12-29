"""Persistent regular Chromium with guarded read-only catalog navigation."""

import os
from pathlib import Path
import signal
import socket
import subprocess
import tempfile
import time
import urllib.request
import uuid
from urllib.parse import urlparse
from contextlib import suppress

from catalog_browser import BrowserTransport
from catalog_profile import ProfileLease

POST_LIST_HEADER = "x-local-catalog-post"
RELATIONSHIP_HYDRATION_MS = 7000
RELATIONSHIP_SCROLL_PAUSE_MS = 1200
PSS_INTERVAL_SECONDS = 30
CHROME_PGID_GRACE_SECONDS = 2.0
CHROME_PGID_KILL_SETTLE_SECONDS = 0.5
CHROME_PGID_POLL_INTERVAL = 0.05

# One sequential browser worker owns these counters. Keep them across browser
# replacements, including launches that fail before a transport is returned.
_navigation_counts = {"chrome_spawns": 0, "goto_attempts": 0, "goto_successes": 0}
_chrome_pgid_callback = None


def nav_snapshot():
    return _navigation_counts.copy()


def set_chrome_pgid_callback(callback):
    global _chrome_pgid_callback
    previous = _chrome_pgid_callback
    _chrome_pgid_callback = callback
    return previous


def _valid_pgid(pgid):
    return (
        isinstance(pgid, int)
        and not isinstance(pgid, bool)
        and pgid > 1
        and pgid != os.getpid()
        and pgid != os.getpgrp()
    )


def _report_chrome_pgid(pgid, *, closed_pgid=None):
    callback = _chrome_pgid_callback
    if not callable(callback):
        return
    with suppress(Exception):
        if closed_pgid is not None:
            callback(None, closed_pgid)
        else:
            callback(pgid, None)


def _proc_has_live_pgid_member(pgid, proc_root=Path("/proc")):
    """Return True if /proc shows any non-zombie process in pgid, False if
    scanned cleanly with none, or None when /proc is unavailable."""
    if not proc_root.is_dir():
        return None
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.name.isdecimal():
            continue
        try:
            _, sep, tail = (entry / "stat").read_bytes().rpartition(b") ")
            fields = tail.split()
            if sep and len(fields) >= 3 and int(fields[2]) == pgid:
                if fields[0] != b"Z":
                    return True
        except (OSError, ValueError):
            continue
    return False


def _pgid_alive(pgid, *, proc_root=Path("/proc")):
    if not _valid_pgid(pgid):
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    proc_live = _proc_has_live_pgid_member(pgid, proc_root=proc_root)
    if proc_live is not None:
        return proc_live
    return True


def _wait_pgid_exit(pgid, timeout, poll_interval=None, *, proc_root=Path("/proc")):
    if poll_interval is None:
        poll_interval = CHROME_PGID_POLL_INTERVAL
    deadline = time.monotonic() + max(0.0, timeout)
    while _pgid_alive(pgid, proc_root=proc_root):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(poll_interval, remaining))
    return True


def _terminate_pgid(pgid, *, grace_timeout=None, poll_interval=None, proc_root=Path("/proc")):
    if grace_timeout is None:
        grace_timeout = CHROME_PGID_GRACE_SECONDS
    if poll_interval is None:
        poll_interval = CHROME_PGID_POLL_INTERVAL
    if not _valid_pgid(pgid):
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    if not _wait_pgid_exit(pgid, grace_timeout, poll_interval=poll_interval, proc_root=proc_root):
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)


def _terminate_chrome_process_group(
    chrome,
    *,
    term_timeout=10,
    grace_timeout=None,
    kill_timeout=5,
    kill_settle_timeout=None,
    poll_interval=None,
    proc_root=Path("/proc"),
):
    if grace_timeout is None:
        grace_timeout = CHROME_PGID_GRACE_SECONDS
    if kill_settle_timeout is None:
        kill_settle_timeout = CHROME_PGID_KILL_SETTLE_SECONDS
    if poll_interval is None:
        poll_interval = CHROME_PGID_POLL_INTERVAL
    pgid = getattr(chrome, "pid", None)
    valid_pgid = _valid_pgid(pgid)
    sent_sigkill = False
    permission_denied = False
    if chrome.poll() is None:
        if valid_pgid:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except PermissionError:
                permission_denied = True
        try:
            chrome.wait(timeout=term_timeout)
        except subprocess.TimeoutExpired:
            if valid_pgid and not permission_denied:
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(pgid, signal.SIGKILL)
                sent_sigkill = True
            with suppress(subprocess.TimeoutExpired):
                chrome.wait(timeout=kill_timeout)
        except BaseException:
            if valid_pgid and not permission_denied:
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(pgid, signal.SIGKILL)
            raise
    elif valid_pgid and _pgid_alive(pgid, proc_root=proc_root):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            permission_denied = True

    if valid_pgid and not permission_denied and _pgid_alive(pgid, proc_root=proc_root):
        if not sent_sigkill:
            if not _wait_pgid_exit(pgid, grace_timeout, poll_interval=poll_interval, proc_root=proc_root):
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(pgid, signal.SIGKILL)
                _wait_pgid_exit(pgid, kill_settle_timeout, poll_interval=poll_interval, proc_root=proc_root)
        else:
            if not _wait_pgid_exit(pgid, kill_settle_timeout, poll_interval=poll_interval, proc_root=proc_root):
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(pgid, signal.SIGKILL)
                _wait_pgid_exit(pgid, kill_settle_timeout, poll_interval=poll_interval, proc_root=proc_root)
    return valid_pgid and not permission_denied and not _pgid_alive(pgid, proc_root=proc_root)


class RegularBrowserTransport(BrowserTransport):
    def __init__(self, name, cookies, anonymous=False, *, allow_post_list=True, allow_relationship_assets=False, relationship_trace=None):
        self.chrome = self.display = self.remote = self.lifecycle = self.cache = None
        self.lease = None
        self.owned_singletons = {}
        self.anonymous = anonymous
        self.allow_post_list = allow_post_list
        self.allow_relationship_assets = allow_relationship_assets
        self.relationship_scroll_pause_ms = RELATIONSHIP_SCROLL_PAUSE_MS
        self.relationship_trace = relationship_trace
        self.opened_monotonic = time.monotonic()
        self.relationship_scans = 0
        self.post_list_token = None
        self.authenticated_context = self.anonymous_context = None
        super().__init__(name, cookies)
        # Let initial navigation settle before confirming memory pressure.
        self._next_pss_at = time.monotonic() + PSS_INTERVAL_SECONDS

    def guard(self, route):
        request = route.request
        if urlparse(request.url).path != "/api/post/item_list/":
            return super().guard(route)
        if getattr(self, "allow_relationship_assets", False):
            parsed = urlparse(request.url)
            if request.method == "GET" and parsed.scheme == "https" and parsed.netloc == "www.tiktok.com":
                return self._continue(route)
            return self._abort(route, "post_list")
        if (
            not self.allow_post_list
            or request.method != "GET"
            or not self.post_list_token
            or request.headers.get(POST_LIST_HEADER) != self.post_list_token
        ):
            return self._abort(route, "post_list")
        # The marker distinguishes our explicit fetch from the page's own preload.
        # Forward the request without the marker, and allow it only once.
        self.post_list_token = None
        headers = request.all_headers()
        headers.pop(POST_LIST_HEADER, None)
        return self._continue(route, headers=headers)

    def post_response(self, url):
        self.post_list_token = uuid.uuid4().hex
        try:
            return super().post_response(url, headers={POST_LIST_HEADER: self.post_list_token})
        finally:
            self.post_list_token = None

    def relationship_dialog_scan(self, kind, sec_uid, scan, **limits):
        if not self.anonymous:
            # The profile count becomes clickable before TikTok finishes initialising its list UI.
            self.page.wait_for_timeout(RELATIONSHIP_HYDRATION_MS)
            trace = self._trace()
            if trace is not None:
                trace.mark("hydrated")
        return super().relationship_dialog_scan(kind, sec_uid, scan, **limits)

    def open(self, name, cookies):
        from playwright.sync_api import sync_playwright

        profile = Path(os.getenv("TIKTOK_CATALOG_PROFILE", "/data/catalog-profile"))
        profile.mkdir(parents=True, exist_ok=True)
        profile.chmod(0o700)
        self.lease = ProfileLease(profile)
        # Use Compose's hard cache mounts when present. Chromium's size switch
        # is a hint, not a bound on allocated cache files.
        cache_root = self.prepare_cache(profile)
        self.engine = sync_playwright().start()
        # No automation/headless switches. CDP is loopback-only and not published.
        self.display = subprocess.Popen(
            ["Xvfb", ":98", "-screen", "0", "1280x800x24"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.5)
        self.chrome = subprocess.Popen(
            [
                self.engine.chromium.executable_path,
                "--user-data-dir=" + str(profile),
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--no-default-browser-check",
                "--password-store=basic",
                "--disable-extensions",
                "--disable-sync",
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-breakpad",
                "--disable-client-side-phishing-detection",
                "--safebrowsing-disable-auto-update",
                "--disable-domain-reliability",
                "--no-pings",
                "--metrics-recording-only",
                "--disable-gpu-shader-disk-cache",
                "--autoplay-policy=user-gesture-required",
                "--mute-audio",
                "--disable-features=BackForwardCache,OptimizationHints,MediaRouter,Translate",
                "--disk-cache-dir=" + cache_root,
                "--disk-cache-size=33554432",
                "--media-cache-size=8388608",
                "--remote-debugging-address=127.0.0.1",
                "--remote-debugging-port=9222",
                "about:blank",
            ],
            env={**os.environ, "DISPLAY": ":98"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        _navigation_counts["chrome_spawns"] += 1
        if _valid_pgid(getattr(self.chrome, "pid", None)):
            _report_chrome_pgid(self.chrome.pid)
        self.wait_for_cdp()
        links = self.lease.chromium_links(self.chrome, socket.gethostname())
        if links:
            self.owned_singletons = links
        self.remote = self.engine.chromium.connect_over_cdp(
            "http://127.0.0.1:9222", timeout=10000
        )
        # Keep the real persistent login context. Disable existing/future TikTok
        # Service Workers before navigation, then guard every automated request.
        self.authenticated_context = self.remote.contexts[0]
        self.context = self.authenticated_context
        self.context.route("**/*", self.guard)
        self.context.route_web_socket("**/*", lambda socket: None)
        if self.anonymous:
            # Park restored authenticated tabs before any anonymous navigation.
            self.prepare_reader_page()
            self.anonymous_context = self.remote.new_context(service_workers="block")
            self.context = self.anonymous_context
            self.context.route("**/*", self.guard)
            self.context.route_web_socket("**/*", lambda socket: None)
        if not self.anonymous:
            self.restore_cookies(profile, cookies)
        self.prepare_reader_page()
        self.lifecycle = self.context.new_cdp_session(self.page)
        self.guard_workers()
        self.navigate(name)

    def _ephemeral_anonymous(self):
        return os.getenv("TIKTOK_CATALOG_EPHEMERAL_ANONYMOUS_CONTEXT", "1") == "1"

    def _discard_anonymous_context(self):
        anon = getattr(self, "anonymous_context", None)
        if anon is None:
            return
        self.anonymous_context = None
        if hasattr(self, "_reader_contexts"):
            self._reader_contexts.discard(anon)
        if hasattr(self, "_worker_guard_contexts"):
            self._worker_guard_contexts.discard(anon)
        with suppress(Exception):
            anon.close()

    def _enable_network_bypass(self, cdp):
        try:
            cdp.send(
                "Network.enable",
                {
                    "maxTotalBufferSize": 0,
                    "maxResourceBufferSize": 0,
                    "maxPostDataSize": 0,
                },
            )
        except TypeError:
            cdp.send("Network.enable")
        cdp.send("Network.setBypassServiceWorker", {"bypass": True})

    def _leave_ephemeral_context(self):
        self._reuse_scope = self._reader_page = None
        self._reuse_ready = False
        old_lifecycle = getattr(self, "lifecycle", None)
        self.lifecycle = None
        if old_lifecycle is not None:
            with suppress(Exception):
                old_lifecycle.detach()
        self.page = None
        self._discard_anonymous_context()
        self.context = self.authenticated_context
        self.anonymous = False
        self.prepare_reader_page()
        self.lifecycle = self.context.new_cdp_session(self.page)
        self.guard_workers()

    def select_anonymous(self, anonymous):
        """Switch identities without restarting Chromium or copying authentication."""
        if self.anonymous == anonymous:
            return False
        ephemeral = self._ephemeral_anonymous()
        if not anonymous and ephemeral and self.anonymous_context is not None:
            self._leave_ephemeral_context()
            return True
        self.park()
        if anonymous and self.anonymous_context is None:
            context = self.remote.new_context(service_workers="block")
            context.route("**/*", self.guard)
            context.route_web_socket("**/*", lambda socket: None)
            self.anonymous_context = context
        self.context = self.anonymous_context if anonymous else self.authenticated_context
        self.anonymous = anonymous
        # Existing popup guards must allow the replacement page during switching.
        old_lifecycle = self.lifecycle
        self.lifecycle = None
        if old_lifecycle is not None:
            with suppress(Exception):
                old_lifecycle.detach()
        self.page = None
        self.prepare_reader_page()
        self.lifecycle = self.context.new_cdp_session(self.page)
        self.guard_workers()
        return True

    def prepare_cache(self, profile):
        if all(os.path.ismount(profile / "Default" / name)
               for name in ("Cache", "Code Cache")):
            return str(profile)
        # Standalone/login smoke tools may not have the Compose cache mounts.
        self.cache = tempfile.TemporaryDirectory(prefix="tiktok-catalog-cache-")
        return self.cache.name

    def wait_for_cdp(self, timeout=60):
        """Allow disk-bound NAS startup without waiting indefinitely."""
        deadline = time.monotonic() + timeout
        hostname = socket.gethostname()
        lease = getattr(self, "lease", None)
        while time.monotonic() < deadline:
            if lease and self.chrome:
                links = lease.chromium_links(self.chrome, hostname)
                if links:
                    self.owned_singletons = links
            if self.chrome.poll() is not None:
                raise RuntimeError("TIKTOK_BROWSER_START_FAILED")
            try:
                with urllib.request.urlopen(
                    "http://127.0.0.1:9222/json/version", timeout=0.5
                ):
                    if lease and self.chrome:
                        links = lease.chromium_links(self.chrome, hostname)
                        if links:
                            self.owned_singletons = links
                    return
            except OSError:
                time.sleep(0.25)
        raise RuntimeError("TIKTOK_BROWSER_CONNECT_TIMEOUT")

    def guard_workers(self):
        cdp = self.lifecycle
        self._enable_network_bypass(cdp)
        registrations = []

        def on_registration(event):
            registrations.extend(event.get("registrations", []))

        cdp.on("ServiceWorker.workerRegistrationUpdated", on_registration)
        try:
            cdp.send("ServiceWorker.enable")
            cdp.send("ServiceWorker.stopAllWorkers")
            self.page.wait_for_timeout(100)
            for registration in registrations:
                scope = registration.get("scopeURL", "")
                host = urlparse(scope).hostname or ""
                if host == "tiktok.com" or host.endswith(".tiktok.com"):
                    cdp.send("ServiceWorker.unregister", {"scopeURL": scope})
        finally:
            with suppress(Exception):
                cdp.send("ServiceWorker.disable")
            with suppress(Exception):
                cdp.remove_listener("ServiceWorker.workerRegistrationUpdated", on_registration)
        if not hasattr(self, "_worker_guard_contexts"):
            self._worker_guard_contexts = set()
        if self.context not in self._worker_guard_contexts:
            self.context.add_init_script(
                "if (window.ServiceWorkerContainer) { ServiceWorkerContainer.prototype.register = () => Promise.reject(new DOMException('Disabled by read guard', 'NotAllowedError')); }"
            )
            self._worker_guard_contexts.add(self.context)

    def _on_frame_navigated(self, frame):
        # A reload can keep the same URL but replace the verified document.
        if self.page is not None and frame is self.page.main_frame:
            self._reuse_ready = False

    def _check_document(self, name, anonymous):
        expected = f"https://www.tiktok.com/@{name}"
        context = self.anonymous_context if anonymous else self.authenticated_context
        if (self.anonymous is not anonymous or context is None or self.context is not context
                or self.page is None or self.page.is_closed() or self.page.context is not context
                or self.page is not getattr(self, "_reader_page", None) or self.profile_url != expected
                or (anonymous and context is self.authenticated_context)):
            raise RuntimeError("TIKTOK_FETCH_IDENTITY_INVALID")
        path = urlparse(self.page.url).path.lower()
        if path.startswith(("/captcha", "/verify", "/login", "/checkpoint")):
            raise RuntimeError("TIKTOK_CAPTCHA_REQUIRED")
        if (not self._reuse_ready or self.page.url != expected or self.navigation is None
                or self.navigation.url != expected or self.navigation.status != 200
                or self.navigation.request.redirected_from is not None):
            raise RuntimeError("TIKTOK_FETCH_IDENTITY_INVALID")

    def verify_reuse(self, name, anonymous, *, item_id=None):
        """Check the live document without issuing a navigation or reusing results."""
        self._check_document(name, anonymous)
        # List reads check the body in BrowserTransport.request. Individual
        # item refreshes bypass that step and must check before sending.
        if item_id is not None:
            try:
                body = self.page.locator("body").inner_text(timeout=5000).lower()
            except Exception as error:
                if str(error) == "TIKTOK_CAPTCHA_REQUIRED":
                    raise
                self._check_document(name, anonymous)
                raise RuntimeError("TIKTOK_BROWSER_TRANSPORT_FAILED") from None
            if any(marker in body for marker in (
                "verify to continue", "complete the puzzle", "verify you are human", "drag the slider",
            )):
                raise RuntimeError("TIKTOK_CAPTCHA_REQUIRED")
            self._check_document(name, anonymous)
        self._reuse_scope = name, anonymous

    def request(self, url):
        scope = getattr(self, "_reuse_scope", None)
        if not scope:
            return super().request(url)
        self._check_document(*scope)
        try:
            response = super().request(url)
        except Exception as error:
            if str(error) == "TIKTOK_CAPTCHA_REQUIRED":
                raise
            # A challenge redirect can destroy the execution context mid-read.
            self._check_document(*scope)
            if url != self.profile_url:
                raise
            raise RuntimeError("TIKTOK_BROWSER_TRANSPORT_FAILED") from None
        self._check_document(*scope)
        return response

    def navigate(self, name):
        self._reuse_scope = None
        verify = os.getenv("TIKTOK_CATALOG_VERIFY_REUSE", "0") == "1"
        if verify and getattr(self, "_reader_page", None) is not self.page:
            self.page.on("framenavigated", self._on_frame_navigated)
            self._reader_page = self.page
        self.profile_url = f"https://www.tiktok.com/@{name}"
        _navigation_counts["goto_attempts"] += 1
        self.navigation = self.page.goto(
            self.profile_url, wait_until="domcontentloaded", timeout=120000
        )
        # A completed goto is not evidence of a successful HTTP or catalog read.
        _navigation_counts["goto_successes"] += 1
        self._reuse_ready = verify
        self.page.wait_for_timeout(2000)
        trace = self._trace()
        if trace is not None:
            trace.mark("navigated")

    def pause(self):
        if os.getenv("TIKTOK_CATALOG_FREEZE_IDLE", "1") == "1":
            self.lifecycle.send("Emulation.setScriptExecutionDisabled", {"value": True})

    def resume(self):
        if os.getenv("TIKTOK_CATALOG_FREEZE_IDLE", "1") == "1":
            self.lifecycle.send("Emulation.setScriptExecutionDisabled", {"value": False})

    def park(self):
        """Release the TikTok renderer between scheduler ticks, retaining login."""
        self._reuse_scope = self._reader_page = None
        self._reuse_ready = False
        if (
            getattr(self, "anonymous", False)
            and self._ephemeral_anonymous()
            and getattr(self, "anonymous_context", None) is not None
            and getattr(self, "authenticated_context", None) is not None
        ):
            self._leave_ephemeral_context()
            self.profile_url = "about:blank"
            self.navigation = None
            return
        old_lifecycle = getattr(self, "lifecycle", None)
        self.lifecycle = None
        if old_lifecycle is not None:
            with suppress(Exception):
                old_lifecycle.detach()
        old_page = self.page
        # Allow exactly this replacement through the popup guard.
        self.page = None
        try:
            self.page = self.context.new_page()
        finally:
            if old_page is not None:
                old_page.close()
        self.lifecycle = self.context.new_cdp_session(self.page)
        self._enable_network_bypass(self.lifecycle)
        self.profile_url = "about:blank"
        self.navigation = None

    def _memory_processes(self, proc_root):
        chrome = getattr(self, "chrome", None)
        if not chrome or chrome.poll() is not None:
            return
        display_pid = getattr(getattr(self, "display", None), "pid", None)
        try:
            entries = list(proc_root.iterdir())
        except OSError:
            return
        for entry in entries:
            if not entry.name.isdecimal():
                continue
            if entry.name == str(display_pid):
                yield entry
                continue
            try:
                # comm can contain spaces and closing parentheses.
                _, sep, tail = (entry / "stat").read_bytes().rpartition(b") ")
                fields = tail.split()
                if sep and len(fields) >= 3 and int(fields[2]) == chrome.pid:
                    yield entry
            except (OSError, ValueError):
                continue

    def memory_rss_mb(self, proc_root=Path("/proc")):
        return self._memory_mb(proc_root, "status", b"VmRSS:")

    def pss_cooling_down(self, now):
        return now < getattr(self, "_next_pss_at", 0)

    def memory_pss_mb(self, proc_root=Path("/proc")):
        # Full smaps on older kernels is expensive. Never cache a positive
        # decision across queries or fall back to double-counted RSS.
        now = time.monotonic()
        if self.pss_cooling_down(now):
            return None
        self._next_pss_at = now + PSS_INTERVAL_SECONDS
        return self._memory_mb(proc_root, "smaps_rollup", b"Pss:")

    def _memory_mb(self, proc_root, filename, key):
        total_kb = 0
        matched = False
        for entry in self._memory_processes(proc_root):
            try:
                try:
                    aggregate = True
                    stream = (entry / filename).open("rb")
                except FileNotFoundError:
                    if filename != "smaps_rollup":
                        continue
                    aggregate = False
                    stream = (entry / "smaps").open("rb")
                with stream:
                    for line in stream:
                        if line.startswith(key):
                            parts = line.split()
                            if len(parts) == 3 and parts[1].isdigit() and parts[2] == b"kB":
                                total_kb += int(parts[1])
                                matched = True
                                if aggregate:
                                    break
            except (OSError, ValueError):
                continue
        return total_kb / 1024 if matched else None

    def close(self):
        lifecycle = getattr(self, "lifecycle", None)
        contexts = []
        for ctx in (
            getattr(self, "context", None),
            getattr(self, "anonymous_context", None),
            getattr(self, "authenticated_context", None),
        ):
            if ctx is not None and ctx not in contexts:
                contexts.append(ctx)
        remote = getattr(self, "remote", None)
        engine = getattr(self, "engine", None)
        chrome = getattr(self, "chrome", None)
        display = getattr(self, "display", None)
        cache = getattr(self, "cache", None)
        owned = getattr(self, "owned_singletons", None) or {}
        lease = getattr(self, "lease", None)

        self.lifecycle = self.page = None
        self.context = self.authenticated_context = self.anonymous_context = None
        self.remote = self.engine = None
        self.chrome = self.display = self.cache = None
        self.owned_singletons = {}
        self.lease = None

        try:
            try:
                if lifecycle is not None:
                    with suppress(Exception):
                        lifecycle.detach()
                for ctx in contexts:
                    with suppress(Exception):
                        ctx.close()
                if remote is not None:
                    with suppress(Exception):
                        remote.close()
            finally:
                if engine is not None:
                    with suppress(Exception):
                        engine.stop()
        finally:
            try:
                if chrome is not None:
                    pgid = getattr(chrome, "pid", None)
                    if _terminate_chrome_process_group(chrome):
                        _report_chrome_pgid(None, closed_pgid=pgid)
            finally:
                try:
                    if display is not None and display.poll() is None:
                        with suppress(ProcessLookupError):
                            display.terminate()
                        try:
                            display.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            with suppress(ProcessLookupError):
                                display.kill()
                            with suppress(subprocess.TimeoutExpired):
                                display.wait(timeout=5)
                finally:
                    try:
                        if cache is not None:
                            cache.cleanup()
                    finally:
                        if lease is not None:
                            try:
                                if chrome is not None and owned:
                                    lease.clear_chromium_links(chrome, owned)
                            finally:
                                lease.close()
