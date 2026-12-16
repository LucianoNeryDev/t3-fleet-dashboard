# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project uses
[Semantic Versioning](https://semver.org/).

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
