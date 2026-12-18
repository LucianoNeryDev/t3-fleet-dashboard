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
from t3_fleet_dashboard.gtk_app import Adw, Window, AgentRow, UsagePanel, APP_ID
app = Adw.Application(application_id=APP_ID)
app.register(None)
Window.refresh = lambda *_: None
window = Window(app, "http://localhost")
window.present()
window.receive([dict(id="test", label="Test", status="offline", host=None, error="Unreachable")])
assert window.notice.get_label() == "Unreachable"
assert len(window.host_rows.rows) == 1
for name in ("overview", "agents", "processes", "usage"):
    window.tabs.set_visible_child_name(name)
    assert window.tabs.get_visible_child_name() == name
row = AgentRow()
row.update(("Test", dict(kind="thread", status="running", title="Example",
                        shared=True, resource_source="shared_pool", pid=42), ""))
assert row.shared.get_visible() and "shared pool" in row.source.get_label()
panel = UsagePanel()
panel.update({
    "provider_limits": [{
        "id": "http:opencode:acct:source",
        "provider": "opencode",
        "label": "OpenCode Go",
        "plan": None,
        "source": "http",
        "updated_at": "2026-12-16T17:00:00.000Z",
        "windows": [
            {"id": "go_rolling", "label": "Session (5h)", "kind": "session", "used_percent": 25.0,
             "resets_at": "2026-12-16T22:00:00.000Z", "status": "ok"},
            {"id": "go_monthly", "label": "Monthly", "kind": "monthly", "used_percent": 100.0,
             "resets_at": "2026-12-18T14:00:00.000Z", "status": "rejected"},
        ],
        "error": None,
    }],
    "token_usage": {
        "available": True,
        "updated_at": "2026-12-16T17:00:00.000Z",
        "since_day": "2026-12-10",
        "until_day": "2026-12-16",
        "today_day": "2026-12-16",
        "days": 7,
        "timezone": "Europe/Rome",
        "totals": {
            "today": {"total_tokens": 102228960, "cost_usd": 2.32},
            "range": {"total_tokens": 841758324, "cost_usd": 114.66},
        },
        "providers": [{
            "provider": "claude",
            "label": "Claude",
            "today": {"total_tokens": 5000, "cost_usd": 0.5},
            "range": {"total_tokens": 1234567, "cost_usd": 80.42, "cached_input_tokens": 1000000,
                      "output_tokens": 25000},
        }],
    },
})
assert len(panel.limits.rows) == 1
assert panel.limits.rows[0].status.get_label() == "LIMIT REACHED"
assert len(panel.limits.rows[0].windows.rows) == 2
assert panel.token_totals.get_visible() and panel.token_table.get_visible()
assert len(panel.token_table.cells) == 1
assert panel.token_table.cells[0][1].get_label() == "5.0K"
panel.update({
    "provider_limits": [],
    "token_usage": {
        "available": True,
        "updated_at": "2026-12-16T17:00:00.000Z",
        "since_day": "2026-12-10",
        "until_day": "2026-12-16",
        "today_day": None,
        "days": 7,
        "timezone": "Europe/Rome",
        "totals": {
            "today": {"total_tokens": 0, "cost_usd": 0.0},
            "range": {"total_tokens": 841758324, "cost_usd": 114.66},
        },
        "providers": [{
            "provider": "claude",
            "label": "Claude",
            "today": {"total_tokens": 0, "cost_usd": 0.0},
            "range": {"total_tokens": 1234567, "cost_usd": 80.42, "cached_input_tokens": 1000000,
                      "output_tokens": 25000},
        }],
    },
})
assert "Today  —" in panel.token_totals.get_label()
assert panel.token_table.cells[0][1].get_label() == "—"
panel.update({"provider_limits": [], "token_usage": {"available": False, "error": "No cache"}})
assert not panel.token_table.get_visible()
window.close()
""",
        ],
        check=True,
        timeout=15,
    )
