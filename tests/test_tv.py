"""Protocol and file-server regression checks (no TV required)."""
import json
import tempfile
import unittest
import urllib.request
from pathlib import Path
from uuid import uuid4
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from castbar.fileserver import FileServer
from castbar.tv import TVClient


class ReceiverHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.headers.get('Authorization') != 'Bearer paired-secret':
            self.send_error(401)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({'position': 12000, 'duration': 60000}).encode())


class TVTests(unittest.TestCase):
    def test_pairing_required_and_status(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), ReceiverHandler)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            identity = uuid4()
            client = TVClient.__new__(TVClient)
            client.devices = {identity: {'host': '127.0.0.1', 'port': server.server_port}}
            client.paired = {}
            with self.assertRaisesRegex(RuntimeError, 'Pair Mac'):
                client.request(identity, 'status')
            client.paired[str(identity)] = 'paired-secret'
            self.assertEqual(client.request(identity, 'status')['position'], 12000)
        finally:
            server.shutdown()
            server.server_close()

    def test_local_video_range_and_token(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / 'video.mp4'
            video.write_bytes(bytes(range(256)) * 10)
            server = FileServer()
            try:
                url = server.url_for(str(video), 'video/mp4', '127.0.0.1')
                req = urllib.request.Request(url, headers={'Range': 'bytes=100-199'})
                with urllib.request.urlopen(req) as response:
                    self.assertEqual(response.status, 206)
                    self.assertEqual(response.read(), video.read_bytes()[100:200])
                    self.assertEqual(response.headers['Content-Range'], 'bytes 100-199/2560')
                with self.assertRaises(urllib.error.HTTPError) as result:
                    urllib.request.urlopen(f'http://127.0.0.1:{server.port}/wrong/video.mp4')
                self.assertEqual(result.exception.code, 404)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == '__main__':
    unittest.main()
