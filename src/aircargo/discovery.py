"""LAN discovery: encrypted UDP beacons over multicast + broadcast.

Beacons are sealed with the room key, so stations with a different secret can't
read them — they can't even tell an aircargo room exists. Receiving may be
impossible on some devices (Android/Termux drops multicast), which is fine:
discovery only has to work in one direction, because whoever hears a beacon dials.
"""

from __future__ import annotations

import asyncio
import socket
import struct
from typing import Callable

from aircargo.crypto import Sealer

DISCOVERY_PORT = 47474

OnBeacon = Callable[[dict, str], None]


def group_for(room: str) -> str:
    """Per-room multicast group in the organization-local scope 239.255.0.0/16."""
    b = bytes.fromhex(room[:4])
    return f"239.255.{b[0]}.{b[1]}"


def local_ip() -> str:
    """Best-guess LAN address (a UDP connect sends no packets)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


class Discovery(asyncio.DatagramProtocol):
    def __init__(self, sealer: Sealer, room: str, on_beacon: OnBeacon, port: int = DISCOVERY_PORT) -> None:
        self.sealer, self.on_beacon, self.port = sealer, on_beacon, port
        self.group = group_for(room)
        self.tx: socket.socket | None = None
        self.rx: asyncio.DatagramTransport | None = None

    async def start(self) -> str | None:
        """Open sockets. Returns None if receiving works, else the reason it doesn't."""
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)  # never leave the LAN
        tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)  # find instances on this host
        tx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        tx.setblocking(False)
        self.tx = tx

        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):  # several instances on one machine
                rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            rx.bind(("", self.port))
            multicast_error = None
            try:
                mreq = struct.pack("4s4s", socket.inet_aton(self.group), socket.inet_aton("0.0.0.0"))
                rx.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            except OSError as e:  # no multicast route: broadcast beacons still arrive
                multicast_error = e
            rx.setblocking(False)
            self.rx, _ = await asyncio.get_running_loop().create_datagram_endpoint(lambda: self, sock=rx)
            return f"multicast off ({multicast_error.strerror})" if multicast_error else None
        except OSError as e:
            rx.close()
            return e.strerror or str(e)

    def send(self, payload: bytes) -> None:
        if self.tx is None:
            return
        for dest in ((self.group, self.port), ("255.255.255.255", self.port)):
            try:
                self.tx.sendto(payload, dest)
            except OSError:
                pass  # no route / broadcast refused: the other path may still work

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        try:
            hdr, _ = self.sealer.open(data)
        except Exception:  # noqa: BLE001 — other rooms, other apps, noise
            return
        if hdr.get("t") == "beacon":
            self.on_beacon(hdr, addr[0])

    def close(self) -> None:
        if self.rx:
            self.rx.close()
        if self.tx:
            self.tx.close()
