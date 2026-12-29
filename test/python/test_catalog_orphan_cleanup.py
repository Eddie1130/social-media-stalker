"""Regression tests for Chromium / renderer / crashpad orphan cleanup."""

import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tiktok"))

import catalog_browser
from catalog_browser_worker import serve
from catalog_profile import ProfileLease
import catalog_query
from catalog_query import BrowserWorker
import catalog_regular_browser as regular
from catalog_regular_browser import RegularBrowserTransport, set_chrome_pgid_callback


def _wait_for_file(path, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.02)
    return None


def _pgid_exists(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # On macOS, killpg(pgid, 0) can return EPERM when the process group
        # is tearing down or contains only zombies awaiting launchd reap.
        probe = subprocess.run(
            ["ps", "-o", "pid=,stat=", "-g", str(pgid)],
            capture_output=True,
            text=True,
            check=False,
        )
        for line in probe.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and not parts[1].startswith("Z"):
                return True
        return False


def _spawn_leader_with_stubborn_child(marker, *, leader_exits_immediately=False, popen=subprocess.Popen):
    """Spawn a new-session leader whose child ignores SIGTERM and writes marker."""
    child_code = (
        "import pathlib, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"p = pathlib.Path({str(marker)!r})\n"
        "while True:\n"
        "    p.write_text(str(time.monotonic()))\n"
        "    time.sleep(0.02)\n"
    )
    if leader_exits_immediately:
        leader_code = (
            "import subprocess, sys\n"
            f"subprocess.Popen([sys.executable, '-c', {child_code!r}], "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        )
    else:
        leader_code = (
            "import signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            f"subprocess.Popen([sys.executable, '-c', {child_code!r}], "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "while True:\n"
            "    time.sleep(0.05)\n"
        )
    return popen(
        [sys.executable, "-c", leader_code],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


class DetachedChromePgidCleanupTests(unittest.TestCase):
    def test_worker_close_kills_detached_chrome_process_group_and_stubborn_renderer(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / "renderer-alive"
            pgid_file = Path(folder) / "chrome-pgid"
            child_code = (
                "import pathlib, signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"p = pathlib.Path({str(marker)!r})\n"
                "while True:\n"
                "    p.write_text(str(time.monotonic()))\n"
                "    time.sleep(0.02)\n"
            )
            chrome_code = (
                "import signal, subprocess, sys, time\n"
                "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
                f"subprocess.Popen([sys.executable, '-c', {child_code!r}], "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                "while True:\n"
                "    time.sleep(0.05)\n"
            )
            worker_code = (
                "import json, os, pathlib, signal, subprocess, sys, time\n"
                "signal.signal(signal.SIGTERM, lambda *_: os._exit(1))\n"
                "line = sys.stdin.readline()\n"
                "job = json.loads(line)\n"
                f"chrome = subprocess.Popen([sys.executable, '-c', {chrome_code!r}], "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)\n"
                f"pathlib.Path({str(pgid_file)!r}).write_text(str(chrome.pid))\n"
                "print(json.dumps({'epoch': job['epoch'], 'chromePgidOnly': True, 'chromePgid': chrome.pid}), flush=True)\n"
                "while True:\n"
                "    time.sleep(0.1)\n"
            )
            worker = BrowserWorker(command=[sys.executable, "-u", "-c", worker_code], timeout=3)
            chrome_pgid = None
            try:
                with patch.object(regular, "CHROME_PGID_GRACE_SECONDS", 0.2):
                    worker.submit("alice", "post")
                    raw_pgid = _wait_for_file(pgid_file, timeout=3.0)
                    self.assertIsNotNone(raw_pgid, "detached fake chrome did not start")
                    chrome_pgid = int(raw_pgid)
                    self.assertNotEqual(chrome_pgid, worker.proc.pid)
                    self.assertIsNotNone(_wait_for_file(marker, timeout=3.0))
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        with worker._chrome_pgid_lock:
                            if chrome_pgid in worker._chrome_pgids:
                                break
                        time.sleep(0.02)
                    with worker._chrome_pgid_lock:
                        self.assertIn(chrome_pgid, worker._chrome_pgids)

                    worker.close()

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and _pgid_exists(chrome_pgid):
                    time.sleep(0.02)
                self.assertFalse(_pgid_exists(chrome_pgid), "detached chrome process group survived worker.close()")
                before = marker.read_text()
                time.sleep(0.15)
                self.assertEqual(marker.read_text(), before, "stubborn renderer kept running after worker.close()")
            finally:
                if chrome_pgid and _pgid_exists(chrome_pgid):
                    try:
                        os.killpg(chrome_pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                worker.close()

    def test_worker_close_kills_tracked_chrome_pgid_after_worker_timeout_sigkill(self):
        worker = BrowserWorker()
        proc = Mock(pid=22222)
        proc.wait.side_effect = [subprocess.TimeoutExpired("worker", 20), 0]
        worker.proc = proc
        worker._observe_chrome_pgid(33333)
        calls = []

        def fake_killpg(pgid, sig):
            calls.append((pgid, sig))
            if pgid == 33333 and sig == 0:
                if (33333, signal.SIGKILL) in calls:
                    raise ProcessLookupError
                return None
            return None

        with patch("catalog_query.os.killpg", side_effect=fake_killpg), patch(
            "catalog_regular_browser.os.killpg", side_effect=fake_killpg
        ), patch.object(regular, "CHROME_PGID_GRACE_SECONDS", 0.05), patch.object(
            regular, "CHROME_PGID_POLL_INTERVAL", 0.01
        ), patch.object(regular, "_proc_has_live_pgid_member", return_value=None):
            worker.close()

        self.assertEqual(calls[0], (22222, signal.SIGKILL))
        self.assertIn((33333, signal.SIGTERM), calls)
        self.assertIn((33333, signal.SIGKILL), calls)
        self.assertLess(calls.index((22222, signal.SIGKILL)), calls.index((33333, signal.SIGTERM)))
        self.assertLess(calls.index((33333, signal.SIGTERM)), calls.index((33333, signal.SIGKILL)))

    def test_ipc_chrome_pgid_updates_respect_epoch_validation_and_closed_pgid(self):
        worker_code = (
            "import json, os, sys\n"
            "for line in sys.stdin:\n"
            "    job = json.loads(line)\n"
            "    ep = job['epoch']\n"
            "    frames = [\n"
            "        {'epoch': 'stale-epoch', 'chromePgidOnly': True, 'chromePgid': 99991},\n"
            "        {'epoch': ep, 'chromePgidOnly': True, 'chromePgid': 0},\n"
            "        {'epoch': ep, 'chromePgidOnly': True, 'chromePgid': 1},\n"
            "        {'epoch': ep, 'chromePgidOnly': True, 'chromePgid': -5},\n"
            "        {'epoch': ep, 'chromePgidOnly': True, 'chromePgid': True},\n"
            "        {'epoch': ep, 'chromePgidOnly': True, 'chromePgid': '12345'},\n"
            "        {'epoch': ep, 'chromePgidOnly': True, 'chromePgid': 44444},\n"
            "        {'epoch': ep, 'chromePgidOnly': True, 'chromePgid': 55555},\n"
            "        {'epoch': ep, 'chromePgidOnly': True, 'chromePgid': None, 'closedPgid': 44444},\n"
            "        {'epoch': ep, 'requestId': job['requestId'], 'result': {'ok': True}},\n"
            "    ]\n"
            "    for f in frames:\n"
            "        sys.stdout.write(json.dumps(f) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )
        worker = BrowserWorker(command=[sys.executable, "-u", "-c", worker_code], timeout=3)
        try:
            self.assertEqual(worker("alice", "post"), {"ok": True})
            with worker._chrome_pgid_lock:
                self.assertEqual(worker._chrome_pgids, {55555})
                active_epoch = worker._active_chrome_epoch

            # A delayed frame from a previous epoch must not mutate the active epoch.
            worker._observe_chrome_pgid(66666, expected_epoch="old-epoch")
            worker._observe_chrome_pgid(None, closed_pgid=55555, expected_epoch="old-epoch")
            with worker._chrome_pgid_lock:
                self.assertEqual(worker._chrome_pgids, {55555})

            # Clear before close so test does not signal synthetic PGID 55555.
            worker._observe_chrome_pgid(None, closed_pgid=55555, expected_epoch=active_epoch)
            with worker._chrome_pgid_lock:
                self.assertEqual(worker._chrome_pgids, set())
        finally:
            worker.close()

    def test_serve_emits_chrome_pgid_on_open_and_close_without_breaking_protocol(self):
        job = {"name": "alice", "kind": "post", "requestId": "req-1", "epoch": "ep-1"}
        out = io.StringIO()

        def run_query(name, kind, cursor, item_id):
            regular._report_chrome_pgid(54321)
            return {"ok": True}

        session = Mock(side_effect=run_query)
        session.browser = object()
        session.manual_required = False
        session.anonymous_manual_required = False
        session.policy.snapshot.return_value = {}
        session.lifecycle_snapshot.return_value = {"launches": 1}

        def close_session():
            regular._report_chrome_pgid(None, closed_pgid=54321)
            session.browser = None

        session.close.side_effect = close_session

        with patch("catalog_browser_worker.select.select", side_effect=[([1], [], []), ([1], [], [])]):
            serve(io.StringIO(json.dumps(job) + "\n"), out, session)

        rows = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(rows[0], {"epoch": "ep-1", "chromePgidOnly": True, "chromePgid": 54321})
        self.assertEqual(rows[1]["requestId"], "req-1")
        self.assertEqual(rows[1]["result"], {"ok": True})
        self.assertEqual(
            rows[2],
            {"epoch": "ep-1", "chromePgidOnly": True, "chromePgid": None, "closedPgid": 54321},
        )
        self.assertTrue(rows[3]["lifecycleOnly"])


class SigtermSystemExitInitCleanupTests(unittest.TestCase):
    def test_base_transport_closes_on_system_exit(self):
        closed = []

        class FailingTransport(catalog_browser.BrowserTransport):
            def open(self, name, cookies):
                raise SystemExit(0)

            def close(self):
                closed.append(True)

        with self.assertRaises(SystemExit) as caught:
            FailingTransport("alice", {})
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(closed, [True])

    def test_regular_transport_cleans_up_on_system_exit_at_every_open_stage(self):
        stages = ("sleep_after_xvfb", "wait_for_cdp", "connect_over_cdp", "navigate")
        for stage in stages:
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as profile:
                marker = Path(profile) / "renderer-alive"
                reported = []
                previous = set_chrome_pgid_callback(lambda pgid, closed=None: reported.append((pgid, closed)))
                real_popen = subprocess.Popen
                real_sleep = time.sleep
                display_proc = None
                chrome_proc = None

                def fake_popen(cmd, **kwargs):
                    nonlocal display_proc, chrome_proc
                    if cmd[0] == "Xvfb":
                        display_proc = real_popen(
                            [sys.executable, "-c", "import time; time.sleep(30)"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        return display_proc
                    chrome_proc = _spawn_leader_with_stubborn_child(marker, popen=real_popen)
                    _wait_for_file(marker, timeout=3.0)
                    return chrome_proc

                fake_context = Mock()
                fake_context.pages = []
                fake_page = Mock()
                fake_context.new_page.return_value = fake_page
                fake_remote = Mock()
                fake_remote.contexts = [fake_context]
                fake_engine = Mock()
                fake_engine.chromium.executable_path = "fake-chrome"
                if stage == "connect_over_cdp":
                    fake_engine.chromium.connect_over_cdp.side_effect = SystemExit(0)
                else:
                    fake_engine.chromium.connect_over_cdp.return_value = fake_remote

                fake_playwright = Mock()
                fake_playwright.sync_playwright.return_value.start.return_value = fake_engine
                modules = {"playwright": Mock(), "playwright.sync_api": fake_playwright}

                def fake_sleep(seconds):
                    if stage == "sleep_after_xvfb" and seconds == 0.5:
                        raise SystemExit(0)
                    real_sleep(seconds)

                def fake_wait_for_cdp(self_obj):
                    if stage == "wait_for_cdp":
                        raise SystemExit(0)

                def fake_navigate(self_obj, name):
                    if stage == "navigate":
                        raise SystemExit(0)

                try:
                    with patch.dict(os.environ, {"TIKTOK_CATALOG_PROFILE": profile}), patch.dict(
                        sys.modules, modules
                    ), patch.object(regular.subprocess, "Popen", side_effect=fake_popen), patch.object(
                        regular.time, "sleep", side_effect=fake_sleep
                    ), patch.object(
                        RegularBrowserTransport, "wait_for_cdp", fake_wait_for_cdp
                    ), patch.object(
                        RegularBrowserTransport, "guard_workers", Mock()
                    ), patch.object(
                        RegularBrowserTransport, "restore_cookies", Mock()
                    ), patch.object(
                        RegularBrowserTransport, "navigate", fake_navigate
                    ), patch.object(
                        regular, "CHROME_PGID_GRACE_SECONDS", 0.15
                    ):
                        with self.assertRaises(SystemExit) as caught:
                            RegularBrowserTransport("alice", {})
                        self.assertEqual(caught.exception.code, 0)

                    self.assertIsNotNone(display_proc)
                    self.assertIsNotNone(display_proc.poll(), f"Xvfb leaked at stage {stage}")

                    if stage != "sleep_after_xvfb":
                        self.assertIsNotNone(chrome_proc)
                        self.assertIsNotNone(chrome_proc.poll(), f"chrome leader leaked at stage {stage}")
                        deadline = time.monotonic() + 2.0
                        while time.monotonic() < deadline and _pgid_exists(chrome_proc.pid):
                            time.sleep(0.02)
                        self.assertFalse(
                            _pgid_exists(chrome_proc.pid),
                            f"chrome process group leaked at stage {stage}",
                        )
                        self.assertIn((chrome_proc.pid, None), reported)
                        self.assertIn((None, chrome_proc.pid), reported)

                    lease = ProfileLease(profile)
                    lease.close()
                    fake_engine.stop.assert_called_once()
                finally:
                    set_chrome_pgid_callback(previous)
                    if chrome_proc and _pgid_exists(chrome_proc.pid):
                        try:
                            os.killpg(chrome_proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    if display_proc and display_proc.poll() is None:
                        display_proc.kill()
                        display_proc.wait(timeout=2)

    def test_close_releases_xvfb_singletons_and_lease_when_interrupted_by_system_exit(self):
        for interrupt_point in ("engine_stop", "chrome_wait"):
            with self.subTest(interrupt_point=interrupt_point), tempfile.TemporaryDirectory() as folder:
                profile = Path(folder) / "profile"
                profile.mkdir()
                cache_dir = Path(folder) / "cache"
                cache_dir.mkdir()
                lease = ProfileLease(profile)
                display = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                chrome = Mock(pid=65440)
                chrome.poll.return_value = None
                lock = profile / "SingletonLock"
                lock.symlink_to(f"host-{chrome.pid}")
                owned = lease.chromium_links(chrome, "host")
                self.assertIn("SingletonLock", owned)

                if interrupt_point == "chrome_wait":
                    def interrupt_wait(timeout=None):
                        chrome.poll.return_value = -9
                        raise SystemExit(0)
                    chrome.wait.side_effect = interrupt_wait
                else:
                    chrome.poll.return_value = 0
                    chrome.wait.return_value = 0

                engine = Mock()
                if interrupt_point == "engine_stop":
                    engine.stop.side_effect = SystemExit(0)
                cache = Mock()
                browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
                browser.lifecycle = Mock()
                browser.context = browser.authenticated_context = Mock()
                browser.anonymous_context = None
                browser.remote = Mock()
                browser.engine = engine
                browser.chrome = chrome
                browser.display = display
                browser.cache = cache
                browser.owned_singletons = owned
                browser.lease = lease

                killpg_calls = []
                def fake_killpg(pgid, sig):
                    killpg_calls.append((pgid, sig))
                    if sig == 0:
                        raise ProcessLookupError

                try:
                    with patch("catalog_regular_browser.os.killpg", side_effect=fake_killpg):
                        with self.assertRaises(SystemExit) as caught:
                            browser.close()
                    self.assertEqual(caught.exception.code, 0)
                    self.assertIsNotNone(display.poll(), "Xvfb survived SystemExit during close()")
                    cache.cleanup.assert_called_once()
                    self.assertFalse(lock.is_symlink(), "SingletonLock was not cleared during interrupted close()")
                    if interrupt_point == "chrome_wait":
                        self.assertIn((65440, signal.SIGTERM), killpg_calls)
                        self.assertIn((65440, signal.SIGKILL), killpg_calls)
                    # Lease must be released so a new lease can be acquired immediately.
                    replacement = ProfileLease(profile)
                    replacement.close()
                    # Second close() must be an idempotent no-op.
                    browser.close()
                finally:
                    if display.poll() is None:
                        display.kill()
                        display.wait(timeout=2)


class RegularTransportProcessGroupCleanupTests(unittest.TestCase):
    def test_close_kills_remaining_process_group_even_when_chrome_leader_already_exited(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / "orphan-renderer"
            chrome = _spawn_leader_with_stubborn_child(marker, leader_exits_immediately=True)
            pgid = chrome.pid
            try:
                chrome.wait(timeout=3)
                self.assertIsNotNone(chrome.poll(), "leader should have exited first")
                self.assertIsNotNone(_wait_for_file(marker, timeout=3.0))
                self.assertTrue(_pgid_exists(pgid), "renderer should still be alive in chrome pgid")

                browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
                browser.chrome = chrome
                browser.display = browser.remote = browser.engine = None
                browser.context = browser.authenticated_context = browser.anonymous_context = None
                browser.lifecycle = browser.cache = browser.lease = None
                browser.owned_singletons = {}

                with patch.object(regular, "CHROME_PGID_GRACE_SECONDS", 0.2):
                    browser.close()

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and _pgid_exists(pgid):
                    time.sleep(0.02)
                self.assertFalse(_pgid_exists(pgid), "orphan renderer survived close() when leader exited early")
                before = marker.read_text()
                time.sleep(0.15)
                self.assertEqual(marker.read_text(), before)
            finally:
                if _pgid_exists(pgid):
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_close_sends_sigkill_when_leader_exits_within_timeout_but_renderer_survives(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / "stubborn-renderer"
            chrome = _spawn_leader_with_stubborn_child(marker, leader_exits_immediately=False)
            pgid = chrome.pid
            try:
                self.assertIsNone(chrome.poll(), "leader should still be running before close")
                self.assertIsNotNone(_wait_for_file(marker, timeout=3.0))

                browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
                browser.chrome = chrome
                browser.display = browser.remote = browser.engine = None
                browser.context = browser.authenticated_context = browser.anonymous_context = None
                browser.lifecycle = browser.cache = browser.lease = None
                browser.owned_singletons = {}

                with patch.object(regular, "CHROME_PGID_GRACE_SECONDS", 0.2):
                    browser.close()

                self.assertIsNotNone(chrome.poll())
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and _pgid_exists(pgid):
                    time.sleep(0.02)
                self.assertFalse(_pgid_exists(pgid), "stubborn renderer survived SIGTERM leader exit")
                before = marker.read_text()
                time.sleep(0.15)
                self.assertEqual(marker.read_text(), before)
            finally:
                if _pgid_exists(pgid):
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_close_does_not_sigkill_when_group_exits_cleanly_after_sigterm(self):
        chrome = Mock(pid=65432)
        chrome.poll.return_value = None
        chrome.wait.return_value = 0
        calls = []

        def fake_killpg(pgid, sig):
            calls.append((pgid, sig))
            if sig == 0:
                raise ProcessLookupError

        with patch("catalog_regular_browser.os.killpg", side_effect=fake_killpg):
            cleared = regular._terminate_chrome_process_group(chrome, grace_timeout=0.5, poll_interval=0.01)

        self.assertTrue(cleared)
        self.assertEqual(calls, [(65432, signal.SIGTERM), (65432, 0), (65432, 0)])

    def test_pgid_alive_ignores_zombie_only_proc_entries_and_terminate_pgid_stops_on_permission_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp)
            # Only a zombie process belongs to pgid 50000; an unrelated live process is in pgid 60000.
            z_entry = proc_root / "50001"
            z_entry.mkdir()
            (z_entry / "stat").write_text("50001 (chrome ) renderer) Z 1 50000 50000 0\n")
            other_entry = proc_root / "60001"
            other_entry.mkdir()
            (other_entry / "stat").write_text("60001 (other) S 1 60000 60000 0\n")

            with patch("catalog_regular_browser.os.killpg", return_value=None):
                self.assertFalse(regular._pgid_alive(50000, proc_root=proc_root))
                self.assertTrue(regular._pgid_alive(60000, proc_root=proc_root))

                # _terminate_chrome_process_group must treat zombie-only pgid as cleared so closed_pgid is reported.
                chrome = Mock(pid=50000)
                chrome.poll.return_value = 0
                self.assertTrue(regular._terminate_chrome_process_group(chrome, proc_root=proc_root))

            # Add a live member to pgid 50000 and confirm _pgid_alive becomes True.
            live_entry = proc_root / "50002"
            live_entry.mkdir()
            (live_entry / "stat").write_text("50002 (chrome-child) S 1 50000 50000 0\n")
            with patch("catalog_regular_browser.os.killpg", return_value=None):
                self.assertTrue(regular._pgid_alive(50000, proc_root=proc_root))

        # _terminate_pgid must return immediately on PermissionError without sleeping or sending SIGKILL.
        calls = []
        def deny(pgid, sig):
            calls.append((pgid, sig))
            raise PermissionError("operation not permitted")

        with patch("catalog_regular_browser.os.killpg", side_effect=deny), patch(
            "catalog_regular_browser.time.sleep"
        ) as sleeper:
            regular._terminate_pgid(50000, grace_timeout=2.0, poll_interval=0.05)

        self.assertEqual(calls, [(50000, signal.SIGTERM)])
        sleeper.assert_not_called()

    def test_close_handles_permission_and_lookup_errors_without_leaking_lease(self):
        for err in (ProcessLookupError, PermissionError):
            with self.subTest(err=err.__name__), tempfile.TemporaryDirectory() as folder:
                chrome = Mock(pid=65433)
                chrome.poll.return_value = 0
                browser = RegularBrowserTransport.__new__(RegularBrowserTransport)
                browser.chrome = chrome
                browser.display = browser.remote = browser.engine = None
                browser.context = browser.authenticated_context = browser.anonymous_context = None
                browser.lifecycle = browser.cache = None
                browser.owned_singletons = {}
                browser.lease = ProfileLease(folder)

                with patch("catalog_regular_browser.os.killpg", side_effect=err), patch.object(
                    regular, "CHROME_PGID_GRACE_SECONDS", 0.02
                ), patch.object(regular, "CHROME_PGID_KILL_SETTLE_SECONDS", 0.02), patch.object(
                    regular, "CHROME_PGID_POLL_INTERVAL", 0.005
                ):
                    browser.close()

                lease = ProfileLease(folder)
                lease.close()
