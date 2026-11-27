import importlib.util
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('rotate_recording', Path(__file__).resolve().parents[1] / 'scripts/rotate_recording.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


class RotateRecordingTests(unittest.TestCase):
    def test_counterclockwise_filter_mapping(self):
        self.assertEqual(r.transpose_chain(90), 'transpose=2')
        self.assertEqual(r.transpose_chain(180), 'transpose=1,transpose=1')
        self.assertEqual(r.transpose_chain(270), 'transpose=1')
        self.assertEqual(r.transpose_chain(-90), 'transpose=1')

    def test_unsupported_rotation(self):
        with self.assertRaises(ValueError):
            r.transpose_chain(45)

    def test_build_command_rotates_video_and_copies_audio(self):
        command = r.build_command(Path('/a/in.mp4'), Path('/a/out.mp4'), 90)
        self.assertEqual(command[:4], ['ffmpeg', '-nostdin', '-y', '-i'])
        self.assertEqual(command[command.index('-vf') + 1], 'transpose=2')
        self.assertEqual(command[command.index('-c:a') + 1], 'copy')
        self.assertEqual(command[-1], '/a/out.mp4')

    def test_unsupported_extension_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp) / 'clip.txt'
            file.write_text('not a video')
            with self.assertRaises(ValueError):
                r.rotate_file(file, 90)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg unavailable')
    def test_rotates_and_keeps_original(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'clip.mp4'
            subprocess.run([
                'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:s=64x128:d=1',
                '-pix_fmt', 'yuv420p', str(source),
            ], check=True)
            backup = r.rotate_file(source, 90)
            self.assertEqual(backup, source.with_name('.clip.orig.mp4'))
            self.assertTrue(backup.is_file())
            probe = json.loads(subprocess.check_output([
                'ffprobe', '-v', 'error', '-select_streams', 'v:0',
                '-show_entries', 'stream=width,height', '-of', 'json', str(source),
            ]))
            self.assertEqual((probe['streams'][0]['width'], probe['streams'][0]['height']), (128, 64))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg unavailable')
    def test_rotates_display_aspect_ratio_with_non_square_pixels(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'clip.mp4'
            subprocess.run([
                'ffmpeg', '-v', 'error', '-f', 'lavfi',
                '-i', 'color=s=128x64:d=0.1,setsar=8/9', str(source),
            ], check=True)
            for degrees, expected in [(90, '9:16'), (180, '16:9'), (270, '9:16')]:
                with self.subTest(degrees=degrees):
                    clip = source.with_name(f'clip-{degrees}.mp4')
                    shutil.copyfile(source, clip)
                    r.rotate_file(clip, degrees, keep_original=False)
                    probe = json.loads(subprocess.check_output([
                        'ffprobe', '-v', 'error', '-select_streams', 'v:0',
                        '-show_entries', 'stream=display_aspect_ratio', '-of', 'json', str(clip),
                    ]))
                    self.assertEqual(probe['streams'][0]['display_aspect_ratio'], expected)

    def test_failed_replacement_preserves_original_and_cleans_output(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'clip.mp4'
            source.write_bytes(b'original')
            existing = source.with_name('clip.rotate.tmp.mp4')
            existing.write_bytes(b'existing')

            def encode(command, **kwargs):
                Path(command[-1]).write_bytes(b'rotated')

            with patch.object(r.subprocess, 'run', side_effect=encode), \
                    patch.object(Path, 'replace', side_effect=OSError('replace failed')):
                with self.assertRaises(OSError):
                    r.rotate_file(source, 90)

            backup = source.with_name('.clip.orig.mp4')
            self.assertEqual(source.read_bytes(), b'original')
            self.assertEqual(backup.read_bytes(), b'original')
            self.assertEqual(existing.read_bytes(), b'existing')
            self.assertCountEqual(Path(temp).iterdir(), [source, backup, existing])

    def test_failed_force_replacement_preserves_previous_backup(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'clip.mp4'
            source.write_bytes(b'current')
            backup = source.with_name('.clip.orig.mp4')
            backup.write_bytes(b'original')
            replace = Path.replace

            def encode(command, **kwargs):
                Path(command[-1]).write_bytes(b'rotated')

            def replace_file(path, target):
                if target == source:
                    raise OSError('replace failed')
                return replace(path, target)

            with patch.object(r.subprocess, 'run', side_effect=encode), \
                    patch.object(Path, 'replace', replace_file):
                with self.assertRaises(OSError):
                    r.rotate_file(source, 90, force=True)

            self.assertEqual(source.read_bytes(), b'current')
            self.assertEqual(backup.read_bytes(), b'original')
            self.assertCountEqual(Path(temp).iterdir(), [source, backup])

    def test_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'clip.mp4'
            source.write_bytes(b'placeholder')
            self.assertIsNone(r.rotate_file(source, 90, dry_run=True))
            self.assertTrue(source.is_file())


if __name__ == '__main__':
    unittest.main()
