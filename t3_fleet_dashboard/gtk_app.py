"""Native read-only T3 Fleet monitor. Run with the system Python."""

import argparse
import json
import os
import threading
import time
from datetime import UTC, datetime
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_foreign("cairo")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

APP_ID = "dev.lucianonery.T3Fleet"
LIMIT = 100


def size(n):
    if n is None:
        return "—"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if n >= 1 and unit != "B" else f"{n:.0f} {unit}"
        n /= 1024


def rate(n):
    return size(n) + "/s" if n is not None else "—"


def pct(n):
    return f"{n:.1f}%" if n is not None else "—"


def duration(n):
    if n is None:
        return "—"
    m, s = divmod(max(0, int(n)), 60)
    h, m = divmod(m, 60)
    return f"{h}h {m:02}m" if h else f"{m}m {s:02}s"


def elapsed(a):
    if a.get("elapsed_s") is not None:
        return duration(a["elapsed_s"])
    try:
        return duration(
            (datetime.fromisoformat(a["completed_at"]) - datetime.fromisoformat(a["started_at"])).total_seconds()
        )
    except (ValueError, KeyError, TypeError):
        return "—"


def tokens(n):
    if n is None:
        return "—"
    value = float(n)
    unit = ""
    for next_unit in ("K", "M", "B", "T"):
        if abs(value) < 999.5:
            break
        value /= 1000
        unit = next_unit
    if not unit:
        return f"{value:.0f}"
    return f"{value:.1f}{unit}" if abs(value) < 100 else f"{value:.0f}{unit}"


def money(n):
    if n is None:
        return "—"
    value = float(n)
    if value == 0:
        return "$0"
    if abs(value) < 0.01:
        return f"${value:.4f}"
    return f"${value:,.2f}"


def parse_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, TypeError):
        return None


def ago_text(value):
    parsed = parse_time(value)
    if parsed is None:
        return "—"
    seconds = max(0, int((datetime.now(UTC) - parsed).total_seconds()))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def reset_text(value):
    parsed = parse_time(value)
    if parsed is None:
        return "no reset time"
    seconds = int((parsed - datetime.now(UTC)).total_seconds())
    if seconds <= 0:
        return "resetting now"
    if seconds < 3600:
        return f"in {max(1, seconds // 60)}m"
    if seconds < 86400:
        return f"in {seconds // 3600}h {(seconds % 3600) // 60:02d}m"
    return f"in {seconds // 86400}d {(seconds % 86400) // 3600}h"


def rounded_rect(cr, x, y, w, h, r):
    r = max(0.0, min(r, w / 2, h / 2))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -1.5708, 0)
    cr.arc(x + w - r, y + h - r, r, 0, 1.5708)
    cr.arc(x + r, y + h - r, r, 1.5708, 3.1416)
    cr.arc(x + r, y + r, r, 3.1416, 4.7124)
    cr.close_path()


def box(*children, vertical=False, gap=8, pad=0, **kwargs):
    b = Gtk.Box(
        orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL,
        spacing=gap,
        margin_top=pad,
        margin_bottom=pad,
        margin_start=pad,
        margin_end=pad,
        **kwargs,
    )
    for child in children:
        b.append(child)
    return b


def label(value="", style="", **kwargs):
    item = Gtk.Label(label=value, xalign=0, **kwargs)
    if style:
        item.add_css_class(style)
    return item


def flex(value="", style=""):
    return label(value, style, hexpand=True, ellipsize=Pango.EllipsizeMode.END)


def put(item, value):
    if item.get_label() != value:
        item.set_label(value)
        if item.get_ellipsize() != Pango.EllipsizeMode.NONE:
            item.set_tooltip_text(value)


def named(widget, name):
    widget.update_property([Gtk.AccessibleProperty.LABEL], [name])
    widget.set_tooltip_text(name)
    return widget


def scroll(child, horizontal=False):
    return Gtk.ScrolledWindow(
        child=child, vexpand=True, hscrollbar_policy=Gtk.PolicyType.AUTOMATIC if horizontal else Gtk.PolicyType.NEVER
    )


def card(*children):
    body = box(*children, vertical=True, pad=12, gap=6)
    frame = box(body, vertical=True)
    frame.add_css_class("card")
    return frame


def primary(h):
    disks = h.get("disks", [])
    return next((d for d in disks if d["mount"] == "/"), disks[0] if disks else {})


def pressure(h):
    return "  ".join(
        f"{key} {pct(h.get('psi', {}).get(key, {}).get('some', {}).get('avg10'))}" for key in ("cpu", "memory", "io")
    )


class Rows(Gtk.Box):
    """Reuse existing rows, changing only the tail when the count changes."""

    def __init__(self, factory, empty="No data"):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.factory = factory
        self.rows = []
        self.empty = label(empty, "dim-label")
        self.append(self.empty)

    def update(self, values):
        self.empty.set_visible(not values)
        while len(self.rows) > len(values):
            self.remove(self.rows.pop().widget)
        for i, value in enumerate(values):
            if i == len(self.rows):
                row = self.factory()
                self.rows.append(row)
                self.append(row.widget)
            self.rows[i].update(value)


class Table(Gtk.Grid):
    def __init__(self, headings):
        super().__init__(column_spacing=14, row_spacing=8, hexpand=True)
        self.cells = []
        self.headings = headings

        for i, title in enumerate(headings):
            self.attach(label(title, "heading"), i, 0, 1, 1)

    def update(self, rows):
        while len(self.cells) > len(rows):
            self.remove_row(len(self.cells))
            self.cells.pop()
        for i, values in enumerate(rows):
            if i == len(self.cells):
                cells = []
                for j, title in enumerate(self.headings):
                    cell = (
                        flex()
                        if title in ("Command", "Owner", "Mount", "Interface", "Device", "Sensor", "Provider")
                        else label()
                    )
                    if title in ("Command", "Owner"):
                        cell.set_size_request(190 if title == "Command" else 115, -1)
                    elif title == "Provider":
                        cell.set_size_request(105, -1)
                    self.attach(cell, j, i + 1, 1, 1)
                    cells.append(cell)
                self.cells.append(cells)
            for cell, value in zip(self.cells[i], values, strict=False):
                put(cell, str(value))


class Chart:
    def __init__(self, title, *keys):
        self.keys = keys
        self.points = []
        self.value = flex("", "caption")
        self.area = Gtk.DrawingArea(content_height=85, hexpand=True)
        self.area.update_property([Gtk.AccessibleProperty.LABEL], [title])
        self.area.set_draw_func(self.draw)
        self.widget = card(label(title, "heading"), self.value, self.area)

    def update(self, history):
        self.points = history[-120:]
        fmt = pct if len(self.keys) == 1 else rate
        put(
            self.value,
            "     /     ".join(fmt(self.points[-1].get(k)) for k in self.keys)
            if self.points
            else "Waiting for samples",
        )
        self.area.queue_draw()

    def draw(self, area, cr, w, h):
        cr.set_source_rgba(1, 1, 1, 0.14)
        cr.set_line_width(1)
        for i in range(5):
            cr.move_to(0, 2 + i * (h - 4) / 4)
            cr.rel_line_to(w, 0)
        cr.stroke()
        if not self.points:
            return
        peak = 100 if len(self.keys) == 1 else max(1, max(p.get(k) or 0 for p in self.points for k in self.keys))
        for key, color in zip(self.keys, ((0.32, 0.88, 0.78), (1, 0.69, 0.34)), strict=False):
            cr.set_source_rgb(*color)
            cr.set_line_width(2)
            for i, point in enumerate(self.points):
                x = w * i / max(1, len(self.points) - 1)
                y = h - 2 - (h - 4) * (point.get(key) or 0) / peak
                cr.line_to(x, y)
            cr.stroke()


class LimitBar(Gtk.DrawingArea):
    def __init__(self):
        super().__init__(content_height=8, hexpand=True)
        self.ratio = 0.0
        self.color = (0.32, 0.88, 0.78)
        self.set_draw_func(self.draw)
        self.update_property([Gtk.AccessibleProperty.LABEL], ["Limit usage"])

    def update(self, percent, status):
        value = max(0.0, min(100.0, float(percent or 0)))
        self.ratio = value / 100.0
        self.color = {
            "rejected": (0.95, 0.40, 0.40),
            "warning": (1.0, 0.69, 0.34),
        }.get(status, (0.32, 0.88, 0.78))
        self.update_property([Gtk.AccessibleProperty.LABEL], [f"{value:.0f}% used"])
        self.queue_draw()

    def draw(self, area, cr, w, h):
        cr.set_source_rgba(1, 1, 1, 0.13)
        rounded_rect(cr, 0, 0, w, h, h / 2)
        cr.fill()
        if self.ratio > 0:
            width = min(w, max(h, w * self.ratio))
            cr.set_source_rgb(*self.color)
            rounded_rect(cr, 0, 0, width, h, h / 2)
            cr.fill()


class LimitWindowRow:
    def __init__(self):
        self.name = flex("", "caption")
        self.value = label("", "caption")
        self.reset = label("", "caption")
        self.bar = LimitBar()
        self.widget = box(box(self.name, self.value, self.reset, gap=8), self.bar, vertical=True, gap=3)

    def update(self, window):
        name = str(window.get("label") or window.get("id") or "Limit")
        percent = window.get("used_percent")
        status = window.get("status") or "ok"
        value = f"{percent:.0f}% used" if percent is not None else "—"
        reset = reset_text(window.get("resets_at"))
        put(self.name, name)
        put(self.value, value)
        put(self.reset, f"resets {reset}")
        self.value.set_css_classes(
            ["caption"] + (["error"] if status == "rejected" else ["warning"] if status == "warning" else [])
        )
        bar_value = percent if percent is not None else (100 if status == "rejected" else 0)
        self.bar.update(bar_value, status)
        description = f"{name}: {value}, {reset}"
        self.widget.update_property([Gtk.AccessibleProperty.LABEL], [description])
        self.widget.set_tooltip_text(description)


class ProviderLimitRow:
    def __init__(self):
        self.title = flex("", "heading")
        self.plan = label("", "caption")
        self.status = label("", "caption")
        self.meta = flex("", "caption")
        self.windows = Rows(LimitWindowRow, "")
        self.error = label("", "warning", wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        self.widget = card(box(self.title, self.plan, self.status, gap=8), self.meta, self.windows, self.error)

    def update(self, entry):
        put(self.title, str(entry.get("label") or entry.get("provider") or "Provider"))
        plan = str(entry.get("plan") or "")
        put(self.plan, plan)
        self.plan.set_visible(bool(plan))
        windows = entry.get("windows") or []
        statuses = {window.get("status") for window in windows}
        if not windows and entry.get("error"):
            status_text, css = "UNAVAILABLE", "warning"
        elif "rejected" in statuses:
            status_text, css = "LIMIT REACHED", "error"
        elif "warning" in statuses:
            status_text, css = "WARNING", "warning"
        else:
            status_text, css = "OK", "success"
        put(self.status, status_text)
        self.status.set_css_classes(["caption", css])
        bits = [f"observed {ago_text(entry.get('updated_at'))}"]
        if entry.get("source"):
            bits.append(str(entry["source"]))
        put(self.meta, "  ·  ".join(bits))
        self.windows.update(windows)
        self.windows.set_visible(bool(windows))
        error = str(entry.get("error") or "")
        put(self.error, error)
        self.error.set_visible(bool(error))
        named(self.widget, f"{entry.get('label') or 'Provider'} limit: {status_text}")


class UsagePanel(Gtk.Box):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.limits = Rows(ProviderLimitRow, "No provider limit data observed yet")
        self.append(box(label("Provider limits", "title-4"), self.limits, vertical=True, gap=8))
        self.token_title = label("Token usage", "heading")
        self.token_info = flex("", "caption")
        self.token_totals = label("", "heading", wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        self.token_table = Table(["Provider", "Today", "Range", "Cost (range)", "Cache read", "Output"])
        self.append(card(box(self.token_title, self.token_info, gap=4), self.token_totals, self.token_table))

    def update(self, host):
        self.limits.update(host.get("provider_limits") or [])
        usage = host.get("token_usage") or {}
        if not usage.get("available"):
            put(self.token_info, str(usage.get("error") or "No T3 usage summary available"))
            self.token_totals.set_visible(False)
            self.token_table.set_visible(False)
            return
        since = usage.get("since_day") or "?"
        until = usage.get("until_day") or "?"
        zone = usage.get("timezone") or "local"
        updated = usage.get("updated_at")
        put(self.token_info, f"{since} → {until}  ·  {zone}  ·  T3 usage cache updated {ago_text(updated)}")
        totals = usage.get("totals") or {}
        today_totals = totals.get("today") or {}
        range_totals = totals.get("range") or {}
        days = usage.get("days") or 0
        has_today = bool(usage.get("today_day"))
        today_text = (
            f"Today  {tokens(today_totals.get('total_tokens'))} tokens  ·  {money(today_totals.get('cost_usd'))}"
            if has_today
            else "Today  —"
        )
        put(
            self.token_totals,
            f"{today_text}"
            f"        {days}d total  {tokens(range_totals.get('total_tokens'))} tokens"
            f"  ·  {money(range_totals.get('cost_usd'))}",
        )
        self.token_totals.set_visible(True)
        self.token_table.set_visible(True)
        rows = []
        for provider in usage.get("providers") or []:
            day = provider.get("today") or {}
            provider_range = provider.get("range") or {}
            rows.append(
                (
                    provider.get("label") or provider.get("provider") or "—",
                    tokens(day.get("total_tokens")) if has_today else "—",
                    tokens(provider_range.get("total_tokens")),
                    money(provider_range.get("cost_usd")),
                    tokens(provider_range.get("cached_input_tokens")),
                    tokens(provider_range.get("output_tokens")),
                )
            )
        self.token_table.update(rows)


class Overview(Gtk.Box):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.charts = [
            Chart("CPU", "cpu"),
            Chart("Memory", "mem"),
            Chart("Network   ↓ RX  /  ↑ TX", "rx_bps", "tx_bps"),
            Chart("Disk   Read  /  Write", "read_bps", "write_bps"),
        ]
        for pair in (self.charts[:2], self.charts[2:]):
            self.append(box(*(c.widget for c in pair), homogeneous=True, gap=12))
        self.signals = label(wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        self.append(card(label("Host signals", "heading"), self.signals))
        self.disks = Table(["Mount", "Type", "Used", "Free", "Total"])
        self.net = Table(["Interface", "RX/s", "TX/s", "RX total", "TX total"])
        self.io = Table(["Device", "Read/s", "Write/s"])
        self.temp = Table(["Sensor", "Temperature"])
        for title, table in (
            ("Filesystems", self.disks),
            ("Network interfaces", self.net),
            ("Device I/O", self.io),
            ("Temperatures", self.temp),
        ):
            self.append(card(label(title, "heading"), table))

    def update(self, host):
        h = host["host"]
        for chart in self.charts:
            chart.update(host.get("history", []))
        m, load = h["memory"], h["load"]
        put(
            self.signals,
            f"{h['cpu_count']} CPUs    ·    Load {load['load1']} / {load['load5']} / {load['load15']}"
            f"    ·    Up {duration(h['uptime_s'])}\nPSI 10s    {pressure(h)}"
            f"\nSwap {size(m['swap_used_bytes'])} of {size(m['swap_total_bytes'])}"
            f"    ·    {h['process_count']} processes\n{h['kernel']}    ·    T3 {h.get('t3_version') or '—'}",
        )
        self.disks.update(
            [
                (d["mount"], d["fstype"], pct(d["used_percent"]), size(d["free_bytes"]), size(d["total_bytes"]))
                for d in h["disks"]
            ]
        )
        self.net.update(
            [
                (d["name"], rate(d["rx_bytes_s"]), rate(d["tx_bytes_s"]), size(d["rx_bytes"]), size(d["tx_bytes"]))
                for d in h["network"]["interfaces"]
            ]
        )
        self.io.update(
            [(d["device"], rate(d["read_bytes_s"]), rate(d["write_bytes_s"])) for d in h["disk_io"]["devices"]]
        )
        self.temp.update([(d["name"], f"{d['celsius']} °C") for d in h["temperatures"]])


class HostRow:
    def __init__(self, window):
        self.title = flex("", "heading")
        self.state = label("", "caption")
        self.metrics = label("", "caption", wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        self.load = flex("", "caption")
        self.psi = flex("", "caption")
        self.widget = Gtk.Button(
            child=box(box(self.title, self.state), self.metrics, self.load, self.psi, vertical=True, gap=4, pad=5)
        )
        self.widget.connect("clicked", lambda *_: window.select(self.key))

    def update(self, data):
        host, selected = data
        self.key = host["id"]
        put(self.title, ("●  " if selected else "") + host["label"])
        put(self.state, host["status"].upper())
        online = host["status"] == "online"
        self.title.set_css_classes(["heading", "accent"] if selected else ["heading"])
        self.state.set_css_classes(["caption", "success" if online else "warning"])
        self.widget.set_css_classes(["card"])
        named(self.widget, f"Select {host['label']} — {host['status']}")
        h = host["host"]
        self.load.set_visible(online)
        self.psi.set_visible(online)
        if not online:
            put(self.metrics, host["error"] or "Connecting…")
            return
        io, net = h["disk_io"], h["network"]
        put(
            self.metrics,
            f"CPU {pct(h['cpu']['percent'])}    ·    {host['summary']['active_agents']} agents"
            f"\nFree   {size(h['memory']['available_bytes'])} RAM    ·    {size(primary(h).get('free_bytes'))} disk"
            f"\nDisk   R {rate(io['read_bytes_s'])}   W {rate(io['write_bytes_s'])}"
            f"\nNet    ↓ {rate(net['total_rx_bytes_s'])}   ↑ {rate(net['total_tx_bytes_s'])}",
        )
        put(self.load, f"Load   {h['load']['load1']} / {h['load']['load5']} / {h['load']['load15']}")
        put(self.psi, f"PSI   {pressure(h)}")


class AgentRow:
    def __init__(self):
        self.kind = label("", "heading")
        self.shared = label("SHARED", "warning")
        self.status = flex("", "caption")
        self.title = flex("", "heading")
        self.provider = flex("", "caption")
        self.stats = label("", "caption", wrap=True)
        self.source = flex("", "caption")
        self.widget = card(box(self.kind, self.shared, self.status), self.title, self.provider, self.stats, self.source)

    def update(self, data):
        host, a, parent = data
        put(self.kind, "↳ Subagent" if a["kind"] == "subagent" else "Thread")
        self.kind.set_css_classes(["heading", "accent" if a["kind"] == "thread" else "success"])
        self.shared.set_visible(bool(a.get("shared")))
        put(self.status, f"{a['status']}   ·   {elapsed(a)}")
        put(self.title, " ".join(a["title"].split()))
        put(self.provider, "  ·  ".join(filter(None, (host, a.get("provider"), a.get("model")))))
        put(
            self.stats,
            f"CPU {pct(a.get('cpu_percent'))}   RAM {size(a.get('rss_bytes'))}"
            f"   R {rate(a.get('io_read_bytes_s'))}   W {rate(a.get('io_write_bytes_s'))}",
        )
        source = (a.get("resource_source") or "none").replace("_", " ")
        if a.get("pid"):
            source += f"   PID {a['pid']}"
        if a.get("process_count"):
            source += f"   ·   {a['process_count']} processes"
        put(self.source, source + (f"   ·   {parent}" if parent else ""))


def agents(host, recent, grouped=False):
    for thread in host["threads"]:
        yield host["label"], thread, ""
        for sub in thread["subagents"]:
            yield host["label"], sub, thread["title"]
        if grouped and recent:
            for sub in thread["recent_subagents"]:
                yield host["label"], sub, thread["title"]
    if recent:
        active = {t["id"] for t in host["threads"]}
        for sub in host["recent_subagents"]:
            if not grouped or sub["thread_id"] not in active:
                yield host["label"], sub, sub.get("parent_title")


def matches(query, *values):
    return not query or query in " ".join(str(v or "") for v in values).casefold()


class Window(Adw.ApplicationWindow):
    def __init__(self, app, url, token=None):
        super().__init__(application=app, title="T3 Fleet — Unofficial", default_width=1240, default_height=850)
        self.set_size_request(820, 560)
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.hosts = {}
        self.selected = ""
        self.last = 0
        self.busy = self.pending = self.closed = False
        header = Adw.HeaderBar()
        header.set_title_widget(label("T3 Fleet", "title-3"))
        self.state = label("Connecting")
        self.clock = label()
        header.pack_start(self.state)
        refresh = named(Gtk.Button(icon_name="view-refresh-symbolic"), "Refresh (Ctrl+R)")
        refresh.connect("clicked", self.refresh)
        header.pack_end(refresh)
        header.pack_end(self.clock)
        self.totals = []
        strip = box(homogeneous=True, gap=6)
        for title in ("Hosts online", "Active agents", "Fleet CPU", "RAM used / free", "Network ↓ / ↑", "Disk free"):
            value = flex("—", "heading")
            self.totals.append(value)
            strip.append(card(flex(title, "caption"), value))

        self.sidebar = Gtk.Stack(vexpand=True)
        self.host_rows = Rows(lambda: HostRow(self), "Waiting for hosts…")
        self.sidebar.add_titled(scroll(self.host_rows), "hosts", "Hosts")
        self.filter = named(Gtk.DropDown.new_from_strings(["All hosts"]), "Filter agents by host")
        self.search = named(Gtk.SearchEntry(placeholder_text="Search agents"), "Search fleet agents")
        self.recent = Gtk.CheckButton(label="Show recently finished subagents")
        self.fleet = Rows(AgentRow, "No matching agents")
        self.sidebar.add_titled(
            box(self.filter, self.search, self.recent, scroll(self.fleet), vertical=True), "fleet", "Fleet agents"
        )
        left = box(
            Gtk.StackSwitcher(stack=self.sidebar, halign=Gtk.Align.CENTER),
            self.sidebar,
            vertical=True,
            gap=12,
            width_request=325,
            hexpand=False,
        )
        self.tabs = Gtk.Stack(vexpand=True, hexpand=True)
        self.overview = Overview()
        self.local = Rows(AgentRow, "No active threads or recent subagents")
        self.usage = UsagePanel()
        self.process_search = named(
            Gtk.SearchEntry(placeholder_text="Search PID, command, category or owner"), "Search processes"
        )
        self.count = label("", "caption")
        self.table = Table(["PID", "Command", "Category", "Owner", "CPU", "RAM", "Read/s", "Write/s", "Uptime"])
        self.tabs.add_titled(scroll(self.overview, True), "overview", "Overview")
        self.tabs.add_titled(scroll(self.local), "agents", "Agents")
        self.tabs.add_titled(
            box(self.process_search, self.count, scroll(self.table, True), vertical=True), "processes", "Processes"
        )
        self.tabs.add_titled(scroll(self.usage, True), "usage", "Usage")
        self.title_label = flex("Select a host", "title-3")
        self.notice = label(wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        self.notice.add_css_class("warning")
        right = box(
            self.title_label,
            Gtk.StackSwitcher(stack=self.tabs),
            self.notice,
            self.tabs,
            vertical=True,
            gap=12,
            hexpand=True,
        )
        self.set_content(
            box(
                header,
                box(strip, box(left, Gtk.Separator(), right, gap=16), vertical=True, pad=16, gap=16),
                vertical=True,
                gap=0,
            )
        )
        self.tabs.connect("notify::visible-child", self.changed)
        self.sidebar.connect("notify::visible-child", self.render_fleet)
        self.filter.connect("notify::selected", self.render_fleet)
        self.recent.connect("toggled", self.render_fleet)
        self.search.connect("search-changed", self.render_fleet)
        self.process_search.connect("search-changed", self.render_detail)
        for entry in (self.search, self.process_search):
            entry.connect("stop-search", lambda e: e.set_text(""))
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.key)
        self.add_controller(keys)
        self.connect("close-request", self.close_window)
        self.timer = GLib.timeout_add(1000, self.tick)
        self.tick()

    def close_window(self, *_):
        self.closed = True
        GLib.source_remove(self.timer)

    def key(self, controller, key, code, mods):
        if key == Gdk.KEY_F11:
            self.unfullscreen() if self.is_fullscreen() else self.fullscreen()
        elif key == Gdk.KEY_Escape:
            for entry in (self.search, self.process_search):
                if entry.get_mapped():
                    entry.set_text("")
        elif mods & Gdk.ModifierType.CONTROL_MASK:
            if Gdk.KEY_1 <= key <= Gdk.KEY_4:
                self.tabs.set_visible_child_name(("overview", "agents", "processes", "usage")[key - Gdk.KEY_1])
            elif key == Gdk.KEY_r:
                self.refresh()
            elif key == Gdk.KEY_f:
                if self.process_search.get_mapped():
                    self.process_search.grab_focus()
                else:
                    self.sidebar.set_visible_child_name("fleet")
                    self.search.grab_focus()
            else:
                return False
        else:
            return False
        return True

    def tick(self):
        put(self.clock, time.strftime("%H:%M:%S"))
        if self.last and time.monotonic() - self.last > 4:
            self.status("Stale")
        if not self.busy:
            self.refresh()
        return True

    def status(self, value):
        put(self.state, "●  " + value)
        self.state.set_css_classes(["success" if value == "Live" else "warning"])

    def refresh(self, *_):
        if self.busy:
            self.pending = True
            return
        self.busy = True
        page = self.tabs.get_visible_child_name()
        query = urlencode(dict(detail=self.selected, history=page == "overview", processes=page == "processes"))
        threading.Thread(target=self.fetch, args=(query,), daemon=True).start()

    def fetch(self, query):
        try:
            request = Request(f"{self.url}/api/snapshot?{query}", headers=self.headers)
            with urlopen(request, timeout=3) as response:
                data = json.load(response)["hosts"]
        except (OSError, ValueError, KeyError, TypeError):
            data = None
        GLib.idle_add(self.receive, data)

    def receive(self, data):
        if self.closed:
            return
        self.busy = False
        if data is None:
            self.status("Stale" if self.last else "Offline")
        else:
            self.last = time.monotonic()
            self.status("Live")
            changed = list(self.hosts) != [h["id"] for h in data]
            self.hosts = {h["id"]: h for h in data}
            if changed:
                self.filter.set_model(Gtk.StringList.new(["All hosts"] + [h["label"] for h in data]))
                self.filter.set_selected(0)
            if self.selected not in self.hosts and data:
                self.selected = next((h["id"] for h in data if h["status"] == "online"), data[0]["id"])
                self.pending = True
            self.summary(data)
            self.render_hosts()
            self.render_fleet()
            self.render_detail()
        if self.pending:
            self.pending = False
            self.refresh()

    def summary(self, data):
        online = [h for h in data if h["status"] == "online"]
        metrics = [h["host"] for h in online]
        cores = sum(h["cpu_count"] for h in metrics)
        cpu = sum(h["cpu"]["percent"] * h["cpu_count"] for h in metrics)
        memory = [size(sum(h["memory"][k] for h in metrics)) for k in ("used_bytes", "available_bytes")]
        network = [rate(sum(h["network"][f"total_{k}_bytes_s"] for h in metrics)) for k in ("rx", "tx")]
        values = [
            f"{len(online)} / {len(data)}",
            str(sum(h["summary"]["active_agents"] for h in online)),
            pct(cpu / cores if cores else None),
            "\n".join(memory),
            "\n".join(network),
            size(sum(primary(h).get("free_bytes", 0) for h in metrics)),
        ]
        for item, value in zip(self.totals, values, strict=True):
            put(item, value)

    def select(self, key):
        self.selected = key
        self.render_hosts()
        self.changed()

    def changed(self, *_):
        self.render_detail()
        self.refresh()

    def render_hosts(self):
        self.host_rows.update([(h, h["id"] == self.selected) for h in self.hosts.values()])

    def render_fleet(self, *_):
        if self.sidebar.get_visible_child_name() != "fleet":
            return
        idx = self.filter.get_selected()
        q = self.search.get_text().casefold()
        rows = []
        for i, host in enumerate(self.hosts.values(), 1):
            if (idx and idx != i) or host["status"] != "online":
                continue
            for name, a, parent in agents(host, self.recent.get_active()):
                if matches(q, name, parent, a["title"], a["provider"], a["model"], a["status"], a["kind"]):
                    rows.append((name, a, parent))
        self.fleet.update(rows)

    def render_detail(self, *_):
        host = self.hosts.get(self.selected)
        online = bool(host and host["status"] == "online")
        self.tabs.set_visible(online)
        put(self.title_label, host["label"] if host else "Select a host")
        message = (host["error"] or host["meta_error"] or "") if host else ""
        put(self.notice, message)
        self.notice.set_visible(bool(message))
        if not online:
            return
        page = self.tabs.get_visible_child_name()
        if page == "overview":
            self.overview.update(host)
        elif page == "agents":
            self.local.update(list(agents(host, True, grouped=True)))
        elif page == "usage":
            self.usage.update(host)
        else:
            q = self.process_search.get_text().casefold()
            rows = [
                p
                for p in host.get("processes", [])
                if matches(q, p["pid"], p["name"], p["cmdline"], p["category"], p["owner"])
            ]
            rows.sort(key=lambda p: (p["cpu_percent"] or 0, p["rss_bytes"]), reverse=True)
            put(self.count, f"Showing {min(LIMIT, len(rows))} of {len(rows)}   ·   Highest CPU first")
            self.table.update(
                [
                    (
                        p["pid"],
                        "  " * min(p["depth"], 5)
                        + ("↳ " if p["depth"] else "")
                        + (p["cmdline"] or p["name"]).replace("\n", " "),
                        p["category"],
                        p["owner"] or "—",
                        pct(p["cpu_percent"]),
                        size(p["rss_bytes"]),
                        rate(p["io_read_bytes_s"]),
                        rate(p["io_write_bytes_s"]),
                        duration(p["run_time_s"]),
                    )
                    for p in rows[:LIMIT]
                ]
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default=os.environ.get("T3_FLEET_URL", "http://127.0.0.1:8787"))
    parser.add_argument(
        "--token-file",
        default=os.environ.get("T3_FLEET_TOKEN_FILE"),
        help="file holding the backend's bearer token, if it was started with one",
    )
    args = parser.parse_args()
    token = None
    if args.token_file:
        with open(os.path.expanduser(args.token_file), encoding="utf-8") as fh:
            token = fh.read().strip()
    app = Adw.Application(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE)
    app.connect("activate", lambda app: Window(app, args.url, token).present())
    Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
    return app.run(None)


if __name__ == "__main__":
    raise SystemExit(main())
