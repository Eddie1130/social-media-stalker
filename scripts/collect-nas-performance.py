#!/usr/bin/env python3
"""Read-only bounded health and resource sampler for NAS baseline measurements.

Never calls Telegram, never writes service state, never reads credentials,
and never emits real target usernames (only anonymized aggregate counts).
"""
import argparse
import importlib.util
from functools import lru_cache
import json
import os
import pathlib
import subprocess
import time


@lru_cache(maxsize=1)
def _lifecycle_validator():
    # The sampler may also run standalone. Only load code relative to this
    # script, never from the user-supplied data root.
    path = pathlib.Path(__file__).resolve().parents[1] / 'tiktok/catalog_metrics.py'
    spec = importlib.util.spec_from_file_location('nas_catalog_metrics', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.validated_browser_lifecycle


def _read_mem_swap(proc=pathlib.Path('/proc')):
    info = {}
    try:
        for line in (proc / 'meminfo').read_text().splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].rstrip(':') in (
                'MemTotal', 'MemFree', 'MemAvailable', 'Buffers', 'Cached', 'SwapTotal', 'SwapFree',
            ):
                info[parts[0].rstrip(':')] = int(parts[1])  # KiB
    except OSError:
        pass
    try:
        for line in (proc / 'vmstat').read_text().splitlines():
            k, _, v = line.partition(' ')
            if k in ('pswpin', 'pswpout'):
                info[k] = int(v.strip())
    except (OSError, ValueError):
        pass
    return info


def _read_diskstats(proc=pathlib.Path('/proc')):
    disks = {}
    try:
        for line in (proc / 'diskstats').read_text().splitlines():
            row = line.split()
            if len(row) >= 14 and row[2].startswith(('sata', 'sd', 'md', 'dm-')):
                disks[row[2]] = {
                    'readSectors': int(row[5]),
                    'writeOps': int(row[7]),
                    'writeSectors': int(row[9]),
                    'writeMs': int(row[10]),
                    'ioMs': int(row[12]),
                }
    except (OSError, ValueError):
        pass
    return disks


def _collect_docker_stats(prefix='social-media-stalker-'):
    try:
        proc = subprocess.run(
            ['docker', 'stats', '--no-stream', '--format',
             '{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.NetIO}}\t{{.BlockIO}}'],
            capture_output=True, text=True, timeout=15,
        )
        if proc.returncode != 0:
            return {'error': f'exit_{proc.returncode}'}
    except (OSError, subprocess.SubprocessError) as exc:
        return {'error': type(exc).__name__}
    containers = {}
    for line in proc.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) < 4:
            continue
        name = parts[0].strip()
        if prefix and not name.startswith(prefix):
            continue
        containers[name] = {
            'cpuPerc': parts[1].strip(),
            'memUsage': parts[2].strip(),
            'memPerc': parts[3].strip(),
            'netIO': parts[4].strip() if len(parts) > 4 else '',
            'blockIO': parts[5].strip() if len(parts) > 5 else '',
        }
    return containers


def _summarize_x_health(h, now_ms):
    targets = h.get('targets')
    if not isinstance(targets, list):
        return {}
    pending_total = 0
    failing_targets = 0
    max_age_ms = 0
    for t in targets:
        if not isinstance(t, dict):
            continue
        pending_total += int(t.get('pending') or 0)
        if int(t.get('failures') or 0) > 0:
            failing_targets += 1
        last_ok = int(t.get('lastSuccess') or 0)
        if last_ok > 0:
            max_age_ms = max(max_age_ms, max(0, now_ms - last_ok))
    summary = {
        'targetCount': len(targets),
        'pendingTotal': pending_total,
        'failingTargets': failing_targets,
        'maxLastSuccessAgeMs': max_age_ms,
    }
    if isinstance(h.get('pool'), dict):
        summary['pool'] = {
            k: h['pool'][k] for k in ('total', 'active', 'available', 'degraded') if k in h['pool']
        }
    return summary


def collect(root, *, include_docker=False, include_system=False, proc=pathlib.Path('/proc')):
    root = pathlib.Path(root)
    state = root / 'state' if (root / 'state').exists() else root / 'data/watch'
    control = root / 'control' if (root / 'control').exists() else root / 'data/control'
    now_ms = int(time.time() * 1000)
    result = {'at': now_ms, 'load': list(os.getloadavg()), 'services': {}}
    for name, file in [
        ('telegram', control / 'health.json'),
        ('ig', state / 'health.json'),
        ('x', state / 'x/health.json'),
        ('tt', state / 'tiktok/catalog/health.json'),
    ]:
        try:
            h = json.loads(file.read_text())
            s = {
                k: h[k]
                for k in (
                    'phase', 'failures', 'pollOk', 'telegramOk', 'pending',
                    'unresolved', 'manualRequired', 'storageBlocked', 'performance',
                )
                if k in h
            }
            s['ageMs'] = now_ms - h.get('at', 0)
            if name == 'tt' and 'browserLifecycle' in h:
                try:
                    s['browserLifecycle'] = _lifecycle_validator()(h['browserLifecycle'])
                except (ValueError, OSError, AttributeError, ImportError):
                    s['browserLifecycleInvalid'] = True
            if name == 'tt' and isinstance(h.get('targets'), dict):
                s['streams'] = [
                    {
                        'kind': k,
                        'failures': v.get('consecutiveFailures', v.get('failures', 0)),
                        'ageMs': now_ms - v.get('lastSuccess', 0),
                    }
                    for t in h.get('targets', {}).values()
                    if isinstance(t, dict)
                    for k, v in t.items()
                    if isinstance(v, dict)
                ]
            if name == 'x':
                s.update(_summarize_x_health(h, now_ms))
            result['services'][name] = s
        except (OSError, ValueError):
            result['services'][name] = {'readError': True}
    if include_system:
        result['system'] = {
            'memory': _read_mem_swap(proc),
            'disks': _read_diskstats(proc),
        }
    if include_docker:
        result['containers'] = _collect_docker_stats()
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root', default='/app')
    p.add_argument('--interval', type=float, default=60)
    p.add_argument('--once', action='store_true')
    p.add_argument('--samples', type=int, default=0, help='Stop after N samples (0 = infinite)')
    p.add_argument('--docker', action='store_true', help='Include docker stats for social-media-stalker-* containers')
    p.add_argument('--system', action='store_true', help='Include /proc meminfo, vmstat swap counters, and diskstats')
    p.add_argument('--output', default='', help='Optional JSONL file path to append samples to')
    a = p.parse_args()
    count = 0
    while True:
        sample = collect(a.root, include_docker=a.docker, include_system=a.system)
        line = json.dumps(sample)
        if a.output:
            out_path = pathlib.Path(a.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with out_path.open('a', encoding='utf-8') as fh:
                fh.write(line + '\n')
        else:
            print(line, flush=True)
        count += 1
        if a.once or (a.samples > 0 and count >= a.samples):
            break
        time.sleep(max(1, a.interval))


if __name__ == '__main__':
    main()
