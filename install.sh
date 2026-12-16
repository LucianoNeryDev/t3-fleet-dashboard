#!/bin/sh
# User-local installer for T3 Fleet Dashboard (unofficial native T3 Code companion).
set -eu

PREFIX="${PREFIX:-$HOME/.local}"
DATADIR="${XDG_DATA_HOME:-$PREFIX/share}"
APPDIR="$DATADIR/t3-fleet-dashboard"
BINDIR="$PREFIX/bin"
APPLICATIONS="$DATADIR/applications"
ICONS="$DATADIR/icons/hicolor/scalable/apps"
APP_ID="dev.lucianonery.T3Fleet"
WITH_SERVICE=0
NO_DESKTOP=0
UNINSTALL=0
PORT="${PORT:-8787}"

usage() {
    cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --prefix DIR     Installation prefix for the launcher (default: ~/.local)
  --service        Also install and start the systemd --user backend service
                   on 127.0.0.1:${PORT:-8787}; requires uv
  --no-desktop     Do not install the .desktop file or icon
  --uninstall      Remove files installed by this script
  -h, --help       Show this help

The GTK window uses /usr/bin/python3 with system PyGObject (GTK4, libadwaita,
Cairo). No system packages are installed by this script.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --prefix) [ $# -ge 2 ] || { echo "error: --prefix needs a directory" >&2; exit 2; }; PREFIX="$2"; shift 2 ;;
        --service) WITH_SERVICE=1; shift ;;
        --no-desktop) NO_DESKTOP=1; shift ;;
        --uninstall) UNINSTALL=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "error: unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

REPO=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DATADIR="${XDG_DATA_HOME:-$PREFIX/share}"
APPDIR="$DATADIR/t3-fleet-dashboard"
BINDIR="$PREFIX/bin"
APPLICATIONS="$DATADIR/applications"
ICONS="$DATADIR/icons/hicolor/scalable/apps"
SERVICE_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICE_FILE="$SERVICE_DIR/t3-fleet-dashboard.service"

if [ "$UNINSTALL" -eq 1 ]; then
    rm -f "$BINDIR/t3-fleet-window" "$APPLICATIONS/$APP_ID.desktop" "$ICONS/$APP_ID.svg"
    rm -rf "$APPDIR"
    if [ -f "$SERVICE_FILE" ]; then
        echo "Note: $SERVICE_FILE was left in place; disable/remove it manually if installed with --service."
    fi
    echo "Removed T3 Fleet Dashboard files from $DATADIR and $BINDIR."
    exit 0
fi

if [ "$(id -u)" -eq 0 ]; then
    echo "warning: installing as root is not recommended; use a regular user account." >&2
fi
if [ ! -f /usr/bin/python3 ]; then
    echo "error: /usr/bin/python3 not found" >&2
    exit 1
fi
if ! /usr/bin/python3 -c 'import gi, cairo; gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1")' 2>/dev/null; then
    echo "error: system Python is missing GTK4/libadwaita PyGObject bindings." >&2
    echo "Install python3-gi, python3-gi-cairo, gir1.2-gtk-4.0 and gir1.2-adw-1" >&2
    echo "(or your distribution's equivalents) and re-run." >&2
    exit 1
fi

echo "Installing application files to $APPDIR..."
mkdir -p "$APPDIR" "$BINDIR"
rm -rf "$APPDIR/t3_fleet_dashboard" "$APPDIR/packaging"
cp -R "$REPO/t3_fleet_dashboard" "$APPDIR/t3_fleet_dashboard"
cp -R "$REPO/packaging" "$APPDIR/packaging"
for item in pyproject.toml uv.lock README.md LICENSE CHANGELOG.md config.example.json; do
    [ -f "$REPO/$item" ] && cp "$REPO/$item" "$APPDIR/$item"
done
find "$APPDIR" -type d -name __pycache__ -prune -exec rm -rf {} +
find "$APPDIR" -type f -name '*.pyc' -delete

cat > "$BINDIR/t3-fleet-window" <<EOF
#!/bin/sh
exec /usr/bin/python3 "$APPDIR/t3_fleet_dashboard/gtk_app.py" "\$@"
EOF
chmod 755 "$BINDIR/t3-fleet-window"
echo "Launcher: $BINDIR/t3-fleet-window"

if [ "$NO_DESKTOP" -eq 0 ]; then
    mkdir -p "$APPLICATIONS" "$ICONS"
    sed "s|^Exec=.*|Exec=\"$BINDIR/t3-fleet-window\"|" "$REPO/packaging/t3-fleet-window.desktop" > "$APPLICATIONS/$APP_ID.desktop"
    cp "$REPO/packaging/icon.svg" "$ICONS/$APP_ID.svg"
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "$APPLICATIONS" >/dev/null 2>&1 || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache "$DATADIR/icons/hicolor" >/dev/null 2>&1 || true
    fi
    echo "Desktop entry: $APPLICATIONS/$APP_ID.desktop"
fi

if [ "$WITH_SERVICE" -eq 1 ]; then
    UV=$(command -v uv 2>/dev/null || true)
    if [ -z "$UV" ]; then
        echo "error: uv is required for --service (https://docs.astral.sh/uv/)" >&2
        exit 1
    fi
    (cd "$APPDIR" && "$UV" sync --frozen --no-dev)
    mkdir -p "$SERVICE_DIR"
    cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=T3 Fleet Dashboard backend (unofficial T3 Code companion)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$APPDIR
ExecStart=$UV run --project $APPDIR t3-fleet-dashboard --host 127.0.0.1 --port $PORT
Restart=on-failure
RestartSec=5
Environment=HOME=$HOME

[Install]
WantedBy=default.target
EOF
    if command -v systemctl >/dev/null 2>&1; then
        systemctl --user daemon-reload || true
        systemctl --user enable --now t3-fleet-dashboard.service || true
        echo "Backend service: $SERVICE_FILE"
    else
        echo "Wrote $SERVICE_FILE (systemctl not available to start it)."
    fi
fi

cat <<EOF
Done.

Start the backend:
  uv run --project "$APPDIR" t3-fleet-dashboard --host 127.0.0.1 --port $PORT
Or install/enable the user service:
  ./install.sh --service

Then open the native window:
  $BINDIR/t3-fleet-window

Configuration is optional for a single local T3 Code host; for more hosts copy
config.example.json to ~/.config/t3-fleet-dashboard/config.json.
EOF
