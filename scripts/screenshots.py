"""Render the README screenshots from the synthetic demo fleet.

Run through scripts/screenshots.sh, which starts `t3-fleet-dashboard --demo` and
an X virtual framebuffer. Uses the system Python (PyGObject, GTK 4, libadwaita).
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gi  # noqa: E402

gi.require_version("GdkX11", "4.0")
from gi.repository import GdkX11, GLib, Gtk  # noqa: E402

from t3_fleet_dashboard.gtk_app import APP_ID, Adw, Window  # noqa: E402

SHOTS = [
    # (file name, sidebar page, host tab)
    ("overview.png", "hosts", "overview"),
    ("agents.png", "hosts", "agents"),
    ("processes.png", "hosts", "processes"),
    ("usage.png", "hosts", "usage"),
    ("fleet-agents.png", "fleet", "overview"),
]


def capture(window: Gtk.Window, path: Path) -> None:
    """Grab the window's X11 surface with ImageMagick `import` (needs an X server, e.g. Xvfb)."""
    surface = window.get_surface()
    if not isinstance(surface, GdkX11.X11Surface):
        raise SystemExit("screenshots need the X11 GDK backend (run under xvfb-run with GDK_BACKEND=x11)")
    subprocess.run(["import", "-window", str(surface.get_xid()), str(path)], check=True)
    print(f"wrote {path} ({window.get_width()}x{window.get_height()})")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--out", type=Path, default=Path("docs/screenshots"))
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    app = Adw.Application(application_id=APP_ID + ".Screenshots")
    Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
    state = {"window": None, "index": 0, "status": 1}

    def step() -> bool:
        window = state["window"]
        index = state["index"]
        if index > 0:
            capture(window, args.out / SHOTS[index - 1][0])
        if index == len(SHOTS):
            state["status"] = 0
            app.quit()
            return False
        _name, sidebar, tab = SHOTS[index]
        window.sidebar.set_visible_child_name(sidebar)
        window.tabs.set_visible_child_name(tab)
        window.refresh()
        state["index"] += 1
        GLib.timeout_add(2500, step)
        return False

    def activate(application: Adw.Application) -> None:
        window = Window(application, args.url)
        window.set_default_size(1240, 850)
        window.present()
        state["window"] = window
        # Wait for the first snapshots and a few chart points.
        GLib.timeout_add(4000, step)

    app.connect("activate", activate)
    GLib.timeout_add_seconds(60, lambda: (app.quit(), False)[1])
    app.run(None)
    return state["status"]


if __name__ == "__main__":
    os.environ.setdefault("GSK_RENDERER", "cairo")
    raise SystemExit(main())
