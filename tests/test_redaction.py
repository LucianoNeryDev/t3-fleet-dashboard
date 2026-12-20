"""Secrets in process command lines and subagent prompts never leave the collected host."""

import os
import subprocess
import sys
import time

import pytest

from t3_fleet_dashboard import collector
from t3_fleet_dashboard.collector import REDACTED, process_cmdline, redact_text

# Fake, clearly synthetic values shaped like real credentials.
ANTHROPIC = "sk-ant-api03-" + "A" * 24
GITHUB = "ghp_" + "b" * 36


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["claude", "--api-key", ANTHROPIC], "claude --api-key [redacted]"),
        (["node", "srv.js", "--token=abc123def456", "--port", "3000"], "node srv.js --token=[redacted] --port 3000"),
        (
            ["env", "OPENAI_API_KEY=x1", f"GH_TOKEN={GITHUB}", "codex"],
            "env OPENAI_API_KEY=[redacted] GH_TOKEN=[redacted] codex",
        ),
        (
            ["git", "clone", "https://dev:hunter2@git.example.com/r.git"],
            "git clone https://dev:[redacted]@git.example.com/r.git",
        ),
        (["curl", "-H", "Authorization: Bearer abcdef123456", "https://h/v1?key=zzz&page=2"], None),
        (["curl", "-H", "X-Api-Key: abcdef0123"], "curl -H X-Api-Key: [redacted]"),
        (["app", "--password", "s3cr3t", "--keyboard", "us"], "app --password [redacted] --keyboard us"),
        (["tool", "--client-secret", "--verbose"], "tool --client-secret --verbose"),
        (["run", f"--model=opus {ANTHROPIC}"], "run --model=opus [redacted]"),
    ],
)
def test_process_cmdline_masks_secrets(argv, expected):
    raw = b"\x00".join(a.encode() for a in argv) + b"\x00"
    out = process_cmdline(raw)
    if expected is not None:
        assert out == expected
    for secret in (ANTHROPIC, GITHUB, "abc123def456", "hunter2", "s3cr3t", "abcdef123456", "zzz", "abcdef0123", "x1"):
        assert secret not in out.split(), out
        assert f"={secret}" not in out and f" {secret}" not in out


@pytest.mark.parametrize(
    "argv",
    [
        ["python3", "-m", "http.server", "--bind", "127.0.0.1"],
        ["ssh", "-p", "22", "user@build.example.net"],
        ["opencode", "serve", "--hostname", "127.0.0.1", "--port", "4096"],
        ["node", "/x/claude", "--resume", "a1b2c3", "--cwd=/home/u/project"],
        ["git", "log", "--format=%H %s", "--since=2026-12-01T10:00:00"],
    ],
)
def test_process_cmdline_keeps_ordinary_arguments(argv):
    raw = b"\x00".join(a.encode() for a in argv)
    assert process_cmdline(raw) == " ".join(argv)
    assert REDACTED not in process_cmdline(raw)


def test_redact_text_known_token_shapes():
    text = f"use AKIAIOSFODNN7EXAMPLE then {GITHUB} and eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4f"
    out = redact_text(text)
    assert "AKIA" not in out and "ghp_" not in out and "eyJ" not in out
    assert out.startswith("use [redacted] then [redacted]")
    assert redact_text("http://localhost:3000 time=12:30 a=b") == "http://localhost:3000 time=12:30 a=b"


def test_collector_redacts_a_live_process():
    """A real child process with a secret flag is reported masked by read_processes()."""
    marker = "fleet-redaction-" + str(os.getpid())
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", marker, "--api-key", ANTHROPIC, f"PASSWORD={GITHUB}"]
    )
    try:
        time.sleep(0.2)
        col = collector.Collector("t", "/nonexistent/statev2.sqlite")
        col.static_info()
        procs = {p["pid"]: p for p in col.read_processes(1.0)}
        cmdline = procs[child.pid]["cmdline"]
        assert marker in cmdline
        assert ANTHROPIC not in cmdline and GITHUB not in cmdline
        assert "--api-key [redacted]" in cmdline and "PASSWORD=[redacted]" in cmdline
    finally:
        child.kill()
        child.wait()
