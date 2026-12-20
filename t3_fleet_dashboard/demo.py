"""Synthetic fleet for `t3-fleet-dashboard --demo`.

Feeds made-up collector messages into the normal backend, so the window, the API
and the attribution code can be shown and tested without T3 Code, SSH hosts or
real process data. Every host name, path, title and number here is invented.
"""

from __future__ import annotations

import asyncio
import math
import time
from datetime import UTC, datetime, timedelta
from typing import Any

GIB = 1024**3
MIB = 1024**2

DEMO_HOSTS: list[dict[str, Any]] = [
    {"id": "workstation", "label": "workstation", "kind": "demo", "cores": 16, "mem": 32, "disk": 512, "phase": 0.0},
    {"id": "build-box", "label": "build-box", "kind": "demo", "cores": 8, "mem": 16, "disk": 256, "phase": 1.3},
    {"id": "edge-node", "label": "edge-node", "kind": "demo", "cores": 4, "mem": 8, "disk": 128, "phase": 2.1},
    {"id": "lab-vm", "label": "lab-vm", "kind": "demo", "offline": True},
]

# (host, thread id, title, provider instance, provider process name, model, worktree, subagents)
DEMO_THREADS = [
    (
        "workstation",
        "t-parser",
        "Refactor the config parser",
        "claudeAgent",
        "claude",
        "claude-sonnet",
        "/srv/work/parser",
        2,
    ),
    ("workstation", "t-docs", "Document the HTTP API", "codex", "codex", "gpt-codex", "/srv/work/api-docs", 0),
    ("build-box", "t-ci", "Fix the flaky integration test", "opencode", "opencode", "open-model", "/srv/work/ci", 1),
]


def demo_config() -> dict[str, Any]:
    return {
        "demo": True,
        "poll_interval_s": 1.0,
        "meta_interval_s": 2.0,
        "history_points": 900,
        "hosts": [{"id": h["id"], "label": h["label"], "kind": "local"} for h in DEMO_HOSTS],
    }


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _wave(t: float, period: float, phase: float, low: float, high: float) -> float:
    return low + (high - low) * (0.5 + 0.5 * math.sin(2 * math.pi * t / period + phase))


def _process(pid: int, ppid: int, name: str, cmdline: str, cwd: str, cpu: float, rss_mib: float, **extra: Any) -> dict:
    return {
        "pid": pid,
        "ppid": ppid,
        "starttime_ms": 0,
        "name": name,
        "exe": f"/usr/bin/{name}",
        "cmdline": cmdline,
        "cwd": cwd,
        "state": "S",
        "category": extra.get("category", "other"),
        "provider": extra.get("provider"),
        "threads": 4,
        "cpu_percent": round(cpu, 1),
        "cpu_time_ms": int(cpu * 1000),
        "rss_bytes": int(rss_mib * MIB),
        "vms_bytes": int(rss_mib * 4 * MIB),
        "io_read_bytes": 0,
        "io_write_bytes": 0,
        "io_rchar": 0,
        "io_wchar": 0,
        "io_read_bytes_s": round(extra.get("io_r", 0.0), 1),
        "io_write_bytes_s": round(extra.get("io_w", 0.0), 1),
        "run_time_s": 3600.0,
    }


def demo_sample(host: dict[str, Any], t: float) -> dict[str, Any]:
    """One collector `sample` message for a synthetic host at time `t` (epoch seconds)."""
    phase = host["phase"]
    cores = host["cores"]
    cpu = _wave(t, 40, phase, 8, 34)
    mem_total = host["mem"] * GIB
    mem_used = int(mem_total * _wave(t, 120, phase, 0.42, 0.55))
    disk_total = host["disk"] * GIB
    disk_free = int(disk_total * (0.55 - 0.1 * phase / 3))
    rx = _wave(t, 55, phase, 120 * 1024, 2.4 * MIB)
    tx = _wave(t, 70, phase + 1, 60 * 1024, 900 * 1024)
    read = _wave(t, 48, phase + 2, 40 * 1024, 700 * 1024)
    write = _wave(t, 40, phase, 200 * 1024, 1.6 * MIB)
    processes = [
        _process(1, 0, "systemd", "/sbin/init", "/", 0.0, 12),
        _process(900, 1, "t3code", "t3code --serve", "/", 1.2, 380, category="t3"),
        _process(950, 1, "bash", "-bash", "/srv/work", 0.0, 6, category="terminal"),
    ]
    pid = 1000
    for owner, _tid, _title, _instance, proc_name, _model, worktree, subs in DEMO_THREADS:
        if owner != host["id"]:
            continue
        load = _wave(t, 30, phase + pid / 500, 4, 38)
        label = {"claude": "Claude Code", "codex": "Codex", "opencode": "OpenCode"}[proc_name]
        processes.append(
            _process(
                pid,
                900,
                proc_name,
                f"{proc_name} --model synthetic",
                worktree,
                load,
                420,
                category="provider",
                provider=label,
                io_r=read / 4,
                io_w=write / 5,
            )
        )
        for child in range(1 + subs):
            processes.append(
                _process(pid + 1 + child, pid, "node", "node tool-runner.js", worktree, load / 3, 160, io_w=write / 9)
            )
        pid += 100
    processes.sort(key=lambda p: -(p["cpu_percent"] + p["rss_bytes"] / MIB))
    return {
        "type": "sample",
        "label": host["id"],
        "ts": int(t * 1000),
        "host": {
            "hostname": host["label"],
            "os": "Linux",
            "kernel": "6.12.0-generic",
            "arch": "x86_64",
            "cpu_count": cores,
            "memory_total_bytes": mem_total,
            "boot_time": int(t - 172800),
            "t3_version": "0.1.18-nightly (demo)",
            "uptime_s": 172800.0,
            "load": {
                "load1": round(cpu / 100 * cores, 2),
                "load5": round(cpu / 110 * cores, 2),
                "load15": round(cpu / 125 * cores, 2),
                "runnable": 2,
                "total": 640,
            },
            "cpu": {
                "percent": round(cpu, 1),
                "core_count": cores,
                "per_core_percent": [round(_wave(t, 20 + i, phase + i, 2, cpu * 1.6), 1) for i in range(cores)],
            },
            "memory": {
                "total_bytes": mem_total,
                "available_bytes": mem_total - mem_used,
                "used_bytes": mem_used,
                "free_bytes": (mem_total - mem_used) // 3,
                "cached_bytes": (mem_total - mem_used) // 2,
                "buffers_bytes": 200 * MIB,
                "swap_total_bytes": 8 * GIB,
                "swap_free_bytes": 7 * GIB,
                "swap_used_bytes": 1 * GIB,
                "used_percent": round(mem_used / mem_total * 100, 1),
            },
            "disks": [
                {
                    "device": "/dev/nvme0n1p2",
                    "mount": "/",
                    "fstype": "ext4",
                    "total_bytes": disk_total,
                    "used_bytes": disk_total - disk_free,
                    "free_bytes": disk_free,
                    "used_percent": round((disk_total - disk_free) / disk_total * 100, 1),
                },
                {
                    "device": "/dev/nvme0n1p1",
                    "mount": "/boot/efi",
                    "fstype": "vfat",
                    "total_bytes": 512 * MIB,
                    "used_bytes": 6 * MIB,
                    "free_bytes": 506 * MIB,
                    "used_percent": 1.2,
                },
            ],
            "disk_io": {
                "read_bytes_s": round(read, 1),
                "write_bytes_s": round(write, 1),
                "read_bytes_total": 0,
                "write_bytes_total": 0,
                "devices": [
                    {
                        "device": "nvme0n1",
                        "read_bytes_total": 0,
                        "write_bytes_total": 0,
                        "read_bytes_s": round(read, 1),
                        "write_bytes_s": round(write, 1),
                    }
                ],
            },
            "network": {
                "interfaces": [
                    {
                        "name": name,
                        "rx_bytes": 0,
                        "tx_bytes": 0,
                        "rx_packets": 0,
                        "tx_packets": 0,
                        "rx_errors": 0,
                        "tx_errors": 0,
                        "rx_dropped": 0,
                        "tx_dropped": 0,
                        "rx_bytes_s": round(rx * share, 1),
                        "tx_bytes_s": round(tx * share, 1),
                    }
                    for name, share in (("eth0", 0.8), ("wg0", 0.2))
                ],
                "total_rx_bytes_s": round(rx, 1),
                "total_tx_bytes_s": round(tx, 1),
                "total_rx_bytes": 0,
                "total_tx_bytes": 0,
            },
            "psi": {
                key: {"some": {"avg10": round(_wave(t, 25, phase + i, 0.0, high), 2), "avg60": 0.1, "avg300": 0.1}}
                for i, (key, high) in enumerate((("cpu", 2.5), ("memory", 0.2), ("io", 3.0)))
            },
            "temperatures": [
                {"name": "k10temp/Tctl", "celsius": round(_wave(t, 60, phase, 48, 63), 1)},
                {"name": "nvme/Composite", "celsius": 41.9},
            ],
            "process_count": 180 + len(processes),
        },
        "processes": processes,
    }


def demo_meta(host: dict[str, Any], t: float) -> dict[str, Any]:
    """One collector `meta` message: T3 threads, subagents, provider limits and token usage."""
    threads, subagents = [], []
    for owner, tid, title, instance, _proc, model, worktree, subs in DEMO_THREADS:
        if owner != host["id"]:
            continue
        started = t - 1500 - 400 * len(threads)
        threads.append(
            {
                "thread_id": tid,
                "project_id": "demo",
                "title": title,
                "provider_instance_id": instance,
                "model": model,
                "worktree_path": worktree,
                "branch": f"demo/{tid}",
                "parent_thread_id": None,
                "created_at": _iso(started - 60),
                "updated_at": _iso(t - 5),
                "run_id": f"{tid}-run",
                "run_status": "running",
                "run_provider": instance,
                "requested_at": _iso(started),
                "started_at": _iso(started),
                "completed_at": None,
            }
        )
        for index in range(subs):
            subagents.append(
                {
                    "subagent_id": f"{tid}-sub{index}",
                    "thread_id": tid,
                    "run_id": f"{tid}-run",
                    "provider": instance,
                    "driver": instance,
                    "origin": "provider_native",
                    "status": "running",
                    "started_at": _iso(t - 300 - 120 * index),
                    "completed_at": None,
                    "updated_at": _iso(t - 3),
                    "title": ("Search call sites", "Run the test suite")[index % 2],
                    "provider_instance_id": instance,
                    "child_thread_id": None,
                    "native_task_id": None,
                    "model": model,
                    "prompt": "Synthetic demo subagent.",
                }
            )
        subagents.append(
            {
                "subagent_id": f"{tid}-done",
                "thread_id": tid,
                "run_id": f"{tid}-run",
                "provider": instance,
                "driver": instance,
                "origin": "provider_native",
                "status": "completed",
                "started_at": _iso(t - 1200),
                "completed_at": _iso(t - 900),
                "updated_at": _iso(t - 900),
                "title": "Read the existing tests",
                "provider_instance_id": instance,
                "child_thread_id": None,
                "native_task_id": None,
                "model": model,
                "prompt": "Synthetic demo subagent.",
            }
        )
    meta: dict[str, Any] = {
        "type": "meta",
        "label": host["id"],
        "ts": int(t * 1000),
        "threads": threads,
        "subagents": subagents,
        "provider_sessions": [],
        "provider_limits": [],
        "token_usage": {"available": False, "error": "Demo host has no T3 usage cache"},
        "error": None,
    }
    if host["id"] == "workstation":
        meta["provider_limits"] = _demo_limits(t)
        meta["token_usage"] = _demo_usage(t)
    return meta


def _demo_limits(t: float) -> list[dict[str, Any]]:
    def window(wid: str, label: str, kind: str, used: float, hours: float, status: str) -> dict[str, Any]:
        return {
            "id": wid,
            "label": label,
            "kind": kind,
            "used_percent": used,
            "resets_at": _iso(t + hours * 3600),
            "status": status,
        }

    return [
        {
            "id": "demo:claude",
            "provider": "claude",
            "label": "Claude",
            "plan": "Max",
            "source": "log",
            "updated_at": _iso(t - 40),
            "windows": [
                window("five_hour", "5h", "session", 82.0, 1.7, "warning"),
                window("seven_day", "Weekly", "weekly", 46.0, 61, "ok"),
            ],
            "error": None,
        },
        {
            "id": "demo:codex",
            "provider": "codex",
            "label": "Codex",
            "plan": "Plus",
            "source": "log",
            "updated_at": _iso(t - 300),
            "windows": [
                window("primary", "5h", "session", 21.0, 3.2, "ok"),
                window("secondary", "Weekly", "weekly", 64.0, 88, "ok"),
            ],
            "error": None,
        },
    ]


def _demo_usage(t: float) -> dict[str, Any]:
    today = datetime.fromtimestamp(t, UTC).date()

    def bucket(total: int, cost: float, cached: int, output: int) -> dict[str, Any]:
        return {"total_tokens": total, "cost_usd": cost, "cached_input_tokens": cached, "output_tokens": output}

    return {
        "available": True,
        "updated_at": _iso(t - 120),
        "since_day": (today - timedelta(days=6)).isoformat(),
        "until_day": today.isoformat(),
        "today_day": today.isoformat(),
        "days": 7,
        "timezone": "UTC",
        "totals": {"today": bucket(18_400_000, 6.12, 15_900_000, 210_000), "range": bucket(96_300_000, 41.75, 0, 0)},
        "providers": [
            {
                "provider": "claude",
                "label": "Claude",
                "today": bucket(12_100_000, 4.40, 10_800_000, 140_000),
                "range": bucket(61_000_000, 29.10, 54_000_000, 820_000),
            },
            {
                "provider": "codex",
                "label": "Codex",
                "today": bucket(6_300_000, 1.72, 5_100_000, 70_000),
                "range": bucket(35_300_000, 12.65, 29_900_000, 400_000),
            },
        ],
    }


async def feed(manager: Any) -> None:
    """Push synthetic messages into every demo host, once per poll interval."""
    specs = {h["id"]: h for h in DEMO_HOSTS}
    for host in manager.hosts:
        spec = specs.get(host.id)
        if spec and spec.get("offline"):
            host.set_status("offline", "ssh: connect to host lab-vm.example.net port 22: Connection timed out")
        elif spec:
            # Backfill a few minutes of history so the charts are not empty at start.
            now = time.time()
            for back in range(180, 0, -1):
                host.handle_message(demo_sample(spec, now - back))
    last_meta = 0.0
    while True:
        now = time.time()
        for host in manager.hosts:
            spec = specs.get(host.id)
            if not spec or spec.get("offline"):
                continue
            host.handle_message(demo_sample(spec, now))
            if now - last_meta >= manager.meta_interval:
                host.handle_message(demo_meta(spec, now))
        if now - last_meta >= manager.meta_interval:
            last_meta = now
        await asyncio.sleep(manager.poll_interval)
