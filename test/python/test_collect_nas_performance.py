import importlib.util
import json
import pathlib
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / 'scripts' / 'collect-nas-performance.py'
SPEC = importlib.util.spec_from_file_location('collect_nas_performance', SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class CollectNasPerformanceTest(unittest.TestCase):
    def test_only_trusted_numeric_lifecycle_counters_leave_health(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            health = root / 'state/tiktok/catalog/health.json'
            health.parent.mkdir(parents=True)
            counters = {'launches': 7, 'closes': {'memory': 5},
                        'reclaim': {'triggers': 3, 'parks': 2, 'failures': 1},
                        'queries': {'story': {'count': 23, 'pageReuses': 4}},
                        'supervisor': {'timeouts': 1}}
            for value in (counters, {'closes': {'private_name': 1}}, {'launches': 'private_name'},
                          {'reclaim': {'private_name': 1}}):
                health.write_text(json.dumps({'pending': 3, 'browserLifecycle': value}))
                result = MOD.collect(root)['services']['tt']
                self.assertEqual(result['pending'], 3)
                if value is counters:
                    self.assertEqual(result['browserLifecycle'], counters)
                else:
                    self.assertTrue(result['browserLifecycleInvalid'])
                    self.assertNotIn('private_name', json.dumps(result))

    def test_collect_anonymizes_targets_and_summarizes_x_and_tt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / 'data/control').mkdir(parents=True)
            (root / 'data/watch/x').mkdir(parents=True)
            (root / 'data/watch/tiktok/catalog').mkdir(parents=True)

            (root / 'data/control/health.json').write_text(json.dumps({
                'at': 1000, 'telegramOk': True, 'pollOk': True, 'pending': 3,
            }))
            (root / 'data/watch/health.json').write_text(json.dumps({
                'at': 1000, 'phase': 'idle', 'failures': 0,
            }))
            (root / 'data/watch/x/health.json').write_text(json.dumps({
                'at': 1000,
                'targets': [
                    {'username': 'secret_account_1', 'pending': 12, 'failures': 0, 'lastSuccess': 900},
                    {'username': 'secret_account_2', 'pending': 5, 'failures': 2, 'lastSuccess': 500},
                ],
                'pool': {'total': 3, 'active': 2, 'available': 2, 'degraded': False},
            }))
            (root / 'data/watch/tiktok/catalog/health.json').write_text(json.dumps({
                'at': 1000,
                'targets': {
                    'secret_tt_user': {'posts': {'consecutiveFailures': 0, 'lastSuccess': 800}},
                },
            }))

            sample = MOD.collect(root)
            serialized = json.dumps(sample)
            self.assertNotIn('secret_account_1', serialized)
            self.assertNotIn('secret_account_2', serialized)
            self.assertNotIn('secret_tt_user', serialized)

            x = sample['services']['x']
            self.assertEqual(x['targetCount'], 2)
            self.assertEqual(x['pendingTotal'], 17)
            self.assertEqual(x['failingTargets'], 1)
            self.assertEqual(x['pool']['active'], 2)
            self.assertEqual(len(sample['services']['tt']['streams']), 1)

    def test_collect_system_reads_mock_proc(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            proc = root / 'proc'
            proc.mkdir()
            (proc / 'meminfo').write_text(
                'MemTotal:       5914624 kB\nMemAvailable:   1970000 kB\nSwapTotal:      2097148 kB\nSwapFree:        460000 kB\n'
            )
            (proc / 'vmstat').write_text('pswpin 100\npswpout 250\n')
            (proc / 'diskstats').write_text(
                '   8       0 sda 10 0 200 5 30 0 400 12 0 15 17 0 0 0 0\n'
                '   7       0 loop0 1 0 2 0 0 0 0 0 0 0 0 0 0 0 0\n'
            )
            sample = MOD.collect(root, include_system=True, proc=proc)
            self.assertEqual(sample['system']['memory']['MemTotal'], 5914624)
            self.assertEqual(sample['system']['memory']['pswpout'], 250)
            self.assertIn('sda', sample['system']['disks'])
            self.assertNotIn('loop0', sample['system']['disks'])


if __name__ == '__main__':
    unittest.main()
