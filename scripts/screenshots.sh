#!/bin/sh
# Regenerate docs/screenshots/*.png from the synthetic demo fleet, headless.
# Needs uv, xvfb-run, ImageMagick (import) and the system GTK 4 / libadwaita
# PyGObject bindings.
set -eu
cd "$(dirname "$0")/.."
port="${PORT:-18787}"
uv run t3-fleet-dashboard --demo --host 127.0.0.1 --port "$port" >/dev/null 2>&1 &
backend=$!
trap 'kill "$backend" 2>/dev/null || true' EXIT INT TERM
for _ in $(seq 1 50); do
    curl -fsS "http://127.0.0.1:$port/api/healthz" >/dev/null 2>&1 && break
    sleep 0.2
done
# An empty config home keeps personal GTK settings and themes out of the images.
config_home=$(mktemp -d)
trap 'kill "$backend" 2>/dev/null || true; rm -rf "$config_home"' EXIT INT TERM
XDG_CONFIG_HOME="$config_home" GDK_BACKEND=x11 GSK_RENDERER=cairo xvfb-run -a -s "-screen 0 1280x900x24" \
    /usr/bin/python3 scripts/screenshots.py --url "http://127.0.0.1:$port" --out docs/screenshots
