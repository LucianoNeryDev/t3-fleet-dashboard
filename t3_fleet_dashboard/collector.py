#!/usr/bin/env python3
"""Host collector for the T3 Fleet Dashboard.

Runs locally or is streamed over SSH as `python3 -u - --label NAME`.
Emits newline-delimited JSON:
  {"type":"sample", ...}  every interval (default 1s)
  {"type":"meta", ...}    every meta interval (default 2s), T3 state projection

Stdlib only: reads /proc, statvfs and the local T3 SQLite state read-only.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import platform
import re
import socket
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
CLK_TCK = os.sysconf("SC_CLK_TCK")
HZ = CLK_TCK

REAL_FS = {
    "ext2",
    "ext3",
    "ext4",
    "xfs",
    "btrfs",
    "zfs",
    "f2fs",
    "vfat",
    "exfat",
    "ntfs",
    "ntfs3",
    "hfsplus",
    "apfs",
    "jfs",
    "reiserfs",
    "overlay",
}
SKIP_MOUNT_PREFIXES = ("/proc", "/sys", "/dev", "/run", "/snap", "/var/lib/docker")
PROVIDER_PATTERNS = (
    ("claude", "Claude Code"),
    ("codex", "Codex"),
    ("opencode", "OpenCode"),
    ("grok", "Grok"),
    ("gemini", "Gemini"),
    ("antigravity", "Antigravity"),
    ("cursor", "Cursor"),
    ("kiro", "Kiro"),
    ("muse", "Muse"),
    ("strix", "Strix"),
    ("pi", "Pi"),
)
SHELLS = {"bash", "zsh", "sh", "dash", "fish", "tmux", "screen"}
INACTIVE_SUBAGENT_STATES = {
    "completed",
    "failed",
    "cancelled",
    "canceled",
    "interrupted",
    "error",
    "aborted",
}
ACTIVE_THREAD_STATES = {"running", "queued", "waiting", "starting", "in_progress", "pending"}


def _read_text(path: str | Path) -> str:
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def _read_bytes(path: str | Path) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError:
        return b""


def meminfo() -> dict[str, int]:
    out: dict[str, int] = {}
    for line in _read_text("/proc/meminfo").splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.split()
        try:
            out[key] = int(parts[0]) * 1024
        except (IndexError, ValueError):
            continue
    return out


def parse_cpu_stat() -> tuple[int, int, list[tuple[int, int]]]:
    total_total = 0
    total_idle = 0
    per_core: list[tuple[int, int]] = []
    for line in _read_text("/proc/stat").splitlines():
        if not line.startswith("cpu"):
            continue
        parts = line.split()
        name = parts[0]
        try:
            nums = [int(x) for x in parts[1:]]
        except ValueError:
            continue
        if len(nums) < 4:
            continue
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums[:8]) if len(nums) >= 8 else sum(nums)
        if name == "cpu":
            total_total, total_idle = total, idle
        else:
            per_core.append((total, idle))
    return total_total, total_idle, per_core


def parse_diskstats() -> dict[str, tuple[int, int]]:
    """Return device -> (read_bytes, write_bytes), whole block devices only."""
    out: dict[str, tuple[int, int]] = {}
    for line in _read_text("/proc/diskstats").splitlines():
        parts = line.split()
        if len(parts) < 10:
            continue
        name = parts[2]
        if name.startswith(("loop", "ram", "fd", "sr", "dm-", "md", "zram", "nbd")):
            continue
        # Skip partitions; keep whole disks (sda, vda, xvda, nvme0n1, mmcblk0).
        if (name[:2] in ("sd", "vd", "hd") or name.startswith("xvd")) and name[-1:].isdigit():
            continue
        if name.startswith("nvme") and "p" in name.rsplit("n", 1)[-1]:
            continue
        if name.startswith("mmcblk") and "p" in name:
            continue
        if not (
            name[:2] in ("sd", "vd", "hd")
            or name.startswith("xvd")
            or name.startswith("nvme")
            or name.startswith("mmcblk")
        ):
            continue
        try:
            sectors_read = int(parts[5])
            sectors_written = int(parts[9])
        except ValueError:
            continue
        out[name] = (sectors_read * 512, sectors_written * 512)
    return out


def parse_net_dev() -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for line in _read_text("/proc/net/dev").splitlines():
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        iface = iface.strip()
        if not iface or iface == "lo":
            continue
        parts = rest.split()
        if len(parts) < 16:
            continue
        try:
            out[iface] = {
                "rx_bytes": int(parts[0]),
                "rx_packets": int(parts[1]),
                "rx_errors": int(parts[2]),
                "rx_dropped": int(parts[3]),
                "tx_bytes": int(parts[8]),
                "tx_packets": int(parts[9]),
                "tx_errors": int(parts[10]),
                "tx_dropped": int(parts[11]),
            }
        except ValueError:
            continue
    return out


def parse_psi() -> dict[str, Any] | None:
    result: dict[str, Any] = {}
    for key in ("cpu", "memory", "io"):
        text = _read_text(f"/proc/pressure/{key}")
        if not text:
            continue
        entry: dict[str, Any] = {}
        for line in text.splitlines():
            parts = line.split()
            if not parts:
                continue
            kind = parts[0]
            vals: dict[str, float | int] = {}
            for pair in parts[1:]:
                if "=" not in pair:
                    continue
                k, v = pair.split("=", 1)
                try:
                    vals[k] = int(float(v)) if k == "total" else float(v)
                except ValueError:
                    continue
            entry[kind] = vals
        if entry:
            result[key] = entry
    return result or None


def parse_mounts() -> list[dict[str, Any]]:
    t3_dir = Path.home() / ".t3"
    try:
        t3_dev = os.stat(t3_dir).st_dev
    except OSError:
        t3_dev = None
    mounts: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for line in _read_text("/proc/mounts").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        device, mount, fstype = parts[0], parts[1], parts[2]
        mount = mount.replace("\\040", " ")
        if mount.startswith(SKIP_MOUNT_PREFIXES):
            continue
        if fstype not in REAL_FS and mount != "/":
            continue
        if (device, mount) in seen:
            continue
        seen.add((device, mount))
        try:
            st = os.statvfs(mount)
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            if total <= 0:
                continue
            used = max(0, total - st.f_bfree * st.f_frsize)
            used_pct = round((total - free) / total * 100, 1) if total else 0.0
            is_t3 = False
            if t3_dev is not None:
                try:
                    is_t3 = os.stat(mount).st_dev == t3_dev
                except OSError:
                    is_t3 = False
            mounts.append(
                {
                    "device": device,
                    "mount": mount,
                    "fstype": fstype,
                    "total_bytes": total,
                    "used_bytes": used,
                    "free_bytes": free,
                    "used_percent": used_pct,
                    "is_t3": is_t3,
                }
            )
        except OSError:
            continue
    mounts.sort(key=lambda m: (m["mount"] != "/", not m["is_t3"], m["mount"]))
    return mounts[:12]


def read_temperatures() -> list[dict[str, Any]]:
    temps: list[dict[str, Any]] = []
    for path in sorted(glob.glob("/sys/class/hwmon/hwmon*/temp*_input"))[:16]:
        try:
            raw = int(Path(path).read_text().strip())
            celsius = raw / 1000.0 if raw > 200 else float(raw)
            if not (-50 <= celsius <= 150):
                continue
            base = os.path.dirname(path)
            name = _read_text(os.path.join(base, "name")).strip() or os.path.basename(base)
            label = _read_text(path.replace("_input", "_label")).strip()
            temps.append({"name": (name + ("/" + label if label else "")).strip("/"), "celsius": round(celsius, 1)})
        except (OSError, ValueError):
            continue
    return temps


def read_loadavg() -> dict[str, Any]:
    parts = _read_text("/proc/loadavg").split()
    try:
        load = [float(parts[0]), float(parts[1]), float(parts[2])]
        runnable, total = (parts[3].split("/") + ["0"])[:2]
        return {"load1": load[0], "load5": load[1], "load15": load[2], "runnable": int(runnable), "total": int(total)}
    except (IndexError, ValueError):
        return {"load1": 0.0, "load5": 0.0, "load15": 0.0, "runnable": 0, "total": 0}


def read_uptime() -> tuple[float, int]:
    parts = _read_text("/proc/uptime").split()
    try:
        uptime = float(parts[0])
    except (IndexError, ValueError):
        uptime = 0.0
    boot = 0
    for line in _read_text("/proc/stat").splitlines():
        if line.startswith("btime "):
            try:
                boot = int(line.split()[1])
            except (IndexError, ValueError):
                boot = 0
            break
    return uptime, boot


PROVIDER_EXACT = {
    "claude": "Claude Code",
    "claude-code": "Claude Code",
    "codex": "Codex",
    "opencode": "OpenCode",
    "grok": "Grok",
    "grok-cli": "Grok",
    "grok-acp": "Grok",
    "gemini": "Gemini",
    "antigravity": "Antigravity",
    "cursor": "Cursor",
    "cursor-agent": "Cursor",
    "kiro": "Kiro",
    "kiro-cli": "Kiro",
    "muse": "Muse",
    "muse-code": "Muse",
    "strix": "Strix",
    "pi": "Pi",
}


def detect_provider(name: str, cmdline: str, exe: str) -> str | None:
    # Avoid matching our own dashboard or T3 desktop internals as agents.
    blob = f"{name} {os.path.basename(exe)} {cmdline}".lower()
    if "t3-resource-monitor" in blob:
        return None
    if "/opt/t3 code" in blob or "apps/server/dist" in blob or "t3-fleet-dashboard" in blob:
        return None
    if name in ("t3", "t3code") or exe.endswith("/t3code"):
        return None
    exe_base = os.path.basename(exe).lower()
    cmd_parts = cmdline.split()
    cmd_base = os.path.basename(cmd_parts[0]).lower() if cmd_parts else ""
    # Grok Bot desktop is a separate app, not the Grok coding agent.
    if "grok-bot" in blob:
        return None
    for token in (name.lower(), exe_base, cmd_base):
        if token in PROVIDER_EXACT:
            return PROVIDER_EXACT[token]
    # Node/python shims often look like `node /path/to/claude` or `npx codex`.
    for part in cmd_parts[:3]:
        base = os.path.basename(part).lower()
        if base in PROVIDER_EXACT:
            return PROVIDER_EXACT[base]
    for needle, label in PROVIDER_PATTERNS:
        if needle == "pi":
            continue
        if re.search(rf"(?:^|[/\s]){re.escape(needle)}(?:$|[\s:._-])", blob):
            return label
    return None


def categorize(name: str, cmdline: str, exe: str, provider: str | None) -> str:
    blob = cmdline.lower()
    if "t3-resource-monitor" in blob:
        return "monitor"
    if name in ("t3", "t3code") or "apps/server/dist" in blob or exe.endswith("/t3code"):
        return "t3"
    if provider:
        return "provider"
    if name in SHELLS or os.path.basename(exe) in SHELLS:
        return "terminal"
    return "other"


class Collector:
    def __init__(self, label: str, t3_db: str, include_all_processes: bool = True) -> None:
        self.label = label
        self.t3_db = Path(os.path.expanduser(t3_db))
        self.include_all_processes = include_all_processes
        self.boot_time = 0
        self.uptime_s = 0.0
        self.host_info: dict[str, Any] = {}
        self.prev_ts: float | None = None
        self.prev_cpu_total: int | None = None
        self.prev_cpu_idle: int | None = None
        self.prev_per_core: list[tuple[int, int]] | None = None
        self.prev_disk: dict[str, tuple[int, int]] = {}
        self.prev_net: dict[str, dict[str, int]] = {}
        self.prev_proc: dict[str, tuple[int, int, int]] = {}
        self.process_count = 0

    def _t3_version(self) -> str | None:
        runtime = Path.home() / ".t3" / "userdata" / "server-runtime.json"
        try:
            data = json.loads(runtime.read_text())
            version = data.get("serverVersion") or data.get("version")
            if version:
                return str(version)
        except (OSError, ValueError):
            pass
        try:
            version = (Path.home() / ".t3" / "userdata" / "desktop-last-started-version").read_text().strip()
            if version:
                return version
        except OSError:
            pass
        return None

    def static_info(self) -> dict[str, Any]:
        self.uptime_s, self.boot_time = read_uptime()
        hostname = socket.gethostname()
        mem = meminfo()
        return {
            "hostname": hostname,
            "os": platform.system(),
            "kernel": platform.release(),
            "arch": platform.machine(),
            "cpu_count": os.cpu_count() or 1,
            "memory_total_bytes": mem.get("MemTotal", 0),
            "boot_time": self.boot_time,
            "t3_version": self._t3_version(),
        }

    def sample(self) -> dict[str, Any]:
        now = time.monotonic()
        dt = (now - self.prev_ts) if self.prev_ts is not None else 0.0
        if dt <= 0:
            dt = 1.0
        self.prev_ts = now

        self.uptime_s, self.boot_time = read_uptime()
        if not self.host_info:
            self.host_info = self.static_info()

        # CPU
        total, idle, per_core = parse_cpu_stat()
        cpu_percent = 0.0
        per_core_pct: list[float] = []
        if self.prev_cpu_total is not None and total > self.prev_cpu_total:
            d_total = total - self.prev_cpu_total
            d_idle = idle - (self.prev_cpu_idle or 0)
            cpu_percent = max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0))
        if self.prev_per_core is not None and len(self.prev_per_core) == len(per_core):
            for (p_total, p_idle), (c_total, c_idle) in zip(self.prev_per_core, per_core, strict=True):
                if c_total > p_total:
                    per_core_pct.append(
                        round(max(0.0, min(100.0, (1.0 - (c_idle - p_idle) / (c_total - p_total)) * 100.0)), 1)
                    )
                else:
                    per_core_pct.append(0.0)
        else:
            per_core_pct = [0.0 for _ in per_core]
        self.prev_cpu_total, self.prev_cpu_idle, self.prev_per_core = total, idle, per_core

        # Memory
        mem = meminfo()
        mem_total = mem.get("MemTotal", 0)
        mem_free = mem.get("MemFree", 0)
        mem_avail = mem.get("MemAvailable", mem_free + mem.get("Cached", 0) + mem.get("Buffers", 0))
        mem_used = max(0, mem_total - mem_avail)
        swap_total = mem.get("SwapTotal", 0)
        swap_free = mem.get("SwapFree", 0)
        memory = {
            "total_bytes": mem_total,
            "available_bytes": mem_avail,
            "used_bytes": mem_used,
            "free_bytes": mem_free,
            "cached_bytes": mem.get("Cached", 0),
            "buffers_bytes": mem.get("Buffers", 0),
            "swap_total_bytes": swap_total,
            "swap_free_bytes": swap_free,
            "swap_used_bytes": max(0, swap_total - swap_free),
            "used_percent": round(mem_used / mem_total * 100.0, 1) if mem_total else 0.0,
        }

        # Disk mounts
        disks = parse_mounts()
        # Disk I/O
        disk_now = parse_diskstats()
        devices_io: list[dict[str, Any]] = []
        total_read_bps = 0.0
        total_write_bps = 0.0
        total_read_bytes = 0
        total_write_bytes = 0
        for dev, (read_bytes, write_bytes) in sorted(disk_now.items()):
            prev = self.prev_disk.get(dev)
            read_bps = max(0.0, (read_bytes - prev[0]) / dt) if prev and read_bytes >= prev[0] else 0.0
            write_bps = max(0.0, (write_bytes - prev[1]) / dt) if prev and write_bytes >= prev[1] else 0.0
            total_read_bps += read_bps
            total_write_bps += write_bps
            total_read_bytes += read_bytes
            total_write_bytes += write_bytes
            devices_io.append(
                {
                    "device": dev,
                    "read_bytes_total": read_bytes,
                    "write_bytes_total": write_bytes,
                    "read_bytes_s": round(read_bps, 1),
                    "write_bytes_s": round(write_bps, 1),
                }
            )
        self.prev_disk = disk_now
        disk_io = {
            "read_bytes_s": round(total_read_bps, 1),
            "write_bytes_s": round(total_write_bps, 1),
            "read_bytes_total": total_read_bytes,
            "write_bytes_total": total_write_bytes,
            "devices": devices_io,
        }

        # Network
        net_now = parse_net_dev()
        interfaces: list[dict[str, Any]] = []
        total_rx_bps = 0.0
        total_tx_bps = 0.0
        total_rx_bytes = 0
        total_tx_bytes = 0
        for iface, cur in sorted(net_now.items()):
            prev = self.prev_net.get(iface)
            rx_bps = (
                max(0.0, (cur["rx_bytes"] - prev["rx_bytes"]) / dt)
                if prev and cur["rx_bytes"] >= prev["rx_bytes"]
                else 0.0
            )
            tx_bps = (
                max(0.0, (cur["tx_bytes"] - prev["tx_bytes"]) / dt)
                if prev and cur["tx_bytes"] >= prev["tx_bytes"]
                else 0.0
            )
            total_rx_bps += rx_bps
            total_tx_bps += tx_bps
            total_rx_bytes += cur["rx_bytes"]
            total_tx_bytes += cur["tx_bytes"]
            interfaces.append(
                {
                    "name": iface,
                    "rx_bytes": cur["rx_bytes"],
                    "tx_bytes": cur["tx_bytes"],
                    "rx_packets": cur["rx_packets"],
                    "tx_packets": cur["tx_packets"],
                    "rx_errors": cur["rx_errors"],
                    "tx_errors": cur["tx_errors"],
                    "rx_dropped": cur["rx_dropped"],
                    "tx_dropped": cur["tx_dropped"],
                    "rx_bytes_s": round(rx_bps, 1),
                    "tx_bytes_s": round(tx_bps, 1),
                }
            )
        self.prev_net = net_now
        network = {
            "interfaces": interfaces,
            "total_rx_bytes_s": round(total_rx_bps, 1),
            "total_tx_bytes_s": round(total_tx_bps, 1),
            "total_rx_bytes": total_rx_bytes,
            "total_tx_bytes": total_tx_bytes,
        }

        # Processes and rates
        processes = self.read_processes(dt)

        host = {
            **self.host_info,
            "uptime_s": round(self.uptime_s, 1),
            "load": read_loadavg(),
            "cpu": {
                "percent": round(cpu_percent, 1),
                "core_count": os.cpu_count() or 1,
                "per_core_percent": per_core_pct,
            },
            "memory": memory,
            "disks": disks,
            "disk_io": disk_io,
            "network": network,
            "psi": parse_psi(),
            "temperatures": read_temperatures(),
            "process_count": self.process_count,
        }
        return {
            "type": "sample",
            "label": self.label,
            "ts": int(time.time() * 1000),
            "host": host,
            "processes": processes,
        }

    def read_processes(self, dt: float) -> list[dict[str, Any]]:
        procs: list[dict[str, Any]] = []
        now_ticks = self.uptime_s * HZ
        seen_keys: set[str] = set()
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            base = f"/proc/{pid}"
            stat_text = _read_text(f"{base}/stat")
            if not stat_text:
                continue
            lpar = stat_text.find("(")
            rpar = stat_text.rfind(")")
            if lpar < 0 or rpar < 0 or rpar <= lpar:
                continue
            name = stat_text[lpar + 1 : rpar]
            rest = stat_text[rpar + 2 :].split()
            if len(rest) < 22:
                continue
            try:
                state = rest[0]
                ppid = int(rest[1])
                utime = int(rest[11])
                stime = int(rest[12])
                num_threads = int(rest[17])
                starttime = int(rest[19])
                vsize = int(rest[20])
                rss_pages = int(rest[21])
            except (ValueError, IndexError):
                continue
            raw_cmd = _read_bytes(f"{base}/cmdline")
            cmdline = raw_cmd.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
            exe = ""
            try:
                exe = os.readlink(f"{base}/exe")
            except OSError:
                exe = ""
            # Skip kernel threads (no cmdline and no userspace exe).
            if not cmdline and not exe:
                continue
            cmdline = cmdline[:360]
            try:
                cwd = os.readlink(f"{base}/cwd")
            except OSError:
                cwd = ""
            io_read = io_write = io_rchar = io_wchar = 0
            io_text = _read_text(f"{base}/io")
            for line in io_text.splitlines():
                if line.startswith("read_bytes:"):
                    try:
                        io_read = int(line.split()[1])
                    except (IndexError, ValueError):
                        pass
                elif line.startswith("write_bytes:"):
                    try:
                        io_write = int(line.split()[1])
                    except (IndexError, ValueError):
                        pass
                elif line.startswith("rchar:"):
                    try:
                        io_rchar = int(line.split()[1])
                    except (IndexError, ValueError):
                        pass
                elif line.startswith("wchar:"):
                    try:
                        io_wchar = int(line.split()[1])
                    except (IndexError, ValueError):
                        pass
            provider = detect_provider(name, cmdline, exe)
            category = categorize(name, cmdline, exe, provider)
            key = f"{pid}:{starttime}"
            seen_keys.add(key)
            ticks = utime + stime
            prev = self.prev_proc.get(key)
            cpu_percent = 0.0
            read_bps = 0.0
            write_bps = 0.0
            if prev is not None:
                d_ticks = max(0, ticks - prev[0])
                cpu_percent = d_ticks / HZ / dt * 100.0
                if io_read >= prev[1]:
                    read_bps = (io_read - prev[1]) / dt
                if io_write >= prev[2]:
                    write_bps = (io_write - prev[2]) / dt
            self.prev_proc[key] = (ticks, io_read, io_write)
            run_time_s = max(0.0, (now_ticks - starttime) / HZ) if starttime else 0.0
            procs.append(
                {
                    "pid": pid,
                    "ppid": ppid,
                    "starttime_ms": int(self.boot_time * 1000 + starttime / HZ * 1000) if self.boot_time else 0,
                    "name": name,
                    "exe": exe[:200],
                    "cmdline": cmdline,
                    "cwd": cwd,
                    "state": state,
                    "category": category,
                    "provider": provider,
                    "threads": num_threads,
                    "cpu_percent": round(min(cpu_percent, 100.0 * (os.cpu_count() or 1)), 1),
                    "cpu_time_ms": int(ticks / HZ * 1000),
                    "rss_bytes": rss_pages * PAGE_SIZE,
                    "vms_bytes": vsize,
                    "io_read_bytes": io_read,
                    "io_write_bytes": io_write,
                    "io_rchar": io_rchar,
                    "io_wchar": io_wchar,
                    "io_read_bytes_s": round(read_bps, 1),
                    "io_write_bytes_s": round(write_bps, 1),
                    "run_time_s": round(run_time_s, 1),
                }
            )
        # Drop old entries so reused pids do not linger.
        self.prev_proc = {k: v for k, v in self.prev_proc.items() if k in seen_keys}
        procs.sort(key=lambda p: (-(p["cpu_percent"] + p["rss_bytes"] / 1048576.0), p["pid"]))
        self.process_count = len(procs)
        if not self.include_all_processes:
            procs = [p for p in procs if p["category"] in ("provider", "t3", "terminal")]
        return procs

    # ---------- T3 state projection (read-only SQLite) ----------

    def read_meta(self) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "type": "meta",
            "label": self.label,
            "ts": int(time.time() * 1000),
            "threads": [],
            "subagents": [],
            "provider_sessions": [],
            "error": None,
        }
        if not self.t3_db.exists():
            meta["error"] = f"T3 state DB not found: {self.t3_db}"
            return meta
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(f"file:{self.t3_db}?mode=ro", uri=True, timeout=0.25)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only = ON")
            con.execute("PRAGMA busy_timeout = 250")
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
            required = ("orchestration_v2_projection_threads", "orchestration_v2_projection_runs")
            missing_required = [name for name in required if name not in tables]
            if missing_required:
                meta["error"] = "Unsupported T3 state schema (missing " + ", ".join(missing_required) + ")"
                return meta
            cutoff = (datetime.now(UTC) - timedelta(hours=24)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            meta["threads"] = self._query_threads(con, cutoff)
            optional = ("orchestration_v2_projection_subagents", "orchestration_v2_projection_provider_sessions")
            missing_optional = [name for name in optional if name not in tables]
            if "orchestration_v2_projection_subagents" in tables:
                meta["subagents"] = self._query_subagents(con, cutoff)
            if "orchestration_v2_projection_provider_sessions" in tables:
                meta["provider_sessions"] = self._query_provider_sessions(con)
            if missing_optional:
                meta["error"] = "T3 state schema partial (missing " + ", ".join(missing_optional) + ")"
        except sqlite3.Error as exc:
            meta["error"] = f"T3 state query failed: {exc}"
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
        return meta

    def _query_threads(self, con: sqlite3.Connection, cutoff: str) -> list[dict[str, Any]]:
        try:
            rows = con.execute(
                """
                SELECT t.thread_id, t.project_id, t.title, t.provider_instance_id,
                       t.created_at, t.updated_at, t.archived_at, t.deleted_at,
                       t.payload_json,
                       r.run_id, r.status AS run_status, r.provider AS run_provider,
                       r.requested_at, r.completed_at, r.payload_json AS run_payload
                FROM orchestration_v2_projection_threads t
                LEFT JOIN orchestration_v2_projection_runs r ON r.run_id = (
                    SELECT run_id FROM orchestration_v2_projection_runs
                    WHERE thread_id = t.thread_id ORDER BY ordinal DESC LIMIT 1
                )
                WHERE t.deleted_at IS NULL
                  AND (
                    r.status IN ('running','queued','waiting','starting','in_progress','pending')
                    OR t.updated_at >= ?
                  )
                ORDER BY COALESCE(r.requested_at, t.updated_at) DESC
                LIMIT 160
                """,
                (cutoff,),
            ).fetchall()
        except sqlite3.Error:
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            try:
                run_payload = json.loads(row["run_payload"] or "{}")
            except (TypeError, ValueError):
                run_payload = {}
            model_sel = payload.get("modelSelection") or {}
            model = model_sel.get("model") if isinstance(model_sel, dict) else None
            if not model and isinstance(model_sel, str):
                model = model_sel
            lineage = payload.get("lineage") or {}
            parent_thread_id = lineage.get("parentThreadId") if isinstance(lineage, dict) else None
            out.append(
                {
                    "thread_id": row["thread_id"],
                    "project_id": row["project_id"],
                    "title": row["title"] or "(untitled)",
                    "provider_instance_id": row["provider_instance_id"] or row["run_provider"],
                    "model": model,
                    "worktree_path": payload.get("worktreePath"),
                    "branch": payload.get("branch"),
                    "parent_thread_id": parent_thread_id,
                    "relationship_to_parent": lineage.get("relationshipToParent")
                    if isinstance(lineage, dict)
                    else None,
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "run_id": row["run_id"],
                    "run_status": row["run_status"],
                    "run_provider": row["run_provider"],
                    "requested_at": row["requested_at"] or run_payload.get("requestedAt"),
                    "started_at": run_payload.get("startedAt") or row["requested_at"],
                    "completed_at": row["completed_at"] or run_payload.get("completedAt"),
                }
            )
        return out

    def _query_subagents(self, con: sqlite3.Connection, cutoff: str) -> list[dict[str, Any]]:
        try:
            rows = con.execute(
                """
                SELECT subagent_id, thread_id, run_id, parent_node_id, provider,
                       child_thread_id, origin, status, started_at, completed_at,
                       updated_at, payload_json, driver, provider_instance_id
                FROM orchestration_v2_projection_subagents
                WHERE status NOT IN ('completed','failed','cancelled','canceled','interrupted','error','aborted')
                   OR updated_at >= ?
                ORDER BY COALESCE(started_at, updated_at) DESC
                LIMIT 160
                """,
                (cutoff,),
            ).fetchall()
        except sqlite3.Error:
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            prompt = payload.get("prompt")
            if isinstance(prompt, str):
                prompt = prompt.strip().replace("\n", " ")[:180]
            out.append(
                {
                    "subagent_id": row["subagent_id"],
                    "thread_id": row["thread_id"],
                    "run_id": row["run_id"],
                    "provider": row["provider"] or row["driver"],
                    "driver": row["driver"],
                    "origin": row["origin"],
                    "status": row["status"],
                    "started_at": row["started_at"],
                    "completed_at": row["completed_at"],
                    "updated_at": row["updated_at"],
                    "title": payload.get("title") or payload.get("description") or None,
                    "provider_instance_id": row["provider_instance_id"],
                    "child_thread_id": payload.get("childThreadId") or row["child_thread_id"],
                    "native_task_id": (payload.get("nativeTaskRef") or {}).get("nativeId")
                    if isinstance(payload.get("nativeTaskRef"), dict)
                    else None,
                    "model": payload.get("executedModel") or payload.get("model"),
                    "prompt": prompt,
                }
            )
        return out

    def _query_provider_sessions(self, con: sqlite3.Connection) -> list[dict[str, Any]]:
        try:
            rows = con.execute(
                """
                SELECT provider_session_id, thread_id, provider, status, model, updated_at,
                       payload_json, driver, provider_instance_id
                FROM orchestration_v2_projection_provider_sessions
                WHERE status IN ('running','starting','busy')
                   OR updated_at >= ?
                ORDER BY updated_at DESC
                LIMIT 80
                """,
                ((datetime.now(UTC) - timedelta(hours=6)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),),
            ).fetchall()
        except sqlite3.Error:
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            out.append(
                {
                    "provider_session_id": row["provider_session_id"],
                    "thread_id": row["thread_id"],
                    "provider": row["provider"] or row["driver"],
                    "status": row["status"],
                    "model": row["model"] or payload.get("model"),
                    "cwd": payload.get("cwd"),
                    "updated_at": row["updated_at"],
                    "driver": row["driver"],
                    "provider_instance_id": row["provider_instance_id"],
                }
            )
        return out


def main() -> None:
    parser = argparse.ArgumentParser(description="T3 Fleet Dashboard host collector")
    parser.add_argument("--label", default=socket.gethostname())
    parser.add_argument("--t3-db", default=str(Path.home() / ".t3" / "userdata" / "statev2.sqlite"))
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--meta-interval", type=float, default=2.0)
    parser.add_argument("--no-all-processes", action="store_true")
    args = parser.parse_args()

    collector = Collector(args.label, args.t3_db, include_all_processes=not args.no_all_processes)
    collector.host_info = collector.static_info()
    last_meta = 0.0
    try:
        while True:
            started = time.monotonic()
            try:
                sample = collector.sample()
                sys.stdout.write(json.dumps(sample, separators=(",", ":")) + "\n")
            except Exception as exc:  # keep stream alive even if one sample fails
                sys.stdout.write(json.dumps({"type": "error", "label": args.label, "error": str(exc)}) + "\n")
            now = time.monotonic()
            if now - last_meta >= args.meta_interval:
                last_meta = now
                try:
                    meta = collector.read_meta()
                    sys.stdout.write(json.dumps(meta, separators=(",", ":")) + "\n")
                except Exception as exc:
                    sys.stdout.write(
                        json.dumps(
                            {
                                "type": "meta",
                                "label": args.label,
                                "ts": int(time.time() * 1000),
                                "threads": [],
                                "subagents": [],
                                "provider_sessions": [],
                                "error": str(exc),
                            }
                        )
                        + "\n"
                    )
            sys.stdout.flush()
            elapsed = time.monotonic() - started
            time.sleep(max(0.05, args.interval - elapsed))
    except (KeyboardInterrupt, BrokenPipeError):
        return


if __name__ == "__main__":
    main()
