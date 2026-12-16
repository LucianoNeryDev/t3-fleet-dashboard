# Contributing to T3 Fleet Dashboard

Thanks for taking the time to improve the project. It is an unofficial, local,
read-only Linux companion for T3 Code.

## Where to contribute

The canonical repository and issue tracker live on the maintainer's Forgejo:

- https://git.lucianonery.dev/LucianoNeryDev/t3-fleet-dashboard
- Mirror: https://github.com/LucianoNeryDev/t3-fleet-dashboard
- Mirror: https://codeberg.org/LucianoNeryDev/t3-fleet-dashboard

Issues and pull requests are preferred on the canonical Forgejo repository;
mirror PRs are handled there.

## Development setup

Requirements:

- Linux with Python 3.11+ and `uv` for the backend and tests.
- System Python 3 with PyGObject and Cairo for the GTK window
  (`python3-gi`, `python3-gi-cairo`, `gir1.2-gtk-4.0`, `gir1.2-adw-1` on
  Debian/Ubuntu; see the README for Fedora and Arch package names).
- `xvfb-run` for the headless GTK smoke test.

Run from a checkout:

```sh
uv sync
uv run pytest -q
uv run t3-fleet-dashboard --host 127.0.0.1 --port 8787
bin/t3-fleet-window
```

The window uses `/usr/bin/python3` because the backend virtual environment does
not include system PyGObject. Do not import GTK from the `uv` environment.

## Checks before a pull request

```sh
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
timeout 12 xvfb-run -a bin/t3-fleet-window --url http://127.0.0.1:8787
```

Keep the native app working on GTK 4.8 / libadwaita 1.2 or newer, the versions
shipped by Debian 13 (trixie) and Ubuntu 24.04-era systems.

## Code guidelines

- Keep the project small and readable; stdlib-only collector and GUI where
  practical.
- The dashboard is **read-only**. Do not add process signals, process kills,
  T3 state writes or remote command execution.
- Keep the backend bound to `127.0.0.1` by default and never commit secrets,
  personal hostnames, Tailscale IPs, SSH usernames or real screenshots.
- T3's `statev2.sqlite` projections are internal and can change between stable
  and nightly releases. Keep SQLite access isolated in the collector adapter,
  fail soft on schema mismatch, and update the supported-versions section in the
  README/tests when adding support.
- Use semantic, accessible GTK widget labels/tooltips and keyboard shortcuts
  consistent with the existing window.
- Add or update tests for collector parsing, attribution, config discovery and
  snapshot API changes.

## Reporting bugs

Include:

- T3 Code version and Linux distribution,
- whether the host is local or SSH-linked,
- exact command and error output (redact tokens, usernames and private hosts),
- whether the issue affects the backend API, the GTK window, or collector data.

## License

By contributing, you agree that your contributions are licensed under the
MIT License in [LICENSE](LICENSE).
