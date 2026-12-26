#!/usr/bin/env python3
"""離線彙總 #46 Docker 與 #53 程序 JSONL。只輸出固定欄位與去識別化統計。"""
import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import math
import re
import statistics
import sys


PROBES = ("ig-watch", "tiktok-catalog", "tiktok-browser-resolver", "archive-viewer")
CONTAINERS = PROBES + (
    "x-watch", "tiktok-watch", "social-media-stalker-watchdog", "stalker-telegram",
    "tiktok-vpn", "archive-tunnel", "archive-export", "telegram-bot-api",
)
ROLES = {"browser", "child", "driver", "node", "fetch", "python"}


def natural(value):
    return type(value) is int and 0 <= value < 2**63


def number(value, units):
    if isinstance(value, str):
        match = re.fullmatch(r"([0-9]{1,16}(?:\.[0-9]+)?)([A-Za-z%]+)", value)
        if match and match[2] in units:
            return float(match[1]) * units[match[2]]
    return None


def field(obj, key):
    return obj.get(key) if isinstance(obj, dict) else None


def summary(values):
    valid = sorted(v for v in values if v is not None)
    size = len(valid)
    return {
        "valid": size, "missing": len(values) - size,
        "median": round(statistics.median(valid), 3) if size else None,
        "p95": round(valid[math.ceil(0.95 * size) - 1], 3) if size else None,
        "max": round(valid[-1], 3) if size else None,
    }


def series(times, values):
    pairs = [(t, v) for t, v in zip(times, values) if v is not None]
    result = summary(values)
    result["slope_mib_h"] = None
    if len(pairs) >= 3:
        xs, ys = zip(*pairs)
        x0, y0 = statistics.mean(xs), statistics.mean(ys)
        numerator = sum((x - x0) * (y - y0) for x, y in pairs)
        denominator = sum((x - x0) ** 2 for x in xs)
        result["slope_mib_h"] = round(3600 * numerator / denominator, 5)
    return result


def docker_report(samples):
    containers = {}
    for name in CONTAINERS:
        key = f"social-media-stalker-{name}-1"
        stats = [field(s.get("containers"), key) for s in samples]
        cpu = [number(field(x, "cpuPerc"), {"%": 1}) for x in stats]
        ram = []
        for stat in stats:
            usage = field(stat, "memUsage")
            used = usage.partition("/")[0].strip() if isinstance(usage, str) else ""
            ram.append(number(used, {"B": 2**-20, "KiB": 2**-10, "MiB": 1, "GiB": 1024}))
        containers[name] = {"cpu_percent": summary(cpu), "ram_mib": summary(ram)}

    memory = [field(s.get("system"), "memory") for s in samples]
    swap = {}
    for counter in ("pswpin", "pswpout"):
        counts = [field(m, counter) for m in memory]
        valid = len(counts) >= 2 and all(map(natural, counts)) and counts == sorted(counts)
        swap[counter] = counts[-1] - counts[0] if valid else None
    available, used = [], []
    for m in memory:
        avail = field(m, "MemAvailable")
        total, free = field(m, "SwapTotal"), field(m, "SwapFree")
        available.append(avail / 1024 if natural(avail) else None)
        used.append((total - free) / 1024 if natural(total) and natural(free) and total >= free else None)
    return {
        "containers": containers, "swap_pages": swap,
        "mem_available_mib": summary(available), "swap_used_mib": summary(used),
    }


def valid_rows(probe):
    if not isinstance(probe, dict) or "error" in probe or probe.get("empty") is not False:
        return None
    rows = probe.get("rows")
    if (not natural(probe.get("missing")) or probe["missing"] != 0
            or not isinstance(rows, list) or not rows):
        return None
    seen = set()
    for row in rows:
        if (not isinstance(row, list) or len(row) != 5 or not isinstance(row[0], str)
                or row[0] not in ROLES or not all(map(natural, row[1:]))
                or not row[1] or row[1] in seen):
            return None
        seen.add(row[1])
    return rows


def pss(rows, *roles):
    if rows is None:
        return None
    return sum(row[4] for row in rows if row[0] in roles) / 1024


def browser_report(samples, times, rows):
    values = []
    present = []
    seen = set()
    launches = None
    longest = range(0)
    start = 0
    previous = None
    for i, procs in enumerate(rows):
        roots = {(r[1], r[2]) for r in procs or [] if r[0] == "browser"}
        if not roots and any(r[0] == "child" for r in procs or []):
            procs = None  # 僅看到子程序，無法確認是否在啟閉途中。
        values.append(pss(procs, "browser", "child"))
        if procs is not None:
            launches = 0 if launches is None else launches + len(roots - seen)
            seen.update(roots)
            if roots:
                present.append(values[-1])
        if (len(roots) != 1 or roots != previous
                or samples[i]["index"] != samples[i - 1]["index"] + 1):
            start = i
        previous = roots
        if len(roots) == 1:
            if not longest or times[i] - times[start] > times[longest[-1]] - times[longest[0]]:
                longest = range(start, i + 1)
    run_times = [times[i] for i in longest]
    return {
        "browser_mib": series(times, values),
        "browser_present_samples": len(present),
        "when_present_mib": summary(present),
        "browser_launches_lower_bound": launches,
        "longest_browser_run": {
            **series(run_times, [values[i] for i in longest]),
            "elapsed_s": round(run_times[-1] - run_times[0], 3) if longest else None,
        },
    }


def pss_report(samples, times):
    services = {}
    for name in PROBES:
        probes = [s.get(name) for s in samples]
        rows = [valid_rows(p) for p in probes]
        if name == "archive-viewer":
            stats = {"python_mib": series(times, [
                pss(r, "python") if any(p[0] == "python" for p in r or []) else None
                for r in rows
            ])}
            for key in ("cache", "rss", "inactive_file"):
                amounts = [field(field(p, "memory_bytes"), key) for p in probes]
                stats[f"{key}_mib"] = series(times, [
                    v / 2**20 if natural(v) else None for v in amounts
                ])
        else:
            stats = browser_report(samples, times, rows)
            role = "fetch" if name == "ig-watch" else "driver"
            stats[f"{role}_mib"] = series(times, [pss(r, role) for r in rows])
        services[name] = stats
    return {
        "services": services,
        "limits": [
            "斜率為有效樣本對實際小時的最小平方法估計，需至少三點。跨啟閉的斜率不能推論洩漏。",
            "啟動數排除首筆存量，按 PID 及啟動 tick 去重，短生命週期可能漏採。",
            "程序存在不等同活躍。IG fetch 含 Playwright，無法分拆 driver。",
            "Viewer 快取並非全可回收。須對齊瀏覽、索引更新及結束事件才能驗證回落。",
        ],
    }


def timestamp(sample, kind):
    if not isinstance(sample, dict):
        raise ValueError
    if kind == "docker":
        if not natural(sample.get("at")):
            raise ValueError
        return sample["at"] / 1000
    if not natural(sample.get("index")) or not isinstance(sample.get("utc"), str):
        raise ValueError
    utc = datetime.fromisoformat(sample["utc"].replace("Z", "+00:00"))
    if utc.tzinfo is None:
        raise ValueError
    return utc.timestamp()


def analyze(lines, kind):
    samples, times = [], []
    for line in lines:
        sample = json.loads(line)
        t = timestamp(sample, kind)
        if times and (t <= times[-1] or kind == "pss" and sample["index"] <= samples[-1]["index"]):
            raise ValueError
        times.append(t)
        samples.append(sample)
    if not samples:
        raise ValueError
    elapsed = times[-1] - times[0]
    target = 24 if kind == "docker" else 72
    window = {
        "samples": len(samples),
        "start_utc": datetime.fromtimestamp(times[0], timezone.utc).isoformat(),
        "end_utc": datetime.fromtimestamp(times[-1], timezone.utc).isoformat(),
        "elapsed_s": round(elapsed, 3),
        "interval_s": summary([b - a for a, b in zip(times, times[1:])]),
        "target_h": target,
        "span_reached": round(elapsed, 3) >= target * 3600,
    }
    if kind == "docker":
        return {"window": window, **docker_report(samples)}
    window["skipped_indices"] = samples[-1]["index"] - samples[0]["index"] + 1 - len(samples)
    return {"window": window, **pss_report(samples, times)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docker", help="#46 samples.jsonl，- 表示標準輸入")
    parser.add_argument("--pss", help="#53 samples.jsonl，- 表示標準輸入")
    options = vars(parser.parse_args())
    if not any(options.values()) or list(options.values()).count("-") > 1:
        parser.error("至少提供一份樣本，標準輸入僅能使用一次")
    reports = {}
    for kind, path in options.items():
        if path:
            try:
                with nullcontext(sys.stdin) if path == "-" else open(path, encoding="utf-8") as lines:
                    reports[kind] = analyze(lines, kind)
            except (ValueError, OSError, OverflowError, RecursionError):
                parser.error(f"{kind} 無法讀取，請檢查 JSONL 格式、完整性及樣本時間順序")
    print(json.dumps(reports, indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
