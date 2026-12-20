# T3 Fleet Dashboard

**Unofficial native GTK4 fleet monitor for T3 Code hosts, agents and resources.**

A small, local, read-only Linux desktop app that shows what is running across
your T3 Code machines: CPU, memory, disks, disk I/O, network throughput,
threads, subagents and processes.

> This is an independent community project and is **not affiliated with or
> endorsed by T3 Code or its maintainers**. “T3 Code” is used only to describe
> compatibility.

- Canonical repository: <https://git.lucianonery.dev/LucianoNeryDev/t3-fleet-dashboard>
- Public mirrors: <https://github.com/LucianoNeryDev/t3-fleet-dashboard> · <https://codeberg.org/LucianoNeryDev/t3-fleet-dashboard>

![Fleet overview](docs/screenshots/overview.png)

## Features

- **Native Linux window** — GTK 4 + libadwaita with Cairo charts; no browser,
  webview, Electron or Tauri.
- **Fleet overview** — hosts online, active agents, fleet CPU, memory, network
  RX/TX and root-disk free.
- **Hosts sidebar** — per-host status, CPU, RAM free, disk free, disk I/O,
  network RX/TX, load average, PSI pressure and active agent count.
- **Fleet agents** — running threads and subagents across every host with
  provider/model, status, elapsed time, CPU/RAM/disk I/O, process attribution
  and a toggle for recently finished subagents.
- **Host detail tabs** — Overview (live charts, filesystems, network interfaces,
  host signals, device I/O, temperatures), Agents, Processes (searchable,
  capped at 100 rows) and Usage.
- **Provider limits & token usage** — the Usage tab shows active Claude, Codex
  and configured HTTP usage-limit windows (used %, reset countdown, warning /
  limit-reached state) and T3's token/cost summary by provider for today and
  the cached range (uncached input, cache read/write, output, reasoning).
- **Read-only** — no process signals, kills, T3 state writes or remote command
  execution.
- **Local-first** — backend binds `127.0.0.1`, no telemetry, no cloud service.

## Architecture

```text
T3 Code machine (local or SSH)
  └─ collector.py — stdlib-only, reads /proc, statvfs, T3 state, logs and usage cache (read-only)
             │ JSON lines over stdin/SSH
             ▼
Dashboard host
  └─ FastAPI backend 127.0.0.1:8787 — JSON /api/snapshot
             │ polling (~1s)
             ▼
     GTK 4 + libadwaita window (Cairo charts)
```

One collector process runs per configured host:

- `kind: "local"` runs `collector.py` as a local subprocess.
- `kind: "ssh"` streams `collector.py` over `ssh -p PORT USER@HOST` via stdin.
  No package install is needed on remote hosts, only Python 3.11+ and a working
  SSH login.

The backend aggregates snapshots, attributes provider processes to T3
threads/subagents, keeps a 15-minute in-memory history and serves the compact
snapshot API. The GTK window polls it off the main thread and updates widgets in
place; it requests only the selected host’s history/processes where possible.

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) describes the collector stream, the
API, the security model, measured collector cost and the supported
configurations.

## Requirements

- Linux with `/proc` and Python 3.11+ for collectors and backend.
- `uv` for the Python backend, tests and service.
- System Python 3 with PyGObject + Cairo, **GTK 4.8+** and **libadwaita 1.2+**
  for the native window.
- `xvfb-run` only for the headless window smoke test.

### System packages

Debian / Ubuntu:

```sh
sudo apt install python3 python3-venv python3-gi python3-gi-cairo \
  gir1.2-gtk-4.0 gir1.2-adw-1 xvfb
```

Fedora:

```sh
sudo dnf install python3 python3-pip python3-gobject gtk4 libadwaita \
  cairo-gobject xorg-x11-server-Xvfb
```

Arch Linux:

```sh
sudo pacman -S python python-gobject gtk4 libadwaita cairo xorg-server-xvfb
```

Install `uv` from <https://docs.astral.sh/uv/> if it is not already present.

The GTK window intentionally uses `/usr/bin/python3` (system PyGObject); the
`uv` virtual environment is only for the backend and tests.

## Install

User-local install into `~/.local`:

```sh
git clone https://git.lucianonery.dev/LucianoNeryDev/t3-fleet-dashboard.git
cd t3-fleet-dashboard
./install.sh
```

This installs:

- `~/.local/share/t3-fleet-dashboard/` — application files,
- `~/.local/bin/t3-fleet-window` — native window launcher,
- `~/.local/share/applications/dev.lucianonery.T3Fleet.desktop` and icon,
- with `--service`: a `systemd --user` backend unit on `127.0.0.1:8787`.

Start the backend:

```sh
uv run t3-fleet-dashboard --host 127.0.0.1 --port 8787
```

Or install and start it as a user service:

```sh
./install.sh --service
```

Then launch the window from the desktop application menu (“T3 Fleet”) or:

```sh
t3-fleet-window
```

Options: `--prefix DIR`, `--no-desktop`, `--uninstall`, `--help`. Unreleased:
`--check` reports missing requirements and exits, and `--uninstall` also stops
and removes the user service (your config is kept).

### Install from a wheel (unreleased)

`uv build` produces a wheel and an sdist in `dist/`. Both install the
`t3-fleet-dashboard` backend and a `t3-fleet-window` command:

```sh
uv build
uv tool install dist/t3_fleet_dashboard-*.whl    # or: pipx install dist/...
t3-fleet-dashboard --host 127.0.0.1 --port 8787 &
t3-fleet-window
```

PyGObject is not a wheel dependency: it comes from the distribution. When the
tool's own Python cannot import GTK 4 and libadwaita, `t3-fleet-window`
re-runs the window with `/usr/bin/python3` (or `T3_FLEET_GTK_PYTHON`). The
wheel does not add a desktop entry; use `install.sh` for that. No AppImage or
Flatpak is built.

### Run from a checkout



```sh
uv sync
uv run t3-fleet-dashboard --host 127.0.0.1 --port 8787
bin/t3-fleet-window
```

The launcher uses `--url http://127.0.0.1:8787` by default; override with
`--url` or `T3_FLEET_URL`.

## Configuration

**Zero-config works for a single local T3 Code host**: if no config file is
found, the backend starts one `local` collector using the machine hostname.

For multiple hosts, copy the example and edit it:

```sh
mkdir -p ~/.config/t3-fleet-dashboard
cp config.example.json ~/.config/t3-fleet-dashboard/config.json
```

```json
{
  "poll_interval_s": 1.0,
  "meta_interval_s": 2.0,
  "history_points": 900,
  "hosts": [
    { "id": "local", "label": "workstation", "kind": "local" },
    {
      "id": "build-box",
      "label": "build-box",
      "kind": "ssh",
      "host": "build-box.example.ts.net",
      "port": 22,
      "user": "youruser"
    }
  ]
}
```

- `kind: "ssh"` requires passwordless SSH (`BatchMode=yes`) and a host key that
  is already in `known_hosts`; see [SSH hosts](#ssh-hosts). If `user` is
  omitted, the current login name is used.
- The config is validated at start-up: host ids, SSH host names, users and
  ports with unexpected characters (for example a leading `-`) are rejected.
- Config lookup order: `--config PATH`, `T3_FLEET_CONFIG`, `./config.json`,
  `~/.config/t3-fleet-dashboard/config.json`, then the zero-config local host.
- Keep personal configs out of git: `config.json` is ignored; only
  `config.example.json` is tracked.
- Unreachable hosts show an offline card with the last error and retry
  automatically.

### SSH hosts

The collector is streamed with `ssh -o BatchMode=yes -o StrictHostKeyChecking=yes`,
so an unknown or changed host key stops the connection and the host card shows
`SSH host key not verified`. Host-key checking is never turned off. Add the key
once, after comparing its fingerprint with the one the host itself reports
(`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on that host):

```sh
ssh-keyscan -p 22 -t ed25519 build-box.example.ts.net > /tmp/build-box.key
ssh-keygen -lf /tmp/build-box.key          # compare with the host's own output
cat /tmp/build-box.key >> ~/.ssh/known_hosts
```

Logging in once with `ssh user@host` and accepting the prompt after checking
the fingerprint does the same. Per-host options (unreleased):

| Key | Default | Meaning |
| --- | --- | --- |
| `known_hosts_file` | OpenSSH default | `UserKnownHostsFile` to verify this host against |
| `host_key_policy` | `"strict"` | `"accept-new"` trusts a host's key the first time it is seen (trust on first use) and still refuses a changed key |
| `connect_timeout_s` | `5` | SSH `ConnectTimeout` in seconds |

## Using the window

- Select a host in the left sidebar, or switch to **Fleet agents** to search
  and filter all hosts.
- `Ctrl+1` / `Ctrl+2` / `Ctrl+3` / `Ctrl+4` — Overview / Agents / Processes / Usage.
- `Ctrl+F` — focus process search on Processes, otherwise fleet search.
- `Esc` — clear search; `Ctrl+R` — refresh now; `F11` — fullscreen.
- **Usage** shows active provider limits with reset countdowns (rejected windows
  first, then warnings), and T3's token usage and estimated cost for today and
  the cached range. Limited windows are omitted once their reset time passes.

| Agents & subagents | Processes |
| --- | --- |
| ![Agents and subagents of one host](docs/screenshots/agents.png) | ![Processes](docs/screenshots/processes.png) |

| Usage | Fleet agents |
| --- | --- |
| ![Provider limits and token usage](docs/screenshots/usage.png) | ![Fleet agents across hosts](docs/screenshots/fleet-agents.png) |

The screenshots show the synthetic demo fleet, not real machines.

## Demo mode

`t3-fleet-dashboard --demo` (unreleased) serves an invented four-host fleet
(threads, subagents, processes, provider limits and token usage) through the
normal backend, so you can try the window without T3 Code or SSH hosts:

```sh
uv run t3-fleet-dashboard --demo
bin/t3-fleet-window
```

`scripts/screenshots.sh` regenerates `docs/screenshots/` from it headless,
under `xvfb-run` with ImageMagick's `import`.

## T3 Code compatibility

- Tested with **T3 Code `0.1.16-nightly.20261212.6093`** on Linux (Debian 13
  era, Python 3.11+).
- Agent/subagent metadata is read **read-only** from T3’s local
  `~/.t3/userdata/statev2.sqlite` SQLite projection
  (`orchestration_v2_projection_*` tables). This is an internal T3 schema and
  may change between T3 releases, especially between stable and nightly.
- The projection reader is tested against synthetic databases built from the
  DDL of T3 Code `0.1.18-nightly.20261219.6491` (projection `schema_version`
  2, in `tests/fixtures/`) and against the same tables without the columns
  later migrations appended. Columns added by later releases (`driver`,
  `provider_instance_id`) are read as empty when absent (unreleased).
- If the projection tables are missing or incompatible, host CPU/memory/disk/
  network telemetry still works, and the UI shows a schema warning naming the
  missing table or column instead of failing. The SQLite queries are isolated in `collector.py` so a future T3
  HTTP/RPC adapter can be added without touching the GTK frontend.
- Provider limits are read-only observations from T3's own artifacts: Claude
  `rate_limit_event` entries and Codex `account/rateLimits/updated` entries in
  `~/.t3/userdata/logs/provider/events*.log`, plus any enabled HTTP
  `usageLimitSources` in `~/.t3/userdata/settings.json` (queried with a short
  timeout and 45-second cache; the management key never leaves the host).
  Windows whose reset time has passed are dropped, and a provider with no
  recent observation simply shows no card. These are **last observed** values,
  not live probes; T3 updates them when a provider runs.
- Token usage and estimated costs come from T3's
  `~/.t3/userdata/usage-summary-cache-v1.json` summary. Totals count uncached
  input, cache read, cache write and output tokens (reasoning tokens are shown
  separately); provider/model pricing and freshness are T3's. If the cache is
  missing or stale, the Usage tab reports that instead of inventing numbers.
- The collector fails soft on all of these files: unknown or partial data yields
  an empty Usage panel or an explanatory card, never a broken telemetry stream.
- Support for other T3 versions is best-effort until verified; please include
  your T3 version in bug reports.

## Attribution and limitations

- **Linux only**; the collector reads `/proc`, `/proc/net/dev`, `/proc/diskstats`,
  `/proc/pressure/*`, `statvfs` and `/sys/class/hwmon`.
- **Network is host-level only** (RX/TX per interface from `/proc/net/dev`).
  Per-agent network accounting would need cgroup/eBPF work and is out of scope.
- Provider processes are matched to running threads by `worktreePath` / session
  `cwd`, then their descendant process tree is summed. Shared provider pools
  (for example a shared `opencode serve` process) are marked **shared**;
  provider-native subagents are marked **shared process** rather than claiming
  isolated numbers. Unmatched resources show `—`.
- Recently finished subagents are shown from the last 24 hours.
- Provider limits are only as fresh as T3's last provider event or quota-source
  poll; the dashboard never calls provider APIs itself. A rejected window stays
  marked until its reset time passes, even if T3 has not emitted a newer sample.
- **Command lines are redacted on the collected host** (unreleased) before they
  are sent: values of flags such as `--api-key`/`--token`/`--password`,
  `NAME=value` pairs whose name contains `token`, `secret`, `password`, `key`
  or `auth`, URL passwords, `Bearer` values and common token shapes (`sk-…`,
  `ghp_…`, `AKIA…`, JWTs) become `[redacted]`. Subagent prompt previews get the
  same treatment. This is pattern-based and cannot recognise every secret: an
  unlabelled secret passed as a bare positional argument is still shown.
- **Not a security boundary**: the local API and window expose process command
  lines and paths. Keep them on a trusted machine and do not expose the backend
  to untrusted networks.

## Local API access

The backend binds `127.0.0.1` by default. Without a token it serves only
requests whose `Host` header names the loopback interface (`127.0.0.1`,
`localhost`, `[::1]`), so a web page cannot read it through DNS rebinding.

To reach it from another machine (unreleased), start it with a bearer token in
a file that only you can read; the backend refuses any non-loopback bind
address without one:

```sh
umask 077; head -c 32 /dev/urandom | base64 > ~/.config/t3-fleet-dashboard/token
uv run t3-fleet-dashboard --host 0.0.0.0 --token-file ~/.config/t3-fleet-dashboard/token
t3-fleet-window --url http://dashboard-host:8787 --token-file ~/.config/t3-fleet-dashboard/token
```

The token travels in clear text over plain HTTP: put the backend behind a VPN
or an SSH tunnel (`ssh -L 8787:127.0.0.1:8787 dashboard-host`) rather than on
an open network. Both commands also read `T3_FLEET_TOKEN_FILE`.

## Development

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
timeout 12 xvfb-run -a bin/t3-fleet-window --url http://127.0.0.1:8787
```

The test suite includes collector parsing, attribution, config discovery,
snapshot API options and a headless GTK smoke test. CI runs the same checks with
Forgejo Actions (`.forgejo/workflows/ci.yml`).

See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md) and
[CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE) © 2026 Luciano Nery.
