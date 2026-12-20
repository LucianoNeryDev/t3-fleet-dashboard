"""The synthetic demo fleet flows through the real backend code paths."""

import time

from fastapi.testclient import TestClient

from t3_fleet_dashboard.demo import DEMO_HOSTS, demo_config, demo_meta, demo_sample
from t3_fleet_dashboard.main import create_app


def test_demo_messages_drive_attribution():
    app = create_app(demo_config())
    manager = app.state.manager
    now = time.time()
    specs = {h["id"]: h for h in DEMO_HOSTS}
    for host in manager.hosts:
        if not specs[host.id].get("offline"):
            host.handle_message(demo_sample(specs[host.id], now))
            host.handle_message(demo_meta(specs[host.id], now))
    snap = {h["id"]: h for h in manager.snapshot()["hosts"]}
    work = snap["workstation"]
    assert work["status"] == "online"
    assert work["summary"] == {"active_threads": 2, "active_subagents": 2, "active_agents": 4}
    parser = next(t for t in work["threads"] if t["thread_id"] == "t-parser")
    assert parser["resource_source"] == "process_tree" and parser["process_count"] == 4
    assert work["provider_limits"] and work["token_usage"]["available"]
    assert snap["build-box"]["summary"]["active_threads"] == 1


def test_demo_server_serves_a_synthetic_fleet():
    with TestClient(create_app(demo_config()), base_url="http://127.0.0.1:8787") as client:
        deadline = time.time() + 5
        while time.time() < deadline:
            hosts = {h["id"]: h for h in client.get("/api/snapshot").json()["hosts"]}
            if hosts["workstation"]["threads"]:
                break
            time.sleep(0.1)
        assert hosts["workstation"]["status"] == "online"
        assert len(hosts["workstation"]["history"]) >= 180
        assert hosts["lab-vm"]["status"] == "offline"
