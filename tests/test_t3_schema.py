"""T3 state projection compatibility, against synthetic databases built from upstream DDL."""

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from t3_fleet_dashboard import collector
from t3_fleet_dashboard.main import derive_host_agents

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime.now(UTC)


def iso(delta_s: float = 0) -> str:
    return (NOW + timedelta(seconds=delta_s)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def build_db(path: Path, schema: str) -> Path:
    """A statev2.sqlite with the given schema and a small synthetic fleet."""
    con = sqlite3.connect(path)
    con.executescript((FIXTURES / f"t3_schema_{schema}.sql").read_text())
    cols = {
        table: {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }

    def insert(table, **row):
        row = {k: v for k, v in row.items() if k in cols[table]}
        keys = ", ".join(row)
        con.execute(f"INSERT INTO {table} ({keys}) VALUES ({', '.join('?' * len(row))})", list(row.values()))

    threads = [
        ("thr-run", "Refactor parser", "running", "claudeAgent", "/work/parser"),
        ("thr-prep", "Write release notes", "preparing", "codex", "/work/notes"),
        ("thr-done", "Old investigation", "completed", "codex", "/work/old"),
    ]
    for thread_id, title, status, provider, worktree in threads:
        insert(
            "orchestration_v2_projection_threads",
            thread_id=thread_id,
            project_id="proj-1",
            title=title,
            default_provider=provider,
            runtime_mode="full-access",
            interaction_mode="default",
            created_at=iso(-3600),
            updated_at=iso(-60),
            payload_json=json.dumps(
                {"worktreePath": worktree, "branch": "feat/x", "modelSelection": {"model": "model-a"}}
            ),
            provider_instance_id=provider,
        )
        for ordinal in (1, 2):
            insert(
                "orchestration_v2_projection_runs",
                run_id=f"{thread_id}-r{ordinal}",
                thread_id=thread_id,
                ordinal=ordinal,
                provider=provider,
                status="completed" if ordinal == 1 else status,
                requested_at=iso(-600 + ordinal),
                completed_at=iso(-500) if ordinal == 1 else None,
                payload_json=json.dumps({"startedAt": iso(-590)}),
                provider_instance_id=provider,
            )
    for sub_id, status, completed in (("sub-live", "running", None), ("sub-done", "completed", iso(-30))):
        insert(
            "orchestration_v2_projection_subagents",
            subagent_id=sub_id,
            thread_id="thr-run",
            run_id="thr-run-r2",
            parent_node_id="node-1",
            provider="claudeAgent",
            origin="provider_native",
            status=status,
            started_at=iso(-120),
            completed_at=completed,
            updated_at=iso(-20),
            payload_json=json.dumps(
                {"title": f"Check {sub_id}", "prompt": "Use GITHUB_TOKEN=ghp_" + "c" * 36 + " to\nlist PRs"}
            ),
            driver="claudeAgent",
            provider_instance_id="claudeAgent",
        )
    insert(
        "orchestration_v2_projection_provider_sessions",
        provider_session_id="sess-1",
        thread_id="thr-run",
        provider="claudeAgent",
        status="running",
        model="model-a",
        updated_at=iso(-5),
        payload_json=json.dumps({"cwd": "/work/parser"}),
        driver="claudeAgent",
    )
    con.commit()
    con.close()
    return path


@pytest.mark.parametrize("schema", ["current", "legacy"])
def test_read_meta_parses_upstream_schema(tmp_path, schema):
    db = build_db(tmp_path / "statev2.sqlite", schema)
    meta = collector.Collector("t", str(db)).read_meta()
    assert meta["error"] is None
    by_id = {t["thread_id"]: t for t in meta["threads"]}
    assert set(by_id) == {"thr-run", "thr-prep", "thr-done"}
    assert by_id["thr-run"]["run_status"] == "running"
    assert by_id["thr-run"]["run_id"] == "thr-run-r2"
    assert by_id["thr-run"]["worktree_path"] == "/work/parser"
    assert by_id["thr-run"]["model"] == "model-a"
    assert by_id["thr-prep"]["run_status"] == "preparing"
    subs = {s["subagent_id"]: s for s in meta["subagents"]}
    assert set(subs) == {"sub-live", "sub-done"}
    assert subs["sub-live"]["provider"] == "claudeAgent"
    assert subs["sub-live"]["driver"] == ("claudeAgent" if schema == "current" else None)
    # Prompt previews are flattened, redacted and capped.
    prompt = subs["sub-live"]["prompt"]
    assert "ghp_" not in prompt and "GITHUB_TOKEN=[redacted]" in prompt and "\n" not in prompt
    assert meta["provider_sessions"][0]["cwd"] == "/work/parser"


def test_preparing_run_counts_as_active(tmp_path):
    meta = collector.Collector("t", str(build_db(tmp_path / "s.sqlite", "current"))).read_meta()
    threads, _recent, summary = derive_host_agents({"processes": []}, meta, "h", "h")
    assert {t["thread_id"] for t in threads} == {"thr-run", "thr-prep"}
    assert summary == {"active_threads": 2, "active_subagents": 1, "active_agents": 3}


def test_missing_required_column_is_reported_not_hidden(tmp_path):
    db = tmp_path / "statev2.sqlite"
    con = sqlite3.connect(db)
    ddl = (FIXTURES / "t3_schema_current.sql").read_text().replace("ordinal INTEGER NOT NULL,", "")
    ddl = "\n".join(line for line in ddl.splitlines() if "runs_thread_ordinal_idx" not in line)
    con.executescript(ddl)
    con.close()
    meta = collector.Collector("t", str(db)).read_meta()
    assert meta["threads"] == []
    assert meta["error"] == "Unsupported T3 state schema (missing column orchestration_v2_projection_runs.ordinal)"


def test_missing_optional_table_is_partial(tmp_path):
    db = build_db(tmp_path / "statev2.sqlite", "current")
    con = sqlite3.connect(db)
    con.execute("DROP TABLE orchestration_v2_projection_subagents")
    con.commit()
    con.close()
    meta = collector.Collector("t", str(db)).read_meta()
    assert len(meta["threads"]) == 3
    assert meta["error"] == "T3 state schema partial (missing orchestration_v2_projection_subagents)"


def test_read_meta_never_writes_the_database(tmp_path):
    db = build_db(tmp_path / "statev2.sqlite", "current")
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    col = collector.Collector("t", str(db))
    for _ in range(3):
        col.read_meta()
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["statev2.sqlite"]
