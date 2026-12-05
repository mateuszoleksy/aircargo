from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import socket
import sys
from pathlib import Path

LAN_PORT = 47475
PHOSPHORS = ["amber", "green", "blue", "white"]


def saved_phosphor() -> str:
    from aircargo import config

    ph = config.load().get("phosphor")
    return ph if ph in PHOSPHORS else "amber"


def peer_addr(text: str) -> tuple[str, int]:
    host, _, port = text.rpartition(":") if ":" in text else (text, "", str(LAN_PORT))
    try:
        return host, int(port)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected HOST or HOST:PORT, got {text!r}") from None


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "relay":
        relay_main(sys.argv[2:])
        return

    p = argparse.ArgumentParser(
        prog="aircargo", description="Retro departures-board file transfer.",
        epilog="Default is LAN mode: stations find each other on the local network, no server needed. "
               "For the internet, run `aircargo relay` somewhere and pass --relay ws://HOST:8765.")
    p.add_argument("--relay", default=os.environ.get("AIRCARGO_RELAY"),
                   help="use a relay instead of the LAN (env AIRCARGO_RELAY)")
    p.add_argument("--peer", action="append", type=peer_addr, default=[], metavar="HOST[:PORT]",
                   help=f"LAN: dial this station directly when discovery is blocked (repeatable; port {LAN_PORT})")
    p.add_argument("--port", type=int, default=LAN_PORT, help="LAN: port to listen on (default %(default)s)")
    p.add_argument("--phosphor", choices=PHOSPHORS,
                   default=os.environ.get("AIRCARGO_PHOSPHOR") or saved_phosphor(),
                   help="screen colour (env AIRCARGO_PHOSPHOR; default: the last one picked with F4, "
                        "remembered in ~/.config/aircargo/config.json)")
    p.add_argument("--no-splash", action="store_true", help="skip the take-off screen")
    p.add_argument("--name", default=socket.gethostname().split(".")[0],
                   help="your callsign (default: hostname)")
    p.add_argument("--downloads", type=Path,
                   default=Path(os.environ.get("AIRCARGO_DOWNLOADS", Path.home() / "Downloads" / "aircargo")),
                   help="where arrivals land (default %(default)s)")
    args = p.parse_args()

    secret = os.environ.get("AIRCARGO_SECRET") or getpass.getpass("SHARED SECRET: ")
    if not secret:
        sys.exit("a shared secret is required")

    from aircargo.app import AirCargoApp  # deferred: keep `relay` startup light

    AirCargoApp(args.name[:24].upper(), secret, args.downloads.expanduser(),
                relay=args.relay, peers=args.peer, port=args.port, splash=not args.no_splash,
                phosphor=args.phosphor).run()


def relay_main(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog="aircargo relay", description="Run the encrypted-frame relay.")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8765)))
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    from aircargo.relay import run_relay

    try:
        asyncio.run(run_relay(args.host, args.port))
    except KeyboardInterrupt:
        pass
