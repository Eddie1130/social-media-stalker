#!/usr/bin/env python3
"""Rotate archived recordings whose pixels were stored sideways.

Some TikTok LIVE streams are encoded rotated ~90 degrees without any rotation
metadata, so players (Telegram, ffmpeg) show them sideways. This tool rotates
the picture counter-clockwise and re-encodes the video, copying audio as-is.

Requires ``ffmpeg``/``ffprobe`` on PATH. On the NAS run it inside a container
that has ffmpeg (for example the TikTok worker), or any host with ffmpeg.

Example (the 2026-11-23 early-session recordings were 90 degrees clockwise,
so rotate 90 degrees counter-clockwise to restore them)::

    python3 rotate_recording.py --rotate 90 \\
        /downloads/tiktok/mxxxxxxxxxxxxs/live/TK_mxxxxxxxxxxxxs_2026.11.23_18-02-56.mp4
"""
import argparse
import subprocess
import sys
from tempfile import TemporaryDirectory
from pathlib import Path

VIDEO_EXTS = {'.mp4', '.mov', '.m4v', '.ts', '.flv', '.mkv'}


def transpose_chain(degrees):
    """Return an ffmpeg filter chain rotating the picture counter-clockwise."""
    turns = degrees % 360
    if turns == 90:
        return 'transpose=2'
    if turns == 180:
        return 'transpose=1,transpose=1'
    if turns == 270:
        return 'transpose=1'
    raise ValueError(f'unsupported rotation: {degrees}')


def build_command(source, destination, degrees):
    """Build the ffmpeg command that rotates ``source`` into ``destination``."""
    return [
        'ffmpeg', '-nostdin', '-y', '-i', str(source),
        '-map', '0:v:0', '-map', '0:a?',
        '-vf', transpose_chain(degrees),
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20', '-pix_fmt', 'yuv420p',
        '-c:a', 'copy', '-movflags', '+faststart',
        str(destination),
    ]


def rotate_file(path, degrees, keep_original=True, force=False, dry_run=False):
    """Rotate one file in place, optionally keeping a ``.orig`` backup."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(path)
    if path.suffix.lower() not in VIDEO_EXTS:
        raise ValueError(f'unsupported file type: {path.suffix}')
    backup = path.with_name('.' + path.stem + '.orig' + path.suffix)
    if dry_run:
        print(' '.join(build_command(path, path.parent / '<temporary-directory>' / path.name, degrees)))
        return None
    if keep_original and backup.exists() and not force:
        raise FileExistsError(f'backup already exists: {backup}')
    with TemporaryDirectory(prefix='.rotate-', dir=path.parent) as directory:
        temporary = Path(directory) / path.name
        subprocess.run(build_command(path, temporary, degrees), check=True)
        if not temporary.exists() or temporary.stat().st_size == 0:
            raise ValueError('rotated output is missing or empty')
        previous_backup = Path(directory) / 'previous-backup'
        created_backup = False
        if keep_original and force and backup.exists():
            previous_backup.hardlink_to(backup)
            staged_backup = Path(directory) / 'original'
            staged_backup.hardlink_to(path)
            staged_backup.replace(backup)
        elif keep_original:
            backup.hardlink_to(path)
            created_backup = True
        try:
            temporary.replace(path)
        except OSError:
            if previous_backup.exists():
                previous_backup.replace(backup)
            elif created_backup:
                backup.unlink(missing_ok=True)
            raise
    return backup if keep_original else None


def main(argv=None):
    parser = argparse.ArgumentParser(description='Rotate sideways recordings counter-clockwise.')
    parser.add_argument('files', nargs='+', help='video files to rotate')
    parser.add_argument('--rotate', type=int, choices=(90, 180, 270), required=True,
                        help='degrees to rotate the picture counter-clockwise')
    parser.add_argument('--no-keep-original', dest='keep_original', action='store_false',
                        help='do not keep the original as .<name>.orig<ext>')
    parser.add_argument('--force', action='store_true', help='overwrite an existing .orig backup')
    parser.add_argument('--dry-run', action='store_true', help='print commands without running')
    args = parser.parse_args(argv)
    status = 0
    for name in args.files:
        try:
            backup = rotate_file(name, args.rotate, args.keep_original, args.force, args.dry_run)
            if not args.dry_run:
                print(f'rotated {name}' + (f' (original kept as {backup})' if backup else ''))
        except Exception as error:
            print(f'error: {name}: {error}', file=sys.stderr)
            status = 1
    return status


if __name__ == '__main__':
    sys.exit(main())
