import os
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from t3_fleet_dashboard.main import create_app, is_loopback, read_token_file, request_host_name

TOKEN = "0123456789abcdef0123456789abcdef"


def _client(token=None, base_url="http://127.0.0.1:8787"):
    # No lifespan: no collector processes are started.
    return TestClient(create_app({"hosts": [{"id": "a"}]}, token=token), base_url=base_url)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("127.0.0.1", True),
        ("127.8.9.10", True),
        ("::1", True),
        ("[::1]", True),
        ("localhost", True),
        ("0.0.0.0", False),
        ("::", False),
        ("192.168.1.10", False),
        ("evil.example", False),
        ("", False),
    ],
)
def test_is_loopback(value, expected):
    assert is_loopback(value) is expected


def test_request_host_name_strips_port():
    assert request_host_name("127.0.0.1:8787") == "127.0.0.1"
    assert request_host_name("[::1]:8787") == "[::1]"
    assert request_host_name("LocalHost") == "localhost"
    assert request_host_name("::1") == "::1"


def test_loopback_host_headers_are_served():
    for base in ("http://127.0.0.1:8787", "http://localhost:8787", "http://[::1]:8787"):
        assert _client(base_url=base).get("/api/healthz").status_code == 200


def test_rebound_host_header_is_refused_without_token():
    # A page on attacker.example that rebinds its name to 127.0.0.1 still sends its own Host.
    r = _client(base_url="http://attacker.example:8787").get("/api/snapshot")
    assert r.status_code == 421
    assert "hosts" not in r.text


def test_token_is_required_when_configured():
    client = _client(token=TOKEN, base_url="http://dashboard.lan:8787")
    assert client.get("/api/snapshot").status_code == 401
    assert client.get("/api/snapshot", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/snapshot", headers={"Authorization": TOKEN}).status_code == 401
    ok = client.get("/api/snapshot", headers={"Authorization": f"Bearer {TOKEN}"})
    assert ok.status_code == 200
    assert ok.json()["hosts"][0]["id"] == "a"
    assert ok.headers["cache-control"] == "no-store"


def test_detail_parameter_is_bounded():
    client = _client()
    assert client.get("/api/snapshot", params={"detail": "x" * 129}).status_code == 422
    # An unknown host id is not an error: the window resets its selection from the reply.
    r = client.get("/api/snapshot", params={"detail": "missing"})
    assert r.status_code == 200
    assert all("processes" not in h for h in r.json()["hosts"])


def test_read_token_file_requires_private_mode(tmp_path):
    path = tmp_path / "token"
    path.write_text(TOKEN + "\n")
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        read_token_file(path)
    path.chmod(0o600)
    assert read_token_file(path) == TOKEN
    path.write_text("short")
    with pytest.raises(ValueError):
        read_token_file(path)


def test_cli_refuses_non_loopback_bind_without_token():
    result = subprocess.run(
        [sys.executable, "-m", "t3_fleet_dashboard.main", "--host", "0.0.0.0", "--port", "1"],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "T3_FLEET_TOKEN_FILE": ""},
    )
    assert result.returncode == 2
    assert "refusing to bind 0.0.0.0 without --token-file" in result.stderr
