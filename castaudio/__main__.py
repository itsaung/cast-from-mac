"""Stream Mac audio to a cast device over Cast Streaming.

    .venv/bin/python -m castaudio --device onn --source tone
    .venv/bin/python -m castaudio --device onn --source tap
"""

from __future__ import annotations

import argparse
from typing import IO
import logging
import fcntl
import signal
import sys
import time

import pychromecast
from pychromecast.discovery import CastBrowser

from .streamer import MirrorSession

_LOGGER = logging.getLogger("castaudio")


def single_instance(host: str) -> IO[bytes]:
    """Two senders on one receiver fight over its UDP port; refuse to start."""
    lock = open(f"/tmp/castaudio-{host}.lock", "wb")  # noqa: SIM115
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(f"castaudio is already streaming to {host}; stop it first")
    return lock


def find_cast(
    name: str | None, host: str | None
) -> tuple[pychromecast.Chromecast, CastBrowser]:
    """The browser must outlive the connection: it resolves mDNS services."""
    casts, browser = pychromecast.get_chromecasts(
        timeout=8, blocking=True, known_hosts=[host] if host else None
    )
    for cast in casts:
        info = cast.cast_info
        if (host and info.host == host) or (
            name and name.lower() in (info.friendly_name or "").lower()
        ):
            return cast, browser
    browser.stop_discovery()
    found = ", ".join(f"{c.cast_info.friendly_name} ({c.cast_info.host})" for c in casts)
    sys.exit(f"device not found; saw: {found or 'nothing'}")


def main() -> None:
    ap = argparse.ArgumentParser(prog="castaudio")
    ap.add_argument("--device", help="substring of the friendly name")
    ap.add_argument("--host", help="device IP (skips mDNS matching)")
    ap.add_argument("--source", choices=["tone", "tap"], default="tone")
    ap.add_argument("--app", choices=["audio", "screen"], default="audio")
    ap.add_argument("--delay", type=int, default=100, help="target playout ms")
    ap.add_argument("--bitrate", type=int, default=128000)
    ap.add_argument("--no-mute", action="store_true", help="keep Mac speakers on")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    if not (args.device or args.host):
        ap.error("--device or --host is required")

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    if not args.verbose:
        logging.getLogger("pychromecast").setLevel(logging.WARNING)

    signal.signal(signal.SIGTERM, signal.default_int_handler)
    cast, browser = find_cast(args.device, args.host)
    lock = single_instance(cast.cast_info.host)
    cast.wait(timeout=15)
    _LOGGER.info("connected to %s (%s)", cast.name, cast.model_name)

    session = MirrorSession(
        cast,
        source=args.source,
        app=args.app,
        delay_ms=args.delay,
        bitrate=args.bitrate,
        mute=not args.no_mute,
        on_state=lambda state, detail: _LOGGER.info("%s %s", state, detail),
    )
    session.start()
    _LOGGER.info("streaming (target delay %d ms); Ctrl-C to stop", args.delay)
    try:
        while session.running:
            time.sleep(0.2)
    except KeyboardInterrupt:
        _LOGGER.info("stopping")
    finally:
        session.stop()
        cast.disconnect(timeout=2)
        browser.stop_discovery()


if __name__ == "__main__":
    main()
