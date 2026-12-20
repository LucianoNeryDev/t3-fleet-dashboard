"""T3 Fleet Dashboard backend.

Read-only local aggregator: one collector per configured host (local subprocess
or SSH stream), in-memory history, agent/subagent attribution, JSON API.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hmac
import ipaddress
import json
import os
import shlex
import socket
import sys
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

ROOT = Path(__file__).resolve().parent.parent
COLLECTOR_PATH = Path(__file__).resolve().parent / "collector.py"
ACTIVE_RUN_STATES = {"running", "queued", "waiting", "starting", "in_progress", "pending"}


def default_config_path() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return config_home / "t3-fleet-dashboard" / "config.json"


def ssh_user(cfg: dict[str, Any]) -> str:
    """Explicit user, else the current login name (never a hard-coded maintainer)."""
    return str(cfg.get("user") or os.environ.get("USER") or getpass.getuser())


def default_config() -> dict[str, Any]:
    """Single-machine zero-config default: one local collector."""
    label = socket.gethostname() or "local"
    return {
        "poll_interval_s": 1.0,
        "meta_interval_s": 2.0,
        "history_points": 900,
        "hosts": [{"id": "local", "label": label, "kind": "local"}],
    }


INACTIVE_SUBAGENT_STATES = {"completed", "failed", "cancelled", "canceled", "interrupted", "error", "aborted"}


def now_ms() -> int:
    return int(time.time() * 1000)


def parse_iso(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def provider_key(value: str | None) -> str:
    v = (value or "").lower()
    if "claude" in v:
        return "claude"
    if "codex" in v:
        return "codex"
    if "opencode" in v:
        return "opencode"
    if "grok" in v:
        return "grok"
    if "gemini" in v or "antigravity" in v:
        return "gemini"
    if "cursor" in v:
        return "cursor"
    if "kiro" in v:
        return "kiro"
    if "muse" in v:
        return "muse"
    if "strix" in v:
        return "strix"
    if v == "pi" or v.startswith("pi-"):
        return "pi"
    return v or "unknown"


def proc_provider_key(label: str | None) -> str:
    return provider_key(label)


def tree_pids(pid: int, children: dict[int, list[int]]) -> set[int]:
    seen: set[int] = set()
    stack = [pid]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(children.get(cur, ()))
    return seen


def compute_depth(proc: dict[str, Any], by_pid: dict[int, dict[str, Any]]) -> int:
    depth = 0
    cur = proc.get("ppid")
    seen = {proc.get("pid")}
    while cur in by_pid and cur not in seen and depth < 32:
        seen.add(cur)
        depth += 1
        cur = by_pid[cur].get("ppid")
    return depth


def derive_host_agents(
    sample: dict[str, Any] | None,
    meta: dict[str, Any],
    host_id: str,
    host_label: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Return (active_threads_with_subagents, recent_subagents, summary)."""
    threads_meta = meta.get("threads") or []
    subagents_meta = meta.get("subagents") or []
    sessions_meta = meta.get("provider_sessions") or []
    processes = (sample or {}).get("processes") or []
    now = time.time()

    by_pid: dict[int, dict[str, Any]] = {int(p["pid"]): p for p in processes if "pid" in p}
    children: dict[int, list[int]] = {}
    for proc in by_pid.values():
        children.setdefault(int(proc.get("ppid", 0)), []).append(int(proc["pid"]))
    depth_map: dict[int, int] = {}
    for pid, proc in by_pid.items():
        depth_map[pid] = compute_depth(proc, by_pid)

    provider_procs = [p for p in processes if p.get("category") == "provider"]
    by_thread_session: dict[str, list[dict[str, Any]]] = {}
    for session in sessions_meta:
        if session.get("cwd"):
            by_thread_session.setdefault(session.get("thread_id"), []).append(session)

    thread_titles = {t.get("thread_id"): (t.get("title") or "(untitled)") for t in threads_meta}

    pid_owners: dict[int, set[str]] = {}
    agents_out: list[dict[str, Any]] = []
    recent_subagents: list[dict[str, Any]] = []

    # Recently finished subagents from every thread, including threads whose run already ended.
    for sub in subagents_meta:
        if sub.get("status") not in INACTIVE_SUBAGENT_STATES:
            continue
        completed = parse_iso(sub.get("completed_at") or sub.get("updated_at"))
        if completed and now - completed > 24 * 3600:
            continue
        recent_subagents.append(
            {
                "id": sub.get("subagent_id"),
                "thread_id": sub.get("thread_id"),
                "parent_title": thread_titles.get(sub.get("thread_id")) or sub.get("thread_id"),
                "kind": "subagent",
                "title": sub.get("title") or "subagent",
                "provider": sub.get("provider") or sub.get("driver"),
                "model": sub.get("model"),
                "origin": sub.get("origin"),
                "status": sub.get("status"),
                "started_at": sub.get("started_at"),
                "completed_at": sub.get("completed_at"),
                "prompt": sub.get("prompt"),
            }
        )

    def match_thread_processes(thread: dict[str, Any]) -> tuple[dict[str, Any] | None, bool, str]:
        """Return (root_process, shared, source)."""
        worktree = (thread.get("worktree_path") or "").rstrip("/")
        wkey = provider_key(thread.get("provider_instance_id") or thread.get("run_provider"))
        candidates: list[dict[str, Any]] = []
        if worktree:
            for p in provider_procs:
                cwd = (p.get("cwd") or "").rstrip("/")
                if cwd == worktree or cwd.startswith(worktree + "/"):
                    candidates.append(p)
        if not candidates:
            for session in by_thread_session.get(thread.get("thread_id"), []):
                cwd = (session.get("cwd") or "").rstrip("/")
                if not cwd:
                    continue
                for p in provider_procs:
                    pcwd = (p.get("cwd") or "").rstrip("/")
                    if pcwd == cwd or pcwd.startswith(cwd + "/"):
                        candidates.append(p)
        if candidates and wkey and wkey != "unknown":
            matching = [p for p in candidates if proc_provider_key(p.get("provider")) == wkey]
            if matching:
                candidates = matching
        if candidates:
            root = sorted(candidates, key=lambda p: (depth_map.get(int(p["pid"]), 0), int(p["pid"])))[0]
            return root, False, "process_tree"
        # Shared provider pool fallback (e.g. a shared opencode server process).
        pool = [p for p in provider_procs if proc_provider_key(p.get("provider")) == wkey]
        if pool:
            root = sorted(pool, key=lambda p: (-float(p.get("rss_bytes") or 0), int(p["pid"])))[0]
            return root, True, "shared_pool"
        return None, False, "none"

    for thread in threads_meta:
        if thread.get("run_status") not in ACTIVE_RUN_STATES:
            continue
        root, shared, source = match_thread_processes(thread)
        resources = {
            "cpu_percent": None,
            "rss_bytes": None,
            "io_read_bytes_s": None,
            "io_write_bytes_s": None,
            "process_count": None,
            "pid": None,
            "shared": shared,
            "resource_source": source,
            "resource_note": None,
        }
        if root is not None:
            pids = tree_pids(int(root["pid"]), children)
            members = [by_pid[p] for p in pids if p in by_pid]
            resources.update(
                {
                    "cpu_percent": round(sum(float(p.get("cpu_percent") or 0) for p in members), 1),
                    "rss_bytes": int(sum(int(p.get("rss_bytes") or 0) for p in members)),
                    "io_read_bytes_s": round(sum(float(p.get("io_read_bytes_s") or 0) for p in members), 1),
                    "io_write_bytes_s": round(sum(float(p.get("io_write_bytes_s") or 0) for p in members), 1),
                    "process_count": len(members),
                    "pid": int(root["pid"]),
                    "resource_note": "shared process pool" if shared else None,
                }
            )
            label = thread.get("title") or thread.get("thread_id")
            for p in pids:
                pid_owners.setdefault(p, set()).add(label)

        active_subs: list[dict[str, Any]] = []
        thread_subs = [s for s in subagents_meta if s.get("thread_id") == thread.get("thread_id")]
        for sub in thread_subs:
            if sub.get("status") in INACTIVE_SUBAGENT_STATES:
                continue
            started = parse_iso(sub.get("started_at") or sub.get("updated_at"))
            active_subs.append(
                {
                    "id": sub.get("subagent_id"),
                    "thread_id": thread.get("thread_id"),
                    "kind": "subagent",
                    "title": sub.get("title") or "subagent",
                    "provider": sub.get("provider") or sub.get("driver"),
                    "model": sub.get("model"),
                    "origin": sub.get("origin"),
                    "status": sub.get("status") or "running",
                    "started_at": sub.get("started_at"),
                    "updated_at": sub.get("updated_at"),
                    "elapsed_s": max(0.0, now - started) if started else None,
                    "prompt": sub.get("prompt"),
                    "native_task_id": sub.get("native_task_id"),
                    # Provider-native subagents usually share the parent process tree.
                    "cpu_percent": None,
                    "rss_bytes": None,
                    "io_read_bytes_s": None,
                    "io_write_bytes_s": None,
                    "process_count": None,
                    "pid": resources["pid"] if sub.get("origin") == "provider_native" else None,
                    "shared": True,
                    "resource_source": "shared_parent" if resources["pid"] else "none",
                    "resource_note": "shares parent process" if resources["pid"] else None,
                }
            )
        started = parse_iso(thread.get("started_at") or thread.get("requested_at"))
        threads_out = {
            "id": thread.get("thread_id"),
            "thread_id": thread.get("thread_id"),
            "kind": "thread",
            "title": thread.get("title") or "(untitled)",
            "provider": thread.get("provider_instance_id") or thread.get("run_provider"),
            "model": thread.get("model"),
            "status": thread.get("run_status") or "running",
            "origin": "thread",
            "started_at": thread.get("started_at") or thread.get("requested_at"),
            "requested_at": thread.get("requested_at"),
            "updated_at": thread.get("updated_at"),
            "elapsed_s": max(0.0, now - started) if started else None,
            "worktree_path": thread.get("worktree_path"),
            "branch": thread.get("branch"),
            "parent_thread_id": thread.get("parent_thread_id"),
            "subagents": active_subs,
            "recent_subagents": [],
            **resources,
        }
        agents_out.append(threads_out)

    # Recent finished subagents, newest first, capped.
    recent_subagents.sort(key=lambda s: s.get("completed_at") or s.get("started_at") or "", reverse=True)
    recent_subagents = recent_subagents[:30]

    # Attach recent subagents to their parent thread output for the detail panel.
    by_thread_out = {a["thread_id"]: a for a in agents_out}
    for sub in recent_subagents:
        parent = by_thread_out.get(sub.get("thread_id"))
        if parent is not None:
            parent["recent_subagents"].append(sub)

    # Annotate processes with owner attribution for the process explorer.
    for pid, proc in by_pid.items():
        owners = pid_owners.get(pid)
        if owners:
            proc["owner"] = ", ".join(sorted(owners)) if len(owners) <= 2 else f"{len(owners)} agents (shared)"
        else:
            proc["owner"] = None
        proc["depth"] = depth_map.get(pid, 0)

    active_threads = len(agents_out)
    active_subagents = sum(len(a["subagents"]) for a in agents_out)
    summary = {
        "active_threads": active_threads,
        "active_subagents": active_subagents,
        "active_agents": active_threads + active_subagents,
    }
    return agents_out, recent_subagents, summary


class HostState:
    def __init__(self, cfg: dict[str, Any], history_points: int) -> None:
        self.cfg = cfg
        self.id = cfg["id"]
        self.label = cfg.get("label") or self.id
        self.kind = cfg.get("kind", "local")
        self.status = "connecting"
        self.error: str | None = None
        self.since = now_ms()
        self.reconnect_count = 0
        self.last_sample_at: int | None = None
        self.last_meta_at: int | None = None
        self.sample: dict[str, Any] | None = None
        self.meta: dict[str, Any] = {
            "threads": [],
            "subagents": [],
            "provider_sessions": [],
            "provider_limits": [],
            "token_usage": {},
            "error": None,
        }
        self.threads: list[dict[str, Any]] = []
        self.recent_subagents: list[dict[str, Any]] = []
        self.summary: dict[str, Any] = {"active_threads": 0, "active_subagents": 0, "active_agents": 0}
        self.history: deque[dict[str, Any]] = deque(maxlen=history_points)
        if self.kind == "ssh":
            self.connection = f"ssh://{ssh_user(cfg)}@{cfg.get('host')}:{cfg.get('port', 22)}"
        else:
            self.connection = "local"

    def set_status(self, status: str, error: str | None = None) -> None:
        if self.status != status:
            self.status = status
            self.since = now_ms()
        self.error = error

    def handle_message(self, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "sample" and isinstance(msg.get("host"), dict):
            self.sample = msg
            self.last_sample_at = msg.get("ts") or now_ms()
            host = msg["host"]
            disks = host.get("disks") or []
            primary = next((d for d in disks if d.get("mount") == "/"), disks[0] if disks else {})
            point = {
                "t": self.last_sample_at,
                "cpu": host.get("cpu", {}).get("percent", 0),
                "mem": host.get("memory", {}).get("used_percent", 0),
                "mem_used": host.get("memory", {}).get("used_bytes", 0),
                "mem_total": host.get("memory", {}).get("total_bytes", 0),
                "disk_free": primary.get("free_bytes", 0),
                "disk_total": primary.get("total_bytes", 0),
                "read_bps": host.get("disk_io", {}).get("read_bytes_s", 0),
                "write_bps": host.get("disk_io", {}).get("write_bytes_s", 0),
                "rx_bps": host.get("network", {}).get("total_rx_bytes_s", 0),
                "tx_bps": host.get("network", {}).get("total_tx_bytes_s", 0),
            }
            self.history.append(point)
            self.set_status("online", None)
            self._derive()
        elif mtype == "meta":
            self.meta = {
                "threads": msg.get("threads") or [],
                "subagents": msg.get("subagents") or [],
                "provider_sessions": msg.get("provider_sessions") or [],
                "provider_limits": msg.get("provider_limits") or [],
                "token_usage": msg.get("token_usage") or {},
                "error": msg.get("error"),
            }
            self.last_meta_at = msg.get("ts") or now_ms()
            self._derive()
        elif mtype == "error":
            self.error = str(msg.get("error") or "collector error")

    def _derive(self) -> None:
        self.threads, self.recent_subagents, self.summary = derive_host_agents(
            self.sample, self.meta, self.id, self.label
        )

    def snapshot(self, include_history: bool = False) -> dict[str, Any]:
        host = self.sample.get("host") if self.sample else None
        processes = self.sample.get("processes", []) if self.sample else []
        data: dict[str, Any] = {
            "id": self.id,
            "label": self.label,
            "kind": self.kind,
            "connection": self.connection,
            "status": self.status,
            "error": self.error,
            "since": self.since,
            "last_sample_at": self.last_sample_at,
            "last_meta_at": self.last_meta_at,
            "reconnect_count": self.reconnect_count,
            "host": host,
            "processes": processes,
            "meta_error": self.meta.get("error"),
            "threads": self.threads,
            "recent_subagents": self.recent_subagents,
            "summary": self.summary,
            "provider_limits": self.meta.get("provider_limits") or [],
            "token_usage": self.meta.get("token_usage") or {},
        }
        if include_history:
            data["history"] = list(self.history)
        return data


class FleetManager:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.started_at = now_ms()
        self.hosts = [HostState(cfg, int(config.get("history_points", 900))) for cfg in config.get("hosts", [])]
        self.by_id = {h.id: h for h in self.hosts}
        self.tasks: list[asyncio.Task[Any]] = []
        self.procs: dict[str, asyncio.subprocess.Process] = {}
        self.poll_interval = float(config.get("poll_interval_s", 1.0))
        self.meta_interval = float(config.get("meta_interval_s", 2.0))

    async def start(self) -> None:
        for host in self.hosts:
            self.tasks.append(asyncio.create_task(self._run_host(host), name=f"collector-{host.id}"))

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        for proc in list(self.procs.values()):
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        for task in self.tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    def snapshot(self, include_history: bool = False) -> dict[str, Any]:
        return {
            "generatedAt": now_ms(),
            "startedAt": self.started_at,
            "pollIntervalMs": int(self.poll_interval * 1000),
            "hosts": [h.snapshot(include_history=include_history) for h in self.hosts],
        }

    async def _run_host(self, host: HostState) -> None:
        cfg = host.cfg
        while True:
            proc: asyncio.subprocess.Process | None = None
            stderr_tail: deque[str] = deque(maxlen=6)
            stderr_task: asyncio.Task[Any] | None = None
            try:
                # Keep the last offline error visible while retrying; only initial state is "connecting".
                if cfg.get("kind") == "ssh":
                    args = [
                        "ssh",
                        "-p",
                        str(cfg.get("port", 22)),
                        "-o",
                        "BatchMode=yes",
                        "-o",
                        f"ConnectTimeout={int(cfg.get('connect_timeout_s', 5))}",
                        "-o",
                        "ServerAliveInterval=10",
                        "-o",
                        "ServerAliveCountMax=3",
                        "-o",
                        "StrictHostKeyChecking=accept-new",
                        f"{ssh_user(cfg)}@{cfg.get('host')}",
                        f"python3 -u - --label {shlex.quote(host.id)} --interval {self.poll_interval} --meta-interval {self.meta_interval}",
                    ]
                    proc = await asyncio.create_subprocess_exec(
                        *args,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        limit=16 * 1024 * 1024,
                    )
                    assert proc.stdin is not None
                    proc.stdin.write(COLLECTOR_PATH.read_bytes())
                    await proc.stdin.drain()
                    proc.stdin.close()
                else:
                    args = [
                        sys.executable,
                        "-u",
                        str(COLLECTOR_PATH),
                        "--label",
                        host.id,
                        "--interval",
                        str(self.poll_interval),
                        "--meta-interval",
                        str(self.meta_interval),
                    ]
                    proc = await asyncio.create_subprocess_exec(
                        *args,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        limit=16 * 1024 * 1024,
                    )
                self.procs[host.id] = proc

                async def drain_stderr(stream: asyncio.StreamReader, tail: deque[str]) -> None:
                    while True:
                        line = await stream.readline()
                        if not line:
                            return
                        text = line.decode("utf-8", errors="replace").strip()
                        if text:
                            tail.append(text[:300])

                stderr_task = asyncio.create_task(drain_stderr(proc.stderr, stderr_tail))  # type: ignore[arg-type]
                assert proc.stdout is not None
                while True:
                    try:
                        raw = await asyncio.wait_for(proc.stdout.readline(), timeout=25.0)
                    except TimeoutError:
                        raise RuntimeError("collector stream timed out after 25s") from None
                    if not raw:
                        break
                    try:
                        msg = json.loads(raw.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    host.handle_message(msg)
                rc = await proc.wait()
                detail = "; ".join(stderr_tail) if stderr_tail else f"collector exited with code {rc}"
                raise RuntimeError(detail[:400])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if proc is not None:
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        pass
                tail = "; ".join(stderr_tail)
                host.set_status("offline", tail[:400] if tail else str(exc)[:400])
            finally:
                if stderr_task is not None:
                    stderr_task.cancel()
                if proc is not None:
                    self.procs.pop(host.id, None)
                    try:
                        if proc.returncode is None:
                            proc.terminate()
                            await asyncio.wait_for(proc.wait(), timeout=3)
                    except (TimeoutError, ProcessLookupError):
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
            host.reconnect_count += 1
            await asyncio.sleep(3.0)


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load config by explicit path/env or discovery, else a local-only default.

    Order: --config, T3_FLEET_CONFIG, ./config.json, ~/.config/t3-fleet-dashboard/config.json,
    then a zero-config local host. An explicit path that is missing is an error.
    """
    explicit = path or os.environ.get("T3_FLEET_CONFIG")
    if explicit:
        candidate = Path(explicit).expanduser()
        if not candidate.exists():
            raise FileNotFoundError(f"config file not found: {candidate}")
        with candidate.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    for candidate in (Path.cwd() / "config.json", default_config_path()):
        if candidate.exists():
            with candidate.open("r", encoding="utf-8") as fh:
                return json.load(fh)
    return default_config()


LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1", "[::1]"}


def is_loopback(host: str) -> bool:
    """True for loopback bind addresses and host names (127.0.0.0/8, ::1, localhost)."""
    name = host.strip().lower()
    if name in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(name.strip("[]")).is_loopback
    except ValueError:
        return False


def request_host_name(header: str) -> str:
    """Host header without its port: `127.0.0.1:8787` -> `127.0.0.1`, `[::1]:8787` -> `[::1]`."""
    value = header.strip().lower()
    if value.startswith("["):
        return value.split("]", 1)[0] + "]"
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def read_token_file(path: str | Path) -> str:
    """Read an API token from a file that only its owner can read."""
    candidate = Path(path).expanduser()
    mode = candidate.stat().st_mode
    if mode & 0o077:
        raise PermissionError(f"token file {candidate} must not be readable by group or others (chmod 600)")
    token = candidate.read_text(encoding="utf-8").strip()
    if len(token) < 16:
        raise ValueError(f"token in {candidate} is shorter than 16 characters")
    return token


def create_app(config: dict[str, Any] | None = None, token: str | None = None) -> FastAPI:
    """Build the read-only API.

    Without a token, only requests whose Host header names the loopback interface are
    served, which stops a web page from reading the API through DNS rebinding. With a
    token, every request must carry `Authorization: Bearer <token>`.
    """
    cfg = config if config is not None else load_config()
    manager = FleetManager(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await manager.start()
        app.state.manager = manager
        try:
            yield
        finally:
            await manager.stop()

    app = FastAPI(title="T3 Fleet Dashboard", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.manager = manager
    expected = f"Bearer {token}".encode() if token else None

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if expected is not None:
            supplied = request.headers.get("authorization", "").encode()
            if not hmac.compare_digest(supplied, expected):
                return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
        elif not is_loopback(request_host_name(request.headers.get("host", ""))):
            return JSONResponse({"error": "host not allowed"}, status_code=421)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/api/snapshot")
    async def snapshot(
        history: bool = True,
        detail: str | None = Query(None, max_length=128),
        processes: bool = True,
    ) -> JSONResponse:
        payload = manager.snapshot(include_history=history and detail is None)
        for host in payload["hosts"]:
            selected = detail is None or host["id"] == detail
            if not selected or not processes:
                host.pop("processes")
            if selected and history and detail is not None:
                host["history"] = list(manager.by_id[detail].history)[-120:]
        return JSONResponse(payload)

    @app.get("/api/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse({"ok": True, "hosts": len(manager.hosts)})

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="T3 Fleet Dashboard")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--config", default=None)
    parser.add_argument(
        "--token-file",
        default=os.environ.get("T3_FLEET_TOKEN_FILE"),
        help="file (mode 600) holding a bearer token every request must send; required off loopback",
    )
    args = parser.parse_args()
    import uvicorn

    token = read_token_file(args.token_file) if args.token_file else None
    if token is None and not is_loopback(args.host):
        parser.error(f"refusing to bind {args.host} without --token-file: the API exposes process command lines")
    app = create_app(load_config(args.config), token=token)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", timeout_graceful_shutdown=3)


# Uvicorn import string target when run from the project directory:
#   uv run uvicorn t3_fleet_dashboard.main:app --host 127.0.0.1 --port 8787
app = create_app() if (ROOT / "config.json").exists() else FastAPI()


if __name__ == "__main__":
    main()
