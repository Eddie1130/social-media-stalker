import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch


def load_resolver_module():
    fake_pw = types.ModuleType("playwright")
    fake_sync = types.ModuleType("playwright.sync_api")
    fake_sync.sync_playwright = None
    fake_sync.TimeoutError = TimeoutError
    fake_pw.sync_api = fake_sync
    saved = {name: sys.modules.get(name) for name in ("playwright", "playwright.sync_api")}
    sys.modules["playwright"] = fake_pw
    sys.modules["playwright.sync_api"] = fake_sync
    try:
        path = Path(__file__).resolve().parents[2] / "tiktok/browser-resolver/resolver.py"
        spec = importlib.util.spec_from_file_location("tiktok_browser_resolver_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


class ResolverHeartbeatTests(unittest.TestCase):
    def test_only_overdue_work_is_unhealthy_and_exception_releases_slot(self):
        resolver = load_resolver_module()
        with patch.object(resolver.time, "monotonic", return_value=10) as clock:
            self.assertTrue(resolver.resolver_health()["ok"])
            with self.assertRaises(RuntimeError):
                with resolver.resolve_slot():
                    self.assertTrue(resolver.resolver_health()["ok"])
                    clock.return_value += resolver.RESOLVE_TIMEOUT_SECONDS
                    self.assertFalse(resolver.resolver_health()["ok"])
                    with patch.object(resolver.Handler, "send_json") as send:
                        handler = object.__new__(resolver.Handler)
                        handler.path = "/health"
                        handler.do_GET()
                        self.assertEqual(send.call_args.args[0], 503)
                    raise RuntimeError("browser failed")
            self.assertTrue(resolver.resolver_health()["ok"])
            self.assertFalse(resolver.RESOLVE_LOCK.locked())

    def test_transient_directory_and_open_errors_allow_retry(self):
        resolver = load_resolver_module()
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "health.json"
            for operation in ("pathlib.Path.mkdir", "os.open"):
                with patch(operation, side_effect=OSError):
                    self.assertFalse(resolver.write_health_atomic(target, {}))
            self.assertTrue(resolver.write_health_atomic(target, {"ok": True}))

    def test_write_health_atomic_and_heartbeat_thread(self):
        resolver = load_resolver_module()
        with tempfile.TemporaryDirectory() as folder:
            health_file = Path(folder) / "tiktok/resolver/health.json"
            self.assertFalse(resolver.write_health_atomic("", {"ok": True}))
            self.assertTrue(resolver.write_health_atomic(str(health_file), {"at": 1234, "phase": "running", "ok": True}))
            self.assertEqual(json.loads(health_file.read_text(encoding="utf-8")), {"at": 1234, "phase": "running", "ok": True})

            stop = threading.Event()
            thread = resolver.start_heartbeat(str(health_file), stop, interval=0.05)
            self.assertIsNotNone(thread)
            try:
                deadline = time.time() + 2.0
                data = None
                while time.time() < deadline:
                    data = json.loads(health_file.read_text(encoding="utf-8"))
                    if data.get("at", 0) > 1234:
                        break
                    time.sleep(0.02)
                self.assertEqual(data["phase"], "running")
                self.assertTrue(data["ok"])
                self.assertEqual(data["service"], "tiktok-browser-resolver")
                self.assertGreater(data["at"], 1234)
            finally:
                stop.set()
                thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
