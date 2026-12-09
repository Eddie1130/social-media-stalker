import importlib.util
import json
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location('tiktok_worker', Path(__file__).resolve().parents[2] / 'tiktok/worker.py')
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


class TikTokWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.patches = [patch.object(w, 'ROOT', self.root / 'downloads'), patch.object(w, 'STATE', self.root / 'state')]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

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


if __name__ == '__main__':
    unittest.main()
