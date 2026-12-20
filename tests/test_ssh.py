"""SSH command construction, config validation and host-key verification."""

import getpass
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest

from t3_fleet_dashboard.main import offline_reason, ssh_command, validate_config


def _ssh_host(**extra):
    return {"id": "build", "kind": "ssh", "host": "build.example.net", "user": "dev", **extra}


def test_ssh_command_verifies_host_keys_by_default():
    argv = ssh_command(_ssh_host(), "build", 1.0, 2.0)
    assert "StrictHostKeyChecking=yes" in argv
    assert not any(a.startswith("StrictHostKeyChecking=no") for a in argv)
    assert not any("accept-new" in a for a in argv)
    # The destination follows `--`, so it can never be read as an option.
    assert argv[argv.index("--") + 1] == "dev@build.example.net"
    assert argv[-1].startswith("python3 -u - --label build ")


def test_ssh_command_trust_on_first_use_is_opt_in_and_known_hosts_is_configurable(tmp_path):
    known = tmp_path / "known_hosts"
    argv = ssh_command(_ssh_host(host_key_policy="accept-new", known_hosts_file=str(known)), "build", 1.0, 2.0)
    assert "StrictHostKeyChecking=accept-new" in argv
    assert f"UserKnownHostsFile={known}" in argv


@pytest.mark.parametrize(
    "host",
    [
        {"id": "-x", "kind": "local"},
        {"id": "a b", "kind": "local"},
        {"id": "a", "kind": "telnet"},
        _ssh_host(host="-oProxyCommand=touch /tmp/pwned"),
        _ssh_host(host="good.example; rm -rf ~"),
        _ssh_host(user="-oProxyCommand=x"),
        _ssh_host(user="root@evil"),
        _ssh_host(port=0),
        _ssh_host(port="22"),
        _ssh_host(host_key_policy="no"),
        _ssh_host(known_hosts_file=""),
        {"id": "build", "kind": "ssh"},
    ],
)
def test_validate_config_rejects_unsafe_hosts(host):
    with pytest.raises(ValueError):
        validate_config({"hosts": [host]})


def test_validate_config_accepts_examples():
    validate_config({"hosts": [{"id": "local"}]})
    validate_config({"hosts": [_ssh_host(port=2222), _ssh_host(id="v6", host="[fd7a:115c::1]")]})
    validate_config(
        {"poll_interval_s": 1.0, "meta_interval_s": 2.0, "history_points": 900, "hosts": [{"id": "a", "kind": "local"}]}
    )
    with pytest.raises(ValueError):
        validate_config({"hosts": [{"id": "a"}, {"id": "a"}]})
    with pytest.raises(ValueError):
        validate_config({"poll_interval_s": 0, "hosts": []})


def test_offline_reason_explains_host_key_failure():
    assert "known_hosts" in offline_reason("Host key verification failed.")
    assert offline_reason("Connection refused") == "Connection refused"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def sshd(tmp_path):
    """An unprivileged sshd on a loopback port with a throwaway host key and user key."""
    sshd_bin = Path("/usr/sbin/sshd")
    if not sshd_bin.exists() or not shutil.which("ssh") or not shutil.which("ssh-keygen"):
        pytest.skip("OpenSSH server and client required")
    home = tmp_path
    for name in ("host_key", "user_key"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(home / name)], check=True)
    (home / "authorized_keys").write_text((home / "user_key.pub").read_text())
    os.chmod(home / "authorized_keys", 0o600)
    port = _free_port()
    config = home / "sshd_config"
    config.write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {home / 'host_key'}\n"
        f"AuthorizedKeysFile {home / 'authorized_keys'}\nPidFile {home / 'sshd.pid'}\n"
        "UsePAM no\nStrictModes no\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n"
    )
    proc = subprocess.Popen([str(sshd_bin), "-D", "-e", "-f", str(config)], stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            if proc.poll() is not None:
                pytest.skip("sshd could not start unprivileged here")
            time.sleep(0.1)
    yield {"home": home, "port": port}
    proc.terminate()
    proc.wait(timeout=5)


def _run(argv, home):
    # Use only the throwaway user key, never the caller's agent or ssh config.
    argv = argv[:1] + ["-F", "/dev/null", "-i", str(home / "user_key"), "-o", "IdentitiesOnly=yes"] + argv[1:]
    argv[-1] = "true"
    env = {k: v for k, v in os.environ.items() if k != "SSH_AUTH_SOCK"}
    return subprocess.run(argv, capture_output=True, text=True, timeout=20, env=env)


def test_strict_policy_refuses_unknown_host_key_and_accepts_known_one(sshd):
    home, port = sshd["home"], sshd["port"]
    known = home / "known_hosts"
    host = {"id": "t", "kind": "ssh", "host": "127.0.0.1", "port": port, "user": getpass.getuser()}

    refused = _run(ssh_command({**host, "known_hosts_file": str(known)}, "t", 1.0, 2.0), home)
    assert refused.returncode == 255
    assert "Host key verification failed" in refused.stderr
    assert not known.exists() or "127.0.0.1" not in known.read_text()

    known.write_text(f"[127.0.0.1]:{port} " + (home / "host_key.pub").read_text())
    accepted = _run(ssh_command({**host, "known_hosts_file": str(known)}, "t", 1.0, 2.0), home)
    assert accepted.returncode == 0, accepted.stderr

    # A different key under the same name is refused even though the name is known.
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(home / "other")], check=True)
    known.write_text(f"[127.0.0.1]:{port} " + (home / "other.pub").read_text())
    mismatch = _run(ssh_command({**host, "known_hosts_file": str(known)}, "t", 1.0, 2.0), home)
    assert mismatch.returncode == 255
    assert "verification failed" in mismatch.stderr or "IDENTIFICATION HAS CHANGED" in mismatch.stderr
