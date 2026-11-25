import importlib.util
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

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
            self.assertEqual(backup, source.with_name('clip.orig.mp4'))
            self.assertTrue(backup.is_file())
            probe = json.loads(subprocess.check_output([
                'ffprobe', '-v', 'error', '-select_streams', 'v:0',
                '-show_entries', 'stream=width,height', '-of', 'json', str(source),
            ]))
            self.assertEqual((probe['streams'][0]['width'], probe['streams'][0]['height']), (128, 64))

    def test_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'clip.mp4'
            source.write_bytes(b'placeholder')
            self.assertIsNone(r.rotate_file(source, 90, dry_run=True))
            self.assertTrue(source.is_file())


if __name__ == '__main__':
    unittest.main()
