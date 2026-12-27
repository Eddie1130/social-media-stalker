"""Isolated browser lifecycle IPC. No live profile, network, or credentials."""

import io
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tiktok'))
from catalog_browser_worker import serve
from catalog_metrics import validated_browser_lifecycle
from catalog_query import BrowserWorker


class LifecycleIPCTests(unittest.TestCase):
    def test_bounded_anonymous_fields_only(self):
        valid = {
            "launches": 1, "launchFailures": 0, "closeFailures": 0,
            "navigation": {"chrome_spawns": 1, "goto_attempts": 3, "goto_successes": 2},
            "closes": {"memory": 1}, "queries": {"post": {"pythonCpuMs": 17}},
            "supervisor": {"timeouts": 0},
        }
        copied = validated_browser_lifecycle(valid)
        self.assertEqual(copied, valid)
        copied["queries"]["post"]["pythonCpuMs"] = 999
        self.assertEqual(valid["queries"]["post"]["pythonCpuMs"], 17)
        for bad in (None, {"queries": []}, {"closes": {"private": 1}},
                    {"queries": {"post": {"caption": 1}}}, {"queries": {"alice": {}}},
                    {"navigation": {"url": 1}}, {"supervisor": {"target": 1}},
                    *({"launches": n} for n in (-1, True, "secret", 1.0, 2**53, {}))):
            with self.subTest(value=bad), self.assertRaisesRegex(
                    ValueError, "^TIKTOK_INVALID_BROWSER_LIFECYCLE$"):
                validated_browser_lifecycle(bad)

    def test_error_response_and_idle_close_emit_latest_snapshot(self):
        job = {"name": "alice", "kind": "post", "requestId": "1", "epoch": "a"}
        session = Mock(side_effect=RuntimeError("TIKTOK_ITEMS_INVALID"))
        session.manual_required = False
        session.policy.snapshot.return_value = {}
        session.lifecycle_snapshot.side_effect = lambda: {
            "launches": 1, "closes": {"idle": int(session.browser is None)}
        }
        session.idle.side_effect = lambda: setattr(session, "browser", None)
        out = io.StringIO()
        with patch("catalog_browser_worker.select.select", side_effect=[
            ([1], [], []), ([], [], []), ([], [], []), ([1], [], [])
        ]):
            serve(io.StringIO(json.dumps(job) + "\n"), out, session)
        rows = list(map(json.loads, out.getvalue().splitlines()))
        self.assertEqual(rows[0]["error"], "TIKTOK_ITEMS_INVALID")
        self.assertEqual(rows[0]["browserLifecycle"]["launches"], 1)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["browserLifecycle"]["closes"], {"idle": 1})

    def test_bad_or_stale_snapshot_cannot_change_totals_or_drop_result(self):
        worker = BrowserWorker()
        worker.epoch = "e"
        row = {"epoch": "e", "requestId": "r", "result": {"ok": True}}
        worker.results.put(dict(row, epoch="stale", browserLifecycle={"launches": 123}))
        with patch.object(worker, "submit", return_value="r"):
            for snapshot in ({"launches": 2}, {"launches": 2}, {"launches": 1},
                             {"supervisor": {"timeouts": 1}}, {"caption": "private"},
                             {"launches": 3}):
                worker.results.put(dict(row, browserLifecycle=snapshot))
                self.assertEqual(worker("alice", "post"), {"ok": True})
        self.assertEqual(worker.browser_lifecycle["launches"], 3)
        self.assertEqual(worker.browser_lifecycle["supervisor"]["invalidSnapshots"], 3)
        self.assertNotIn("private", json.dumps(worker.browser_lifecycle))

    def test_multiple_epochs_and_idle_updates_do_not_fill_result_queue(self):
        code = """
import json,sys
for line in sys.stdin:
    job=json.loads(line)
    print(json.dumps(dict(job, result={}, browserLifecycle={"launches":1})),flush=True)
    for i in range(1,21):
        print(json.dumps(dict(epoch=job['epoch'], lifecycleOnly=True,
                              browserLifecycle={"launches":1,"closes":{"idle":i}})),flush=True)
"""
        worker = BrowserWorker(command=[sys.executable, "-u", "-c", code], timeout=3)
        for epoch in (1, 2):
            try:
                self.assertEqual(worker("alice", "post"), {})
                until = time.monotonic() + 2
                while time.monotonic() < until:
                    worker.idle()
                    if worker.browser_lifecycle.get("closes", {}).get("idle") == 20 * epoch:
                        break
                    time.sleep(.01)
                self.assertEqual(worker.browser_lifecycle["closes"]["idle"], 20 * epoch)
                self.assertEqual(worker.browser_lifecycle["launches"], epoch)
                self.assertEqual(worker.browser_lifecycle["supervisor"]["starts"], epoch)
            finally:
                worker.close()

    def test_timeout_and_transport_are_distinct_from_browser_close(self):
        worker = BrowserWorker(command=[sys.executable, "-c", "import time;time.sleep(4)"], timeout=.15)
        try:
            with self.assertRaisesRegex(RuntimeError, "QUERY_TIMEOUT"):
                worker("alice", "post")
            worker.command = [sys.executable, "-c", "raise SystemExit(1)"]
            worker.timeout = 3
            with self.assertRaisesRegex(RuntimeError, "TRANSPORT_FAILED"):
                worker("alice", "post")
            counters = worker.browser_lifecycle["supervisor"]
            self.assertEqual(counters["timeouts"], 1)
            self.assertEqual(counters["disconnects"], 1)
            self.assertEqual(counters["starts"], 2)
        finally:
            worker.close()

    def test_idle_update_arriving_during_next_job_cannot_regress_its_reply(self):
        # First idle frame arrives after submit() drained the slot, but before
        # the newer response. Second frame represents the next idle period.
        code = """
import json,sys
for line in sys.stdin:
    job=json.loads(line)
    def idle(n):
        print(json.dumps(dict(epoch=job['epoch'], lifecycleOnly=True,
                              browserLifecycle={"launches":n})),flush=True)
    idle(1)
    print(json.dumps(dict(job, result={}, browserLifecycle={"launches":2})),flush=True)
    sys.stdin.readline()
    idle(3)
"""
        worker = BrowserWorker(command=[sys.executable, "-u", "-c", code], timeout=3)
        try:
            worker("alice", "post")
            worker.idle()
            self.assertEqual(worker.browser_lifecycle["launches"], 2)
            self.assertEqual(worker.browser_lifecycle["supervisor"]["invalidSnapshots"], 0)
            worker.proc.stdin.write("\n")
            worker.proc.stdin.flush()
            until = time.monotonic() + 2
            while time.monotonic() < until and worker.browser_lifecycle["launches"] != 3:
                time.sleep(.01)
            self.assertEqual(worker.browser_lifecycle["launches"], 3)
        finally:
            worker.close()
