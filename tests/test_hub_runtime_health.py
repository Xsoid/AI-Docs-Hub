from __future__ import annotations

import runpy
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
docs_site_ok = runpy.run_path(str(ROOT / "scripts/hub-dev"))["docs_site_ok"]


class HealthHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(204 if self.path == "/status/" else 503)
        self.end_headers()

    def log_message(self, *_):
        pass


class HubRuntimeHealthTest(unittest.TestCase):
    def test_listening_port_without_http_is_not_ready(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            host, port = listener.getsockname()
            ok, reason = docs_site_ok(f"http://{host}:{port}/status/", timeout=0.15)
        self.assertFalse(ok)
        self.assertIn("timeout", reason)

    def test_http_status_is_used_for_readiness(self):
        with HTTPServer(("127.0.0.1", 0), HealthHandler) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                host, port = server.server_address
                self.assertEqual(docs_site_ok(f"http://{host}:{port}/status/"), (True, "HTTP 204"))
                self.assertEqual(docs_site_ok(f"http://{host}:{port}/other"), (False, "HTTP 503"))
            finally:
                server.shutdown()
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive())
