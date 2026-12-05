"""Departures-board TUI."""

from __future__ import annotations

import asyncio
import base64
import glob
import os
import random
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

import segno
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.color import Color
from textual.theme import Theme
from textual.widgets import Button, DataTable, DirectoryTree, Footer, Input, Static

from aircargo import __version__, config
from aircargo.art import LOGO, PLANE, TAGLINE, WIDTH
from aircargo.crypto import derive
from aircargo.session import LAN_PORT, Session

PHOSPHORS = ["amber", "green", "blue", "white"]
THEMES = [
    Theme(name="phosphor-amber", primary="#ffb000", secondary="#c88a00", accent="#ffd36b",
          foreground="#ffb000", background="#0c0800", surface="#0c0800", panel="#1c1300",
          warning="#ffd36b", error="#ff5a2a", success="#ffcf4a", dark=True),
    Theme(name="phosphor-green", primary="#33ff66", secondary="#1fae46", accent="#a6ffbf",
          foreground="#33ff66", background="#010a03", surface="#010a03", panel="#06200d",
          warning="#d8ff66", error="#ff5a4a", success="#7dff9e", dark=True),
    Theme(name="phosphor-blue", primary="#5ccbff", secondary="#2a80b9", accent="#b3e8ff",
          foreground="#5ccbff", background="#010812", surface="#010812", panel="#071a2e",
          warning="#b3e8ff", error="#ff6a5a", success="#8fdcff", dark=True),
    Theme(name="phosphor-white", primary="#e6e6e6", secondary="#9a9a9a", accent="#ffffff",
          foreground="#d8d8d8", background="#070707", surface="#070707", panel="#1a1a1a",
          warning="#ffffff", error="#ff6666", success="#ffffff", dark=True),
]

FLAP_GLYPHS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789#*/"
HELP = [
    "─── TOWER MANUAL ──────────────────────────────────────",
    " <text>              broadcast a message to the room",
    " /send <path…>       ship files, folders or globs to everyone",
    " drag & drop         drop files onto the window: instant takeoff",
    " 📎 / >              pick files to ship / send the message",
    " select text         drag with the mouse: copied automatically",
    " /qr  (F2)           boarding pass: scan with a phone to join",
    " /who                aircraft in your airspace",
    " /hangar             open the downloads folder",
    " ENTER on arrival    open the received file",
    " F4 phosphor  F5 hangar  F10 / ctrl+q land (quit)",
    "───────────────────────────────────────────────────────",
]


def human(n: int) -> str:
    for unit in ("B", "K", "M", "G"):
        if n < 1024 or unit == "G":
            return f"{n:.0f}{unit}" if unit == "B" or n >= 100 else f"{n:.1f}{unit}"
        n /= 1024
    return str(n)


def duration(sec: float) -> str:
    if sec < 10:
        return f"{sec:.1f}s"
    if sec < 60:
        return f"{sec:.0f}s"
    m, s = divmod(int(sec), 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def bar(done: int, size: int, width: int = 8) -> str:
    pct = 100 if size == 0 else int(done * 100 / size)
    fill = pct * width // 100
    return "▓" * fill + "░" * (width - fill) + f" {pct:3d}%"


def open_path(path: Path) -> None:
    if sys.platform == "darwin":
        cmd = ["open", str(path)]
    elif os.name == "nt":
        os.startfile(path)  # type: ignore[attr-defined]  # noqa: S606
        return
    elif shutil.which("termux-open"):
        cmd = ["termux-open", str(path)]
    else:
        cmd = ["xdg-open", str(path)]
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603


def expand(tokens: list[str]) -> list[Path]:
    files: list[Path] = []
    for tok in tokens:
        matches = glob.glob(os.path.expanduser(tok)) or [os.path.expanduser(tok)]
        for m in matches:
            p = Path(m)
            if p.is_dir():
                files += sorted(f for f in p.rglob("*") if f.is_file() and not f.name.startswith("."))
            elif p.is_file():
                files.append(p)
    return files


def drop_tokens(text: str) -> list[str]:
    """Turn whatever a terminal pastes on file drop into path strings.

    Handles: backslash-escaped (Terminal.app, Ghostty), quoted (iTerm2, VS Code),
    one-per-line (kitty, GNOME), and file:// URIs (some Linux terminals).
    """
    tokens: list[str] = []
    for line in text.replace("\r", "\n").split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.startswith("file://"):
            tokens += [unquote(urlparse(u).path) for u in line.split() if u.startswith("file://")]
        elif os.path.exists(os.path.expanduser(line)):
            tokens.append(line)  # raw path with spaces, one per line
        else:
            try:
                tokens += shlex.split(line)
            except ValueError:
                tokens.append(line)
    return tokens


def looks_like_paths(tokens: list[str]) -> bool:
    """Absolute / home paths only, so chat like "ok" never ships a file called ok,
    and commands like "/who" stay commands."""
    return bool(tokens) and all(t.startswith("~") or (t.startswith("/") and "/" in t[1:]) for t in tokens)


def qr_text(data: str, light: str, dark: str) -> Text:
    """QR code drawn with half blocks: two modules per character cell, quiet zone included."""
    rows = [list(r) for r in segno.make(data, error="m").matrix_iter(scale=1, border=2)]
    if len(rows) % 2:
        rows.append([0] * len(rows[0]))
    lines = []
    for top, bottom in zip(rows[::2], rows[1::2]):
        # foreground = light module, background = dark module, so the code reads dark-on-light
        lines.append("".join(" ▄▀█"[(not t) * 2 + (not b)] for t, b in zip(top, bottom)))
    return Text("\n".join(lines), style=f"{light} on {dark}", no_wrap=True)


class Splash(Screen):
    """Take-off screen: the plane flies in while the preflight checklist runs."""

    DEFAULT_CSS = f"""
    Splash {{ align: center middle; background: $background; }}
    #splash {{ width: {WIDTH + 4}; height: auto; }}
    #plane {{ width: {WIDTH}; height: {len(PLANE)}; color: $primary; margin-left: 2; }}
    #logo {{ width: 100%; margin-top: 1; text-align: center; color: $accent; text-style: bold; }}
    #tag {{ width: 100%; text-align: center; color: $secondary; }}
    #checks {{ width: 100%; height: auto; margin-top: 1; padding: 0 14; color: $foreground; }}
    #hint {{ width: 100%; height: 1; margin-top: 1; text-align: center; color: $secondary; }}
    """

    def __init__(self) -> None:
        super().__init__()
        self.frame = 0
        self.lines: list[str] = []
        self.cleared = False

    def compose(self) -> ComposeResult:
        with Vertical(id="splash"):
            yield Static(id="plane")
            yield Static(Text(LOGO), id="logo")
            yield Static(Text(TAGLINE), id="tag")
            yield Static(id="checks")
            yield Static(id="hint")

    def on_mount(self) -> None:
        self.flight = self.set_interval(1 / 60, self.fly)
        self.render_checks()  # boot may have run ahead of the first paint

    def render_checks(self) -> None:
        if not self.is_mounted:
            return
        self.query_one("#checks", Static).update(Text("\n".join(self.lines)))
        if self.cleared:
            self.query_one("#hint", Static).update(Text("─ cleared for boarding · any key ─"))

    def fly(self) -> None:
        """The nose appears at the left edge and the plane taxis in."""
        self.frame = min(self.frame + 2, WIDTH)
        self.query_one("#plane", Static).update(Text("\n".join(l[WIDTH - self.frame:] for l in PLANE)))
        if self.frame == WIDTH:
            self.flight.stop()

    def check(self, label: str, value: str) -> None:
        self.lines.append(f"{label} {'.' * max(2, 24 - len(label))} {value}")
        self.render_checks()

    def ready(self) -> None:
        self.cleared = True
        self.render_checks()
        self.set_timer(1.6, self.board)

    def board(self) -> None:
        if self.app.screen is self:
            self.app.pop_screen()

    def on_key(self, event: events.Key) -> None:
        event.stop()
        self.board()


class BoardingPass(ModalScreen):
    BINDINGS = [Binding("escape,q,enter,f2", "dismiss", "CLOSE")]
    DEFAULT_CSS = """
    BoardingPass { align: center middle; background: $background 70%; }
    #pass { width: auto; height: auto; padding: 0 2; border: heavy $primary; background: $background; }
    #pass > Static { width: auto; content-align: center middle; }
    #pass .caption { color: $accent; text-style: bold; width: 100%; text-align: center; }
    #pass .hint { color: $secondary; width: 100%; text-align: center; }
    """

    def __init__(self, url: str, gate: str, address: str) -> None:
        super().__init__()
        self.url, self.gate, self.address = url, gate, address

    def compose(self) -> ComposeResult:
        theme = self.app.current_theme
        with Vertical(id="pass"):
            yield Static(f"✈ BOARDING PASS ─ GATE {self.gate}", classes="caption")
            yield Static(qr_text(self.url, theme.foreground or "white", theme.background or "black"))
            yield Static("scan with your phone camera", classes="hint")
            yield Static(self.address, classes="hint")
            yield Static("whoever scans this joins · ESC", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#pass").border_title = "AIRCARGO"


class Tower(VerticalScroll):
    """The tower log. Built from one Static per line (not RichLog) so the text can be
    selected with the mouse and copied."""

    MAX_LINES = 500
    DEFAULT_CSS = "Tower > Static { width: 100%; height: auto; }"

    def write(self, text: Text) -> None:
        follow = self.scroll_y >= self.max_scroll_y - 1  # don't yank the view if the user scrolled up
        line = Static(text)
        line.plain = text.plain  # type: ignore[attr-defined]
        self.mount(line)
        for old in list(self.children)[: max(0, len(self.children) - self.MAX_LINES)]:
            old.remove()
        if follow:
            self.call_after_refresh(self.scroll_end, animate=False)

    @property
    def lines(self) -> list[str]:
        return [getattr(c, "plain", "") for c in self.children]


class CargoTree(DirectoryTree):
    ICON_NODE = "▸ "
    ICON_NODE_EXPANDED = "▾ "

    def __init__(self, path: Path, picked: set[Path]) -> None:
        super().__init__(path)
        self.picked = picked

    def filter_paths(self, paths):
        return [p for p in paths if not p.name.startswith(".")]

    def render_label(self, node, base_style, style):
        picked = node.data is not None and node.data.path in self.picked
        self.ICON_FILE = "■ " if picked else "□ "
        return super().render_label(node, base_style, style)


class CargoPicker(ModalScreen[list[Path]]):
    """📎: browse and tick files, then ship them. Works where drag & drop can't (Termux, SSH)."""

    BINDINGS = [Binding("escape", "dismiss([])", "CANCEL"), Binding("ctrl+s", "ship", "SHIP")]
    DEFAULT_CSS = """
    CargoPicker { align: center middle; background: $background 70%; }
    #picker { width: 80%; max-width: 100; height: 80%; border: heavy $primary; background: $background; padding: 0 1; }
    #manifest { height: 1; color: $accent; text-style: bold; margin-bottom: 1; }
    CargoTree { height: 1fr; background: $background; }
    #picker-buttons { height: 3; align-horizontal: right; }
    #picker-buttons Button { margin-left: 1; }
    """

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root
        self.picked: set[Path] = set()

    def compose(self) -> ComposeResult:
        with Vertical(id="picker"):
            yield Static(id="manifest")
            yield CargoTree(self.root, self.picked)
            with Horizontal(id="picker-buttons"):
                yield Button("CANCEL", id="cancel")
                yield Button("SHIP ▸", id="ship", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#picker").border_title = f"SELECT CARGO ─ {self.root}"
        self.update_manifest()
        self.query_one(CargoTree).focus()

    def update_manifest(self) -> None:
        total = sum(p.stat().st_size for p in self.picked if p.exists())
        text = (f"MANIFEST: {len(self.picked)} item(s), {human(total)} ─ ctrl+s or SHIP ▸ to depart"
                if self.picked else "click / ENTER a file to tick it ─ ▸ folders open")
        self.query_one("#manifest", Static).update(Text(text))

    def on_directory_tree_file_selected(self, event: DirectoryTree.FileSelected) -> None:
        self.picked.symmetric_difference_update({event.path})
        event.node.refresh()  # the tree caches rendered lines; repaint this one for □ → ■
        self.update_manifest()

    def action_ship(self) -> None:
        self.dismiss(sorted(self.picked))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "ship":
            self.action_ship()
        else:
            self.dismiss([])


@dataclass
class Row:
    table: DataTable
    flight: str
    name: str
    size: int
    pct: int = -1
    gen: int = 0
    path: Path | None = None
    start: float | None = None  # monotonic, set when bytes start moving
    done: int = 0
    landed: bool = False


class AirCargoApp(App):
    TITLE = "AIRCARGO"
    CSS_PATH = "aircargo.tcss"
    BINDINGS = [
        Binding("f1", "help", "MANUAL"),
        Binding("f2", "boarding_pass", "QR PASS"),
        Binding("f4", "phosphor", "PHOSPHOR"),
        Binding("f5", "hangar", "HANGAR"),
        Binding("f10", "quit", "LAND"),
        Binding("ctrl+q", "quit", "LAND", show=False, priority=True),
    ]

    def __init__(self, name: str, secret: str, downloads: Path, *, relay: str | None = None,
                 peers: list[tuple[str, int]] | None = None, port: int = LAN_PORT, splash: bool = True,
                 theme: str = "amber") -> None:
        super().__init__()
        self.callsign, self._secret, self.downloads = name, secret, downloads
        self.relay, self.peers, self.port = relay, peers or [], port
        self.mode = "RELAY" if relay else "LAN"
        self.splash: Splash | None = Splash() if splash else None
        self.wanted_theme = f"phosphor-{theme}" if theme in PHOSPHORS else theme
        self._pass_key = ""  # base64url room key for the phone page's URL fragment
        self.lan_address = ""
        self.session: Session | None = None
        self.gate = "----"
        self.carrier = False
        self.flights = 0
        self.rows: dict[str, Row] = {}

    # ── layout ────────────────────────────────────────────────────────────
    def compose(self) -> ComposeResult:
        with Horizontal(id="masthead"):
            yield Static(id="title")
            yield Static(id="clock")
        yield DataTable(id="arrivals", cursor_type="row", zebra_stripes=True)
        yield DataTable(id="departures", cursor_type="none", zebra_stripes=True)
        yield Tower(id="tower")
        with Horizontal(id="tx"):
            yield Button("📎", id="attach", tooltip="pick files to ship")
            yield Input(id="cmd", placeholder="talk to the tower, drop files here, or /help")
            yield Button(">", id="send", tooltip="send")
        yield Footer()

    def on_mount(self) -> None:
        for theme in THEMES:
            self.register_theme(theme)
        self.theme = self.wanted_theme if self.wanted_theme in self.available_themes else THEMES[0].name
        self._remember_theme = True  # from here on, theme changes are the user's choice
        self.arrivals = self.query_one("#arrivals", DataTable)
        self.departures = self.query_one("#departures", DataTable)
        self.tower = self.query_one("#tower", Tower)
        self.arrivals.border_title = "ARRIVALS"
        self.departures.border_title = "DEPARTURES"
        self.tower.border_title = "TOWER"
        for table, who in ((self.arrivals, "FROM"), (self.departures, "TO")):
            table.add_column("FLIGHT", key="flt")
            table.add_column(who, key="who")
            table.add_column("CARGO", key="cargo")
            table.add_column("SIZE", key="size")
            table.add_column("TIME", key="time")
            table.add_column("FLT TIME", key="dur")
            table.add_column("STATUS", key="status")
        self.refresh_masthead()
        self.set_interval(1, self.refresh_masthead)
        self.query_one("#cmd", Input).focus()
        if self.splash:
            self.push_screen(self.splash)
        self.run_worker(self.boot(), name="boot")

    def refresh_masthead(self) -> None:
        stations = len(self.session.stations) if self.session else 0
        state = "RUNWAY OPEN" if self.carrier else ("HOLDING" if self.mode == "LAN" else "NO CONTACT")
        self.query_one("#title", Static).update(
            f" ✈ AIRCARGO ─ {self.mode} ─ GATE {self.gate} ─ {self.callsign} ─ {stations} IN AIRSPACE ─ {state}"
        )
        self.query_one("#clock", Static).update(time.strftime("%H:%M:%S "))
        for fid, row in self.rows.items():
            if row.start is not None and not row.landed:
                self.tick(fid, row)

    def say(self, line: str, style: str = "") -> None:
        self.tower.write(Text(f"{time.strftime('%H:%M')} {line}", style=style))

    def preflight(self, label: str, value: str) -> None:
        if self.splash:
            self.splash.check(label, value)

    async def boot(self) -> None:
        self.preflight("PREFLIGHT CHECK", "OK")
        self.preflight("CALLSIGN", self.callsign)
        key, room = await asyncio.to_thread(derive, self._secret)
        self._secret = ""
        self._pass_key = base64.urlsafe_b64encode(key).rstrip(b"=").decode()
        self.gate = room[:4].upper()
        self.preflight("CARGO HOLD SEALED", "OK")
        self.preflight("GATE ASSIGNED", self.gate)
        self.preflight("AIRSPACE", "LOCAL NETWORK" if self.mode == "LAN" else "VIA RELAY")
        self.say(f"AIRCARGO v{__version__} ─ {self.callsign} AT GATE {self.gate} ─ CARGO HOLD SEALED", "dim")
        if self.theme != self.wanted_theme:
            self.say(f"UNKNOWN THEME {self.wanted_theme.removeprefix('phosphor-')!r} ─ ctrl+p → theme lists them", "dim")
        if self.relay:
            self.say(f"CONTACTING TOWER AT {self.relay}", "dim")
        else:
            self.say("LOCAL AIRSPACE ─ no tower needed, every aircraft talks directly", "dim")
        self.session = Session(self.callsign, key, room, self.downloads, self.on_net,
                               relay=self.relay, peers=self.peers, port=self.port)
        self.share_palette()
        self.run_worker(self.session.run(), name="net")
        if self.splash:
            self.splash.ready()

    # ── board helpers ─────────────────────────────────────────────────────
    def add_flight(self, fid: str, table: DataTable, who: str, name: str, size: int, status: str) -> None:
        self.flights += 1
        flight = f"AC{self.flights:03d}"
        table.add_row(flight, Text(who.upper()), Text(name), human(size), "--:--:--", "", status, key=fid)
        self.rows[fid] = Row(table, flight, name, size)
        if table is self.arrivals:
            table.move_cursor(row=table.row_count - 1)

    def set_status(self, fid: str, status: str, flap: bool = True) -> None:
        row = self.rows.get(fid)
        if row is None:
            return
        row.gen += 1
        gen = row.gen
        if not flap:
            row.table.update_cell(fid, "status", status, update_width=True)
            return

        def step(n: int) -> None:
            if row.gen != gen:
                return
            if n == 0:
                row.table.update_cell(fid, "status", status, update_width=True)
                return
            noise = "".join(random.choice(FLAP_GLYPHS) if c != " " else " " for c in status)
            row.table.update_cell(fid, "status", noise, update_width=True)
            self.set_timer(0.045, lambda: step(n - 1))

        step(5)

    def progress(self, fid: str, done: int, size: int, label: str) -> None:
        row = self.rows.get(fid)
        if row is None:
            return
        row.done = done
        pct = 100 if size == 0 else int(done * 100 / size)
        if pct != row.pct:
            row.pct = pct
            self.set_status(fid, f"{label} {bar(done, size)}", flap=False)
            self.tick(fid, row)

    def take_off(self, fid: str) -> None:
        if row := self.rows.get(fid):
            row.start = time.monotonic()
            self.tick(fid, row)

    def tick(self, fid: str, row: Row) -> None:
        """Live flight time, and an ETA in the TIME column once there's enough to go on."""
        elapsed = time.monotonic() - (row.start or time.monotonic())
        row.table.update_cell(fid, "dur", duration(elapsed), update_width=True)
        if 0 < row.done < row.size and elapsed >= 0.5:
            eta = elapsed * (row.size - row.done) / row.done
            row.table.update_cell(fid, "time", f"ETA {duration(eta)}", update_width=True)

    def land(self, fid: str, status: str, ok: bool) -> None:
        """Stamp the clock time and final flight time; report speed in the tower."""
        row = self.rows.get(fid)
        if row is None:
            return
        row.landed = True
        elapsed = time.monotonic() - row.start if row.start is not None else 0.0
        clock = time.strftime("%H:%M:%S")
        row.table.update_cell(fid, "time", clock if ok else "--:--:--", update_width=True)
        row.table.update_cell(fid, "dur", duration(elapsed) if row.start is not None else "", update_width=True)
        self.set_status(fid, status)
        if ok:
            speed = f" ({human(int(row.size / elapsed))}/s)" if elapsed >= 0.2 and row.size else ""
            self.say(f"{row.flight} {status} {clock} ─ {row.name} {human(row.size)} in {duration(elapsed)}{speed}")

    # ── network events ────────────────────────────────────────────────────
    def on_net(self, event: str, **kw) -> None:
        if not self.is_running or not self.rows_ready:
            return  # landing (shutting down) or not yet built: nothing to draw on
        handler = getattr(self, f"net_{event}", None)
        if handler:
            handler(**kw)

    @property
    def rows_ready(self) -> bool:
        return bool(self.query("#title"))

    def net_carrier(self, up: bool, mode: str) -> None:
        self.carrier = up
        if up:
            self.say("TOWER CONTACT ─ RUNWAY OPEN", "bold")
        elif mode == "LAN":
            self.say("HOLDING ─ no other aircraft in range", "dim")
        self.refresh_masthead()

    def net_redial(self, error: str, retry: int) -> None:
        self.say(f"LOST CONTACT ({error}) ─ GO-AROUND IN {retry}s", "bold reverse")

    def net_lan(self, ip: str, port: int, group: str, rx_error: str | None) -> None:
        self.lan_address = f"{ip}:{port}"
        self.say(f"AIRFIELD OPEN AT {ip}:{port} ─ F2 boarding pass for phones", "dim")
        self.say(f"BEACON LIGHTS ON {group} + BROADCAST", "dim")
        if rx_error:
            self.say(f"CAN'T SEE OTHER BEACONS ({rx_error}) ─ they can still find you; or use --peer", "bold")
        for host, port in self.peers:
            self.say(f"CONTACTING {host}:{port}", "dim")

    def net_station_joined(self, name: str) -> None:
        self.say(f"✈ {name.upper()} ENTERED AIRSPACE")
        self.refresh_masthead()

    def net_station_left(self, name: str) -> None:
        self.say(f"{name.upper()} LEFT AIRSPACE", "dim")
        self.refresh_masthead()

    def net_chat(self, name: str, text: str) -> None:
        self.say(f"[{name.lower()}] {text}")

    def net_in_new(self, fid: str, sender: str, name: str, size: int) -> None:
        self.add_flight(fid, self.arrivals, sender, name, size, "INBOUND")
        self.set_status(fid, "INBOUND")
        self.take_off(fid)

    def net_in_progress(self, fid: str, done: int, size: int) -> None:
        self.progress(fid, done, size, "LANDING")

    def net_in_done(self, fid: str, path: str) -> None:
        if row := self.rows.get(fid):
            row.path = Path(path)
        self.land(fid, "ARRIVED", ok=True)

    def net_in_failed(self, fid: str, reason: str) -> None:
        self.land(fid, reason, ok=False)

    def net_out_new(self, fid: str, name: str, size: int) -> None:
        self.add_flight(fid, self.departures, "ALL", name, size, "CHECK-IN")

    def net_out_boarding(self, fid: str) -> None:
        self.set_status(fid, "BOARDING")

    def net_out_takeoff(self, fid: str) -> None:
        self.take_off(fid)

    def net_out_progress(self, fid: str, done: int, size: int) -> None:
        self.progress(fid, done, size, "IN FLIGHT")

    def net_out_done(self, fid: str) -> None:
        self.land(fid, "DEPARTED", ok=True)

    def net_out_failed(self, fid: str, reason: str, error: str = "") -> None:
        self.land(fid, reason, ok=False)
        if error:
            self.say(f"FLIGHT CANCELLED: {error}", "bold")

    # ── input ─────────────────────────────────────────────────────────────
    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "send":
            self.submit()
        elif event.button.id == "attach":
            self.action_attach()
        self.query_one("#cmd", Input).focus()

    def action_attach(self) -> None:
        def shipped(files: list[Path] | None) -> None:
            if files:
                self.ship(files)

        self.push_screen(CargoPicker(Path.home()), shipped)

    def on_text_selected(self, event: events.TextSelected) -> None:
        """Copy on select, like a terminal: drag across tower lines and it's on the clipboard."""
        text = self.screen.get_selected_text()
        if text and text.strip():
            self.copy_to_clipboard(text)
            self.notify(f"copied {len(text)} characters", title="CLIPBOARD", timeout=1.5)

    def copy_to_clipboard(self, text: str) -> None:
        # Textual uses the terminal's OSC 52 escape, which macOS Terminal.app ignores — so also
        # hand it to the OS clipboard tool when there is one.
        super().copy_to_clipboard(text)
        for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["termux-clipboard-set"]):
            if shutil.which(cmd[0]):
                try:
                    subprocess.run(cmd, input=text.encode(), timeout=2, check=False)  # noqa: S603
                except (OSError, subprocess.SubprocessError):
                    continue
                break

    def submit(self) -> None:
        box = self.query_one("#cmd", Input)
        text = box.value.strip()
        box.value = ""
        if not text:
            return
        if self.handle_drop(text):
            return
        if text.startswith("/"):
            cmd, _, arg = text[1:].partition(" ")
            self.command(cmd.lower(), arg.strip())
        else:
            self.transmit(text)

    async def on_event(self, event: events.Event) -> None:
        # Terminals deliver a file drop as a paste. Catch it before Textual forwards it to
        # the focused widget (Input would keep only the first line; the board would drop it).
        if isinstance(event, events.Paste) and not event.is_forwarded and self.handle_drop(event.text):
            return
        await super().on_event(event)

    def handle_drop(self, text: str) -> bool:
        """Ship dropped/pasted paths. Returns False if the text isn't paths at all."""
        tokens = drop_tokens(text)
        if not looks_like_paths(tokens):
            return False
        found: list[str] = []
        for tok in tokens:
            try:
                os.stat(os.path.expanduser(tok))
                found.append(tok)
            except PermissionError:
                self.say(f"?ACCESS DENIED {tok}", "bold")
                if sys.platform == "darwin":
                    self.say("  grant your terminal access: System Settings › Privacy & Security › Files and Folders", "dim")
            except OSError:
                self.say(f"?FILE NOT FOUND {tok}", "bold")
        if found:
            if files := expand(found):
                self.ship(files)
            else:
                self.say("?NOTHING TO SHIP ─ folder is empty", "bold")
        return True

    def command(self, cmd: str, arg: str) -> None:
        if cmd in ("help", "h", "?"):
            self.action_help()
        elif cmd in ("send", "s"):
            try:
                files = expand(shlex.split(arg))
            except ValueError as e:
                self.say(f"?SYNTAX ERROR  {e}", "bold")
                return
            if files:
                self.ship(files)
            else:
                self.say("?FILE NOT FOUND", "bold")
        elif cmd == "qr":
            self.action_boarding_pass()
        elif cmd == "who":
            names = sorted(st.name.upper() for st in self.session.stations.values()) if self.session else []
            self.say("IN AIRSPACE: " + (", ".join(names) if names else "clear skies ─ nobody else around"))
        elif cmd == "hangar":
            self.action_hangar()
        elif cmd in ("quit", "q", "bye"):
            self.run_worker(self.action_quit())
        else:
            self.say(f"?UNKNOWN COMMAND /{cmd}  ─ try /help", "bold")

    def transmit(self, text: str) -> None:
        if not (self.session and self.session.connected):
            self.say("NO CONTACT ─ message not sent", "bold")
            return
        self.say(f"[{self.callsign.lower()}] {text}", "bold")
        self.run_worker(self.session.chat(text))

    def ship(self, files: list[Path]) -> None:
        if not (self.session and self.session.connected):
            self.say("NO CONTACT ─ cargo stays in the hangar", "bold")
            return
        total = sum(f.stat().st_size for f in files)
        self.say(f"MANIFEST: {len(files)} item(s), {human(total)} ─ cleared for departure")
        self.run_worker(self.session.send_files(files), group="departures")

    # ── actions ───────────────────────────────────────────────────────────
    def action_help(self) -> None:
        for line in HELP:
            self.tower.write(Text(line, style="dim"))

    def action_boarding_pass(self) -> None:
        if isinstance(self.screen, BoardingPass):
            return
        if self.mode != "LAN":
            self.say("?QR BOARDING IS LAN-ONLY ─ start without --relay", "bold")
        elif not self.lan_address:
            self.say("?STILL WARMING UP ─ try again in a second", "bold")
        else:
            url = f"http://{self.lan_address}/#k={self._pass_key}&g={self.gate}&p={self.theme.removeprefix('phosphor-')}"
            self.push_screen(BoardingPass(url, self.gate, f"http://{self.lan_address}"))

    def watch_theme(self, theme: str) -> None:
        # F4, the command palette (ctrl+p → tokyo-night …), whatever changed it: remember it for next time
        if getattr(self, "_remember_theme", False):
            config.save(theme=theme.removeprefix("phosphor-"))
        self.share_palette()

    def share_palette(self) -> None:
        """Hand the current colours to the phone page (served at /palette.json)."""
        if not self.session:
            return
        v = self.get_css_variables()
        keys = {"fg": "primary", "dim": "secondary", "acc": "accent", "bg": "background",
                "panel": "panel", "err": "error", "text": "foreground"}
        self.session.palette = {k: Color.parse(v[c]).hex6 for k, c in keys.items() if c in v}
        self.session.palette["name"] = self.theme.removeprefix("phosphor-")
        self.session.palette["dark"] = self.current_theme.dark

    def action_phosphor(self) -> None:
        names = [t.name for t in THEMES]
        self.theme = names[(names.index(self.theme) + 1) % len(names)] if self.theme in names else names[0]
        self.say(f"PHOSPHOR {self.theme.split('-')[1].upper()} ─ ctrl+p → theme for more", "dim")

    def action_hangar(self) -> None:
        self.downloads.mkdir(parents=True, exist_ok=True)
        open_path(self.downloads)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        row = self.rows.get(str(event.row_key.value))
        if row and row.path and row.path.exists():
            open_path(row.path)

    async def action_quit(self) -> None:
        if self.session:
            await self.session.bye()
        self.exit()
