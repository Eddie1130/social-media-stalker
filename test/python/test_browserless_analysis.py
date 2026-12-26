import importlib.util
import io
import json
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "analyze-browserless.py"
SPEC = importlib.util.spec_from_file_location("browserless_analysis", SCRIPT)
analysis = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(analysis)


def report(kind, *samples):
    return analysis.analyze(io.StringIO("\n".join(json.dumps(s) for s in samples)), kind)


def snap(index, rows, **options):
    return {
        "utc": f"2026-12-25T{index:02}:00:00+00:00",
        "index": index, "hz": 100,
        "tiktok-catalog": {"rows": rows, "missing": 0, "empty": False, **options},
    }


DRIVER = ["driver", 2, 99, 100, 2048]


class BrowserlessAnalysisTest(unittest.TestCase):
    def test_units_swap_timestamp_window_and_allowlist(self):
        samples = []
        for i, mem in enumerate(("1GiB", "512MiB", "invalid")):
            samples.append({
                "at": 1700000000000 + i * 63000,
                "containers": {
                    "social-media-stalker-ig-watch-1": {
                        "cpuPerc": f"{i * 120}%", "memUsage": f"{mem} / 1GiB",
                    },
                    "private-container": {"memUsage": "1GiB"},
                },
                "system": {"memory": {"pswpin": i * 9, "pswpout": 4 - i}},
                "services": {"tt": {"streams": [{"kind": "private-kind", "ageMs": i}]}},
            })
        data = report("docker", *samples)
        self.assertNotIn("private", json.dumps(data))
        self.assertEqual(data["window"]["elapsed_s"], 126)
        self.assertFalse(data["window"]["span_reached"])
        ig = data["containers"]["ig-watch"]
        self.assertEqual(ig["ram_mib"]["median"], 768)
        self.assertEqual(ig["ram_mib"]["missing"], 1)
        self.assertEqual(ig["cpu_percent"]["p95"], 240)
        self.assertEqual(data["swap_pages"]["pswpin"], 18)
        self.assertIsNone(data["swap_pages"]["pswpout"])

    def test_browser_identity_pss_and_gaps(self):
        def browser(start, mib):
            return ["browser", 3, start, 100, mib * 1024]

        child = ["child", 4, 40, 100, 1024]
        data = report("pss",
                      snap(0, [DRIVER, browser(7, 2), child]),
                      snap(1, [DRIVER, browser(7, 3), child]),
                      snap(2, [DRIVER, browser(7, 4), child]),
                      snap(4, [DRIVER, browser(7, 100)], missing=1),
                      snap(5, [DRIVER]),
                      snap(6, [DRIVER, browser(8, 5)]))
        self.assertEqual(data["window"]["skipped_indices"], 1)
        tt = data["services"]["tiktok-catalog"]
        self.assertEqual(tt["browser_launches_lower_bound"], 1)
        self.assertEqual(tt["browser_mib"]["missing"], 1)
        self.assertEqual(tt["browser_mib"]["median"], 4)
        self.assertEqual(tt["browser_mib"]["max"], 5)
        self.assertEqual(tt["browser_present_samples"], 4)
        self.assertEqual(tt["when_present_mib"]["median"], 4.5)
        self.assertEqual(tt["longest_browser_run"]["slope_mib_h"], 1)
        self.assertEqual(tt["driver_mib"]["median"], 2)
        self.assertIsNone(data["services"]["ig-watch"]["browser_launches_lower_bound"])

    def test_viewer_cache_and_activity_not_inferred(self):
        sample = snap(0, [DRIVER])
        sample["archive-viewer"] = {
            "rows": [["python", 1, 2, 3, 4096]], "missing": 0, "empty": False,
            "memory_bytes": {"rss": 1048576, "cache": 3145728, "inactive_file": 1048576},
        }
        viewer = report("pss", sample)["services"]["archive-viewer"]
        self.assertEqual(viewer["python_mib"]["median"], 4)
        self.assertEqual(viewer["cache_mib"]["median"], 3)
        self.assertEqual(viewer["inactive_file_mib"]["median"], 1)
        self.assertIsNone(viewer["python_mib"]["slope_mib_h"])
        self.assertNotIn("browser_mib", viewer)

    def test_elapsed_target_does_not_hide_missing_process_samples(self):
        first = snap(0, [DRIVER])
        last = snap(1, [DRIVER])
        last.update(utc="2026-12-28T00:00:00Z", index=4320)
        window = report("pss", first, last)["window"]
        self.assertTrue(window["span_reached"])
        self.assertEqual(window["skipped_indices"], 4319)

    def test_longest_run_stops_when_browser_disappears_or_changes(self):
        browser = ["browser", 1, 50, 0, 1024]
        data = report("pss", snap(0, [browser]), snap(1, [browser]), snap(2, [DRIVER]),
                      snap(3, [browser]), snap(4, [["child", 9, 100, 0, 1024]]))
        tt = data["services"]["tiktok-catalog"]
        self.assertEqual(tt["longest_browser_run"]["valid"], 2)
        self.assertEqual(tt["browser_launches_lower_bound"], 0)
        self.assertEqual(tt["browser_mib"]["missing"], 1)

    def test_partial_or_unrecognized_input_cannot_be_treated_as_zero(self):
        sample = snap(1, [["private-role", 9, 8, 7, 6]])
        data = report("pss", sample, snap(2, [], empty=True), snap(3, [DRIVER], error="private"))
        self.assertNotIn("private", json.dumps(data))
        self.assertIsNone(data["services"]["tiktok-catalog"]["browser_mib"]["median"])
        for line in ("", "broken", "{}", '{"utc":"private"}', '[]'):
            with self.assertRaises(ValueError):
                analysis.analyze(io.StringIO(line), "pss")
        with self.assertRaises(ValueError):
            report("pss", snap(0, [DRIVER]), snap(0, [DRIVER]))
