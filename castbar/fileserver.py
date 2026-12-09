"""Tiny HTTP server that exposes chosen local files to cast devices on the LAN."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import re
import secrets
import socket
import threading
from urllib.parse import quote, unquote

CHUNK = 256 * 1024


class _Handler(BaseHTTPRequestHandler):
    server: FileServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass  # keep the console quiet

    def _send_cors(self) -> None:
        # The cast receiver fetches media from a web page context; HLS/DASH need CORS.
        self.send_header("Access-Control-Allow-Origin", "*")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_cors()
        self.send_header("Access-Control-Allow-Headers", "Range")
        self.end_headers()

    def do_HEAD(self) -> None:
        self._serve(head_only=True)

    def do_GET(self) -> None:
        self._serve(head_only=False)

    def _serve(self, head_only: bool) -> None:
        parts = self.path.split("/", 2)
        entry = self.server.files.get(parts[1]) if len(parts) == 3 else None
        if entry is None or unquote(parts[2]) != os.path.basename(entry[0]):
            self.send_error(404)
            return
        path, ctype = entry
        try:
            size = os.path.getsize(path)
        except OSError:
            self.send_error(404)
            return

        start, end = 0, size - 1
        status = 200
        if rng := self.headers.get("Range"):
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                else:  # suffix range: last N bytes
                    start = max(0, size - int(m.group(2)))
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                status = 206

        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self._send_cors()
        self.end_headers()
        if head_only:
            return

        try:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = f.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # receiver seeked or stopped


class FileServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("0.0.0.0", 0), _Handler)
        self.files: dict[str, tuple[str, str]] = {}
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def url_for(self, path: str, content_type: str, device_host: str) -> str:
        """Register path and return a URL reachable from device_host."""
        token = secrets.token_urlsafe(12)
        self.files[token] = (path, content_type)
        ip = local_ip_for(device_host)
        return f"http://{ip}:{self.port}/{token}/{quote(os.path.basename(path))}"


def local_ip_for(remote_host: str) -> str:
    """Return the local interface IP used to reach remote_host."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((remote_host, 8009))  # UDP connect sends nothing
        return s.getsockname()[0]
