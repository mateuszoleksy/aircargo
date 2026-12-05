"""Network session: presence, chat and file transfer.

Two transports share one protocol:
  * RELAY — a single link to `aircargo relay`, which fans frames out to the room
  * LAN   — every station is its own server; peers find each other with encrypted
            UDP beacons and form a mesh of direct WebSocket links

A "link" is one WebSocket. Every frame is sealed once and sent down every link.

In LAN mode a station also serves a small web page on the same port (see /qr in the
TUI). Browsers can't run servers or hear beacons, so a phone joins as a *guest* of the
station whose QR code it scanned, and that station forwards sealed frames between its
guests and the mesh (never mesh -> mesh, so nothing loops).

UI-agnostic — every state change is reported through `emit(event, **fields)`.
Events: lan, redial, carrier, station_joined, station_left, chat,
        in_new, in_progress, in_done, in_failed,
        out_new, out_boarding, out_takeoff, out_progress, out_done, out_failed
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any, Callable, Coroutine

from cryptography.exceptions import InvalidTag
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from aircargo.crypto import Sealer
from aircargo.discovery import Discovery, local_ip

CHUNK = 64 * 1024
MAX_FRAME = 1 << 20
HEARTBEAT = 15
STALE = 45
BEACON_EVERY = 2
DIAL_BACKOFF = 10
HANDSHAKE_TIMEOUT = 5
LAN_PORT = 47475
SID_RE = re.compile(r"^[0-9a-f]{8}$")
CHALLENGE_RE = re.compile(r"^[0-9a-f]{32}$")

WEB = files("aircargo") / "web"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/noble.js": ("noble.js", "text/javascript; charset=utf-8"),
}
CSP = ("default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; "
       "connect-src 'self' ws:; img-src data: blob:; base-uri 'none'; form-action 'none'")

Emit = Callable[..., None]


def _safe(name: str, fallback: str) -> str:
    name = re.sub(r"[^\w.\- ()]", "_", Path(name).name).strip(" .")
    return name[:120] or fallback


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(1 << 20):
            h.update(block)
    return h.hexdigest()


def _unique(directory: Path, name: str) -> Path:
    p = directory / name
    stem, suffix, n = p.stem, p.suffix, 1
    while p.exists() or p.with_name(p.name + ".part").exists():
        p = directory / f"{stem} ({n}){suffix}"
        n += 1
    return p


def _cancelling() -> bool:
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


@dataclass(eq=False)
class Link:
    ws: Any
    label: str
    dialer: str | None = None  # sid of whoever opened it (LAN), for duplicate resolution
    peer_sid: str | None = None  # LAN: the station at the other end; RELAY: None (many behind it)
    guest: bool = False  # a browser that joined through our web page; we forward for it
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    live: bool = True


@dataclass
class Station:
    name: str
    seen: float
    link: Link


class Incoming:
    def __init__(self, sid: str, path: Path, size: int, sha256: str) -> None:
        self.sid, self.path, self.size, self.sha256 = sid, path, size, sha256
        self.part = path.with_name(path.name + ".part")
        self.fh = self.part.open("wb")
        self.hash = hashlib.sha256()
        self.next = 0
        self.received = 0

    def abort(self) -> None:
        self.fh.close()
        self.part.unlink(missing_ok=True)


class Session:
    def __init__(self, name: str, key: bytes, room: str, downloads: Path, emit: Emit, *,
                 relay: str | None = None, peers: list[tuple[str, int]] | None = None,
                 port: int = LAN_PORT) -> None:
        self.name, self.room, self.downloads, self.emit = name, room, downloads, emit
        self.relay, self.peers, self.port = relay, peers or [], port
        self.mode = "RELAY" if relay else "LAN"
        self.sealer = Sealer(key)
        self.sid = secrets.token_hex(4)
        self.links: set[Link] = set()
        self.stations: dict[str, Station] = {}
        self.incoming: dict[str, Incoming] = {}
        self._dialing: set[str] = set()
        self._retry_at: dict[str, float] = {}
        self._peer_sid: dict[str, str] = {}  # manual --peer address -> sid it turned out to be
        self._tasks: set[asyncio.Task] = set()
        self.palette: dict[str, str] = {}  # the station's screen colours, for the phone page

    @property
    def connected(self) -> bool:
        return bool(self.links)

    def _spawn(self, coro: Coroutine) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ── lifecycle ─────────────────────────────────────────────────────────
    async def run(self) -> None:
        heartbeat = asyncio.create_task(self._heartbeat())
        try:
            await (self._run_relay() if self.relay else self._run_lan())
        finally:
            heartbeat.cancel()
            for task in list(self._tasks):
                task.cancel()

    async def bye(self) -> None:
        if self.links:
            try:
                await asyncio.wait_for(self._send({"t": "bye"}), 1)
            except Exception:  # noqa: BLE001
                pass

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT)
            if self.links:
                try:
                    await self._send({"t": "hello"})
                except Exception:  # noqa: BLE001
                    pass
            now = time.monotonic()
            for sid, st in list(self.stations.items()):
                if now - st.seen > STALE:
                    self._station_gone(sid)

    # ── links ─────────────────────────────────────────────────────────────
    def _link_up(self, link: Link) -> None:
        first = not self.links
        self.links.add(link)
        if first:
            self.emit("carrier", up=True, mode=self.mode)

    def _link_down(self, link: Link) -> None:
        if not link.live or link not in self.links:
            link.live = False
            return  # retired as a duplicate, or never adopted
        link.live = False
        self.links.discard(link)
        for sid, st in list(self.stations.items()):
            if st.link is link:
                self._station_gone(sid)
                self._spawn(self._bye_for(sid, st.name, link))
        if not self.links:
            self.emit("carrier", up=False, mode=self.mode)

    def _station_gone(self, sid: str) -> None:
        st = self.stations.pop(sid, None)
        if st is None:
            return
        for fid, inc in list(self.incoming.items()):
            if inc.sid == sid:
                del self.incoming[fid]
                inc.abort()
                self.emit("in_failed", fid=fid, reason="LOST")
        self.emit("station_left", name=st.name)

    async def _bye_for(self, sid: str, name: str, via: Link) -> None:
        """Stations we forward for can't say goodbye themselves once their link is gone."""
        targets = [l for l in self.links if via.guest or l.guest]
        if targets:
            frame = self.sealer.seal({"t": "bye", "sid": sid, "from": name})
            await asyncio.gather(*(self._send_link(l, frame) for l in targets), return_exceptions=True)

    async def _forward(self, frame: bytes, src: Link) -> None:
        """Guest -> everyone else; mesh/relay -> guests. Never mesh -> mesh, so no loops."""
        targets = [l for l in self.links if l is not src and (src.guest or l.guest)]
        if targets:
            await asyncio.gather(*(self._send_link(l, frame) for l in targets), return_exceptions=True)

    async def _read(self, link: Link) -> None:
        try:
            async for frame in link.ws:
                if isinstance(frame, bytes):
                    await self._handle(frame, link)
        except ConnectionClosed:
            pass

    async def _send(self, header: dict, data: bytes = b"") -> None:
        links = list(self.links)
        if not links:
            raise ConnectionError("no contact")
        frame = self.sealer.seal({**header, "sid": self.sid, "from": self.name}, data)
        results = await asyncio.gather(*(self._send_link(l, frame) for l in links), return_exceptions=True)
        if all(isinstance(r, BaseException) for r in results):
            raise ConnectionError("no contact")

    @staticmethod
    async def _send_link(link: Link, frame: bytes) -> None:
        async with link.lock:
            await link.ws.send(frame)

    # ── relay transport ───────────────────────────────────────────────────
    async def _run_relay(self) -> None:
        backoff = 1
        while True:
            try:
                async with connect(self.relay, max_size=MAX_FRAME, open_timeout=10) as ws:
                    await ws.send(json.dumps({"room": self.room}))
                    link = Link(ws, "relay")
                    self._link_up(link)
                    backoff = 1
                    try:
                        await self._send({"t": "hello"})
                        await self._read(link)
                    finally:
                        self._link_down(link)
                error = "relay closed"
            except Exception as e:  # noqa: BLE001 — any failure means "redial"
                if _cancelling():
                    raise asyncio.CancelledError from e  # don't let a close error swallow shutdown
                error = str(e) or type(e).__name__
            self.emit("redial", error=error, retry=backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)

    # ── LAN transport ─────────────────────────────────────────────────────
    async def _run_lan(self) -> None:
        try:
            server = await serve(self._accept, "0.0.0.0", self.port, max_size=MAX_FRAME,
                                 process_request=self._http)
        except OSError:  # port taken (another instance on this machine): any free port
            server = await serve(self._accept, "0.0.0.0", 0, max_size=MAX_FRAME, process_request=self._http)
        port = next(s.getsockname()[1] for s in server.sockets)
        discovery = Discovery(self.sealer, self.room, self._on_beacon)
        rx_error = await discovery.start()
        self.emit("lan", ip=local_ip(), port=port, group=discovery.group, rx_error=rx_error)
        try:
            while True:
                discovery.send(self.sealer.seal({"t": "beacon", "sid": self.sid, "from": self.name, "port": port}))
                for host, peer_port in self.peers:
                    key = f"{host}:{peer_port}"
                    sid = self._peer_sid.get(key)
                    if not (sid and self._linked(sid)):
                        self._maybe_dial(key, host, peer_port)
                await asyncio.sleep(BEACON_EVERY)
        finally:
            discovery.close()
            server.close()
            try:
                await asyncio.wait_for(server.wait_closed(), 2)
            except BaseException:  # noqa: BLE001 — shutting down either way
                pass

    def _http(self, connection: Any, request: Request) -> Response | None:
        """Plain HTTP on the WebSocket port: serve the phone page. Upgrades pass through."""
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return None
        path = request.path.split("?", 1)[0]
        if path == "/palette.json":  # colours only: nothing secret
            entry, body = ("", "application/json"), json.dumps(self.palette).encode()
        elif (entry := STATIC.get(path)) is None:
            return connection.respond(404, "no such gate\n")
        else:
            body = (WEB / entry[0]).read_bytes()
        headers = Headers([
            ("Content-Type", entry[1]), ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer"),
            ("X-Content-Type-Options", "nosniff"), ("Content-Security-Policy", CSP),
        ])
        return Response(200, "OK", headers, body)

    def _linked(self, sid: str) -> bool:
        return any(l.peer_sid == sid for l in self.links)

    def _on_beacon(self, hdr: dict, ip: str) -> None:
        sid, port = hdr.get("sid"), hdr.get("port")
        if not isinstance(sid, str) or not SID_RE.match(sid) or sid == self.sid:
            return
        if not isinstance(port, int) or not 0 < port < 65536 or self._linked(sid):
            return
        self._maybe_dial(sid, ip, port)

    def _maybe_dial(self, key: str, host: str, port: int) -> None:
        if key in self._dialing or time.monotonic() < self._retry_at.get(key, 0):
            return
        self._dialing.add(key)
        self._spawn(self._dial(key, host, port))

    async def _dial(self, key: str, host: str, port: int) -> None:
        link: Link | None = None
        try:
            async with connect(f"ws://{host}:{port}", max_size=MAX_FRAME, open_timeout=HANDSHAKE_TIMEOUT) as ws:
                sid, name, _ = await self._handshake(ws)
                self._peer_sid[key] = sid
                link = Link(ws, f"{host}:{port}", dialer=self.sid, peer_sid=sid)
                if self._adopt(link, name):
                    await self._read(link)
        except Exception as e:  # noqa: BLE001
            if _cancelling():
                raise asyncio.CancelledError from e
            if link is None:  # never got through: don't hammer it on every beacon
                self._retry_at[key] = time.monotonic() + DIAL_BACKOFF
        finally:
            self._dialing.discard(key)
            if link is not None:
                self._link_down(link)

    async def _accept(self, ws: Any) -> None:
        try:
            sid, name, guest = await self._handshake(ws)
        except Exception:  # noqa: BLE001 — wrong secret, port scanner, timeout
            await ws.close(1008, "auth")
            return
        link = Link(ws, str(ws.remote_address[0]), dialer=sid, peer_sid=sid, guest=guest)
        if not self._adopt(link, name):
            await ws.close(1000, "duplicate")
            return
        try:
            await self._read(link)
        finally:
            self._link_down(link)

    async def _handshake(self, ws: Any) -> tuple[str, str, bool]:
        """Mutual challenge-response: each side proves it holds the room key.

        Rejecting our own sid stops a stranger from reflecting our answer back at us.
        """
        challenge = secrets.token_hex(16)
        await ws.send(json.dumps({"c": challenge}))
        theirs = json.loads(await asyncio.wait_for(ws.recv(), HANDSHAKE_TIMEOUT)).get("c")
        if not isinstance(theirs, str) or not CHALLENGE_RE.match(theirs):
            raise PermissionError("bad challenge")
        await ws.send(self.sealer.seal({"t": "auth", "c": theirs, "sid": self.sid, "from": self.name}))
        reply = await asyncio.wait_for(ws.recv(), HANDSHAKE_TIMEOUT)
        if not isinstance(reply, bytes):
            raise PermissionError("bad auth")
        hdr, _ = self.sealer.open(reply)  # InvalidTag: different secret
        sid = hdr.get("sid")
        if hdr.get("t") != "auth" or hdr.get("c") != challenge or not isinstance(sid, str) \
                or not SID_RE.match(sid) or sid == self.sid:
            raise PermissionError("bad auth")
        return sid, str(hdr.get("from", "?"))[:32], hdr.get("guest") is True

    def _adopt(self, link: Link, name: str) -> bool:
        """Register a fresh LAN link. When two stations dial each other at once, both
        sides keep the link dialed by the lower sid, so they always agree."""
        sid = link.peer_sid
        assert sid is not None
        existing = next((l for l in self.links if l.peer_sid == sid), None)
        if existing is not None:
            # A phone reconnecting after screen lock replaces its stale link outright.
            if not (link.guest or link.dialer == min(self.sid, sid)):
                return False
            existing.live = False  # retire quietly: the station stays, it just moves link
            self.links.discard(existing)
            self.links.add(link)
            if st := self.stations.get(sid):
                st.link = link
            self._spawn(existing.ws.close())
            return True
        self._link_up(link)
        self.stations[sid] = Station(name, time.monotonic(), link)
        self.emit("station_joined", name=name)
        return True

    # ── inbound ───────────────────────────────────────────────────────────
    async def _handle(self, frame: bytes, link: Link) -> None:
        try:
            hdr, data = self.sealer.open(frame)
        except (InvalidTag, ValueError):
            return  # someone with a different secret, or garbage: just static on the line
        sid, name, t = hdr.get("sid"), str(hdr.get("from", "?"))[:32], hdr.get("t")
        if not isinstance(sid, str) or sid == self.sid:
            return
        if link.guest and sid != link.peer_sid:
            return  # a guest only ever speaks for itself
        await self._forward(frame, link)

        if t == "bye":
            self._station_gone(sid)
            return
        st = self.stations.get(sid)
        if st is None:
            self.stations[sid] = Station(name, time.monotonic(), link)
            self.emit("station_joined", name=name)
            if t == "hello" and not hdr.get("re"):
                await self._send({"t": "hello", "re": True})
        else:
            st.seen = time.monotonic()

        if t == "chat":
            self.emit("chat", name=name, text=str(hdr.get("text", ""))[:2000])
        elif t == "offer":
            self._on_offer(hdr, sid, name)
        elif t == "chunk":
            self._on_chunk(hdr, data)
        elif t == "done":
            self._on_done(hdr)
        elif t == "cancel":
            inc = self.incoming.pop(hdr.get("fid"), None)
            if inc:
                inc.abort()
                self.emit("in_failed", fid=hdr["fid"], reason="CANCELLED")

    def _on_offer(self, hdr: dict, sid: str, sender: str) -> None:
        fid = str(hdr.get("fid"))
        size = int(hdr.get("size", 0))
        directory = self.downloads / _safe(sender, "UNKNOWN")
        directory.mkdir(parents=True, exist_ok=True)
        path = _unique(directory, _safe(str(hdr.get("name", "")), f"cargo-{fid}"))
        self.incoming[fid] = Incoming(sid, path, size, str(hdr.get("sha256", "")))
        self.emit("in_new", fid=fid, sender=sender, name=path.name, size=size)

    def _on_chunk(self, hdr: dict, data: bytes) -> None:
        fid = hdr.get("fid")
        inc = self.incoming.get(fid)
        if inc is None:
            return  # joined mid-flight; ignore
        if hdr.get("i") != inc.next or inc.received + len(data) > inc.size:
            del self.incoming[fid]
            inc.abort()
            self.emit("in_failed", fid=fid, reason="DIVERTED")
            return
        inc.fh.write(data)
        inc.hash.update(data)
        inc.next += 1
        inc.received += len(data)
        self.emit("in_progress", fid=fid, done=inc.received, size=inc.size)

    def _on_done(self, hdr: dict) -> None:
        fid = hdr.get("fid")
        inc = self.incoming.pop(fid, None)
        if inc is None:
            return
        inc.fh.close()
        if inc.received != inc.size or inc.hash.hexdigest() != inc.sha256:
            inc.part.unlink(missing_ok=True)
            self.emit("in_failed", fid=fid, reason="DIVERTED")
            return
        inc.part.rename(inc.path)
        self.emit("in_done", fid=fid, path=str(inc.path))

    # ── outbound ──────────────────────────────────────────────────────────
    async def chat(self, text: str) -> None:
        await self._send({"t": "chat", "text": text})

    async def send_files(self, paths: list[Path]) -> None:
        """Check in every file on the board, then fly them one after another."""
        jobs = [(secrets.token_hex(6), p) for p in paths]
        for fid, p in jobs:
            self.emit("out_new", fid=fid, name=p.name, size=p.stat().st_size)
        for fid, p in jobs:
            try:
                await self._send_one(fid, p)
            except Exception as e:  # noqa: BLE001
                self.emit("out_failed", fid=fid, reason="CANCELLED", error=str(e))
                try:
                    await self._send({"t": "cancel", "fid": fid})
                except Exception:  # noqa: BLE001
                    pass

    async def _send_one(self, fid: str, path: Path) -> None:
        self.emit("out_boarding", fid=fid)
        size = path.stat().st_size
        digest = await asyncio.to_thread(_sha256_file, path)
        chunks = -(-size // CHUNK)
        await self._send({"t": "offer", "fid": fid, "name": path.name, "size": size,
                          "sha256": digest, "chunks": chunks})
        self.emit("out_takeoff", fid=fid)  # hashing done: the flight clock starts now
        sent = 0
        with path.open("rb") as f:
            i = 0
            while block := f.read(CHUNK):
                await self._send({"t": "chunk", "fid": fid, "i": i}, block)
                i += 1
                sent += len(block)
                self.emit("out_progress", fid=fid, done=sent, size=size)
        await self._send({"t": "done", "fid": fid})
        self.emit("out_done", fid=fid)
