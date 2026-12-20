# Architecture

This document describes the `dev` branch. Items marked *(unreleased)* are not
in 0.1.0. The README covers installation and day-to-day use.

## Components

| Component | File | Runs as | Dependencies |
| --- | --- | --- | --- |
| Collector | `t3_fleet_dashboard/collector.py` | one process per host, local or over SSH | Python 3.11+ standard library only |
| Backend | `t3_fleet_dashboard/main.py` | one process on the dashboard machine | FastAPI, Uvicorn |
| Window | `t3_fleet_dashboard/gtk_app.py` | desktop process | system PyGObject, GTK 4.8+, libadwaita 1.2+, Cairo |
| Demo feed | `t3_fleet_dashboard/demo.py` | inside the backend with `--demo` *(unreleased)* | none |

```text
host A: python3 - (collector.py on stdin) ──┐  JSON lines on stdout
host B: python3 - over ssh ─────────────────┤
local:  python3 collector.py ───────────────┘
                                            ▼
              backend: HostState per host, attribution, history
                                            │  GET /api/snapshot (JSON)
                                            ▼
              GTK window: polls once a second on a worker thread
```

For SSH hosts the backend writes `collector.py` to the remote `python3 -`
over stdin, so nothing is installed remotely. If the stream ends, errors, or
is silent for 25 seconds, the backend terminates the collector, marks the host
offline with the last stderr lines, and starts a new one after 3 seconds.

## Collector stream

One JSON object per line on stdout. The collector never writes to T3 files;
the state database is opened with `mode=ro` and `PRAGMA query_only`.

| `type` | Default cadence | Contents |
| --- | --- | --- |
| `sample` | every `poll_interval_s` (1 s) | `host` (CPU, memory, disks, disk I/O, network, PSI, temperatures) and `processes` (pid, ppid, command line, CPU, RSS, I/O) |
| `meta` | every `meta_interval_s` (2 s) | `threads`, `subagents`, `provider_sessions` from the T3 projection, `provider_limits`, `token_usage`, and `error` |
| `error` | on failure | `error` text; the backend shows it on the host card |

Unknown types and lines that are not JSON are ignored. Command lines and
subagent prompt previews are redacted inside the collector, before they reach
the stream *(unreleased)*.

### Measured cost

Measured on 2026-12-20 with the local collector at default intervals, run for
60 seconds on an AMD Ryzen 7 5825U laptop (Debian 12, Python 3.11.2, 627
processes, a T3 database with 18 threads), single run:

- CPU: 631 clock ticks at 100 Hz in 60 s, about 10.5% of one core.
- Resident memory at the end: 44.5 MB.
- Stream: 60 `sample` lines, median 209 KB, and 24 `meta` lines, median
  30 KB, so about 1.8 Mbit/s for one host. Most of a sample is the process
  list.
- `meta` arrived 24 times instead of 30 because reading the T3 database took
  about 0.7 s per pass on this machine.

Numbers on other hosts depend mostly on the process count and the size of the
T3 database. Remote hosts over slow links are not tested.

## Backend

`FleetManager` owns one `HostState` per configured host. A `HostState` keeps
the last sample, the last meta, a ring of `history_points` (900) chart points
and the derived agent view. Attribution matches T3 threads to provider
processes by worktree path and session `cwd`, then sums each matched process
tree; shared provider pools are labelled shared instead of being split.

### HTTP API

Both endpoints are read-only `GET`s. Interactive API docs are disabled.

| Endpoint | Query | Response |
| --- | --- | --- |
| `/api/snapshot` | `history` (bool, default true), `detail` (host id, at most 128 characters), `processes` (bool, default true) | `generatedAt`, `startedAt`, `pollIntervalMs` and `hosts`; with `detail`, only that host keeps its process list and its last 120 history points |
| `/api/healthz` | none | `{"ok": true, "hosts": N}` |

Every response carries `Cache-Control: no-store` and
`X-Content-Type-Options: nosniff` *(unreleased)*.

## Security model

The API exposes process command lines, paths and agent prompts of every
monitored host. It is designed for a single trusted user.

| Boundary | Control |
| --- | --- |
| Network exposure | Binds `127.0.0.1` by default. A non-loopback `--host` is refused unless `--token-file` is given *(unreleased)*. |
| Browser pages on the same machine | Without a token, a request whose `Host` header is not a loopback name gets `421`, which blocks DNS-rebinding reads *(unreleased)*. |
| Token | Read from a file that must not be group- or world-accessible and is at least 16 characters; compared in constant time; sent as `Authorization: Bearer` *(unreleased)*. |
| SSH hosts | `StrictHostKeyChecking=yes`; the key must already be in `known_hosts` or a per-host `known_hosts_file`. `accept-new` is an explicit per-host opt-in. Host, user and port are validated, and the destination follows `--` *(unreleased)*. |
| Secrets in process arguments | Pattern-based redaction in the collector *(unreleased)*. A secret passed as an unlabelled positional argument is not recognised. |
| T3 data | Read-only database connection; provider limits come from T3's own logs and caches, and no provider API is called. |

Not covered: TLS for the API (put it behind a TLS proxy or an SSH tunnel if
it must leave the machine), per-user authorisation, and audit logging.

## Supported configurations

| Configuration | Status |
| --- | --- |
| Linux collector host, Python 3.11 | tested (Debian 12, Python 3.11.2) |
| Window on GTK 4.8.3 / libadwaita 1.2.2 | tested (Debian 12 packages) |
| Window on newer GTK 4 / libadwaita | not tested here |
| T3 Code server 0.1.18-nightly.20261219.6491 with desktop 0.1.16-nightly.20261212.6093 | tested read-only against a live database |
| T3 projection schema of 0.1.18-nightly.20261219.6491 and the same tables without later columns | tested with synthetic fixtures (`tests/fixtures/`) |
| Other T3 releases | not tested; schema drift is reported on the host card |
| SSH hosts with OpenSSH 9.2 | tested against a throwaway local `sshd` in `tests/test_ssh.py` |
| macOS, Windows, BSD collectors | not supported (the collector reads `/proc`) |
| Window under X11 | tested (Xvfb, for the smoke test and screenshots) |
| Window under Wayland | not tested |
| AppImage, Flatpak, distribution packages | not built |
