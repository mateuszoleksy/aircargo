"""Dumb WebSocket relay: forwards opaque encrypted frames between peers in a room.

The relay never sees keys, names, chat or file contents — only room ids and ciphertext.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import defaultdict

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

log = logging.getLogger("aircargo.relay")
ROOM_RE = re.compile(r"^[0-9a-f]{32}$")
MAX_FRAME = 1 << 20

rooms: dict[str, set[ServerConnection]] = defaultdict(set)


async def handler(ws: ServerConnection) -> None:
    try:
        join = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        room = join["room"]
        if not isinstance(room, str) or not ROOM_RE.match(room):
            raise ValueError("bad room")
    except Exception:
        await ws.close(1008, "expected join")
        return

    peers = rooms[room]
    peers.add(ws)
    log.info("join  room=%s… peers=%d", room[:6], len(peers))
    try:
        async for frame in ws:
            if not isinstance(frame, bytes):
                continue
            others = [p for p in peers if p is not ws]
            # Await each send so a slow receiver applies backpressure to the sender
            # instead of growing the relay's memory without bound.
            await asyncio.gather(*(p.send(frame) for p in others), return_exceptions=True)
    except ConnectionClosed:
        pass
    finally:
        peers.discard(ws)
        if not peers:
            rooms.pop(room, None)
        log.info("leave room=%s… peers=%d", room[:6], len(peers))


async def run_relay(host: str, port: int) -> None:
    async with serve(handler, host, port, max_size=MAX_FRAME) as server:
        log.info("relay listening on ws://%s:%d", host, port)
        await server.serve_forever()
