"""Loopback HTTP/RFC 6455 contract test; no real panel, Agent or remote shell."""
from __future__ import annotations

import base64
from hashlib import sha1
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from config import AgentConfig
from terminal_sessions import OperationLog, TerminalManager


NODE = "loopback-node"
SESSION = "LoopbackExistingSession"
COOKIE = "session_token=loopback-fixture"
WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class Fixture(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.rpc_calls.append((self.path, self.headers.get("Cookie"), message))
        if message["method"] == "common:getNodesLatestStatus":
            # The singular node filter in Komari 1.6.2 returns the record, not a map.
            result = {"client": NODE, "online": True}
        else:
            result = [{"uuid": NODE, "request_id": SESSION, "agent_connected": False}]
        body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_frame(self, opcode, data):
        if len(data) >= 126:
            raise ValueError("fixture sends only small frames")
        self.wfile.write(bytes((0x80 | opcode, len(data))) + data)
        self.wfile.flush()

    def control(self, kind, **fields):
        self.send_frame(1, json.dumps({"type": kind, **fields}).encode())

    def read_frame(self):
        first = self.rfile.read(2)
        if not first:
            return 8, b""
        size = first[1] & 127
        if size in (126, 127):
            size = struct.unpack("!H" if size == 126 else "!Q", self.rfile.read(2 if size == 126 else 8))[0]
        if size > 4096 or not (first[1] & 128):
            raise ValueError("invalid test frame")
        mask = self.rfile.read(4)
        raw = self.rfile.read(size)
        return first[0] & 15, bytes(value ^ mask[n % 4] for n, value in enumerate(raw))

    def do_GET(self):
        request = urlsplit(self.path)
        self.server.upgrades.append((request.path, parse_qs(request.query), self.headers.get("Cookie")))
        key = self.headers["Sec-WebSocket-Key"]
        accept = base64.b64encode(sha1((key + WEBSOCKET_GUID).encode()).digest()).decode()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.close_connection = True
        self.connection.settimeout(5)
        try:
            self.control("ready")  # Verified upstream reattach order: ready can arrive first.
            self.control("assigned", request_id=SESSION)
            while True:
                opcode, data = self.read_frame()
                if opcode == 8:
                    break
                if opcode == 1:
                    message = json.loads(data)
                    self.server.control_frames.append(message)
                    if message["type"] == "heartbeat" and message.get("id"):
                        self.control("heartbeat", id=message["id"])
                    if message["type"] == "terminate":
                        self.server.terminated.set()
                        break
                elif opcode == 2:
                    self.send_frame(2, b"binary reply:" + data)
        except (OSError, EOFError):
            return


def eventually(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(0.01)
    raise AssertionError("timed out waiting for the local fixture")


class LoopbackContractTests(unittest.TestCase):
    def test_selected_resume_uses_real_http_and_websocket_without_starting_shell(self):
        fixture = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        fixture.rpc_calls, fixture.upgrades, fixture.control_frames = [], [], []
        fixture.terminated = threading.Event()
        serve = threading.Thread(target=fixture.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        serve.start()
        self.addCleanup(fixture.server_close)
        self.addCleanup(fixture.shutdown)
        directory = self.enterContext(TemporaryDirectory())
        log = OperationLog(Path(directory))
        self.addCleanup(log.close)
        cfg = AgentConfig(base_url=f"http://127.0.0.1:{fixture.server_port}", session_token="loopback-fixture")
        manager = TerminalManager(cfg, log)
        self.addCleanup(manager.shutdown)
        manager.update_catalog(cfg, [{"uuid": NODE}], {})
        with patch.dict("os.environ", {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
            self.assertEqual(manager.list_recoverable(NODE)[0]["request_id"], SESSION)
            opened = manager.resume_recoverable(NODE, SESSION)["connection"]
            session = manager.get(opened["connection_id"])
            eventually(lambda: session.status == "connected")
            # Heartbeat can round to 0 ms on a loopback, so check presence, not truthiness.
            eventually(lambda: session.snapshot()["heartbeat_rtt_ms"] is not None)
            self.assertEqual([frame["type"] for frame in fixture.control_frames], ["heartbeat"])
            session.resize(101, 31, actor="test")
            session.send(b"fixture", actor="test")
            eventually(lambda: bytes(session.output.data) == b"binary reply:fixture")
            self.assertEqual(session.bytes_received, len(b"binary reply:fixture"))
            manager.disconnect(session.connection_id)
            self.assertTrue(fixture.terminated.wait(2))
        expected_methods = ["admin:listRecoverableTerminalSessions",
                            "admin:listRecoverableTerminalSessions", "common:getNodesLatestStatus"]
        self.assertEqual(len(fixture.rpc_calls), len(expected_methods))
        for (endpoint, cookie, message), method in zip(fixture.rpc_calls, expected_methods, strict=True):
            self.assertEqual(endpoint, "/api/rpc2")
            self.assertIn(COOKIE, cookie)
            self.assertEqual(message["method"], method)
            self.assertEqual(message["params"], {"uuid": NODE})
        [(path, query, cookie)] = fixture.upgrades  # No fallback to a new terminal.
        self.assertEqual(path, f"/api/admin/client/{NODE}/terminal")
        self.assertEqual(query["request_id"], [SESSION])
        self.assertTrue(query["client_id"][0])
        self.assertNotIn("2fa_code", query)
        self.assertIn(COOKIE, cookie)
        self.assertEqual([frame["type"] for frame in fixture.control_frames], ["heartbeat", "resize", "terminate"])
        self.assertNotIn(SESSION, log.export_text())


if __name__ == "__main__":
    unittest.main()
