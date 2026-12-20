# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Security

- The backend refuses a non-loopback bind address unless it is started with
  `--token-file` (or `T3_FLEET_TOKEN_FILE`); with a token every request needs
  `Authorization: Bearer <token>`, compared in constant time. The window sends
  it with the same option.
- Without a token, requests whose `Host` header is not a loopback name get
  `421`, which blocks DNS-rebinding reads of the API from a browser.
- API responses carry `Cache-Control: no-store`; `detail` is limited to 128
  characters.
- SSH collectors verify host keys with `StrictHostKeyChecking=yes` instead of
  `accept-new`, so a host is trusted only once its key is in `known_hosts`.
  Per-host `known_hosts_file` and an explicit `host_key_policy: "accept-new"`
  opt-in are available; an unverified key is reported on the host card.
- The config is validated before any collector starts: host ids, SSH host
  names, users, ports and intervals with unexpected values are rejected, and
  the SSH destination follows `--` so it can never be parsed as an option.
- Process command lines and subagent prompt previews are redacted by the
  collector before they leave the host: secret-named flags and variables, URL
  passwords, `Bearer` values and common token shapes become `[redacted]`.

### Fixed

- On a T3 state database without the later `provider_instance_id`/`driver`
  columns, the thread query failed silently and no agents were shown. Optional
  columns are now read as empty when absent, a missing required column is
  reported as a schema error, and SQLite errors are no longer swallowed.
- Runs in T3's `preparing` state count as active.
- Usage totals no longer label the cache's last day as "Today" when the T3 usage
  summary is stale; the panel shows "Today —" until today's bucket is present.

### Added

- The wheel now carries full package metadata (readme, licence, URLs,
  classifiers) and a `t3-fleet-window` command that runs the window with the
  system Python when the install's own Python lacks GTK 4.
- `install.sh --check` reports missing requirements without installing.
- `install.sh --uninstall` stops, disables and removes the user service
  instead of leaving it behind; the service unit sets `NoNewPrivileges=yes`
  and `UMask=0077`, and a failed service start is reported.
- `t3-fleet-dashboard --demo` serves a synthetic fleet through the real backend
  and attribution code; `scripts/screenshots.sh` renders the README
  screenshots from it headless. The screenshots now include the Usage tab and
  the fleet agents view.
- Native **Usage** tab (`Ctrl+4`) with provider usage limits and token usage
  from T3's read-only caches/logs: Claude and Codex limit windows with reset
  countdowns and warning/limit-reached states, configured HTTP quota sources
  (e.g. OpenCode Go), and T3 token usage/cost totals by provider for today and
  the cached range.
- Collector meta messages now carry `provider_limits` and `token_usage`; host
  snapshots expose both fields to the API and GTK window.
- Unit tests for log parsing, HTTP quota sources, token aggregation, expired
  window pruning and the Usage UI smoke test.

## [0.1.0] - 2026-12-16

First public open-source release.

### Added

- Native GTK4 + libadwaita desktop window with Cairo charts and keyboard
  shortcuts: fleet summary, hosts sidebar, Fleet agents view with search and
  recent subagents, and host Overview / Agents / Processes tabs.
- Read-only FastAPI backend with JSON snapshot API, compact `detail`,
  `history` and `processes` query options.
- Stdlib host collector streamed locally or over SSH (stdin); Linux `/proc`,
  `statvfs`, disk I/O, network interface counters, PSI pressure, temperatures
  and T3 state projection metadata.
- Thread/subagent attribution with shared-provider-pool labeling.
- Zero-config single-machine default; optional `~/.config/t3-fleet-dashboard/config.json`.
- `install.sh` user-local installer, `t3-fleet-window` launcher, desktop entry
  and icon; optional systemd user backend service.
- MIT License, contributing/security/changelog docs, issue templates and CI
  workflow (ruff + pytest + GTK Xvfb smoke test).
