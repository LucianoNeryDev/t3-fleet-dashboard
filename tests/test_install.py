"""install.sh and the wheel's window launcher, run against throwaway directories."""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

needs_system_gtk = pytest.mark.skipif(
    subprocess.run(
        [
            "/usr/bin/python3",
            "-c",
            "import gi, cairo; gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1')",
        ],
        capture_output=True,
    ).returncode
    != 0
    if Path("/usr/bin/python3").exists()
    else True,
    reason="install.sh requires system PyGObject with GTK 4 and libadwaita",
)


def _shim(directory: Path, name: str, log: Path) -> None:
    path = directory / name
    path.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\nexit 0\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def sandbox(tmp_path):
    shims = tmp_path / "shims"
    shims.mkdir()
    log = tmp_path / "calls.log"
    for name in ("systemctl", "uv"):
        _shim(shims, name, log)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "PATH": f"{shims}:/usr/bin:/bin",
        "HOME": str(home),
        "PREFIX": str(tmp_path / "prefix"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
    }
    return tmp_path, env, log


def _run(env, *args):
    return subprocess.run(["sh", str(REPO / "install.sh"), *args], env=env, capture_output=True, text=True)


@needs_system_gtk
def test_install_with_service_then_uninstall(sandbox):
    root, env, log = sandbox
    result = _run(env, "--service")
    assert result.returncode == 0, result.stderr

    appdir = root / "data" / "t3-fleet-dashboard"
    launcher = root / "prefix" / "bin" / "t3-fleet-window"
    unit = root / "config" / "systemd" / "user" / "t3-fleet-dashboard.service"
    assert (appdir / "t3_fleet_dashboard" / "gtk_app.py").is_file()
    assert not list(appdir.rglob("__pycache__"))
    assert str(appdir / "t3_fleet_dashboard" / "gtk_app.py") in launcher.read_text()
    assert (root / "data" / "applications" / "dev.lucianonery.T3Fleet.desktop").is_file()
    service = unit.read_text()
    assert "--host 127.0.0.1" in service
    assert "NoNewPrivileges=yes" in service and "UMask=0077" in service
    calls = log.read_text()
    assert "uv sync --frozen --no-dev" in calls
    assert "systemctl --user enable --now t3-fleet-dashboard.service" in calls

    config = root / "config" / "t3-fleet-dashboard"
    config.mkdir()
    (config / "config.json").write_text("{}")
    log.write_text("")
    result = _run(env, "--uninstall")
    assert result.returncode == 0, result.stderr
    assert not appdir.exists() and not launcher.exists() and not unit.exists()
    assert not (root / "data" / "applications" / "dev.lucianonery.T3Fleet.desktop").exists()
    assert (config / "config.json").is_file()
    calls = log.read_text()
    assert "systemctl --user disable --now t3-fleet-dashboard.service" in calls
    assert "systemctl --user daemon-reload" in calls


def test_check_reports_without_installing(sandbox):
    root, env, _ = sandbox
    result = _run(env, "--check")
    assert result.returncode in (0, 1)
    assert "uv (backend and --service)" in result.stdout
    assert not (root / "data").exists() and not (root / "prefix").exists()


def test_unknown_option_is_rejected(sandbox):
    _, env, _ = sandbox
    result = _run(env, "--bogus")
    assert result.returncode == 2 and "unknown option" in result.stderr


def test_window_launcher_falls_back_to_the_configured_python(tmp_path):
    fake = tmp_path / "python"
    fake.write_text('#!/bin/sh\necho "$@"\n')
    fake.chmod(0o755)
    code = (
        "import sys; from t3_fleet_dashboard import window; "
        "window.has_gtk = lambda: False; sys.argv = ['t3-fleet-window', '--url', 'http://127.0.0.1:1']; "
        "raise SystemExit(window.main())"
    )
    env = {**os.environ, "T3_FLEET_GTK_PYTHON": str(fake)}
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert result.returncode == 0
    assert result.stdout.split() == [str(REPO / "t3_fleet_dashboard" / "gtk_app.py"), "--url", "http://127.0.0.1:1"]

    env["T3_FLEET_GTK_PYTHON"] = str(tmp_path / "missing")
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert result.returncode == 1 and "not found" in result.stderr
