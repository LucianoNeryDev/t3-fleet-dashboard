#!/usr/bin/env python3
"""Host collector for the T3 Fleet Dashboard.

Runs locally or is streamed over SSH as `python3 -u - --label NAME`.
Emits newline-delimited JSON:
  {"type":"sample", ...}  every interval (default 1s)
  {"type":"meta", ...}    every meta interval (default 2s), T3 state projection

Stdlib only: reads /proc, statvfs and the local T3 SQLite state read-only.
"""

from __future__ import annotations

import argparse
import functools
import glob
import json
import os
import platform
import re
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
CLK_TCK = os.sysconf("SC_CLK_TCK")
HZ = CLK_TCK

REAL_FS = {
    "ext2",
    "ext3",
    "ext4",
    "xfs",
    "btrfs",
    "zfs",
    "f2fs",
    "vfat",
    "exfat",
    "ntfs",
    "ntfs3",
    "hfsplus",
    "apfs",
    "jfs",
    "reiserfs",
    "overlay",
}
SKIP_MOUNT_PREFIXES = ("/proc", "/sys", "/dev", "/run", "/snap", "/var/lib/docker")
PROVIDER_PATTERNS = (
    ("claude", "Claude Code"),
    ("codex", "Codex"),
    ("opencode", "OpenCode"),
    ("grok", "Grok"),
    ("gemini", "Gemini"),
    ("antigravity", "Antigravity"),
    ("cursor", "Cursor"),
    ("kiro", "Kiro"),
    ("muse", "Muse"),
    ("strix", "Strix"),
    ("pi", "Pi"),
)
SHELLS = {"bash", "zsh", "sh", "dash", "fish", "tmux", "screen"}
INACTIVE_SUBAGENT_STATES = {
    "completed",
    "failed",
    "cancelled",
    "canceled",
    "interrupted",
    "error",
    "aborted",
}
ACTIVE_THREAD_STATES = {"running", "queued", "preparing", "waiting", "starting", "in_progress", "pending"}


def _read_text(path: str | Path) -> str:
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def _read_bytes(path: str | Path) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError:
        return b""


# ---------- Secret redaction (runs on the collected host, before anything is sent) ----------

REDACTED = "[redacted]"
# Name segments (split on - and _) that mark a flag, variable or query parameter as secret.
SECRET_NAME_PARTS = {
    "token",
    "tokens",
    "secret",
    "secrets",
    "password",
    "passwd",
    "passphrase",
    "pass",
    "pwd",
    "apikey",
    "key",
    "auth",
    "authorization",
    "credential",
    "credentials",
    "cookie",
    "bearer",
    "signature",
}
SECRET_VALUE_PATTERNS = (
    re.compile(r"\b(?:sk|pk|rk)-(?:[A-Za-z0-9]+-)*[A-Za-z0-9_]{16,}"),  # OpenAI/Anthropic/Stripe style
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),  # GitHub tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"),  # GitLab
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),  # Slack
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key id
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}"),  # Google API key
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),  # JWT
)
URL_USERINFO = re.compile(r"(\b[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]*):[^/\s@]+@")
AUTH_SCHEME = re.compile(r"(?i)\b(bearer|basic|token)(\s+|=)[A-Za-z0-9._~+/=-]{6,}")
ASSIGNMENT = re.compile(r"(?<![A-Za-z0-9_-])([A-Za-z][A-Za-z0-9_.-]*)(=|:\s*)(?!//)([^\s&;,'\"]+)")


def _secret_name(name: str) -> bool:
    parts = re.split(r"[-_.]+", name.strip("-").lower())
    return any(part in SECRET_NAME_PARTS or part.endswith(("token", "secret", "password")) for part in parts)


def redact_text(text: str) -> str:
    """Mask credentials in free text: known token shapes, URL passwords, `Bearer x`, `NAME=secret`."""
    if not text:
        return text
    text = URL_USERINFO.sub(lambda m: f"{m.group(1)}:{REDACTED}@", text)
    text = AUTH_SCHEME.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    text = ASSIGNMENT.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}" if _secret_name(m.group(1)) else m.group(0),
        text,
    )
    for pattern in SECRET_VALUE_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def redact_argv(argv: list[str]) -> list[str]:
    """Mask secret values in a process argv.

    `--api-key VALUE` masks the next argument; `--api-key=VALUE`, `TOKEN=VALUE` and
    known token shapes are masked inside the argument itself.
    """
    out: list[str] = []
    mask_next = False
    for arg in argv:
        if mask_next and arg and not arg.startswith("-"):
            out.append(REDACTED)
            mask_next = False
            continue
        mask_next = False
        if arg.startswith("-") and "=" not in arg and _secret_name(arg):
            mask_next = True
            out.append(arg)
            continue
        out.append(redact_text(arg))
    return out


@functools.lru_cache(maxsize=4096)
def process_cmdline(raw: bytes) -> str:
    """Readable, redacted command line from /proc/<pid>/cmdline.

    Cached by the raw bytes: command lines rarely change between samples, and
    redacting every process every second would cost tens of milliseconds.
    """
    argv = [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]
    return " ".join(redact_argv(argv)).strip()


# ---------- Provider limits and token usage (T3 read-only caches and logs) ----------

PROVIDER_LABELS = {
    "claude": "Claude",
    "codex": "Codex",
    "opencode": "OpenCode",
    "antigravity": "Antigravity",
    "grok": "Grok",
    "gemini": "Gemini",
    "cursor": "Cursor",
    "kiro": "Kiro",
    "strix": "Strix",
    "muse": "Muse",
    "pi": "Pi",
}
CANONICAL_INSTANCES = {
    "claude",
    "claudeAgent",
    "claudeApi",
    "codex",
    "opencode",
    "antigravity",
    "grok",
    "grok-acp",
}
PROVIDER_LOG_MAX_AGE_S = 30 * 24 * 3600
HTTP_SOURCE_TTL_S = 45.0
HTTP_SOURCE_TIMEOUT_S = 2.0
HTTP_SOURCE_MAX_BYTES = 1024 * 1024
CLAUDE_WINDOW_LABELS = {
    "five_hour": "5h",
    "seven_day": "Weekly",
    "seven_day_opus": "Weekly · Opus",
    "seven_day_sonnet": "Weekly · Sonnet",
    "seven_day_oauth_apps": "Weekly · OAuth apps",
    "seven_day_claude_code": "Weekly · Claude Code",
}


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        stamp = float(value)
        if stamp > 1e11:
            stamp /= 1000.0
        try:
            return datetime.fromtimestamp(stamp, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
        except ValueError:
            return None
    return None


def _normalize_ts(value: Any) -> str | None:
    dt = _parse_dt(value)
    if dt is None:
        return None
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _ts_epoch(value: Any) -> float:
    dt = _parse_dt(value)
    return dt.timestamp() if dt is not None else 0.0


def _epoch_to_iso(value: Any) -> str | None:
    return _normalize_ts(value)


def _provider_key(value: Any) -> str:
    v = str(value or "").lower()
    if "claude" in v:
        return "claude"
    if "codex" in v:
        return "codex"
    if "opencode" in v:
        return "opencode"
    if "antigravity" in v:
        return "antigravity"
    if "grok" in v:
        return "grok"
    if "gemini" in v:
        return "gemini"
    if "cursor" in v:
        return "cursor"
    if "kiro" in v:
        return "kiro"
    if "strix" in v:
        return "strix"
    if "muse" in v:
        return "muse"
    if v == "pi" or v.startswith("pi-"):
        return "pi"
    return v or "unknown"


def _provider_label(provider: str, instance: str, settings_providers: dict[str, Any]) -> str:
    info = settings_providers.get(instance) if isinstance(settings_providers, dict) else None
    name = info.get("displayName") if isinstance(info, dict) else None
    if not isinstance(name, str) or not name.strip():
        name = PROVIDER_LABELS.get(provider, provider.replace("_", " ").title() if provider else "Provider")
        if instance and instance not in CANONICAL_INSTANCES and _provider_key(instance) == provider:
            name = f"{name} ({instance})"
    return name.strip()


def _window_label(minutes: float | None, fallback: str = "Limit") -> str:
    if minutes is None or minutes <= 0:
        return fallback
    mins = int(round(minutes))
    if mins % 10080 == 0:
        weeks = mins // 10080
        return "Weekly" if weeks == 1 else f"{weeks}w"
    if mins % 1440 == 0:
        days = mins // 1440
        return "Daily" if days == 1 else f"{days}d"
    if mins % 60 == 0:
        return f"{mins // 60}h"
    return f"{mins}m"


def _window_kind(minutes: float | None, slot: str = "") -> str:
    if minutes is not None and minutes > 0:
        if minutes <= 1440:
            return "session"
        if minutes >= 10080:
            return "weekly"
        return "window"
    return "weekly" if slot == "secondary" else "session"


def _claude_window_label(window_id: str) -> str:
    if window_id in CLAUDE_WINDOW_LABELS:
        return CLAUDE_WINDOW_LABELS[window_id]
    match = re.match(r"^(\d+)_(hour|day|week)$", window_id)
    if match:
        count, unit = match.groups()
        suffix = {"hour": "h", "day": "d", "week": "w"}[unit]
        return f"{count}{suffix}"
    return window_id.replace("_", " ").title()


def _plan_label(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.islower():
        return " ".join(part.capitalize() for part in re.split(r"[_-]", text))
    return text


def _limit_status(raw_status: Any, used_percent: float | None) -> str:
    raw = str(raw_status or "").lower()
    pct = used_percent if used_percent is not None else 0.0
    if raw in ("rejected", "exhausted", "blocked", "hard_limit", "limit_reached") or pct >= 100.0:
        return "rejected"
    if raw in ("allowed_warning", "warning") or pct >= 80.0:
        return "warning"
    return "ok"


def _session_instance(value: Any) -> str | None:
    match = re.search(r"provider-instance:([^:]+)", str(value or ""))
    return match.group(1) if match else None


def _iter_rate_limit_infos(obj: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    stack = [obj]
    seen = 0
    while stack and seen < 4000:
        cur = stack.pop()
        seen += 1
        if isinstance(cur, dict):
            info = cur.get("rate_limit_info")
            if isinstance(info, dict) and any(
                key in info for key in ("unifiedWindows", "rateLimitType", "rateLimitId", "resetsAt", "status")
            ):
                found.append(info)
            for value in cur.values():
                if isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(cur, list):
            stack.extend(value for value in cur if isinstance(value, (dict, list)))
    return found


def _claude_window(window_id: str, window: dict[str, Any], info: dict[str, Any]) -> dict[str, Any] | None:
    raw_status = str(window.get("status") or info.get("status") or "")
    raw_util = _num(window.get("utilization"))
    pct = None
    if raw_util is not None:
        pct = round(max(0.0, min(100.0, raw_util * 100.0)), 1)
    if raw_status.lower() == "rejected":
        pct = 100.0
    if pct is None and not raw_status:
        return None
    resets = window.get("resetsAt")
    if resets is None:
        resets = info.get("resetsAt")
    return {
        "id": window_id,
        "label": _claude_window_label(window_id),
        "kind": "weekly" if ("seven_day" in window_id or "week" in window_id) else "session",
        "used_percent": pct,
        "resets_at": _epoch_to_iso(resets),
        "status": _limit_status(raw_status, pct),
    }


def _parse_claude_rate_limits(data: dict[str, Any], ts: str) -> list[dict[str, Any]]:
    infos = _iter_rate_limit_infos(data)
    if not infos:
        return []
    instance = _session_instance(data.get("providerSessionId")) or str(data.get("provider") or "claudeAgent")
    provider = _provider_key(instance)
    if provider == "unknown":
        provider = _provider_key(data.get("provider") or "claude")
    out: list[dict[str, Any]] = []
    for info in infos:
        windows: dict[str, dict[str, Any]] = {}
        unified = info.get("unifiedWindows")
        if isinstance(unified, dict) and unified:
            for window_id, window in unified.items():
                if not isinstance(window, dict):
                    continue
                parsed = _claude_window(str(window_id), window, info)
                if parsed is not None:
                    windows[str(window_id)] = parsed
        if not windows:
            window_id = str(info.get("rateLimitType") or info.get("rateLimitId") or "limit")
            parsed = _claude_window(window_id, info, info)
            if parsed is not None:
                windows[window_id] = parsed
        if windows:
            out.append(
                {
                    "ts": ts,
                    "provider": provider,
                    "instance": instance,
                    "limit_id": "claude",
                    "source": "claude",
                    "plan": None,
                    "credits": None,
                    "label_override": None,
                    "windows": windows,
                    "error": None,
                }
            )
    return out


def _codex_credits(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        "has_credits": bool(value.get("hasCredits")),
        "unlimited": bool(value.get("unlimited")),
        "balance": value.get("balance"),
    }


def _codex_limit_objects(payload: dict[str, Any]) -> list[dict[str, Any]]:
    params = payload.get("params")
    if not isinstance(params, dict):
        return []
    candidates: list[dict[str, Any]] = []

    def add_limits(raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        if "primary" in raw or "secondary" in raw:
            candidates.append(raw)
            return
        for value in raw.values():
            if isinstance(value, dict) and ("primary" in value or "secondary" in value):
                candidates.append(value)

    add_limits(params.get("rateLimits"))
    by_id = params.get("rateLimitsByLimitId")
    if isinstance(by_id, dict):
        for value in by_id.values():
            if isinstance(value, dict) and ("primary" in value or "secondary" in value):
                candidates.append(value)
    return candidates


def _parse_codex_rate_limits(data: dict[str, Any], ts: str) -> list[dict[str, Any]]:
    event = data.get("event")
    payload = event.get("payload") if isinstance(event, dict) else None
    if not isinstance(payload, dict):
        return []
    limits = _codex_limit_objects(payload)
    if not limits:
        return []
    instance = _session_instance(data.get("providerSessionId")) or str(data.get("provider") or "codex") or "codex"
    provider = _provider_key(instance)
    if provider == "unknown":
        provider = _provider_key(data.get("provider") or "codex")
    out: list[dict[str, Any]] = []
    for limit in limits:
        limit_id = str(limit.get("limitId") or limit.get("id") or "codex")
        label_override = limit.get("limitName") if isinstance(limit.get("limitName"), str) else None
        plan = _plan_label(limit.get("planType"))
        credits = _codex_credits(limit.get("credits"))
        reached = str(limit.get("rateLimitReachedType") or "").lower()
        windows: dict[str, dict[str, Any]] = {}
        for slot in ("primary", "secondary"):
            window = limit.get(slot)
            if not isinstance(window, dict):
                continue
            used = _num(window.get("usedPercent"))
            minutes = _num(window.get("windowDurationMins"))
            is_rejected = bool(reached) and reached in (slot, limit_id.lower(), "reached", "limit_reached")
            raw_status = "rejected" if is_rejected else None
            if used is None and is_rejected:
                used = 100.0
            pct = None if used is None else round(max(0.0, min(100.0, used)), 1)
            if pct is None:
                continue
            windows[slot] = {
                "id": slot,
                "label": _window_label(minutes, slot.title()),
                "kind": _window_kind(minutes, slot),
                "used_percent": pct,
                "resets_at": _epoch_to_iso(window.get("resetsAt")),
                "status": _limit_status(raw_status, pct),
            }
        if windows:
            out.append(
                {
                    "ts": ts,
                    "provider": provider,
                    "instance": instance,
                    "limit_id": limit_id,
                    "source": "codex",
                    "plan": plan,
                    "credits": credits,
                    "label_override": label_override,
                    "windows": windows,
                    "error": None,
                }
            )
    return out


def parse_provider_log_line(line: str) -> list[dict[str, Any]]:
    """Extract provider limit observations from one T3 provider event log line."""
    if "NTIVE: " not in line or not any(
        hint in line for hint in ("rateLimit", "rate_limit", "usage_limit", "unifiedWindows", "rateLimits")
    ):
        return []
    match = re.match(r"^\[([^\]]+)\]", line)
    line_ts = _normalize_ts(match.group(1) if match else None)
    try:
        data = json.loads(line.split("NTIVE: ", 1)[1])
    except (ValueError, IndexError):
        return []
    if not isinstance(data, dict):
        return []
    ts = line_ts or _normalize_ts(data.get("written_at")) or _normalize_ts(time.time())
    if ts is None:
        return []
    provider_raw = str(data.get("provider") or "").lower()
    samples: list[dict[str, Any]] = []
    if provider_raw == "codex" or "account/rateLimits" in line:
        samples.extend(_parse_codex_rate_limits(data, ts))
    if provider_raw != "codex" and "rate_limit_info" in line:
        samples.extend(_parse_claude_rate_limits(data, ts))
    return samples


def parse_http_quota_accounts(
    source_id: str, config: dict[str, Any], payload: dict[str, Any], ts: str
) -> list[dict[str, Any]]:
    """Convert a T3 HTTP usage-limit source response into limit samples."""
    accounts = payload.get("accounts") if isinstance(payload, dict) else None
    if not isinstance(accounts, list):
        raise ValueError("missing accounts")
    samples: list[dict[str, Any]] = []
    source_label = str(config.get("label") or source_id)
    for account in accounts:
        if not isinstance(account, dict):
            continue
        provider_instance = str(account.get("providerInstanceId") or account.get("id") or "unknown")
        provider = _provider_key(provider_instance)
        label = str(account.get("label") or source_label)
        account_id = str(account.get("id") or provider_instance)
        windows: dict[str, dict[str, Any]] = {}
        for window in account.get("windows") or []:
            if not isinstance(window, dict):
                continue
            window_id = str(window.get("id") or window.get("label") or "window")
            label_text = str(window.get("label") or window_id)
            if label and label_text.startswith(label + " · "):
                label_text = label_text[len(label) + 3 :]
            pct_raw = _num(window.get("usedPercent"))
            pct = None if pct_raw is None else round(max(0.0, min(100.0, pct_raw)), 1)
            if pct is None:
                continue
            windows[window_id] = {
                "id": window_id,
                "label": label_text,
                "kind": str(window.get("kind") or "window"),
                "used_percent": pct,
                "resets_at": _normalize_ts(window.get("resetsAt")),
                "status": _limit_status(None, pct),
            }
        if windows:
            samples.append(
                {
                    "ts": ts,
                    "provider": provider,
                    "instance": account_id,
                    "limit_id": "source",
                    "source": "http",
                    "source_id": source_id,
                    "plan": None,
                    "credits": None,
                    "label_override": label,
                    "windows": windows,
                    "error": None,
                }
            )
    return samples


def merge_provider_limits(
    samples: list[dict[str, Any]],
    settings_providers: dict[str, Any] | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Keep the latest active window observations per provider instance."""
    settings_providers = settings_providers if isinstance(settings_providers, dict) else {}
    now_epoch = time.time() if now is None else float(now)
    groups: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    ordered = sorted(samples, key=lambda sample: _ts_epoch(sample.get("ts")))
    for sample in ordered:
        source = str(sample.get("source") or "unknown")
        provider = str(sample.get("provider") or "unknown")
        instance = str(sample.get("instance") or provider)
        limit_id = str(sample.get("limit_id") or "limit")
        key = (source, provider, instance, limit_id)
        ts = sample.get("ts") or _epoch_to_iso(now_epoch)
        ts_e = _ts_epoch(ts) or now_epoch
        group = groups.setdefault(
            key,
            {
                "source": source,
                "provider": provider,
                "instance": instance,
                "limit_id": limit_id,
                "ts": ts,
                "ts_epoch": ts_e,
                "plan": None,
                "credits": None,
                "label_override": None,
                "error": None,
                "windows": {},
            },
        )
        if ts_e >= group["ts_epoch"]:
            group["ts"] = ts
            group["ts_epoch"] = ts_e
            if sample.get("plan"):
                group["plan"] = sample["plan"]
            if sample.get("credits") is not None:
                group["credits"] = sample["credits"]
            if sample.get("label_override"):
                group["label_override"] = sample["label_override"]
            group["error"] = sample.get("error")
        for window_id, window in (sample.get("windows") or {}).items():
            old = group["windows"].get(window_id)
            if old is None or ts_e >= old.get("_ts", 0.0):
                group["windows"][window_id] = {**window, "_ts": ts_e}

    kind_order = {"session": 0, "weekly": 1, "monthly": 2, "window": 3}
    entries: list[dict[str, Any]] = []
    for group in groups.values():
        windows: list[dict[str, Any]] = []
        for window in group["windows"].values():
            resets_at = window.get("resets_at")
            if resets_at and _ts_epoch(resets_at) and _ts_epoch(resets_at) <= now_epoch:
                continue
            if window.get("used_percent") is None and window.get("status") != "rejected":
                continue
            windows.append(
                {
                    "id": window.get("id"),
                    "label": window.get("label"),
                    "kind": window.get("kind") or "window",
                    "used_percent": window.get("used_percent"),
                    "resets_at": resets_at,
                    "status": window.get("status") or "ok",
                }
            )
        windows.sort(
            key=lambda window: (
                kind_order.get(window.get("kind"), 3),
                _ts_epoch(window.get("resets_at")),
                str(window.get("label") or ""),
            )
        )
        error = group.get("error")
        if not windows and not error:
            continue
        label = group["label_override"] or _provider_label(group["provider"], group["instance"], settings_providers)
        if group["limit_id"] not in ("claude", "codex", "source") and not group["label_override"]:
            label = f"{label} · {group['limit_id']}"
        entries.append(
            {
                "id": ":".join((group["source"], group["provider"], group["instance"], group["limit_id"])),
                "provider": group["provider"],
                "label": label,
                "instance": group["instance"],
                "plan": group["plan"],
                "source": group["source"],
                "updated_at": group["ts"],
                "windows": windows,
                "credits": group["credits"],
                "error": error,
            }
        )

    def sort_key(entry: dict[str, Any]) -> tuple[int, str, str]:
        statuses = {window.get("status") for window in entry.get("windows") or []}
        rank = 0 if "rejected" in statuses else 1 if "warning" in statuses else 2
        return (rank, str(entry.get("label") or "").casefold(), str(entry.get("instance") or ""))

    entries.sort(key=sort_key)
    return entries


def _http_error_text(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code} from usage-limit source"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            return "usage-limit source timed out"
        return "usage-limit source unreachable"
    if isinstance(exc, TimeoutError):
        return "usage-limit source timed out"
    if isinstance(exc, ValueError):
        return "usage-limit source returned invalid data"
    return "usage-limit source could not be read"


class ProviderLimitsCollector:
    """Incrementally reads T3 provider logs and configured HTTP quota sources."""

    def __init__(
        self,
        logs_dir: str | Path,
        settings_path: str | Path,
        http_ttl: float = HTTP_SOURCE_TTL_S,
        http_timeout: float = HTTP_SOURCE_TIMEOUT_S,
    ) -> None:
        self.logs_dir = Path(logs_dir)
        self.settings_path = Path(settings_path)
        self.http_ttl = http_ttl
        self.http_timeout = http_timeout
        self._log_offsets: dict[str, dict[str, Any]] = {}
        self._samples: list[dict[str, Any]] = []
        self._http_cache: dict[str, dict[str, Any]] = {}

    def scan_logs(self, now_epoch: float) -> None:
        if not self.logs_dir.is_dir():
            return
        for path in sorted(self.logs_dir.glob("events*.log")):
            key = str(path)
            try:
                st = path.stat()
            except OSError:
                continue
            prev = self._log_offsets.get(key)
            if prev and prev.get("ino") == st.st_ino and prev.get("size") == st.st_size:
                continue
            if not prev and now_epoch - st.st_mtime > PROVIDER_LOG_MAX_AGE_S:
                continue
            if prev and prev.get("ino") == st.st_ino and st.st_size >= prev.get("offset", 0):
                start = int(prev.get("offset", 0))
            else:
                start = 0
            try:
                with path.open("rb") as fh:
                    fh.seek(start)
                    chunk = fh.read()
            except OSError:
                continue
            last_nl = chunk.rfind(b"\n")
            consumed = last_nl + 1 if last_nl >= 0 else 0
            for raw_line in chunk[:consumed].splitlines():
                self._samples.extend(parse_provider_log_line(raw_line.decode("utf-8", "replace")))
            self._log_offsets[key] = {
                "ino": st.st_ino,
                "size": st.st_size,
                "offset": start + consumed,
            }
        if len(self._samples) > 4000:
            self._samples.sort(key=lambda sample: _ts_epoch(sample.get("ts")))
            self._samples = self._samples[-2000:]

    def _read_settings(self) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}, {}
        if not isinstance(data, dict):
            return {}, {}
        providers = data.get("providerInstances")
        sources = data.get("usageLimitSources")
        return (
            providers if isinstance(providers, dict) else {},
            sources if isinstance(sources, dict) else {},
        )

    def _fetch_http_source(self, source_id: str, config: dict[str, Any], ts: str) -> list[dict[str, Any]]:
        url = config.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")) or any(c.isspace() for c in url):
            raise ValueError("invalid URL")
        headers = {"Accept": "application/json"}
        management_key = config.get("managementKey")
        if isinstance(management_key, str) and management_key.strip() and not management_key.startswith("secret"):
            headers["Authorization"] = f"Bearer {management_key.strip()}"
        request = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(request, timeout=self.http_timeout) as response:
            body = response.read(HTTP_SOURCE_MAX_BYTES + 1)
        if len(body) > HTTP_SOURCE_MAX_BYTES:
            raise ValueError("response too large")
        try:
            payload = json.loads(body)
        except ValueError:
            raise ValueError("invalid JSON") from None
        return parse_http_quota_accounts(source_id, config, payload, ts)

    def http_limit_samples(self, now_epoch: float, now_iso: str) -> list[dict[str, Any]]:
        _providers, sources = self._read_settings()
        out: list[dict[str, Any]] = []
        for source_id, config in sources.items():
            if not isinstance(config, dict) or not config.get("enabled", True) or config.get("kind") != "http":
                continue
            cached = self._http_cache.get(source_id)
            if cached is None or now_epoch - float(cached.get("at", 0.0)) >= self.http_ttl:
                try:
                    samples = self._fetch_http_source(str(source_id), config, now_iso)
                    cached = {"at": now_epoch, "samples": samples, "error": None}
                except Exception as exc:
                    previous = cached.get("samples", []) if cached else []
                    cached = {"at": now_epoch, "samples": previous, "error": _http_error_text(exc)}
                self._http_cache[str(source_id)] = cached
            samples = cached.get("samples") or []
            error = cached.get("error")
            if samples:
                for sample in samples:
                    copy = dict(sample)
                    copy["error"] = error
                    out.append(copy)
            elif error:
                out.append(
                    {
                        "ts": now_iso,
                        "provider": "unknown",
                        "instance": str(source_id),
                        "limit_id": "source",
                        "source": "http",
                        "plan": None,
                        "credits": None,
                        "label_override": str(config.get("label") or source_id),
                        "windows": {},
                        "error": error,
                    }
                )
        return out

    def collect(self, now: float | None = None) -> list[dict[str, Any]]:
        now_epoch = time.time() if now is None else float(now)
        now_iso = _epoch_to_iso(now_epoch) or ""
        self.scan_logs(now_epoch)
        providers, _sources = self._read_settings()
        http_samples = self.http_limit_samples(now_epoch, now_iso)
        return merge_provider_limits(self._samples + http_samples, providers, now_epoch)


def _empty_token_totals() -> dict[str, Any]:
    return {
        "total_tokens": 0,
        "uncached_input_tokens": 0,
        "cached_input_tokens": 0,
        "cache_creation_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "cost_usd": 0.0,
        "records": 0,
        "unpriced_records": 0,
    }


def _empty_token_usage(error: str) -> dict[str, Any]:
    return {
        "available": False,
        "error": error,
        "updated_at": None,
        "since_day": None,
        "until_day": None,
        "today_day": None,
        "timezone": None,
        "days": 0,
        "totals": {"today": _empty_token_totals(), "range": _empty_token_totals()},
        "providers": [],
    }


def _add_token_bucket(acc: dict[str, Any], bucket: dict[str, Any]) -> None:
    totals = bucket.get("totals") if isinstance(bucket.get("totals"), dict) else {}
    uncached = int(totals.get("uncachedInputTokens") or 0)
    cached = int(totals.get("cachedInputTokens") or 0)
    cache_creation = int(totals.get("cacheCreationTokens") or 0)
    output = int(totals.get("outputTokens") or 0)
    reasoning = int(totals.get("reasoningTokens") or 0)
    acc["uncached_input_tokens"] += uncached
    acc["cached_input_tokens"] += cached
    acc["cache_creation_tokens"] += cache_creation
    acc["output_tokens"] += output
    acc["reasoning_tokens"] += reasoning
    # T3's usage summary counts the three input pools plus output; reasoning is tracked separately.
    acc["total_tokens"] += uncached + cached + cache_creation + output
    acc["cost_usd"] += float(bucket.get("costUsd") or 0.0)
    acc["records"] += int(bucket.get("records") or 0)
    acc["unpriced_records"] += int(bucket.get("unpricedRecords") or 0)


def _finish_token_totals(acc: dict[str, Any]) -> dict[str, Any]:
    out = dict(acc)
    out["cost_usd"] = round(float(out.get("cost_usd") or 0.0), 6)
    return out


def _usage_today_day(until_day: Any, zone_name: Any, now: datetime | None) -> str | None:
    """Return until_day only when it is today's date in the summary's timezone."""
    if not until_day:
        return None
    tz = None
    if isinstance(zone_name, str) and zone_name:
        try:
            tz = ZoneInfo(zone_name)
        except (ZoneInfoNotFoundError, ValueError):
            tz = None
    if tz is None:
        tz = datetime.now().astimezone().tzinfo or UTC
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return str(until_day) if current.astimezone(tz).date().isoformat() == str(until_day) else None


def read_token_usage(usage_path: str | Path, now: datetime | None = None) -> dict[str, Any]:
    """Read T3's usage summary cache and aggregate token usage by provider."""
    path = Path(usage_path)
    if not path.exists():
        return _empty_token_usage("T3 usage summary cache not found")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_token_usage("T3 usage summary cache could not be read")
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return _empty_token_usage("T3 usage summary cache has no entries")
    candidates: list[tuple[tuple[str, str, int], dict[str, Any]]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        summary = item.get("summary")
        if not isinstance(summary, dict) or not isinstance(summary.get("buckets"), list):
            continue
        score = (
            str(summary.get("untilDay") or ""),
            str(summary.get("readAt") or ""),
            len(summary.get("buckets") or []),
        )
        candidates.append((score, summary))
    if not candidates:
        return _empty_token_usage("T3 usage summary cache has no valid summary")
    summary = max(candidates, key=lambda pair: pair[0])[1]
    buckets = [bucket for bucket in summary.get("buckets") or [] if isinstance(bucket, dict)]
    until_day = summary.get("untilDay") or max((str(b.get("day")) for b in buckets if b.get("day")), default=None)
    since_day = summary.get("sinceDay") or min((str(b.get("day")) for b in buckets if b.get("day")), default=None)
    today_day = _usage_today_day(until_day, summary.get("timeZone"), now)
    days = 0
    if since_day and until_day:
        try:
            days = (
                datetime.fromisoformat(str(until_day)).date() - datetime.fromisoformat(str(since_day)).date()
            ).days + 1
        except ValueError:
            days = len({str(b.get("day")) for b in buckets if b.get("day")})

    total_today = _empty_token_totals()
    total_range = _empty_token_totals()
    provider_map: dict[str, dict[str, Any]] = {}
    for bucket in buckets:
        provider = _provider_key(bucket.get("provider") or "unknown")
        model = str(bucket.get("model") or "unknown")
        entry = provider_map.get(provider)
        if entry is None:
            entry = {
                "provider": provider,
                "label": PROVIDER_LABELS.get(provider, provider.replace("_", " ").title()),
                "today": _empty_token_totals(),
                "range": _empty_token_totals(),
                "models": {},
            }
            provider_map[provider] = entry
        _add_token_bucket(entry["range"], bucket)
        _add_token_bucket(total_range, bucket)
        if today_day and bucket.get("day") == today_day:
            _add_token_bucket(entry["today"], bucket)
            _add_token_bucket(total_today, bucket)
        model_entry = entry["models"].setdefault(model, {"model": model, "total_tokens": 0, "cost_usd": 0.0})
        model_totals = bucket.get("totals") if isinstance(bucket.get("totals"), dict) else {}
        model_entry["total_tokens"] += (
            int(model_totals.get("uncachedInputTokens") or 0)
            + int(model_totals.get("cachedInputTokens") or 0)
            + int(model_totals.get("cacheCreationTokens") or 0)
            + int(model_totals.get("outputTokens") or 0)
        )
        model_entry["cost_usd"] += float(bucket.get("costUsd") or 0.0)

    providers: list[dict[str, Any]] = []
    for entry in provider_map.values():
        models = [
            {"model": m["model"], "total_tokens": m["total_tokens"], "cost_usd": round(m["cost_usd"], 6)}
            for m in entry["models"].values()
        ]
        models.sort(key=lambda item: (-item["total_tokens"], item["model"]))
        providers.append(
            {
                "provider": entry["provider"],
                "label": entry["label"],
                "today": _finish_token_totals(entry["today"]),
                "range": _finish_token_totals(entry["range"]),
                "models": models,
            }
        )
    providers.sort(key=lambda item: (-item["range"]["total_tokens"], item["label"].casefold()))
    return {
        "available": True,
        "error": None,
        "updated_at": summary.get("readAt"),
        "since_day": since_day,
        "until_day": until_day,
        "today_day": today_day,
        "timezone": summary.get("timeZone"),
        "days": days,
        "totals": {
            "today": _finish_token_totals(total_today),
            "range": _finish_token_totals(total_range),
        },
        "providers": providers,
    }


def meminfo() -> dict[str, int]:
    out: dict[str, int] = {}
    for line in _read_text("/proc/meminfo").splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.split()
        try:
            out[key] = int(parts[0]) * 1024
        except (IndexError, ValueError):
            continue
    return out


def parse_cpu_stat() -> tuple[int, int, list[tuple[int, int]]]:
    total_total = 0
    total_idle = 0
    per_core: list[tuple[int, int]] = []
    for line in _read_text("/proc/stat").splitlines():
        if not line.startswith("cpu"):
            continue
        parts = line.split()
        name = parts[0]
        try:
            nums = [int(x) for x in parts[1:]]
        except ValueError:
            continue
        if len(nums) < 4:
            continue
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums[:8]) if len(nums) >= 8 else sum(nums)
        if name == "cpu":
            total_total, total_idle = total, idle
        else:
            per_core.append((total, idle))
    return total_total, total_idle, per_core


def parse_diskstats() -> dict[str, tuple[int, int]]:
    """Return device -> (read_bytes, write_bytes), whole block devices only."""
    out: dict[str, tuple[int, int]] = {}
    for line in _read_text("/proc/diskstats").splitlines():
        parts = line.split()
        if len(parts) < 10:
            continue
        name = parts[2]
        if name.startswith(("loop", "ram", "fd", "sr", "dm-", "md", "zram", "nbd")):
            continue
        # Skip partitions; keep whole disks (sda, vda, xvda, nvme0n1, mmcblk0).
        if (name[:2] in ("sd", "vd", "hd") or name.startswith("xvd")) and name[-1:].isdigit():
            continue
        if name.startswith("nvme") and "p" in name.rsplit("n", 1)[-1]:
            continue
        if name.startswith("mmcblk") and "p" in name:
            continue
        if not (
            name[:2] in ("sd", "vd", "hd")
            or name.startswith("xvd")
            or name.startswith("nvme")
            or name.startswith("mmcblk")
        ):
            continue
        try:
            sectors_read = int(parts[5])
            sectors_written = int(parts[9])
        except ValueError:
            continue
        out[name] = (sectors_read * 512, sectors_written * 512)
    return out


def parse_net_dev() -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for line in _read_text("/proc/net/dev").splitlines():
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        iface = iface.strip()
        if not iface or iface == "lo":
            continue
        parts = rest.split()
        if len(parts) < 16:
            continue
        try:
            out[iface] = {
                "rx_bytes": int(parts[0]),
                "rx_packets": int(parts[1]),
                "rx_errors": int(parts[2]),
                "rx_dropped": int(parts[3]),
                "tx_bytes": int(parts[8]),
                "tx_packets": int(parts[9]),
                "tx_errors": int(parts[10]),
                "tx_dropped": int(parts[11]),
            }
        except ValueError:
            continue
    return out


def parse_psi() -> dict[str, Any] | None:
    result: dict[str, Any] = {}
    for key in ("cpu", "memory", "io"):
        text = _read_text(f"/proc/pressure/{key}")
        if not text:
            continue
        entry: dict[str, Any] = {}
        for line in text.splitlines():
            parts = line.split()
            if not parts:
                continue
            kind = parts[0]
            vals: dict[str, float | int] = {}
            for pair in parts[1:]:
                if "=" not in pair:
                    continue
                k, v = pair.split("=", 1)
                try:
                    vals[k] = int(float(v)) if k == "total" else float(v)
                except ValueError:
                    continue
            entry[kind] = vals
        if entry:
            result[key] = entry
    return result or None


def parse_mounts() -> list[dict[str, Any]]:
    t3_dir = Path.home() / ".t3"
    try:
        t3_dev = os.stat(t3_dir).st_dev
    except OSError:
        t3_dev = None
    mounts: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for line in _read_text("/proc/mounts").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        device, mount, fstype = parts[0], parts[1], parts[2]
        mount = mount.replace("\\040", " ")
        if mount.startswith(SKIP_MOUNT_PREFIXES):
            continue
        if fstype not in REAL_FS and mount != "/":
            continue
        if (device, mount) in seen:
            continue
        seen.add((device, mount))
        try:
            st = os.statvfs(mount)
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            if total <= 0:
                continue
            used = max(0, total - st.f_bfree * st.f_frsize)
            used_pct = round((total - free) / total * 100, 1) if total else 0.0
            is_t3 = False
            if t3_dev is not None:
                try:
                    is_t3 = os.stat(mount).st_dev == t3_dev
                except OSError:
                    is_t3 = False
            mounts.append(
                {
                    "device": device,
                    "mount": mount,
                    "fstype": fstype,
                    "total_bytes": total,
                    "used_bytes": used,
                    "free_bytes": free,
                    "used_percent": used_pct,
                    "is_t3": is_t3,
                }
            )
        except OSError:
            continue
    mounts.sort(key=lambda m: (m["mount"] != "/", not m["is_t3"], m["mount"]))
    return mounts[:12]


def read_temperatures() -> list[dict[str, Any]]:
    temps: list[dict[str, Any]] = []
    for path in sorted(glob.glob("/sys/class/hwmon/hwmon*/temp*_input"))[:16]:
        try:
            raw = int(Path(path).read_text().strip())
            celsius = raw / 1000.0 if raw > 200 else float(raw)
            if not (-50 <= celsius <= 150):
                continue
            base = os.path.dirname(path)
            name = _read_text(os.path.join(base, "name")).strip() or os.path.basename(base)
            label = _read_text(path.replace("_input", "_label")).strip()
            temps.append({"name": (name + ("/" + label if label else "")).strip("/"), "celsius": round(celsius, 1)})
        except (OSError, ValueError):
            continue
    return temps


def read_loadavg() -> dict[str, Any]:
    parts = _read_text("/proc/loadavg").split()
    try:
        load = [float(parts[0]), float(parts[1]), float(parts[2])]
        runnable, total = (parts[3].split("/") + ["0"])[:2]
        return {"load1": load[0], "load5": load[1], "load15": load[2], "runnable": int(runnable), "total": int(total)}
    except (IndexError, ValueError):
        return {"load1": 0.0, "load5": 0.0, "load15": 0.0, "runnable": 0, "total": 0}


def read_uptime() -> tuple[float, int]:
    parts = _read_text("/proc/uptime").split()
    try:
        uptime = float(parts[0])
    except (IndexError, ValueError):
        uptime = 0.0
    boot = 0
    for line in _read_text("/proc/stat").splitlines():
        if line.startswith("btime "):
            try:
                boot = int(line.split()[1])
            except (IndexError, ValueError):
                boot = 0
            break
    return uptime, boot


PROVIDER_EXACT = {
    "claude": "Claude Code",
    "claude-code": "Claude Code",
    "codex": "Codex",
    "opencode": "OpenCode",
    "grok": "Grok",
    "grok-cli": "Grok",
    "grok-acp": "Grok",
    "gemini": "Gemini",
    "antigravity": "Antigravity",
    "cursor": "Cursor",
    "cursor-agent": "Cursor",
    "kiro": "Kiro",
    "kiro-cli": "Kiro",
    "muse": "Muse",
    "muse-code": "Muse",
    "strix": "Strix",
    "pi": "Pi",
}


def detect_provider(name: str, cmdline: str, exe: str) -> str | None:
    # Avoid matching our own dashboard or T3 desktop internals as agents.
    blob = f"{name} {os.path.basename(exe)} {cmdline}".lower()
    if "t3-resource-monitor" in blob:
        return None
    if "/opt/t3 code" in blob or "apps/server/dist" in blob or "t3-fleet-dashboard" in blob:
        return None
    if name in ("t3", "t3code") or exe.endswith("/t3code"):
        return None
    exe_base = os.path.basename(exe).lower()
    cmd_parts = cmdline.split()
    cmd_base = os.path.basename(cmd_parts[0]).lower() if cmd_parts else ""
    # Grok Bot desktop is a separate app, not the Grok coding agent.
    if "grok-bot" in blob:
        return None
    for token in (name.lower(), exe_base, cmd_base):
        if token in PROVIDER_EXACT:
            return PROVIDER_EXACT[token]
    # Node/python shims often look like `node /path/to/claude` or `npx codex`.
    for part in cmd_parts[:3]:
        base = os.path.basename(part).lower()
        if base in PROVIDER_EXACT:
            return PROVIDER_EXACT[base]
    for needle, label in PROVIDER_PATTERNS:
        if needle == "pi":
            continue
        if re.search(rf"(?:^|[/\s]){re.escape(needle)}(?:$|[\s:._-])", blob):
            return label
    return None


def categorize(name: str, cmdline: str, exe: str, provider: str | None) -> str:
    blob = cmdline.lower()
    if "t3-resource-monitor" in blob:
        return "monitor"
    if name in ("t3", "t3code") or "apps/server/dist" in blob or exe.endswith("/t3code"):
        return "t3"
    if provider:
        return "provider"
    if name in SHELLS or os.path.basename(exe) in SHELLS:
        return "terminal"
    return "other"


# Columns the collector reads from T3's projection tables. Required columns must exist;
# optional ones were added by later T3 releases (ALTER TABLE) and read as NULL when absent.
T3_TABLES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "orchestration_v2_projection_threads": (
        ("thread_id", "project_id", "title", "created_at", "updated_at", "deleted_at", "payload_json"),
        ("provider_instance_id", "archived_at"),
    ),
    "orchestration_v2_projection_runs": (
        ("run_id", "thread_id", "ordinal", "provider", "status", "requested_at", "payload_json"),
        ("completed_at",),
    ),
    "orchestration_v2_projection_subagents": (
        ("subagent_id", "thread_id", "status", "updated_at", "payload_json"),
        (
            "run_id",
            "parent_node_id",
            "provider",
            "child_thread_id",
            "origin",
            "started_at",
            "completed_at",
            "driver",
            "provider_instance_id",
        ),
    ),
    "orchestration_v2_projection_provider_sessions": (
        ("provider_session_id", "thread_id", "status", "updated_at", "payload_json"),
        ("provider", "model", "driver", "provider_instance_id"),
    ),
}
ACTIVE_STATES_SQL = ",".join(f"'{state}'" for state in sorted(ACTIVE_THREAD_STATES))
INACTIVE_STATES_SQL = ",".join(f"'{state}'" for state in sorted(INACTIVE_SUBAGENT_STATES))


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in con.execute(f"PRAGMA table_info({table})").fetchall()}


def _select(alias: str, table: str, columns: set[str], prefix: str = "") -> str:
    """`alias.col AS prefixcol` for every known column, `NULL AS ...` for optional ones T3 lacks."""
    required, optional = T3_TABLES[table]
    return ", ".join(
        f"{alias}.{name} AS {prefix}{name}" if name in columns else f"NULL AS {prefix}{name}"
        for name in (*required, *optional)
    )


class Collector:
    def __init__(self, label: str, t3_db: str, include_all_processes: bool = True) -> None:
        self.label = label
        self.t3_db = Path(os.path.expanduser(t3_db))
        self.include_all_processes = include_all_processes
        self.boot_time = 0
        self.uptime_s = 0.0
        self.host_info: dict[str, Any] = {}
        self.prev_ts: float | None = None
        self.prev_cpu_total: int | None = None
        self.prev_cpu_idle: int | None = None
        self.prev_per_core: list[tuple[int, int]] | None = None
        self.prev_disk: dict[str, tuple[int, int]] = {}
        self.prev_net: dict[str, dict[str, int]] = {}
        self.prev_proc: dict[str, tuple[int, int, int]] = {}
        self.process_count = 0
        userdata_dir = self.t3_db.parent
        self.settings_path = userdata_dir / "settings.json"
        self.usage_cache_path = userdata_dir / "usage-summary-cache-v1.json"
        self.limits_collector = ProviderLimitsCollector(
            userdata_dir / "logs" / "provider",
            self.settings_path,
        )

    def _t3_version(self) -> str | None:
        runtime = Path.home() / ".t3" / "userdata" / "server-runtime.json"
        try:
            data = json.loads(runtime.read_text())
            version = data.get("serverVersion") or data.get("version")
            if version:
                return str(version)
        except (OSError, ValueError):
            pass
        try:
            version = (Path.home() / ".t3" / "userdata" / "desktop-last-started-version").read_text().strip()
            if version:
                return version
        except OSError:
            pass
        return None

    def static_info(self) -> dict[str, Any]:
        self.uptime_s, self.boot_time = read_uptime()
        hostname = socket.gethostname()
        mem = meminfo()
        return {
            "hostname": hostname,
            "os": platform.system(),
            "kernel": platform.release(),
            "arch": platform.machine(),
            "cpu_count": os.cpu_count() or 1,
            "memory_total_bytes": mem.get("MemTotal", 0),
            "boot_time": self.boot_time,
            "t3_version": self._t3_version(),
        }

    def sample(self) -> dict[str, Any]:
        now = time.monotonic()
        dt = (now - self.prev_ts) if self.prev_ts is not None else 0.0
        if dt <= 0:
            dt = 1.0
        self.prev_ts = now

        self.uptime_s, self.boot_time = read_uptime()
        if not self.host_info:
            self.host_info = self.static_info()

        # CPU
        total, idle, per_core = parse_cpu_stat()
        cpu_percent = 0.0
        per_core_pct: list[float] = []
        if self.prev_cpu_total is not None and total > self.prev_cpu_total:
            d_total = total - self.prev_cpu_total
            d_idle = idle - (self.prev_cpu_idle or 0)
            cpu_percent = max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0))
        if self.prev_per_core is not None and len(self.prev_per_core) == len(per_core):
            for (p_total, p_idle), (c_total, c_idle) in zip(self.prev_per_core, per_core, strict=True):
                if c_total > p_total:
                    per_core_pct.append(
                        round(max(0.0, min(100.0, (1.0 - (c_idle - p_idle) / (c_total - p_total)) * 100.0)), 1)
                    )
                else:
                    per_core_pct.append(0.0)
        else:
            per_core_pct = [0.0 for _ in per_core]
        self.prev_cpu_total, self.prev_cpu_idle, self.prev_per_core = total, idle, per_core

        # Memory
        mem = meminfo()
        mem_total = mem.get("MemTotal", 0)
        mem_free = mem.get("MemFree", 0)
        mem_avail = mem.get("MemAvailable", mem_free + mem.get("Cached", 0) + mem.get("Buffers", 0))
        mem_used = max(0, mem_total - mem_avail)
        swap_total = mem.get("SwapTotal", 0)
        swap_free = mem.get("SwapFree", 0)
        memory = {
            "total_bytes": mem_total,
            "available_bytes": mem_avail,
            "used_bytes": mem_used,
            "free_bytes": mem_free,
            "cached_bytes": mem.get("Cached", 0),
            "buffers_bytes": mem.get("Buffers", 0),
            "swap_total_bytes": swap_total,
            "swap_free_bytes": swap_free,
            "swap_used_bytes": max(0, swap_total - swap_free),
            "used_percent": round(mem_used / mem_total * 100.0, 1) if mem_total else 0.0,
        }

        # Disk mounts
        disks = parse_mounts()
        # Disk I/O
        disk_now = parse_diskstats()
        devices_io: list[dict[str, Any]] = []
        total_read_bps = 0.0
        total_write_bps = 0.0
        total_read_bytes = 0
        total_write_bytes = 0
        for dev, (read_bytes, write_bytes) in sorted(disk_now.items()):
            prev = self.prev_disk.get(dev)
            read_bps = max(0.0, (read_bytes - prev[0]) / dt) if prev and read_bytes >= prev[0] else 0.0
            write_bps = max(0.0, (write_bytes - prev[1]) / dt) if prev and write_bytes >= prev[1] else 0.0
            total_read_bps += read_bps
            total_write_bps += write_bps
            total_read_bytes += read_bytes
            total_write_bytes += write_bytes
            devices_io.append(
                {
                    "device": dev,
                    "read_bytes_total": read_bytes,
                    "write_bytes_total": write_bytes,
                    "read_bytes_s": round(read_bps, 1),
                    "write_bytes_s": round(write_bps, 1),
                }
            )
        self.prev_disk = disk_now
        disk_io = {
            "read_bytes_s": round(total_read_bps, 1),
            "write_bytes_s": round(total_write_bps, 1),
            "read_bytes_total": total_read_bytes,
            "write_bytes_total": total_write_bytes,
            "devices": devices_io,
        }

        # Network
        net_now = parse_net_dev()
        interfaces: list[dict[str, Any]] = []
        total_rx_bps = 0.0
        total_tx_bps = 0.0
        total_rx_bytes = 0
        total_tx_bytes = 0
        for iface, cur in sorted(net_now.items()):
            prev = self.prev_net.get(iface)
            rx_bps = (
                max(0.0, (cur["rx_bytes"] - prev["rx_bytes"]) / dt)
                if prev and cur["rx_bytes"] >= prev["rx_bytes"]
                else 0.0
            )
            tx_bps = (
                max(0.0, (cur["tx_bytes"] - prev["tx_bytes"]) / dt)
                if prev and cur["tx_bytes"] >= prev["tx_bytes"]
                else 0.0
            )
            total_rx_bps += rx_bps
            total_tx_bps += tx_bps
            total_rx_bytes += cur["rx_bytes"]
            total_tx_bytes += cur["tx_bytes"]
            interfaces.append(
                {
                    "name": iface,
                    "rx_bytes": cur["rx_bytes"],
                    "tx_bytes": cur["tx_bytes"],
                    "rx_packets": cur["rx_packets"],
                    "tx_packets": cur["tx_packets"],
                    "rx_errors": cur["rx_errors"],
                    "tx_errors": cur["tx_errors"],
                    "rx_dropped": cur["rx_dropped"],
                    "tx_dropped": cur["tx_dropped"],
                    "rx_bytes_s": round(rx_bps, 1),
                    "tx_bytes_s": round(tx_bps, 1),
                }
            )
        self.prev_net = net_now
        network = {
            "interfaces": interfaces,
            "total_rx_bytes_s": round(total_rx_bps, 1),
            "total_tx_bytes_s": round(total_tx_bps, 1),
            "total_rx_bytes": total_rx_bytes,
            "total_tx_bytes": total_tx_bytes,
        }

        # Processes and rates
        processes = self.read_processes(dt)

        host = {
            **self.host_info,
            "uptime_s": round(self.uptime_s, 1),
            "load": read_loadavg(),
            "cpu": {
                "percent": round(cpu_percent, 1),
                "core_count": os.cpu_count() or 1,
                "per_core_percent": per_core_pct,
            },
            "memory": memory,
            "disks": disks,
            "disk_io": disk_io,
            "network": network,
            "psi": parse_psi(),
            "temperatures": read_temperatures(),
            "process_count": self.process_count,
        }
        return {
            "type": "sample",
            "label": self.label,
            "ts": int(time.time() * 1000),
            "host": host,
            "processes": processes,
        }

    def read_processes(self, dt: float) -> list[dict[str, Any]]:
        procs: list[dict[str, Any]] = []
        now_ticks = self.uptime_s * HZ
        seen_keys: set[str] = set()
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            base = f"/proc/{pid}"
            stat_text = _read_text(f"{base}/stat")
            if not stat_text:
                continue
            lpar = stat_text.find("(")
            rpar = stat_text.rfind(")")
            if lpar < 0 or rpar < 0 or rpar <= lpar:
                continue
            name = stat_text[lpar + 1 : rpar]
            rest = stat_text[rpar + 2 :].split()
            if len(rest) < 22:
                continue
            try:
                state = rest[0]
                ppid = int(rest[1])
                utime = int(rest[11])
                stime = int(rest[12])
                num_threads = int(rest[17])
                starttime = int(rest[19])
                vsize = int(rest[20])
                rss_pages = int(rest[21])
            except (ValueError, IndexError):
                continue
            cmdline = process_cmdline(_read_bytes(f"{base}/cmdline"))
            exe = ""
            try:
                exe = os.readlink(f"{base}/exe")
            except OSError:
                exe = ""
            # Skip kernel threads (no cmdline and no userspace exe).
            if not cmdline and not exe:
                continue
            cmdline = cmdline[:360]
            try:
                cwd = os.readlink(f"{base}/cwd")
            except OSError:
                cwd = ""
            io_read = io_write = io_rchar = io_wchar = 0
            io_text = _read_text(f"{base}/io")
            for line in io_text.splitlines():
                if line.startswith("read_bytes:"):
                    try:
                        io_read = int(line.split()[1])
                    except (IndexError, ValueError):
                        pass
                elif line.startswith("write_bytes:"):
                    try:
                        io_write = int(line.split()[1])
                    except (IndexError, ValueError):
                        pass
                elif line.startswith("rchar:"):
                    try:
                        io_rchar = int(line.split()[1])
                    except (IndexError, ValueError):
                        pass
                elif line.startswith("wchar:"):
                    try:
                        io_wchar = int(line.split()[1])
                    except (IndexError, ValueError):
                        pass
            provider = detect_provider(name, cmdline, exe)
            category = categorize(name, cmdline, exe, provider)
            key = f"{pid}:{starttime}"
            seen_keys.add(key)
            ticks = utime + stime
            prev = self.prev_proc.get(key)
            cpu_percent = 0.0
            read_bps = 0.0
            write_bps = 0.0
            if prev is not None:
                d_ticks = max(0, ticks - prev[0])
                cpu_percent = d_ticks / HZ / dt * 100.0
                if io_read >= prev[1]:
                    read_bps = (io_read - prev[1]) / dt
                if io_write >= prev[2]:
                    write_bps = (io_write - prev[2]) / dt
            self.prev_proc[key] = (ticks, io_read, io_write)
            run_time_s = max(0.0, (now_ticks - starttime) / HZ) if starttime else 0.0
            procs.append(
                {
                    "pid": pid,
                    "ppid": ppid,
                    "starttime_ms": int(self.boot_time * 1000 + starttime / HZ * 1000) if self.boot_time else 0,
                    "name": name,
                    "exe": exe[:200],
                    "cmdline": cmdline,
                    "cwd": cwd,
                    "state": state,
                    "category": category,
                    "provider": provider,
                    "threads": num_threads,
                    "cpu_percent": round(min(cpu_percent, 100.0 * (os.cpu_count() or 1)), 1),
                    "cpu_time_ms": int(ticks / HZ * 1000),
                    "rss_bytes": rss_pages * PAGE_SIZE,
                    "vms_bytes": vsize,
                    "io_read_bytes": io_read,
                    "io_write_bytes": io_write,
                    "io_rchar": io_rchar,
                    "io_wchar": io_wchar,
                    "io_read_bytes_s": round(read_bps, 1),
                    "io_write_bytes_s": round(write_bps, 1),
                    "run_time_s": round(run_time_s, 1),
                }
            )
        # Drop old entries so reused pids do not linger.
        self.prev_proc = {k: v for k, v in self.prev_proc.items() if k in seen_keys}
        procs.sort(key=lambda p: (-(p["cpu_percent"] + p["rss_bytes"] / 1048576.0), p["pid"]))
        self.process_count = len(procs)
        if not self.include_all_processes:
            procs = [p for p in procs if p["category"] in ("provider", "t3", "terminal")]
        return procs

    # ---------- T3 state projection (read-only SQLite) ----------

    def read_meta(self) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "type": "meta",
            "label": self.label,
            "ts": int(time.time() * 1000),
            "threads": [],
            "subagents": [],
            "provider_sessions": [],
            "provider_limits": [],
            "token_usage": _empty_token_usage("T3 usage summary cache not found"),
            "error": None,
        }
        try:
            meta["provider_limits"] = self.limits_collector.collect()
        except Exception:
            meta["provider_limits"] = []
        meta["token_usage"] = read_token_usage(self.usage_cache_path)
        if not self.t3_db.exists():
            meta["error"] = f"T3 state DB not found: {self.t3_db}"
            return meta
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(f"file:{self.t3_db}?mode=ro", uri=True, timeout=0.25)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only = ON")
            con.execute("PRAGMA busy_timeout = 250")
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
            required = ("orchestration_v2_projection_threads", "orchestration_v2_projection_runs")
            missing_required = [name for name in required if name not in tables]
            if missing_required:
                meta["error"] = "Unsupported T3 state schema (missing " + ", ".join(missing_required) + ")"
                return meta
            columns = {name: _columns(con, name) for name in T3_TABLES if name in tables}
            missing_columns = [
                f"{name}.{column}"
                for name, cols in columns.items()
                for column in T3_TABLES[name][0]
                if column not in cols
            ]
            if missing_columns:
                meta["error"] = "Unsupported T3 state schema (missing column " + ", ".join(missing_columns) + ")"
                return meta
            cutoff = (datetime.now(UTC) - timedelta(hours=24)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            meta["threads"] = self._query_threads(con, cutoff, columns)
            optional = ("orchestration_v2_projection_subagents", "orchestration_v2_projection_provider_sessions")
            missing_optional = [name for name in optional if name not in tables]
            if "orchestration_v2_projection_subagents" in tables:
                meta["subagents"] = self._query_subagents(con, cutoff, columns)
            if "orchestration_v2_projection_provider_sessions" in tables:
                meta["provider_sessions"] = self._query_provider_sessions(con, columns)
            if missing_optional:
                meta["error"] = "T3 state schema partial (missing " + ", ".join(missing_optional) + ")"
        except sqlite3.Error as exc:
            meta["error"] = f"T3 state query failed: {exc}"
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
        return meta

    def _query_threads(
        self, con: sqlite3.Connection, cutoff: str, columns: dict[str, set[str]]
    ) -> list[dict[str, Any]]:
        threads = _select("t", "orchestration_v2_projection_threads", columns["orchestration_v2_projection_threads"])
        runs = _select("r", "orchestration_v2_projection_runs", columns["orchestration_v2_projection_runs"], "r_")
        rows = con.execute(
            f"""
            SELECT {threads}, {runs}
            FROM orchestration_v2_projection_threads t
            LEFT JOIN orchestration_v2_projection_runs r ON r.run_id = (
                SELECT run_id FROM orchestration_v2_projection_runs
                WHERE thread_id = t.thread_id ORDER BY ordinal DESC LIMIT 1
            )
            WHERE t.deleted_at IS NULL
              AND (r.status IN ({ACTIVE_STATES_SQL}) OR t.updated_at >= ?)
            ORDER BY COALESCE(r.requested_at, t.updated_at) DESC
            LIMIT 160
            """,
            (cutoff,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            try:
                run_payload = json.loads(row["r_payload_json"] or "{}")
            except (TypeError, ValueError):
                run_payload = {}
            model_sel = payload.get("modelSelection") or {}
            model = model_sel.get("model") if isinstance(model_sel, dict) else None
            if not model and isinstance(model_sel, str):
                model = model_sel
            lineage = payload.get("lineage") or {}
            parent_thread_id = lineage.get("parentThreadId") if isinstance(lineage, dict) else None
            out.append(
                {
                    "thread_id": row["thread_id"],
                    "project_id": row["project_id"],
                    "title": row["title"] or "(untitled)",
                    "provider_instance_id": row["provider_instance_id"] or row["r_provider"],
                    "model": model,
                    "worktree_path": payload.get("worktreePath"),
                    "branch": payload.get("branch"),
                    "parent_thread_id": parent_thread_id,
                    "relationship_to_parent": lineage.get("relationshipToParent")
                    if isinstance(lineage, dict)
                    else None,
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "run_id": row["r_run_id"],
                    "run_status": row["r_status"],
                    "run_provider": row["r_provider"],
                    "requested_at": row["r_requested_at"] or run_payload.get("requestedAt"),
                    "started_at": run_payload.get("startedAt") or row["r_requested_at"],
                    "completed_at": row["r_completed_at"] or run_payload.get("completedAt"),
                }
            )
        return out

    def _query_subagents(
        self, con: sqlite3.Connection, cutoff: str, columns: dict[str, set[str]]
    ) -> list[dict[str, Any]]:
        table = "orchestration_v2_projection_subagents"
        rows = con.execute(
            f"""
            SELECT {_select("s", table, columns[table])}
            FROM {table} s
            WHERE s.status NOT IN ({INACTIVE_STATES_SQL}) OR s.updated_at >= ?
            ORDER BY COALESCE(started_at, s.updated_at) DESC
            LIMIT 160
            """,
            (cutoff,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            prompt = payload.get("prompt")
            if isinstance(prompt, str):
                prompt = redact_text(prompt.strip().replace("\n", " "))[:180]
            out.append(
                {
                    "subagent_id": row["subagent_id"],
                    "thread_id": row["thread_id"],
                    "run_id": row["run_id"],
                    "provider": row["provider"] or row["driver"],
                    "driver": row["driver"],
                    "origin": row["origin"],
                    "status": row["status"],
                    "started_at": row["started_at"],
                    "completed_at": row["completed_at"],
                    "updated_at": row["updated_at"],
                    "title": payload.get("title") or payload.get("description") or None,
                    "provider_instance_id": row["provider_instance_id"],
                    "child_thread_id": payload.get("childThreadId") or row["child_thread_id"],
                    "native_task_id": (payload.get("nativeTaskRef") or {}).get("nativeId")
                    if isinstance(payload.get("nativeTaskRef"), dict)
                    else None,
                    "model": payload.get("executedModel") or payload.get("model"),
                    "prompt": prompt,
                }
            )
        return out

    def _query_provider_sessions(self, con: sqlite3.Connection, columns: dict[str, set[str]]) -> list[dict[str, Any]]:
        table = "orchestration_v2_projection_provider_sessions"
        cutoff = (datetime.now(UTC) - timedelta(hours=6)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        rows = con.execute(
            f"""
            SELECT {_select("p", table, columns[table])}
            FROM {table} p
            WHERE p.status IN ('running','starting','busy') OR p.updated_at >= ?
            ORDER BY p.updated_at DESC
            LIMIT 80
            """,
            (cutoff,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            out.append(
                {
                    "provider_session_id": row["provider_session_id"],
                    "thread_id": row["thread_id"],
                    "provider": row["provider"] or row["driver"],
                    "status": row["status"],
                    "model": row["model"] or payload.get("model"),
                    "cwd": payload.get("cwd"),
                    "updated_at": row["updated_at"],
                    "driver": row["driver"],
                    "provider_instance_id": row["provider_instance_id"],
                }
            )
        return out


def main() -> None:
    parser = argparse.ArgumentParser(description="T3 Fleet Dashboard host collector")
    parser.add_argument("--label", default=socket.gethostname())
    parser.add_argument("--t3-db", default=str(Path.home() / ".t3" / "userdata" / "statev2.sqlite"))
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--meta-interval", type=float, default=2.0)
    parser.add_argument("--no-all-processes", action="store_true")
    args = parser.parse_args()

    collector = Collector(args.label, args.t3_db, include_all_processes=not args.no_all_processes)
    collector.host_info = collector.static_info()
    last_meta = 0.0
    try:
        while True:
            started = time.monotonic()
            try:
                sample = collector.sample()
                sys.stdout.write(json.dumps(sample, separators=(",", ":")) + "\n")
            except Exception as exc:  # keep stream alive even if one sample fails
                sys.stdout.write(json.dumps({"type": "error", "label": args.label, "error": str(exc)}) + "\n")
            now = time.monotonic()
            if now - last_meta >= args.meta_interval:
                last_meta = now
                try:
                    meta = collector.read_meta()
                    sys.stdout.write(json.dumps(meta, separators=(",", ":")) + "\n")
                except Exception as exc:
                    sys.stdout.write(
                        json.dumps(
                            {
                                "type": "meta",
                                "label": args.label,
                                "ts": int(time.time() * 1000),
                                "threads": [],
                                "subagents": [],
                                "provider_sessions": [],
                                "provider_limits": [],
                                "token_usage": _empty_token_usage(str(exc)),
                                "error": str(exc),
                            }
                        )
                        + "\n"
                    )
            sys.stdout.flush()
            elapsed = time.monotonic() - started
            time.sleep(max(0.05, args.interval - elapsed))
    except (KeyboardInterrupt, BrokenPipeError):
        return


if __name__ == "__main__":
    main()
