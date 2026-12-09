"""Castbar TV discovery and paired local-network receiver client."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import threading
import urllib.request
import urllib.error
from uuid import UUID
from collections.abc import Callable
from typing import Any

from zeroconf import ServiceBrowser, ServiceInfo, Zeroconf

STORE = Path.home() / "Library/Application Support/Castbar/tv.json"
SERVICE = "_castbar._tcp.local."


class TVClient:
    def __init__(self, zconf: Zeroconf, changed: Callable[[], None]) -> None:
        self.changed = changed
        self.devices: dict[UUID, dict[str, Any]] = {}
        self.status: dict[UUID, dict[str, Any]] = {}
        self.refresh: Callable[[UUID, dict], None] | None = None
        self._refreshed: dict[UUID, str] = {}
        try:
            self.paired = json.loads(STORE.read_text())
        except (OSError, ValueError):
            self.paired = {}
        self.browser = ServiceBrowser(zconf, SERVICE, self)
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self._poll, daemon=True)
        self.thread.start()

    def add_service(self, zconf: Zeroconf, kind: str, name: str) -> None:
        self.update_service(zconf, kind, name)

    def update_service(self, zconf: Zeroconf, kind: str, name: str) -> None:
        info: ServiceInfo | None = zconf.get_service_info(kind, name)
        if not info or not info.parsed_addresses():
            return
        try:
            identity = UUID(info.properties[b"id"].decode())
        except (KeyError, ValueError, AttributeError):
            return
        addresses = info.parsed_addresses()
        host = next((a for a in addresses if ":" not in a), addresses[0])
        self.devices[identity] = {"host": host, "port": info.port, "service": name}
        self.changed()

    def remove_service(self, zconf: Zeroconf, kind: str, name: str) -> None:
        for identity, info in list(self.devices.items()):
            if info["service"] == name:
                self.devices.pop(identity, None)
                self.status.pop(identity, None)
        self.changed()

    def request(self, identity: UUID, path: str, data: dict | None = None) -> dict:
        info = self.devices.get(identity)
        if info is None:
            raise RuntimeError("Open Castbar TV on your TV and check Wi-Fi")
        host = info['host']
        if ':' in host:
            host = f'[{host}]'
        headers = {"Content-Type": "application/json"}
        if token := self.paired.get(str(identity)):
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(f"http://{host}:{info['port']}/{path}", data=json.dumps(data).encode() if data is not None else None, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=7) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise RuntimeError("Choose Pair Mac in TV Settings, then enter its code in CastMyMac") from error
            raise
        except OSError as error:
            raise RuntimeError("Cannot reach Castbar TV. Open it on the TV and try again.") from error

    def pair(self, identity: UUID, code: str) -> str:
        reply = self.request(identity, "pair", {"code": code.strip(), "name": socket.gethostname()})
        if reply.get("id") != str(identity):
            raise RuntimeError("TV identity changed; rediscover and pair again")
        self.paired[str(identity)] = reply["token"]
        STORE.parent.mkdir(parents=True, exist_ok=True)
        temporary = STORE.with_suffix(".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(self.paired, stream)
        temporary.replace(STORE)
        return "Castbar TV"

    def _poll(self) -> None:
        while not self.closed.wait(1):
            for identity in list(self.devices):
                if str(identity) not in self.paired:
                    continue
                try:
                    self.status[identity] = self.request(identity, "status")
                    refresh = self.status[identity].get("refresh")
                    if refresh and self.refresh and self._refreshed.get(identity) != refresh.get("requestId"):
                        self._refreshed[identity] = refresh.get("requestId", "")
                        self.refresh(identity, refresh)
                except Exception:
                    self.status.pop(identity, None)

    def close(self) -> None:
        self.closed.set()
        self.browser.cancel()
