import json
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from t3_fleet_dashboard import collector
from t3_fleet_dashboard.main import create_app, derive_host_agents


def _proc(pid, ppid, name, category="other", provider=None, cwd="", cpu=0.0, rss=0, io_r=0, io_w=0):
    return {
        "pid": pid,
        "ppid": ppid,
        "name": name,
        "cmdline": name,
        "cwd": cwd,
        "category": category,
        "provider": provider,
        "cpu_percent": cpu,
        "rss_bytes": rss,
        "io_read_bytes_s": io_r,
        "io_write_bytes_s": io_w,
    }


def _thread(thread_id, title, provider="claudeAgent", worktree="/work/t1", status="running", model="claude-sonnet-5"):
    return {
        "thread_id": thread_id,
        "title": title,
        "provider_instance_id": provider,
        "run_provider": provider,
        "model": model,
        "worktree_path": worktree,
        "branch": "feat/x",
        "run_status": status,
        "requested_at": "2026-12-15T10:00:00.000Z",
        "started_at": "2026-12-15T10:00:01.000Z",
        "updated_at": "2026-12-15T10:01:00.000Z",
    }


def test_attribution_matches_process_tree_and_children():
    sample = {
        "processes": [
            _proc(
                100,
                1,
                "claude",
                category="provider",
                provider="Claude Code",
                cwd="/work/t1",
                cpu=12.5,
                rss=1000,
                io_r=10,
                io_w=20,
            ),
            _proc(101, 100, "node", category="other", cwd="/work/t1", cpu=2.5, rss=500, io_r=5, io_w=5),
            _proc(200, 1, "unrelated", category="other", cwd="/tmp", cpu=99.0, rss=99999),
        ]
    }
    meta = {
        "threads": [_thread("t1", "Thread one")],
        "subagents": [
            {
                "subagent_id": "s1",
                "thread_id": "t1",
                "provider": "claudeAgent",
                "driver": "claudeAgent",
                "origin": "provider_native",
                "status": "running",
                "started_at": "2026-12-15T10:00:02.000Z",
                "updated_at": "2026-12-15T10:00:10.000Z",
                "title": "Explore",
                "model": "claude-sonnet-5",
            }
        ],
        "provider_sessions": [],
    }
    threads, recent, summary = derive_host_agents(sample, meta, "host1", "host1")
    assert len(threads) == 1
    t = threads[0]
    assert t["resource_source"] == "process_tree"
    assert t["shared"] is False
    assert t["pid"] == 100
    assert t["process_count"] == 2
    assert t["cpu_percent"] == 15.0
    assert t["rss_bytes"] == 1500
    assert t["io_read_bytes_s"] == 15
    assert t["io_write_bytes_s"] == 25
    assert summary["active_threads"] == 1
    assert summary["active_subagents"] == 1
    sub = t["subagents"][0]
    assert sub["shared"] is True
    assert sub["resource_source"] == "shared_parent"
    assert sub["pid"] == 100
    assert recent == []


def test_attribution_ignores_other_provider_process_in_same_worktree():
    sample = {
        "processes": [
            _proc(50, 1, "codex", category="provider", provider="Codex", cwd="/work/t1", rss=50000),
            _proc(100, 1, "claude", category="provider", provider="Claude Code", cwd="/work/t1", rss=1000),
        ]
    }
    meta = {
        "threads": [
            _thread("t1", "Claude thread", provider="claudeAgent", worktree="/work/t1"),
            _thread("t2", "Codex thread", provider="codex", worktree="/work/t1"),
        ],
        "subagents": [],
        "provider_sessions": [],
    }
    threads, _, _ = derive_host_agents(sample, meta, "host1", "host1")
    by_id = {t["thread_id"]: t for t in threads}
    assert by_id["t1"]["resource_source"] == "process_tree"
    assert by_id["t1"]["pid"] == 100
    assert by_id["t1"]["rss_bytes"] == 1000
    assert by_id["t2"]["resource_source"] == "process_tree"
    assert by_id["t2"]["pid"] == 50
    assert by_id["t2"]["rss_bytes"] == 50000


def test_shared_provider_pool_and_recent_subagents():
    sample = {
        "processes": [
            _proc(300, 1, "opencode", category="provider", provider="OpenCode", cwd="/home/user", cpu=8.0, rss=4000),
        ]
    }
    meta = {
        "threads": [
            _thread("t1", "Thread A", provider="opencode", worktree="/work/a"),
            _thread("t2", "Thread B", provider="opencode", worktree="/work/b"),
            _thread("t0", "Finished thread", provider="opencode", worktree="/work/z", status="completed"),
        ],
        "subagents": [
            {
                "subagent_id": "s-old",
                "thread_id": "t0",
                "provider": "codex",
                "driver": "codex",
                "origin": "app_owned",
                "status": "completed",
                "started_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
                "completed_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                "updated_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                "title": "Old subagent",
            }
        ],
        "provider_sessions": [],
    }
    threads, recent, summary = derive_host_agents(sample, meta, "host1", "host1")
    assert [t["thread_id"] for t in threads] == ["t1", "t2"]
    for t in threads:
        assert t["shared"] is True
        assert t["resource_source"] == "shared_pool"
        assert t["pid"] == 300
        assert t["rss_bytes"] == 4000
    assert summary["active_threads"] == 2
    assert len(recent) == 1
    assert recent[0]["title"] == "Old subagent"
    assert recent[0]["parent_title"] == "Finished thread"


def test_detect_provider_avoids_false_positives():
    assert (
        collector.detect_provider(
            "opencode", "/home/user/.opencode/bin/opencode serve", "/home/user/.opencode/bin/opencode"
        )
        == "OpenCode"
    )
    assert collector.detect_provider("claude", "claude --print", "/usr/local/bin/claude") == "Claude Code"
    assert collector.detect_provider("python3", "python3 -m http.server", "/usr/bin/python3") is None
    assert collector.detect_provider("pipewire", "/usr/bin/pipewire", "/usr/bin/pipewire") is None
    assert collector.detect_provider("grok-bot", "/home/user/grok-bot --type=renderer", "/home/user/grok-bot") is None


def test_api_snapshot_empty_fleet():
    cfg = {"poll_interval_s": 1.0, "meta_interval_s": 2.0, "history_points": 10, "hosts": []}
    app = create_app(cfg)
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        r = client.get("/api/snapshot")
        assert r.status_code == 200
        data = r.json()
        assert data["hosts"] == []
        assert data["pollIntervalMs"] == 1000
        r = client.get("/api/healthz")
        assert r.json() == {"ok": True, "hosts": 0}
        assert client.get("/").status_code == 404
        assert client.get("/static/app.js").status_code == 404


def test_snapshot_detail_projection():
    app = create_app({"hosts": [{"id": "a"}, {"id": "b"}]})
    client = TestClient(app, base_url="http://127.0.0.1:8787")  # No lifespan, so no collectors.
    app.state.manager.hosts[0].history.extend({"t": i} for i in range(130))
    full = client.get("/api/snapshot").json()["hosts"]
    assert len(full[0]["history"]) == 130
    assert all("processes" in h for h in full)
    a, b = client.get("/api/snapshot?detail=a&processes=false").json()["hosts"]
    assert len(a["history"]) == 120 and "history" not in b
    assert "processes" not in a and "processes" not in b
    a, b = client.get("/api/snapshot?detail=b&history=false").json()["hosts"]
    assert "processes" not in a and "processes" in b
    assert "history" not in b


def test_snapshot_includes_provider_limits_and_token_usage():
    app = create_app({"hosts": [{"id": "a", "label": "A"}]})
    host = app.state.manager.hosts[0]
    limits = [{"id": "codex:codex:codex:codex", "provider": "codex", "label": "Codex", "windows": []}]
    usage = {"available": True, "providers": [], "totals": {"today": {}, "range": {}}}
    host.handle_message(
        {
            "type": "meta",
            "threads": [],
            "subagents": [],
            "provider_sessions": [],
            "provider_limits": limits,
            "token_usage": usage,
            "error": None,
        }
    )
    snap = app.state.manager.snapshot()["hosts"][0]
    assert snap["provider_limits"] == limits
    assert snap["token_usage"] == usage
    # Absent meta still yields conservative empty defaults for older collectors.
    fresh = create_app({"hosts": [{"id": "b"}]}).state.manager.snapshot()["hosts"][0]
    assert fresh["provider_limits"] == []
    assert fresh["token_usage"] == {}


def test_default_config_is_single_local_host(tmp_path, monkeypatch):
    from t3_fleet_dashboard.main import load_config

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.delenv("T3_FLEET_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    cfg = load_config()
    assert len(cfg["hosts"]) == 1
    assert cfg["hosts"][0]["kind"] == "local"
    assert cfg["hosts"][0]["id"] == "local"


def test_config_discovery_from_user_config(tmp_path, monkeypatch):
    from t3_fleet_dashboard.main import load_config

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.delenv("T3_FLEET_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    cfg_path = tmp_path / ".config" / "t3-fleet-dashboard" / "config.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(json.dumps({"hosts": [{"id": "demo", "label": "demo", "kind": "local"}]}))
    cfg = load_config()
    assert [h["id"] for h in cfg["hosts"]] == ["demo"]
    assert cfg["hosts"][0]["label"] == "demo"


def test_explicit_missing_config_raises(tmp_path):
    import pytest

    from t3_fleet_dashboard.main import load_config

    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "nope.json")
