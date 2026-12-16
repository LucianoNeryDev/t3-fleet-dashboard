import json
from pathlib import Path

from t3_fleet_dashboard import collector


def test_t3_meta_read_is_read_only_and_parses(tmp_path):
    # Minimal T3-shaped DB with no rows: queries must not raise and missing tables are tolerated.
    db = tmp_path / "statev2.sqlite"
    import sqlite3

    con = sqlite3.connect(db)
    con.close()
    c = collector.Collector("test", str(db))
    meta = c.read_meta()
    assert meta["type"] == "meta"
    assert meta["threads"] == []
    assert meta["subagents"] == []
    assert meta["error"] and "Unsupported T3 state schema" in meta["error"]


def test_collector_emits_sample_and_meta(tmp_path):
    params = [
        "--label",
        "unit-test",
        "--t3-db",
        str(tmp_path / "missing.sqlite"),
        "--interval",
        "0.5",
        "--meta-interval",
        "0.5",
    ]
    import subprocess
    import sys
    import time

    proc = subprocess.Popen(
        [sys.executable, "-u", str(Path(collector.__file__)), *params],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    lines = []
    try:
        deadline = time.time() + 5
        while time.time() < deadline and len(lines) < 3:
            line = proc.stdout.readline()
            if line:
                lines.append(json.loads(line))
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    types = [m["type"] for m in lines]
    assert "sample" in types
    assert "meta" in types
    sample = next(m for m in lines if m["type"] == "sample")
    assert sample["host"]["hostname"]
    assert "cpu" in sample["host"]
    assert "memory" in sample["host"]
    assert "network" in sample["host"]
    assert "disk_io" in sample["host"]
    assert isinstance(sample["processes"], list)
