from concurrent.futures import ThreadPoolExecutor
import errno
import importlib.util
import json
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch, Mock
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location('tiktok_worker', Path(__file__).resolve().parents[2] / 'tiktok/worker.py')
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)

err_spec = importlib.util.spec_from_file_location('tiktok_catalog_errors', Path(__file__).resolve().parents[2] / 'tiktok/catalog_errors.py')
catalog_errors = importlib.util.module_from_spec(err_spec)
err_spec.loader.exec_module(catalog_errors)


class TikTokWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.patches = [patch.object(w, 'ROOT', self.root / 'downloads'), patch.object(w, 'STATE', self.root / 'state')]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_notice_prefers_live_delivery_wal_over_stale_json(self):
        with patch.object(w, 'CONTROL', self.root):
            database = self.root / 'delivery.sqlite'
            db = sqlite3.connect(database)
            self.addCleanup(db.close)
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE roots(scope TEXT PRIMARY KEY, value TEXT)')
            notices = {json.dumps(['1', 'issue']): {'resolved': False}}
            db.execute('INSERT INTO roots VALUES (?,?)', ('tiktok', json.dumps({'notices': notices})))
            db.commit()
            self.assertTrue(w.has_unresolved_notice('issue'))
            (self.root / 'tiktok').mkdir()
            (self.root / 'tiktok/x-delivery.json').write_text(json.dumps({'notices': notices}))
            db.execute("UPDATE roots SET value='{}'")
            db.commit()
            self.assertFalse(w.has_unresolved_notice('issue'))

    def test_subscription_union_and_revocation(self):
        s = {'allowedIds': ['100', '200'], 'users': {uid: {'tiktokTargets': {'alice': {'generation': uid}}} for uid in ['100', '200']}}
        self.assertEqual(len(w.subscriptions(s)['alice']), 2)
        s['allowedIds'] = ['200']
        self.assertEqual(w.subscriptions(s)['alice'][0]['userId'], '200')
        s['users']['200']['tiktokTargets'] = {}
        self.assertEqual(w.subscriptions(s), {})

    def test_live_message_uses_room_id_and_jst(self):
        self.assertEqual(w.live_message('alice', '123', 57600000),
                         '@alice\n[TikTok Live]\n123\n1970-01-02 01:00:00 JST\nhttps://www.tiktok.com/@alice/live')
        self.assertEqual(w.live_message('alice', '123', 57600000, recording=True),
                         '@alice\n[TikTok Live Recording]\n123\n1970-01-02 01:00:00 JST\nhttps://www.tiktok.com/@alice/live')

    def test_cookie_dictionary_and_browser_array_without_exposing_values(self):
        file = self.root / 'cookies.json'
        for raw in ({'example': 'private'}, [{'name': 'example', 'value': 'private'}]):
            file.write_text(json.dumps(raw))
            with patch.dict(w.os.environ, {'TIKTOK_COOKIE_FILE': str(file)}):
                self.assertEqual(set(w.cookies()), {'example'})
        file.write_text('42')
        with patch.dict(w.os.environ, {'TIKTOK_COOKIE_FILE': str(file)}):
            with self.assertRaises(ValueError):
                w.cookies()

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg unavailable')
    def test_real_mp4_remux_and_durable_video_event(self):
        folder = w.ROOT / 'tiktok/alice/live'
        folder.mkdir(parents=True)
        source = folder / '20261114_120000_JST_123_hls.ts'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=128x128:rate=10', '-t', '2', '-c:v', 'mpeg2video', '-f', 'mpegts', str(source)], check=True)
        dest = folder / '20261114_120000_JST_123.mp4'
        job = {'source': str(source), 'dest': str(dest), 'username': 'alice', 'recipients': [{'userId': '100', 'generation': 'test'}], 'at': 1000}
        w.finalize(job)
        self.assertGreater(dest.stat().st_size, 4096)
        self.assertFalse(source.exists())
        event = next(e for e in (json.loads(p.read_text()) for p in (w.STATE / 'events').glob('*.json')) if e['kind'] == 'video')
        self.assertEqual(event['kind'], 'video')
        self.assertEqual(event['text'], '@alice\n[TikTok Live]\n—\n1970-01-01 09:00:01 JST\nhttps://www.tiktok.com/@alice/live')
        self.assertEqual(event['files'], [str(dest.relative_to(w.ROOT))])

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg unavailable')
    def test_real_split_preserves_full_mp4_and_caps_every_part(self):
        folder = w.ROOT / 'tiktok/alice/live'
        folder.mkdir(parents=True)
        source = folder / 'recording.ts'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=128x128:rate=10', '-t', '10', '-c:v', 'mpeg2video', '-g', '5', '-f', 'mpegts', str(source)], check=True)
        dest = folder / 'recording.mp4'
        job = {'source': str(source), 'dest': str(dest), 'username': 'alice', 'recipients': [], 'at': 1000}
        w.finalize(job, limit=60000)
        self.assertGreater(dest.stat().st_size, 60000)
        event = next(e for e in (json.loads(p.read_text()) for p in (w.STATE / 'events').glob('*.json')) if e['kind'] == 'video')
        self.assertGreater(len(event['files']), 1)
        self.assertTrue(all((w.ROOT / f).stat().st_size <= 60000 for f in event['files']))

    def test_start_cleanup_is_durable_and_scoped_to_recording(self):
        job = {'username': 'alice', 'recipients': [], 'at': 1000,
               'dest': str(self.root / 'recording.mp4')}
        w.cleanup_recording_start(job)
        w.cleanup_recording_start(job)
        events = list((w.STATE / 'events').glob('*.json'))
        self.assertEqual(len(events), 1)
        event = json.loads(events[0].read_text())
        self.assertEqual(event['noticeKey'], 'recording-start:alice:1000')
        self.assertEqual(event['noticeKind'], 'recovery')

    def test_failed_conversion_keeps_original(self):
        source = self.root / 'broken.ts'
        source.write_bytes(b'preserve me')
        job = {'source': str(source), 'dest': str(self.root / 'out.mp4')}
        with patch.object(w, 'run_tool', side_effect=RuntimeError('failed')):
            with self.assertRaises(RuntimeError):
                w.finalize(job)
        self.assertTrue(source.exists())

    def test_processing_waits_three_attempts_and_persists_failure_count(self):
        file = w.STATE / 'processing/test.json'
        w.atomic(file, {'username': 'alice', 'recipients': []})
        jobs = queue.Queue()
        jobs.put(file)
        stop = Mock()
        stop.is_set.return_value = False

        def fail(_job):
            if _job.get('failures', 0) >= 3:
                stop.is_set.return_value = True
                return
            raise TimeoutError()

        with patch.object(w, 'PROCESSING', jobs), patch.object(w, 'PROCESS_STOP', stop), \
                patch.object(w, 'STOP', Mock(is_set=Mock(return_value=False))), \
                patch.object(w, 'finalize', side_effect=fail), patch.object(w, 'emit') as emit:
            w.processing()
        self.assertEqual(emit.call_count, 2)
        self.assertEqual(emit.call_args_list[0].kwargs['notice_kind'], 'error')
        self.assertEqual(emit.call_args_list[1].kwargs['notice_kind'], 'recovery')
        self.assertEqual(emit.call_args_list[0].kwargs['notice_key'], emit.call_args_list[1].kwargs['notice_key'])
        self.assertFalse(file.exists())

    def test_link_records_without_subscription_and_routes_to_requester(self):
        self.assert_live_link_records('123')

    def test_link_uses_verified_room_when_username_has_no_room(self):
        self.assert_live_link_records(None, room_owner='Alice')

    def test_link_does_not_record_a_room_owned_by_another_account(self):
        self.assert_live_link_records(None, room_owner='bob', expect_recording=False)

    def assert_live_link_records(self, username_room, room_owner=None, expect_recording=True):
        job = {'id': '100-1-0', 'userId': '100', 'name': 'alice', 'room': '123',
               'url': 'https://vt.tiktok.com/test/', 'at': 1}
        config = {'allowedIds': ['100'], 'users': {'100': {}}, 'tiktokRequests': {job['id']: job}}
        pending = w.STATE / 'live-requests' / (job['id'] + '.json')
        w.atomic(pending, job)
        api = Mock()
        api.get_room_id_from_user.return_value = username_room
        api.get_user_from_room_id.return_value = room_owner
        api.is_room_alive.return_value = True
        class Base:
            def __init__(self, config):
                self.tiktok = api
            def start_recording(self, name, room):
                source = self._build_output_path(name)
                Path(source).write_bytes(b'x' * 4096)
                self.finalize(source)
        modules = {'core.tiktok_recorder': SimpleNamespace(TikTokRecorder=Base),
                   'utils.custom_exceptions': SimpleNamespace(UserLiveError=ValueError, LiveNotFound=LookupError),
                   'utils.enums': SimpleNamespace(TikTokError=SimpleNamespace(USER_NOT_CURRENTLY_LIVE='offline'))}
        with patch.dict(sys.modules, modules), patch.object(w, 'settings', return_value=config), patch.object(w, 'PROCESSING', queue.Queue()):
            w.record_account('alice', {})
        self.assertFalse(pending.exists())
        if username_room is None:
            api.get_user_from_room_id.assert_called_once_with('123')
        if not expect_recording:
            api.is_room_alive.assert_not_called()
            self.assertFalse(list((w.STATE / 'processing').glob('*.json')))
            return
        api.is_room_alive.assert_called_once_with('123')
        result = json.loads(next((w.STATE / 'processing').glob('*.json')).read_text())
        self.assertEqual(result['recipients'], [w.manual_recipient(job)])
        self.assertEqual(w.subscriptions(config), {})

    def run_live_monitor(self, outcomes):
        recipients = {'allowedIds': ['100'], 'users': {'100': {
            'tiktokTargets': {'alice': {'generation': 'test'}}}}}
        api = Mock()
        api.get_room_id_from_user.return_value = '123'
        api.is_room_alive.side_effect = outcomes

        class BaseRecorder:
            def __init__(self, _config):
                self.tiktok = api

        class UserLiveError(Exception):
            pass

        class LiveNotFound(Exception):
            pass

        modules = {
            'core.tiktok_recorder': SimpleNamespace(TikTokRecorder=BaseRecorder),
            'utils.custom_exceptions': SimpleNamespace(UserLiveError=UserLiveError, LiveNotFound=LiveNotFound),
            'utils.enums': SimpleNamespace(TikTokError=SimpleNamespace(USER_NOT_CURRENTLY_LIVE='offline')),
        }
        stop = Mock()
        ticks = []
        stop.is_set.side_effect = lambda: len(ticks) >= len(outcomes)
        stop.wait.side_effect = lambda _seconds: ticks.append(1)
        with patch.dict(sys.modules, modules), patch.object(w, 'STOP', stop), \
                patch.object(w, 'settings', return_value=recipients), patch.object(w, 'emit') as emit:
            w.record_account('alice', {})
        return emit

    def test_live_monitor_waits_three_failures_then_recovers_once(self):
        emit = self.run_live_monitor([TimeoutError(), TimeoutError(), TimeoutError(), False])
        self.assertEqual(emit.call_count, 2)
        self.assertIn('失敗', emit.call_args_list[0].args[2])
        self.assertIn('恢復', emit.call_args_list[1].args[2])

    def test_live_monitor_two_failures_recover_silently(self):
        emit = self.run_live_monitor([TimeoutError(), TimeoutError(), False, TimeoutError()])
        self.assertEqual(emit.call_count, 0)

    def test_live_monitor_captcha_is_immediate(self):
        emit = self.run_live_monitor([RuntimeError('TIKTOK_CAPTCHA_REQUIRED')])
        self.assertEqual(emit.call_count, 1)

    def test_recover_captures_does_not_overwrite_existing_processing_job(self):
        folder = w.ROOT / 'tiktok/alice/live'
        folder.mkdir(parents=True)
        existing = w.STATE / 'processing/alice.json'
        previous_stem = w.STATE / 'processing/TK_alice_2026.01.01_10-00-00_alice.json'
        w.atomic(existing, {'username': 'alice', 'dest': str(folder / 'old.mp4')})
        w.atomic(previous_stem, {'username': 'alice', 'dest': str(folder / 'TK_alice_2026.01.01_10-00-00.mp4')})
        source = folder / 'TK_alice_2026.01.01_12-00-00_flv.mp4'
        source.write_bytes(b'x' * 8192)
        dest = folder / 'TK_alice_2026.01.01_12-00-00.mp4'
        capture = w.STATE / 'captures/alice.json'
        w.atomic(capture, {
            'source': str(source),
            'dest': str(dest),
            'username': 'alice',
            'recipients': [{'userId': '100', 'generation': 'gen1'}],
            'at': 1000,
            'room': '123',
        })
        config = {'version': 1, 'allowedIds': ['100'], 'users': {'100': {}}, 'tiktokRequests': {}}
        with patch.object(w, 'settings', return_value=config):
            w.recover_captures()
        self.assertFalse(capture.exists())
        self.assertEqual(json.loads(existing.read_text())['dest'], str(folder / 'old.mp4'))
        self.assertEqual(json.loads(previous_stem.read_text())['dest'], str(folder / 'TK_alice_2026.01.01_10-00-00.mp4'))
        recovered = w.STATE / 'processing/TK_alice_2026.01.01_12-00-00_alice.json'
        self.assertTrue(recovered.is_file())
        self.assertEqual(json.loads(recovered.read_text())['dest'], str(dest))

    def test_video_duration_reuses_links_and_retries_invalid_probes(self):
        file = self.root / 'clip.mp4'
        alias = self.root / 'alias.mp4'
        file.write_bytes(b'clip')
        alias.hardlink_to(file)
        with patch.object(w.subprocess, 'check_output', side_effect=[b'nan', b'3.25', b'4.5']) as probe:
            with self.assertRaises(ValueError):
                w.video_duration(file)
            self.assertEqual(w.video_duration(file), 3.25)
            self.assertEqual(w.video_duration(alias), 3.25)
            self.assertEqual(probe.call_count, 2)
            file.write_bytes(b'longer')
            self.assertEqual(w.video_duration(alias), 4.5)
            self.assertEqual(probe.call_count, 3)

    def test_video_duration_rejects_invalid_values_and_denied_cache_hits(self):
        file = self.root / 'clip.mp4'
        file.write_bytes(b'clip')
        invalid = [b'0', b'-2', b'inf', b'nan', b'N/A']
        with patch.object(w.subprocess, 'check_output', side_effect=invalid + [b'1.5']) as probe:
            for value in invalid:
                with self.subTest(value=value), self.assertRaises(ValueError):
                    w.video_duration(file)
            self.assertEqual(w.video_duration(file), 1.5)
            with patch.object(w.os, 'access', return_value=False), self.assertRaises(PermissionError) as denied:
                w.video_duration(file)
            self.assertEqual(denied.exception.errno, errno.EACCES)
            self.assertEqual(probe.call_count, len(invalid) + 1)

    def test_video_duration_missing_and_access_denied_preserve_errno_and_classification(self):
        missing = self.root / 'missing.mp4'
        cached = self.root / 'cached.mp4'
        cached.write_bytes(b'clip')
        with patch.object(w, '_durations', w.OrderedDict()), patch.object(
                w.subprocess, 'check_output', return_value=b'2.5') as probe:
            with self.assertRaises(FileNotFoundError) as missing_err:
                w.video_duration(missing)
            self.assertEqual(missing_err.exception.errno, errno.ENOENT)
            self.assertTrue(w.needs_attention(missing_err.exception))
            self.assertEqual(
                catalog_errors.classify_failure(missing_err.exception),
                catalog_errors.Failure('parse_contract', 'TIKTOK_PROVIDER_FAILED', False),
            )
            self.assertEqual(catalog_errors.safe_diagnostic(missing_err.exception)['errno'], errno.ENOENT)
            self.assertEqual(probe.call_count, 0)

            self.assertEqual(w.video_duration(cached), 2.5)
            self.assertEqual(probe.call_count, 1)

            with patch.object(w.os, 'access', return_value=False), self.assertRaises(PermissionError) as mocked_denied:
                w.video_duration(cached)
            self.assertEqual(mocked_denied.exception.errno, errno.EACCES)
            self.assertTrue(w.needs_attention(mocked_denied.exception))
            self.assertEqual(
                catalog_errors.classify_failure(mocked_denied.exception),
                catalog_errors.Failure('storage', 'TIKTOK_STORAGE_FAILED', False),
            )
            self.assertEqual(catalog_errors.safe_diagnostic(mocked_denied.exception)['errno'], errno.EACCES)
            self.assertEqual(probe.call_count, 1)

            if hasattr(os, 'geteuid') and os.geteuid() != 0:
                cached.chmod(0o000)
                try:
                    with self.assertRaises(PermissionError) as real_denied:
                        w.video_duration(cached)
                finally:
                    cached.chmod(0o600)
                self.assertEqual(real_denied.exception.errno, errno.EACCES)
                self.assertTrue(w.needs_attention(real_denied.exception))
                self.assertEqual(
                    catalog_errors.classify_failure(real_denied.exception),
                    catalog_errors.Failure('storage', 'TIKTOK_STORAGE_FAILED', False),
                )
                self.assertEqual(probe.call_count, 1)

            self.assertEqual(w.video_duration(cached), 2.5)
            self.assertEqual(probe.call_count, 1)

            cached.unlink()
            with self.assertRaises(FileNotFoundError) as deleted_err:
                w.video_duration(cached)
            self.assertEqual(deleted_err.exception.errno, errno.ENOENT)
            self.assertTrue(w.needs_attention(deleted_err.exception))
            self.assertEqual(probe.call_count, 1)

    def test_video_duration_lru_refreshes_hits(self):
        files = [self.root / f'{index}.mp4' for index in range(257)]
        with patch.object(w, '_durations', w.OrderedDict()), patch.object(
                w.subprocess, 'check_output', return_value=b'3') as probe:
            for file in files[:-1]:
                file.touch()
                w.video_duration(file)
            w.video_duration(files[0])
            files[-1].touch()
            w.video_duration(files[-1])
            self.assertEqual(len(w._durations), 256)
            w.video_duration(files[0])
            self.assertEqual(probe.call_count, 257)
            w.video_duration(files[1])
            self.assertEqual(probe.call_count, 258)

    def test_video_duration_slow_probe_only_blocks_its_own_links(self):
        first, alias, other = [self.root / name for name in ('first', 'alias', 'other')]
        first.write_bytes(b'first')
        alias.hardlink_to(first)
        other.write_bytes(b'other')
        started, release = threading.Event(), threading.Event()

        def probe_file(args, **kwargs):
            if args[-1] == str(first):
                started.set()
                self.assertTrue(release.wait(10))
                return b'4'
            return b'7'

        with patch.object(w.subprocess, 'check_output', side_effect=probe_file) as probe, ThreadPoolExecutor(3) as pool:
            slow = pool.submit(w.video_duration, first)
            try:
                self.assertTrue(started.wait(3))
                waiting = pool.submit(w.video_duration, alias)
                self.assertEqual(pool.submit(w.video_duration, other).result(timeout=3), 7)
            finally:
                release.set()
            self.assertEqual(slow.result(), 4)
            self.assertEqual(waiting.result(), 4)
            self.assertEqual(probe.call_count, 2)

    def test_finalize_accepts_valid_short_tail_segment_without_infinite_resplit(self):
        folder = w.ROOT / 'tiktok/alice/live'
        folder.mkdir(parents=True)
        source = folder / 'recording.ts'
        source.write_bytes(b'x' * 8192)
        dest = folder / 'recording.mp4'
        dest.write_bytes(b'y' * 120000)
        job = {'source': str(source), 'dest': str(dest), 'username': 'alice', 'recipients': [], 'at': 1000}
        parts_dir = folder / 'recording_parts'
        split_calls = []

        def fake_run_tool(args):
            split_calls.append(args)
            (parts_dir / '0000.mp4').write_bytes(b'a' * 50000)
            (parts_dir / '0001.mp4').write_bytes(b'b' * 50000)
            # Final trailing segment is shorter than 4096 bytes but non-empty.
            (parts_dir / '0002.mp4').write_bytes(b'c' * 1200)

        with patch.object(w.subprocess, 'check_output', return_value=b'30.0\n'), \
                patch.object(w, 'run_tool', side_effect=fake_run_tool):
            w.finalize(job, limit=60000)
        self.assertEqual(len(split_calls), 1)
        event = next(e for e in (json.loads(p.read_text()) for p in (w.STATE / 'events').glob('*.json')) if e['kind'] == 'video')
        self.assertEqual(len(event['files']), 3)
        self.assertFalse(source.exists())

    def test_finalize_cleans_part_file_on_remux_failure(self):
        folder = w.ROOT / 'tiktok/alice/live'
        folder.mkdir(parents=True)
        source = folder / 'broken.ts'
        source.write_bytes(b'preserve me')
        dest = folder / 'broken.mp4'
        part = dest.with_suffix('.part.mp4')
        job = {'source': str(source), 'dest': str(dest), 'username': 'alice', 'recipients': [], 'at': 1000}

        def write_tiny_part(args):
            Path(args[-1]).write_bytes(b'tiny')

        with patch.object(w, 'run_tool', side_effect=write_tiny_part):
            with self.assertRaisesRegex(ValueError, 'TIKTOK_MP4_INCOMPLETE'):
                w.finalize(job)
        self.assertFalse(part.exists())
        self.assertTrue(source.exists())

    def test_processing_uses_exponential_backoff(self):
        file = w.STATE / 'processing/backoff.json'
        w.atomic(file, {'username': 'alice', 'recipients': []})
        jobs = queue.Queue()
        jobs.put(file)
        process_stop = Mock()
        process_stop.is_set.return_value = False
        waits = []

        def fake_wait(delay):
            waits.append(delay)
            if len(waits) >= 5:
                process_stop.is_set.return_value = True

        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = fake_wait
        with patch.object(w, 'PROCESSING', jobs), patch.object(w, 'PROCESS_STOP', process_stop), \
                patch.object(w, 'STOP', stop), patch.object(w, 'finalize', side_effect=TimeoutError()), \
                patch.object(w, 'emit'):
            w.processing()
        self.assertEqual(waits, [30, 60, 120, 240, 300])

    def test_record_account_cleans_invalid_capture_on_live_not_found(self):
        job = {'id': '100-1-0', 'userId': '100', 'name': 'alice', 'room': '123',
               'url': 'https://vt.tiktok.com/test/', 'at': 1}
        config = {'allowedIds': ['100'], 'users': {'100': {}}, 'tiktokRequests': {job['id']: job}}
        pending = w.STATE / 'live-requests' / (job['id'] + '.json')
        w.atomic(pending, job)
        api = Mock()
        api.get_room_id_from_user.return_value = '123'
        api.is_room_alive.return_value = True

        class LiveNotFound(Exception):
            pass

        class Base:
            def __init__(self, _config):
                self.tiktok = api

            def start_recording(self, name, _room):
                source = self._build_output_path(name)
                Path(source).write_bytes(b'tiny')
                raise LiveNotFound('offline')

        modules = {
            'core.tiktok_recorder': SimpleNamespace(TikTokRecorder=Base),
            'utils.custom_exceptions': SimpleNamespace(UserLiveError=ValueError, LiveNotFound=LiveNotFound),
            'utils.enums': SimpleNamespace(TikTokError=SimpleNamespace(USER_NOT_CURRENTLY_LIVE='offline')),
        }
        with patch.dict(sys.modules, modules), patch.object(w, 'settings', return_value=config):
            w.record_account('alice', {})
        self.assertFalse((w.STATE / 'captures/alice.json').exists())

    def test_browser_resolver_sanitizes_logs_cleans_stale_singletons_and_blocks_heavy_routes(self):
        import contextlib
        import io
        import os
        import socket

        resolver_path = Path(__file__).resolve().parents[2] / 'tiktok/browser-resolver/resolver.py'
        fake_pw = SimpleNamespace(sync_playwright=Mock(), TimeoutError=TimeoutError)
        with patch.dict(sys.modules, {'playwright': SimpleNamespace(sync_api=fake_pw), 'playwright.sync_api': fake_pw}):
            res_spec = importlib.util.spec_from_file_location('tiktok_browser_resolver', resolver_path)
            resolver = importlib.util.module_from_spec(res_spec)
            res_spec.loader.exec_module(resolver)

        # 1. Stale singletons are cleaned, while active local SingletonLock is preserved.
        profile = self.root / 'profile'
        profile.mkdir()
        (profile / 'SingletonLock').symlink_to('old-container-999999')
        (profile / 'SingletonCookie').symlink_to('12345')
        (profile / 'SingletonSocket').symlink_to('/tmp/stale.sock')
        resolver.clear_stale_singletons(profile)
        self.assertFalse((profile / 'SingletonLock').is_symlink())
        self.assertFalse((profile / 'SingletonCookie').is_symlink())
        self.assertFalse((profile / 'SingletonSocket').is_symlink())

        active_lock = profile / 'SingletonLock'
        active_lock.symlink_to(f'{socket.gethostname()}-{os.getpid()}')
        resolver.clear_stale_singletons(profile)
        self.assertTrue(active_lock.is_symlink())

        # 2. Route filter blocks images, fonts, media, and stream segments while allowing API/scripts.
        self.assertTrue(resolver.should_abort_request('image', 'https://cdn.example/pic.jpg'))
        self.assertTrue(resolver.should_abort_request('font', 'https://cdn.example/a.woff2'))
        self.assertTrue(resolver.should_abort_request('media', 'https://pull.tiktokcdn.com/live.flv'))
        self.assertTrue(resolver.should_abort_request('xhr', 'https://pull.tiktokcdn.com/live.m3u8'))
        self.assertFalse(resolver.should_abort_request('document', 'https://www.tiktok.com/@target_user/live'))
        self.assertFalse(resolver.should_abort_request('fetch', 'https://webcast.tiktok.com/webcast/room/enter/'))

        # 3. Handler stdout logs must never expose the target username.
        handler = resolver.Handler.__new__(resolver.Handler)
        handler.path = '/resolve?user=target_user'
        sent = []
        handler.send_json = lambda status, payload: sent.append((status, payload))
        output = io.StringIO()
        with patch.object(resolver, 'resolve_live', return_value={
            'ok': True, 'user': 'target_user', 'source': 'room_enter', 'count': 1, 'urls': []
        }), contextlib.redirect_stdout(output):
            handler.do_GET()
        self.assertEqual(sent[0][0], 200)
        self.assertNotIn('target_user', output.getvalue())

    def _load_vendor_recorder(self):
        import logging

        class FakeUserLiveError(Exception):
            pass

        class FakeLiveNotFound(Exception):
            pass

        class FakeTikTokRecorderError(Exception):
            pass

        class FakeTikRecUnavailableError(Exception):
            pass

        class FakeRequestException(Exception):
            def __init__(self, message='', response=None):
                super().__init__(message)
                self.response = response

        test_logger = logging.getLogger('test.tiktok.recorder')
        fake_modules = {
            'requests': SimpleNamespace(RequestException=FakeRequestException, get=Mock()),
            'upload': SimpleNamespace(),
            'upload.telegram': SimpleNamespace(Telegram=Mock()),
            'core': SimpleNamespace(),
            'core.tiktok_api': SimpleNamespace(TikTokAPI=Mock()),
            'utils': SimpleNamespace(),
            'utils.logger_manager': SimpleNamespace(logger=test_logger),
            'utils.recorder_config': SimpleNamespace(RecorderConfig=object),
            'utils.video_management': SimpleNamespace(VideoManagement=Mock()),
            'utils.custom_exceptions': SimpleNamespace(
                LiveNotFound=FakeLiveNotFound,
                UserLiveError=FakeUserLiveError,
                TikTokRecorderError=FakeTikTokRecorderError,
                TikRecUnavailableError=FakeTikRecUnavailableError,
            ),
            'utils.enums': SimpleNamespace(
                Mode=SimpleNamespace(AUTOMATIC='automatic', MANUAL='manual', FOLLOWERS='followers'),
                Error=SimpleNamespace(CONNECTION_CLOSED_AUTOMATIC='closed'),
                TimeOut=SimpleNamespace(ONE_MINUTE=60, CONNECTION_CLOSED=1),
                StatusCode=SimpleNamespace(OK=200, REDIRECT=302, MOVED=301),
                TikTokError=SimpleNamespace(
                    USER_NOT_CURRENTLY_LIVE='The user is not hosting a live stream at the moment.',
                    RETRIEVE_LIVE_URL='Unable to retrieve live streaming url.',
                    LIVE_RESTRICTION='LIVE restriction',
                    ACCOUNT_PRIVATE='private',
                    ACCOUNT_PRIVATE_FOLLOW='private follow',
                    USERNAME_ERROR='username error',
                    INVALID_TIKTOK_LIVE_URL='invalid url',
                    COUNTRY_BLACKLISTED='country blacklisted',
                    COUNTRY_BLACKLISTED_AUTO_MODE='country blacklisted auto',
                    COUNTRY_BLACKLISTED_FOLLOWERS_MODE='country blacklisted followers',
                    WAF_BLOCKED='waf blocked',
                ),
            ),
            'http_utils': SimpleNamespace(),
            'http_utils.http_client': SimpleNamespace(HttpClient=Mock()),
        }
        rec_path = Path(__file__).resolve().parents[2] / 'tiktok/vendor/tiktok_recorder.py'
        api_path = Path(__file__).resolve().parents[2] / 'tiktok/vendor/tiktok_api.py'
        with patch.dict(sys.modules, fake_modules):
            rec_spec = importlib.util.spec_from_file_location('vendor_tiktok_recorder', rec_path)
            rec_mod = importlib.util.module_from_spec(rec_spec)
            rec_spec.loader.exec_module(rec_mod)
            api_spec = importlib.util.spec_from_file_location('vendor_tiktok_api', api_path)
            api_mod = importlib.util.module_from_spec(api_spec)
            api_spec.loader.exec_module(api_mod)
        return rec_mod, api_mod, fake_modules, test_logger

    def _make_recorder_instance(self, rec_mod, api):
        class TestRecorder(rec_mod.TikTokRecorder):
            RECONNECT_BACKOFFS = (2, 5, 10, 15)
            OBSERVATION_WINDOW_SECONDS = 30
            PAUSE_POLL_INTERVAL_SECONDS = 12

            def __init__(self, out_dir):
                self.tiktok = api
                self.url = None
                self.user = 'alice'
                self.room_id = '999'
                self.mode = None
                self.automatic_interval = 1
                self.duration = None
                self.output = str(out_dir)
                self.bitrate = None
                self.ffmpeg_path = 'ffmpeg'
                self.use_telegram = False
                self._proxy = None
                self._cookies = {}
                self._part_index = 1
                self._recording_bytes = 0
                self._recording_phase = 'starting'
                self._stream_retry_failures = 0
                self.waits = []
                self.finalized = []
                self.alerts = []
                self.infos = []
                self.finished_sessions = 0
                self._stopped = False

            def stopping(self):
                return self._stopped

            def wait(self, seconds):
                self.waits.append(seconds)

            def _build_output_path(self, user, protocol='flv', timestamp=None):
                suffix = '_hls.ts' if protocol == 'hls' else '_flv.mp4'
                part_suffix = '' if self._part_index <= 1 else f'_part{self._part_index}'
                return str(Path(self.output) / f'TK_{user}_2026.12.14_18-00-00{part_suffix}{suffix}')

            def finalize(self, output, continuing=False):
                self.finalized.append((output, continuing, Path(output).stat().st_size))

            def _tiktok_alert(self, kind, reason, stage=None):
                self.alerts.append((kind, reason, stage))

            def _tiktok_info_notice(self, message, identity_suffix='info'):
                self.infos.append((identity_suffix, message))

            def _finish_session(self):
                self.finished_sessions += 1

        out_dir = self.root / 'rec_out'
        out_dir.mkdir(parents=True, exist_ok=True)
        return TestRecorder(out_dir)

    def test_room_state_classification_2_3_4_and_unknown(self):
        import io
        import logging

        rec_mod, _api_mod, _mods, test_logger = self._load_vendor_recorder()
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setLevel(logging.INFO)
        test_logger.handlers = [handler]
        test_logger.setLevel(logging.INFO)
        test_logger.propagate = False

        api = Mock()
        api.API_URL = 'https://www.tiktok.com/api-live/user/room/'
        rec = self._make_recorder_instance(rec_mod, api)

        def make_resp(status_code, payload):
            r = Mock()
            r.status_code = status_code
            r.json.return_value = payload
            r.raise_for_status = Mock()
            return r

        api.http_client.get.side_effect = [
            make_resp(200, {'statusCode': 0, 'data': {'user': {'roomId': '999'}, 'liveRoom': {'status': 4}}}),
            make_resp(200, {'statusCode': 0, 'data': {'user': {'roomId': '999'}, 'liveRoom': {'status': 3}}}),
            make_resp(200, {'statusCode': 0, 'data': {'user': {'roomId': '999'}, 'liveRoom': {'status': 2}}}),
            make_resp(200, {'statusCode': 0, 'data': {'user': {'roomId': '1000'}, 'liveRoom': {'status': 2}}}),
            make_resp(403, {}),
        ]
        self.assertEqual(rec._check_live_room_state('alice', '999')['state'], 'ended')
        self.assertEqual(rec._check_live_room_state('alice', '999')['state'], 'paused')
        self.assertEqual(rec._check_live_room_state('alice', '999')['state'], 'active')
        self.assertEqual(rec._check_live_room_state('alice', '999')['state'], 'ended')
        blocked = rec._check_live_room_state('alice', '999')
        self.assertEqual(blocked['state'], 'unknown')
        self.assertTrue(blocked['waf_or_auth'])
        self.assertEqual(blocked['http_status'], 403)

        output = buf.getvalue()
        self.assertIn('native status=4, http=200', output)
        self.assertIn('native status=3, http=200', output)
        self.assertIn('native status=2, http=200', output)
        self.assertIn('http=403', output)

    def test_retry_counter_resets_between_candidates_and_logs_http_status(self):
        import io
        import logging

        rec_mod, _api_mod, mods, test_logger = self._load_vendor_recorder()
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        test_logger.handlers = [handler]
        test_logger.setLevel(logging.INFO)
        test_logger.propagate = False

        ReqErr = mods['requests'].RequestException
        api = Mock()
        api.API_URL = 'https://www.tiktok.com/api-live/user/room/'
        api.is_hls_url.side_effect = lambda u: u.endswith('.m3u8')
        api.is_room_alive.return_value = True
        api.get_live_url_candidates.return_value = [
            'https://cdn1.example.com/live/s1.flv',
            'https://cdn2.example.com/live/s2.flv',
        ]
        calls = {'s1': 0, 's2': 0}

        def fake_flv(url):
            if 's1.flv' in url:
                calls['s1'] += 1
                raise ReqErr('502 Server Error', response=SimpleNamespace(status_code=502))
            calls['s2'] += 1
            if calls['s2'] == 1:
                raise ReqErr('503 Server Error', response=SimpleNamespace(status_code=503))
            yield b'v' * 8192

        api.download_flv_stream.side_effect = fake_flv
        end_resp = Mock(status_code=200)
        end_resp.json.return_value = {'statusCode': 0, 'data': {'user': {'roomId': '999'}, 'liveRoom': {'status': 4}}}
        api.http_client.get.return_value = end_resp

        rec = self._make_recorder_instance(rec_mod, api)
        rec.start_recording('alice', '999')

        # Candidate 1 retried 3 times; candidate 2 counter was reset so it got attempt 2 and succeeded.
        self.assertEqual(calls['s1'], 3)
        self.assertEqual(calls['s2'], 2)
        self.assertEqual(len(rec.finalized), 1)
        self.assertFalse(rec.finalized[0][1])  # immediate finalize, continuing=False
        self.assertEqual(rec.alerts, [])
        self.assertIn('http=502', buf.getvalue())
        self.assertIn('http=503', buf.getvalue())
        self.assertNotIn('(4/3', buf.getvalue())

    def test_hls_stream_error_redacts_signed_url_and_confirms_ended_without_alert(self):
        rec_mod, _api_mod, _mods, _logger = self._load_vendor_recorder()
        api = Mock()
        api.API_URL = 'https://www.tiktok.com/api-live/user/room/'
        api.get_stream_headers.return_value = {'User-Agent': 'TestUA', 'Cookie': 'sessionid=SECRET_COOKIE_VAL'}
        api.is_hls_url.side_effect = lambda u: u.endswith('.m3u8')
        api.is_room_alive.return_value = True
        api.get_live_url_candidates.return_value = ['https://pull-hls.example.com/stage/stream-1_hd/index.m3u8']

        rec = self._make_recorder_instance(rec_mod, api)

        # 1. Verify _download_hls_stream captures stderr HTTP 404 and strips signed URL query params.
        fake_proc = Mock()
        fake_proc.stdout.read.side_effect = [b'']
        fake_proc.stderr.read.side_effect = [
            b'[in#0] Error opening input: Server returned 404 Not Found\n'
            b'Error opening input file https://pull-hls.example.com/stage/stream-1_hd/index.m3u8?expire=9999&sign=TOPSECRET_SIGN_99\n',
            b'',
        ]
        fake_proc.wait.return_value = 8
        fake_proc.poll.return_value = 8
        with patch.object(rec_mod.subprocess, 'Popen', return_value=fake_proc):
            with self.assertRaises(rec_mod.StreamError) as ctx:
                list(rec._download_hls_stream('https://pull-hls.example.com/stage/stream-1_hd/index.m3u8?expire=9999&sign=TOPSECRET_SIGN_99'))
        self.assertEqual(ctx.exception.protocol, 'hls')
        self.assertEqual(ctx.exception.http_status, 404)
        self.assertEqual(ctx.exception.return_code, 8)
        self.assertNotIn('TOPSECRET_SIGN_99', str(ctx.exception))
        self.assertNotIn('expire=9999', str(ctx.exception))

        # 2. Verify HLS failure after viable bytes checks room status=4 and finalizes immediately with no alert.
        def hls_then_404(_url):
            yield b't' * 8192
            raise rec_mod.StreamError('Server returned 404 Not Found', protocol='hls', http_status=404, return_code=8)

        rec._download_hls_stream = hls_then_404
        end_resp = Mock(status_code=200)
        end_resp.json.return_value = {'statusCode': 0, 'data': {'user': {'roomId': '999'}, 'liveRoom': {'status': 4}}}
        api.http_client.get.return_value = end_resp

        rec.start_recording('alice', '999')
        self.assertEqual(len(rec.finalized), 1)
        self.assertFalse(rec.finalized[0][1])
        self.assertEqual(rec.waits, [])  # zero delay on normal end
        self.assertEqual(rec.alerts, [])

    def test_midstream_reconnect_backoff_rotates_protocol_and_creates_part2(self):
        rec_mod, _api_mod, mods, _logger = self._load_vendor_recorder()
        ReqErr = mods['requests'].RequestException
        api = Mock()
        api.API_URL = 'https://www.tiktok.com/api-live/user/room/'
        api.is_hls_url.side_effect = lambda u: '.m3u8' in u
        api.is_room_alive.return_value = True
        api.get_room_id_from_user.return_value = '999'

        flv_url = 'https://cdn.example.com/s1.flv'
        hls_url = 'https://cdn.example.com/s1.m3u8'
        api.get_live_url_candidates.side_effect = [
            [flv_url, hls_url],
            [flv_url, hls_url],
            [flv_url, hls_url],
        ]

        # Part 1 (FLV) yields 8KB then EOF; reconnect attempt 1 fails (HLS + FLV 404); attempt 2 succeeds on HLS (part 2).
        flv_calls = []
        hls_calls = []

        def fake_flv(url):
            flv_calls.append(url)
            if len(flv_calls) == 1:
                yield b'a' * 8192
                return
            raise ReqErr('404 Not Found', response=SimpleNamespace(status_code=404))

        def fake_hls(url):
            hls_calls.append(url)
            if len(hls_calls) == 1:
                raise rec_mod.StreamError('404 Not Found', protocol='hls', http_status=404, return_code=8)
            yield b'b' * 12288

        api.download_flv_stream.side_effect = fake_flv

        def make_resp(status_val):
            r = Mock(status_code=200)
            r.json.return_value = {'statusCode': 0, 'data': {'user': {'roomId': '999'}, 'liveRoom': {'status': status_val}}}
            return r

        # Post-part1 check: active(2); attempt1 check: active(2); attempt2 check: active(2); post-part2 check: ended(4)
        api.http_client.get.side_effect = [make_resp(2), make_resp(2), make_resp(2), make_resp(4)]

        rec = self._make_recorder_instance(rec_mod, api)
        rec._download_hls_stream = fake_hls
        rec.start_recording('alice', '999')

        # Backoff sequence started with 2s then 5s.
        self.assertEqual(rec.waits[:2], [2, 5])
        # Refresh passed include_user_room_fallback=True.
        self.assertTrue(api.get_live_url_candidates.call_args_list[1].kwargs.get('include_user_room_fallback'))
        # Protocol rotated to HLS first during reconnect after FLV drop.
        self.assertGreaterEqual(len(hls_calls), 2)
        # Two distinct files finalized: part 1 (continuing=True) and part 2 (continuing=False).
        self.assertEqual(len(rec.finalized), 2)
        p1_path, p1_cont, p1_size = rec.finalized[0]
        p2_path, p2_cont, p2_size = rec.finalized[1]
        self.assertTrue(p1_cont)
        self.assertFalse(p2_cont)
        self.assertNotEqual(p1_path, p2_path)
        self.assertIn('_flv.mp4', p1_path)
        self.assertIn('_part2_hls.ts', p2_path)
        self.assertEqual(p1_size, 8192)
        self.assertEqual(p2_size, 12288)
        self.assertEqual(rec.alerts, [])

    def test_alert_grading_info_on_ended_after_drop_vs_urgent_on_active_timeout(self):
        rec_mod, _api_mod, mods, _logger = self._load_vendor_recorder()
        ReqErr = mods['requests'].RequestException

        def make_resp(status_val):
            r = Mock(status_code=200)
            r.json.return_value = {'statusCode': 0, 'data': {'user': {'roomId': '999'}, 'liveRoom': {'status': status_val}}}
            return r

        # Case A: Stream drops -> status=3 (paused) -> turns status=4 (ended) within observation window => info notice only.
        api_a = Mock()
        api_a.API_URL = 'https://www.tiktok.com/api-live/user/room/'
        api_a.is_hls_url.return_value = False
        api_a.is_room_alive.return_value = True
        api_a.get_live_url_candidates.return_value = ['https://cdn.example.com/s1.flv']
        api_a.download_flv_stream.side_effect = [iter([b'x' * 8192])]
        api_a.http_client.get.side_effect = [make_resp(3), make_resp(4)]

        rec_a = self._make_recorder_instance(rec_mod, api_a)
        rec_a.start_recording('alice', '999')
        self.assertEqual(rec_a.alerts, [])
        self.assertEqual(len(rec_a.infos), 1)
        self.assertIn('ℹ️', rec_a.infos[0][1])
        self.assertIn('JST', rec_a.infos[0][1])
        self.assertEqual(rec_a.finished_sessions, 1)

        # Case B: Stream drops -> stays status=2 (active) past observation window with 404 => urgent alert with stage=downloading_hls.
        api_b = Mock()
        api_b.API_URL = 'https://www.tiktok.com/api-live/user/room/'
        api_b.is_hls_url.return_value = True
        api_b.is_room_alive.return_value = True
        api_b.get_room_id_from_user.return_value = '999'
        api_b.get_live_url_candidates.return_value = ['https://cdn.example.com/s1.m3u8']
        api_b.http_client.get.side_effect = lambda *_a, **_kw: make_resp(2)

        rec_b = self._make_recorder_instance(rec_mod, api_b)
        rec_b.OBSERVATION_WINDOW_SECONDS = 32
        clock = {'t': 1000.0}

        def fake_wait(secs):
            rec_b.waits.append(secs)
            clock['t'] += secs

        rec_b.wait = fake_wait
        hls_attempt = {'n': 0}

        def fake_hls(_url):
            hls_attempt['n'] += 1
            if hls_attempt['n'] == 1:
                yield b'y' * 8192
                raise rec_mod.StreamError('404 Not Found', protocol='hls', http_status=404, return_code=8)
            raise rec_mod.StreamError('404 Not Found', protocol='hls', http_status=404, return_code=8)

        rec_b._download_hls_stream = fake_hls
        with patch.object(rec_mod.time, 'monotonic', side_effect=lambda: clock['t']):
            rec_b.start_recording('alice', '999')

        self.assertEqual(rec_b.waits, [2, 5, 10, 15])
        self.assertEqual(len(rec_b.alerts), 1)
        self.assertEqual(rec_b.alerts[0][0], 'interrupted')
        self.assertEqual(rec_b.alerts[0][2], 'downloading_hls')
        self.assertIn('status=2', rec_b.alerts[0][1])
        self.assertIn('http=404', rec_b.alerts[0][1])
        self.assertEqual(rec_b.infos, [])
        self.assertEqual(rec_b.finished_sessions, 1)

        # Avoid unused variable lint
        self.assertIsNotNone(ReqErr)

    def test_worker_configure_logging_redacts_cookies_signed_urls_and_tracebacks(self):
        import io
        import logging

        buf = io.StringIO()
        w.configure_logging(stream=buf)
        log = logging.getLogger('logger')

        log.info('stream url https://pull-flv.example.com/stage/s1.flv?expire=1799999&sign=SUPER_SECRET_SIGN_1')
        log.warning('auth Cookie: sessionid=SECRET_COOKIE_2; ttwid=SECRET_TTWID_3')
        try:
            raise RuntimeError(
                'failed url=https://www.tiktok.com/api-live/user/room/?msToken=SECRET_MS_4&X-Bogus=SECRET_BOGUS_5 '
                'sessionid=SECRET_SESS_6'
            )
        except RuntimeError:
            log.error('request crashed with sessionid=SECRET_SESS_7', exc_info=True)

        text = buf.getvalue()
        self.assertIn('[INFO]', text)
        self.assertIn('[WARNING]', text)
        self.assertIn('[ERROR]', text)
        self.assertIn('https://pull-flv.example.com/stage/s1.flv?[REDACTED]', text)
        for secret in (
            'SUPER_SECRET_SIGN_1',
            'SECRET_COOKIE_2',
            'SECRET_TTWID_3',
            'SECRET_MS_4',
            'SECRET_BOGUS_5',
            'SECRET_SESS_6',
            'SECRET_SESS_7',
            'expire=1799999',
        ):
            self.assertNotIn(secret, text)

    def test_worker_clears_stale_prerestart_live_monitor_notice_on_first_healthy_poll(self):
        control_dir = self.root / 'control'
        w.atomic(control_dir / 'tiktok/x-delivery.json', {
            'version': 1,
            'notices': {
                '["100","live-monitor:alice"]': {'at': 1000, 'messages': [2934], 'resolved': False},
            },
        })
        with patch.object(w, 'CONTROL', control_dir):
            emit = self.run_live_monitor([False])
        self.assertEqual(emit.call_count, 1)
        self.assertEqual(emit.call_args_list[0].kwargs['notice_key'], 'live-monitor:alice')
        self.assertEqual(emit.call_args_list[0].kwargs['notice_kind'], 'recovery')

    def test_api_user_room_fallback_and_sanitized_page_log(self):
        import io
        import logging

        _rec_mod, api_mod, _mods, test_logger = self._load_vendor_recorder()
        buf = io.StringIO()
        test_logger.handlers = [logging.StreamHandler(buf)]
        test_logger.setLevel(logging.INFO)
        test_logger.propagate = False

        api = api_mod.TikTokAPI(proxy=None, cookies={})
        room_info_resp = Mock()
        room_info_resp.json.return_value = {
            'status_code': 0,
            'data': {
                'status': 2,
                'stream_url': {
                    'flv_pull_url': {'HD1': 'https://cdn1.example.com/a.flv'},
                },
            },
        }
        api.http_client.get.return_value = room_info_resp
        with patch.object(api, '_get_stream_urls_from_user_room_api', return_value=['https://cdn2.example.com/b.m3u8']) as fb:
            urls = api.get_live_url_candidates('999', user='alice', include_user_room_fallback=True)
        fb.assert_called_once_with('alice')
        self.assertEqual(urls, ['https://cdn1.example.com/a.flv', 'https://cdn2.example.com/b.m3u8'])

        # Page scraper log strips signed URL query params.
        page_resp = Mock(text='https://cdn3.example.com/live/stream_or4.flv?expire=123&sign=SECRET_PAGE_SIGN')
        api.http_client.get.return_value = page_resp
        found = api._get_stream_url_from_page('alice')
        self.assertIn('stream_or4.flv', found)
        self.assertNotIn('SECRET_PAGE_SIGN', buf.getvalue())

    def test_worker_recorder_part2_does_not_overwrite_part1_and_info_notice_has_no_sticky_key(self):
        config = {'version': 1, 'allowedIds': ['100'], 'users': {'100': {
            'tiktokTargets': {'alice': {'generation': 'gen1'}}}}, 'tiktokRequests': {}}
        api = Mock()
        api.get_room_id_from_user.return_value = '123'
        api.is_room_alive.return_value = True

        class Base:
            def __init__(self, _config):
                self.tiktok = api

            def start_recording(self, name, _room):
                self._part_index = 1
                p1 = self._build_output_path(name, protocol='flv')
                Path(p1).write_bytes(b'1' * 8192)
                self.finalize(p1, continuing=True)
                self._part_index = 2
                p2 = self._build_output_path(name, protocol='hls')
                Path(p2).write_bytes(b'2' * 8192)
                self._tiktok_info_notice('ℹ️ 直播串流中斷後房間已結束', identity_suffix='ended-after-drop')
                self.finalize(p2, continuing=False)

        modules = {
            'core.tiktok_recorder': SimpleNamespace(TikTokRecorder=Base),
            'utils.custom_exceptions': SimpleNamespace(UserLiveError=ValueError, LiveNotFound=LookupError),
            'utils.enums': SimpleNamespace(TikTokError=SimpleNamespace(USER_NOT_CURRENTLY_LIVE='offline')),
        }
        stop = Mock()
        ticks = []
        stop.is_set.side_effect = lambda: len(ticks) >= 1
        stop.wait.side_effect = lambda _s: ticks.append(1)

        with patch.dict(sys.modules, modules), patch.object(w, 'STOP', stop), \
                patch.object(w, 'settings', return_value=config), patch.object(w, 'PROCESSING', queue.Queue()):
            w.record_account('alice', {})

        jobs = sorted((w.STATE / 'processing').glob('*.json'))
        self.assertEqual(len(jobs), 2)
        parsed = [json.loads(j.read_text()) for j in jobs]
        dests = [j['dest'] for j in parsed]
        self.assertEqual(len(set(dests)), 2)
        self.assertTrue(any(d.endswith('_part2.mp4') for d in dests))
        self.assertTrue(any(j.get('keepStartNotice') is True for j in parsed))
        self.assertTrue(any(not j.get('keepStartNotice') for j in parsed))

        events = [json.loads(p.read_text()) for p in (w.STATE / 'events').glob('*.json')]
        info_events = [e for e in events if e['kind'] == 'notice' and 'ℹ️' in e['text']]
        self.assertEqual(len(info_events), 1)
        self.assertNotIn('noticeKey', info_events[0])


if __name__ == '__main__':
    unittest.main()
