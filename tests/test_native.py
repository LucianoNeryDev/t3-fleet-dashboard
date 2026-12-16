"""Use the system interpreter because the backend venv does not ship GTK."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_native_window():
    python = Path("/usr/bin/python3")
    if not python.exists() or not shutil.which("xvfb-run"):
        pytest.skip("System Python and Xvfb required")
    if subprocess.run([python, "-c", "import gi, cairo; gi.require_version('Adw','1')"]).returncode:
        pytest.skip("Native GTK dependencies unavailable")
    subprocess.run(
        [
            "xvfb-run",
            "-a",
            python,
            "-c",
            """
from t3_fleet_dashboard.gtk_app import Adw, Window, AgentRow, APP_ID
app = Adw.Application(application_id=APP_ID)
app.register(None)
Window.refresh = lambda *_: None
window = Window(app, "http://localhost")
window.present()
window.receive([dict(id="test", label="Test", status="offline", host=None, error="Unreachable")])
assert window.notice.get_label() == "Unreachable"
assert len(window.host_rows.rows) == 1
for name in ("overview", "agents", "processes"):
    window.tabs.set_visible_child_name(name)
    assert window.tabs.get_visible_child_name() == name
row = AgentRow()
row.update(("Test", dict(kind="thread", status="running", title="Example",
                        shared=True, resource_source="shared_pool", pid=42), ""))
assert row.shared.get_visible() and "shared pool" in row.source.get_label()
window.close()
""",
        ],
        check=True,
        timeout=15,
    )
