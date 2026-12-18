import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from t3_fleet_dashboard.collector import (
    Collector,
    ProviderLimitsCollector,
    merge_provider_limits,
    parse_provider_log_line,
    read_token_usage,
)


def _iso(offset_seconds: int = 0) -> str:
    moment = datetime.now(UTC) + timedelta(seconds=offset_seconds)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _log_line(data: dict, ts: str | None = None) -> str:
    return f"[{ts or _iso()}] NTIVE: {json.dumps(data)}\n"


def _claude_line(now_ts: str | None = None) -> str:
    payload = {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "allowed_warning",
            "resetsAt": int(datetime.now(UTC).timestamp()) + 3600,
            "rateLimitType": "five_hour",
            "unifiedWindows": {
                "five_hour": {
                    "utilization": 0.84,
                    "resetsAt": int(datetime.now(UTC).timestamp()) + 3600,
                    "status": "allowed_warning",
                },
                "seven_day": {
                    "utilization": 0.21,
                    "resetsAt": int(datetime.now(UTC).timestamp()) + 86400,
                    "status": "allowed",
                },
            },
        },
        "written_at": now_ts or _iso(),
    }
    return _log_line(
        {
            "provider": "claudeAgent",
            "providerSessionId": "provider-session:provider-instance:claudeAgent:thread:demo:session",
            "event": {"direction": "incoming", "stage": "decoded", "payload": payload},
        },
        now_ts,
    )


def _codex_line() -> str:
    payload = {
        "method": "account/rateLimits/updated",
        "params": {
            "rateLimits": {
                "limitId": "codex",
                "primary": {
                    "usedPercent": 98,
                    "windowDurationMins": 300,
                    "resetsAt": int(datetime.now(UTC).timestamp()) + 1800,
                },
                "secondary": {
                    "usedPercent": 44,
                    "windowDurationMins": 10080,
                    "resetsAt": int(datetime.now(UTC).timestamp()) + 2 * 86400,
                },
                "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
                "planType": "plus",
                "rateLimitReachedType": None,
            }
        },
    }
    return _log_line(
        {
            "provider": "codex",
            "providerSessionId": "provider-session:provider-instance:codex:shared",
            "event": {"direction": "incoming", "stage": "decoded", "payload": payload},
        }
    )


def _summary_entry() -> dict:
    return {
        "key": "test",
        "summary": {
            "contractVersion": 6,
            "readAt": "2026-12-16T16:57:02.344Z",
            "timeZone": "Europe/Rome",
            "sinceDay": "2026-12-10",
            "untilDay": "2026-12-16",
            "buckets": [
                {
                    "day": "2026-12-15",
                    "provider": "claude",
                    "model": "claude-opus-5-5",
                    "totals": {
                        "uncachedInputTokens": 100,
                        "cachedInputTokens": 1000,
                        "cacheCreationTokens": 50,
                        "outputTokens": 20,
                        "reasoningTokens": 0,
                    },
                    "costUsd": 1.5,
                    "records": 2,
                    "unpricedRecords": 0,
                },
                {
                    "day": "2026-12-16",
                    "provider": "claude",
                    "model": "claude-sonnet-5-5",
                    "totals": {
                        "uncachedInputTokens": 10,
                        "cachedInputTokens": 200,
                        "cacheCreationTokens": 0,
                        "outputTokens": 5,
                        "reasoningTokens": 1,
                    },
                    "costUsd": 0.25,
                    "records": 1,
                    "unpricedRecords": 0,
                },
                {
                    "day": "2026-12-16",
                    "provider": "codex",
                    "model": "gpt-6.3-astra",
                    "totals": {
                        "uncachedInputTokens": 300,
                        "cachedInputTokens": 0,
                        "cacheCreationTokens": 0,
                        "outputTokens": 40,
                        "reasoningTokens": 5,
                    },
                    "costUsd": 0.5,
                    "records": 1,
                    "unpricedRecords": 0,
                },
            ],
        },
    }


def test_parse_provider_log_lines_and_merge_limits():
    claude_samples = parse_provider_log_line(_claude_line())
    assert len(claude_samples) == 1
    assert claude_samples[0]["provider"] == "claude"
    assert claude_samples[0]["instance"] == "claudeAgent"

    codex_samples = parse_provider_log_line(_codex_line())
    assert len(codex_samples) == 1
    assert codex_samples[0]["source"] == "codex"
    assert codex_samples[0]["plan"] == "Plus"
    assert codex_samples[0]["credits"] == {"has_credits": False, "unlimited": False, "balance": "0"}

    entries = merge_provider_limits(
        claude_samples + codex_samples,
        {"claudeAgent": {"displayName": "Claude"}},
        now=datetime.now(UTC).timestamp(),
    )
    by_provider = {entry["provider"]: entry for entry in entries}
    claude = by_provider["claude"]
    assert claude["label"] == "Claude"
    assert [window["label"] for window in claude["windows"]] == ["5h", "Weekly"]
    five_hour = claude["windows"][0]
    assert five_hour["used_percent"] == 84.0
    assert five_hour["status"] == "warning"
    assert claude["windows"][1]["status"] == "ok"

    codex = by_provider["codex"]
    assert codex["label"] == "Codex"
    assert codex["plan"] == "Plus"
    assert [(window["label"], window["status"]) for window in codex["windows"]] == [
        ("5h", "warning"),
        ("Weekly", "ok"),
    ]
    # Rejected providers sort first when they have an active rejected window.
    rejected_samples = parse_provider_log_line(
        _log_line(
            {
                "provider": "claudeAgent",
                "providerSessionId": "provider-session:provider-instance:claudeAgent:thread:demo:session",
                "event": {
                    "direction": "incoming",
                    "stage": "decoded",
                    "payload": {
                        "type": "rate_limit_event",
                        "rate_limit_info": {
                            "status": "rejected",
                            "resetsAt": int(datetime.now(UTC).timestamp()) + 7200,
                            "rateLimitType": "seven_day",
                            "unifiedWindows": {
                                "seven_day": {
                                    "utilization": 1,
                                    "resetsAt": int(datetime.now(UTC).timestamp()) + 7200,
                                    "status": "rejected",
                                }
                            },
                        },
                    },
                },
            }
        )
    )
    assert rejected_samples[0]["windows"]["seven_day"]["status"] == "rejected"
    assert rejected_samples[0]["windows"]["seven_day"]["used_percent"] == 100.0


def test_expired_windows_are_dropped_and_provider_log_ignores_noise():
    old_reset = int(datetime.now(UTC).timestamp()) - 60
    payload = {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "allowed",
            "unifiedWindows": {"five_hour": {"utilization": 0.5, "resetsAt": old_reset, "status": "allowed"}},
        },
    }
    line = _log_line(
        {
            "provider": "claudeAgent",
            "providerSessionId": "provider-session:provider-instance:claudeAgent:thread:demo:session",
            "event": {"payload": payload},
        }
    )
    samples = parse_provider_log_line(line)
    assert merge_provider_limits(samples, {}, now=datetime.now(UTC).timestamp()) == []
    assert parse_provider_log_line("[2026-12-16T00:00:00.000Z] INFO: ordinary log line") == []
    assert parse_provider_log_line("NTIVE: not json containing rate_limit_info") == []


def test_provider_limits_collector_reads_logs_and_http_source(tmp_path):
    logs_dir = tmp_path / "logs" / "provider"
    logs_dir.mkdir(parents=True)
    (logs_dir / "events._global.log").write_text(_codex_line(), encoding="utf-8")
    response = {
        "version": 1,
        "accounts": [
            {
                "id": "acct_demo",
                "providerInstanceId": "opencode",
                "label": "OpenCode Go",
                "windows": [
                    {
                        "id": "go_rolling",
                        "kind": "session",
                        "label": "OpenCode Go · Session (5h)",
                        "usedPercent": 25,
                        "resetsAt": _iso(3600),
                    },
                    {
                        "id": "go_monthly",
                        "kind": "monthly",
                        "label": "OpenCode Go · Monthly",
                        "usedPercent": 100,
                        "resetsAt": _iso(86400),
                    },
                ],
            }
        ],
    }
    seen_headers = []
    state = {"requests": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            state["requests"] += 1
            seen_headers.append(dict(self.headers))
            body = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        settings = {
            "providerInstances": {"codex": {"displayName": "Codex"}},
            "usageLimitSources": {
                "go-accounts": {
                    "enabled": True,
                    "kind": "http",
                    "label": "OpenCode Go",
                    "url": f"http://127.0.0.1:{server.server_port}/usage",
                    "managementKey": "demo-token",
                }
            },
        }
        settings_path = tmp_path / "settings.json"
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        limits = ProviderLimitsCollector(logs_dir, settings_path, http_ttl=60)
        entries = limits.collect()
        entries_again = limits.collect()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    by_source = {entry["source"]: entry for entry in entries}
    assert set(by_source) == {"codex", "http"}
    assert state["requests"] == 1
    assert seen_headers and seen_headers[0].get("Authorization") == "Bearer demo-token"

    go = by_source["http"]
    assert go["label"] == "OpenCode Go"
    assert go["provider"] == "opencode"
    assert [(window["label"], window["used_percent"], window["status"]) for window in go["windows"]] == [
        ("Session (5h)", 25.0, "ok"),
        ("Monthly", 100.0, "rejected"),
    ]
    # Rejected provider sorts first, then the warning provider.
    assert [entry["provider"] for entry in entries] == ["opencode", "codex"]
    assert len(entries_again) == len(entries)
    assert "demo-token" not in json.dumps(entries)


def test_read_token_usage_aggregates_providers_and_totals(tmp_path):
    cache_path = tmp_path / "usage-summary-cache-v1.json"
    older_entry = _summary_entry()
    older_entry["summary"] = {
        **older_entry["summary"],
        "untilDay": "2026-12-15",
        "readAt": "2026-12-15T23:00:00.000Z",
    }
    cache_path.write_text(json.dumps({"version": 1, "entries": [older_entry, _summary_entry()]}), encoding="utf-8")
    usage = read_token_usage(cache_path, now=datetime(2026, 12, 16, 17, 0, tzinfo=UTC))
    assert usage["available"] is True
    assert usage["error"] is None
    assert usage["updated_at"] == "2026-12-16T16:57:02.344Z"
    assert usage["since_day"] == "2026-12-10"
    assert usage["until_day"] == "2026-12-16"
    assert usage["days"] == 7
    assert usage["timezone"] == "Europe/Rome"
    assert usage["totals"]["today"]["total_tokens"] == 555
    assert usage["totals"]["range"]["total_tokens"] == 1725
    assert usage["totals"]["range"]["cost_usd"] == 2.25
    assert [provider["provider"] for provider in usage["providers"]] == ["claude", "codex"]

    claude = usage["providers"][0]
    assert claude["label"] == "Claude"
    assert claude["today"]["total_tokens"] == 215
    assert claude["range"]["total_tokens"] == 1385
    assert claude["range"]["cached_input_tokens"] == 1200
    assert claude["range"]["output_tokens"] == 25
    assert claude["range"]["reasoning_tokens"] == 1
    assert [model["model"] for model in claude["models"]] == ["claude-opus-5-5", "claude-sonnet-5-5"]

    codex = usage["providers"][1]
    assert codex["today"]["total_tokens"] == 340
    assert codex["range"]["total_tokens"] == 340


def test_read_token_usage_does_not_promote_stale_cache_day_to_today(tmp_path):
    cache_path = tmp_path / "usage-summary-cache-v1.json"
    cache_path.write_text(json.dumps({"version": 1, "entries": [_summary_entry()]}), encoding="utf-8")
    usage = read_token_usage(cache_path, now=datetime(2026, 12, 18, 10, 0, tzinfo=UTC))
    assert usage["available"] is True
    assert usage["until_day"] == "2026-12-16"
    assert usage["today_day"] is None
    assert usage["totals"]["today"]["total_tokens"] == 0
    assert usage["totals"]["today"]["cost_usd"] == 0.0
    assert usage["totals"]["range"]["total_tokens"] == 1725
    assert all(provider["today"]["total_tokens"] == 0 for provider in usage["providers"])


def test_read_token_usage_uses_cache_timezone_for_today(tmp_path):
    cache_path = tmp_path / "usage-summary-cache-v1.json"
    cache_path.write_text(json.dumps({"version": 1, "entries": [_summary_entry()]}), encoding="utf-8")
    # 23:30 UTC on 16 Dec is already 17 Dec in Europe/Rome, so the cache day is stale.
    late_usage = read_token_usage(cache_path, now=datetime(2026, 12, 16, 23, 30, tzinfo=UTC))
    assert late_usage["today_day"] is None
    assert late_usage["totals"]["today"]["total_tokens"] == 0
    # 22:30 UTC on 16 Dec is still 16 Dec in Europe/Rome.
    live_usage = read_token_usage(cache_path, now=datetime(2026, 12, 16, 22, 30, tzinfo=UTC))
    assert live_usage["today_day"] == "2026-12-16"
    assert live_usage["totals"]["today"]["total_tokens"] == 555


def test_read_token_usage_missing_or_invalid_cache(tmp_path):
    missing = read_token_usage(tmp_path / "missing.json")
    assert missing["available"] is False
    assert "not found" in missing["error"]
    assert missing["providers"] == []
    assert missing["totals"]["today"]["total_tokens"] == 0

    invalid_path = tmp_path / "invalid.json"
    invalid_path.write_text("{not json", encoding="utf-8")
    invalid = read_token_usage(invalid_path)
    assert invalid["available"] is False
    assert "could not be read" in invalid["error"]


def test_collector_meta_includes_usage_when_state_db_missing(tmp_path):
    userdata = tmp_path / "userdata"
    logs_dir = userdata / "logs" / "provider"
    logs_dir.mkdir(parents=True)
    (logs_dir / "events.test.log").write_text(_claude_line() + _codex_line(), encoding="utf-8")
    (userdata / "usage-summary-cache-v1.json").write_text(
        json.dumps({"version": 1, "entries": [_summary_entry()]}), encoding="utf-8"
    )
    c = Collector("test", str(userdata / "statev2.sqlite"))
    meta = c.read_meta()
    assert meta["error"] and "not found" in meta["error"]
    assert {entry["provider"] for entry in meta["provider_limits"]} == {"claude", "codex"}
    assert meta["token_usage"]["available"] is True
    assert meta["token_usage"]["totals"]["range"]["total_tokens"] == 1725
