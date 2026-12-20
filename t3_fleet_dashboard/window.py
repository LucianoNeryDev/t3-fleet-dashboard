"""`t3-fleet-window` entry point for wheel installs (pipx, `uv tool install`).

The window needs PyGObject with GTK 4 and libadwaita, which distributions ship
for their system Python and which a virtual environment usually lacks. This
launcher runs the window with the current interpreter when it has them, and
otherwise re-executes `gtk_app.py` with the system Python.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

GTK_APP = Path(__file__).with_name("gtk_app.py")


def has_gtk() -> bool:
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
    except (ImportError, ValueError):
        return False
    return True


def main() -> int:
    python = sys.executable if has_gtk() else os.environ.get("T3_FLEET_GTK_PYTHON", "/usr/bin/python3")
    if not Path(python).exists():
        sys.stderr.write(
            f"t3-fleet-window: {python} not found. Install your distribution's GTK 4 and libadwaita "
            "PyGObject packages (see README), or point T3_FLEET_GTK_PYTHON at a Python that has them.\n"
        )
        return 1
    os.execv(python, [python, str(GTK_APP), *sys.argv[1:]])
    return 1  # not reached


if __name__ == "__main__":
    raise SystemExit(main())
