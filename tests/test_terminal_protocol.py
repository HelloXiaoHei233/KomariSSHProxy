"""Replay Komari terminal frames locally. No SSH, panel or credentials required."""
import json
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from websocket import ABNF

from config import AgentConfig
from komari_client import KomariClient
from ssh_bridge import TerminalBridge
from terminal_protocol import TerminalProtocol
from terminal_sessions import TerminalError, TerminalSession


TEXT, BINARY = ABNF.OPCODE_TEXT, ABNF.OPCODE_BINARY
RID = "r" * 32
LEGACY = json.dumps({"request_id": RID}).encode()
ASSIGNED = json.dumps({"type": "assigned", "request_id": RID}).encode()
READY = b'{"type":"ready"}'
ABORT = b'{"type":"abort"}'
END = b'{"type":"terminate"}'
WAIT = "等待被控端连接 waiting for agent...\n".encode()


class TerminalProtocolTests(unittest.TestCase):
    def setUp(self):
        self.p = TerminalProtocol()
        self.p.begin_socket()

    def test_legacy_first_attach_and_recovery(self):
        # 1.5.0–1.6.1: no ready; legacy banner only visible on first attach.
        self.assertTrue(self.p.waiting)
        self.assertEqual(self.p.consume(TEXT, LEGACY), ("assigned", RID))
        self.assertFalse(self.p.waiting)
        self.assertFalse(self.p.modern)
        self.assertEqual(self.p.stop_type, "close")
        self.assertEqual(self.p.consume(TEXT, WAIT), ("data", ""))
        self.p.begin_socket(reattached=True)
        self.assertTrue(self.p.waiting)
        self.assertEqual(self.p.consume(TEXT, LEGACY), ("assigned", RID))
        self.assertFalse(self.p.waiting)
        self.assertEqual(self.p.consume(TEXT, WAIT), ("wait", ""))
        self.assertEqual(self.p.consume(TEXT, WAIT + b"!"), ("data", ""))
        self.assertEqual(self.p.consume(TEXT, b'{"type":"close"}'), ("legacy_close", ""))

    def test_modern_lifecycle_and_reversed_reattach_order(self):
        self.assertEqual(self.p.consume(TEXT, ASSIGNED), ("assigned", RID))
        self.assertTrue(self.p.modern)
        self.assertTrue(self.p.waiting)
        self.assertEqual(self.p.stop_type, "terminate")
        self.assertEqual(self.p.consume(TEXT, READY), ("ready", ""))
        self.assertFalse(self.p.waiting)
        self.assertEqual(self.p.consume(TEXT, ABORT), ("abort", ""))
        self.assertTrue(self.p.waiting)
        self.assertEqual(self.p.consume(TEXT, READY), ("ready", ""))
        self.assertFalse(self.p.waiting)
        # 1.6.2 request.go:77–83 and terminal.go:296–299: ready before assigned
        # on reattach when the agent is already present.
        self.p.begin_socket(reattached=True)
        self.assertTrue(self.p.modern)
        self.assertTrue(self.p.waiting)
        self.p.consume(TEXT, READY)
        self.assertFalse(self.p.waiting)
        self.assertEqual(self.p.consume(TEXT, ASSIGNED), ("assigned", RID))
        self.assertFalse(self.p.waiting)
        self.assertEqual(self.p.consume(TEXT, END), ("terminate", ""))

    def test_assigned_is_not_ready_and_does_not_downgrade(self):
        self.p.consume(TEXT, ASSIGNED)
        self.p.consume(TEXT, LEGACY)
        self.assertTrue(self.p.modern)
        self.assertTrue(self.p.waiting)
        self.assertNotEqual(self.p.consume(TEXT, WAIT)[0], "data")
        self.p.consume(TEXT, READY)
        self.assertFalse(self.p.waiting)

    def test_binary_always_survives_even_when_bytes_look_like_controls(self):
        self.p.consume(TEXT, ASSIGNED)
        self.p.consume(TEXT, READY)
        for raw in (WAIT, END, LEGACY, ASSIGNED, ABORT, b"\xff\x00\r\n"):
            with self.subTest(raw=raw):
                self.assertEqual(self.p.consume(BINARY, raw), ("data", ""))
                self.assertFalse(self.p.waiting)

    def test_text_unknown_control_and_legacy_agent_output(self):
        for raw in (b'{"type":"heartbeat"}', b' {"type":"future","request_id":"x"}\n',
                    b'{"type":"resize","cols":132,"rows":45}'):
            with self.subTest(raw=raw):
                self.assertEqual(self.p.consume(TEXT, raw), ("ignore", ""))
        for raw in (b"agent error\n", b"{bad json", b'{"value":12}', b'["text"]'):
            with self.subTest(raw=raw):
                self.assertEqual(self.p.consume(TEXT, raw), ("data", ""))

    def test_invalid_assignment_never_creates_a_synthetic_id(self):
        for invalid in (None, {}, [], 0, False, "", "   "):
            with self.subTest(invalid=invalid):
                for frame in ({"request_id": invalid}, {"type": "assigned", "request_id": invalid}):
                    _, request_id = self.p.consume(TEXT, json.dumps(frame).encode())
                    self.assertEqual(request_id, "")

    def test_legacy_expired_banner_is_terminal_only_on_reattached_text(self):
        expired = "Terminal session expired\n终端会话已过期\n".encode()
        self.assertEqual(self.p.consume(TEXT, expired), ("data", ""))
        self.p.begin_socket(reattached=True)
        self.assertEqual(self.p.consume(BINARY, expired), ("data", ""))
        self.assertEqual(self.p.consume(TEXT, expired), ("terminate", ""))

    def test_tab_identity_is_stable_but_not_shared(self):
        identity = self.p.client_id
        self.assertTrue(identity)
        self.assertNotEqual(TerminalProtocol().client_id, identity)
        self.p.consume(TEXT, ASSIGNED)
        self.p.begin_socket(reattached=True)
        self.assertEqual(self.p.client_id, identity)

    def test_wait_deadline_is_cleared_on_ready(self):
        self.p.consume(TEXT, ASSIGNED)
        self.p.consume(TEXT, READY)
        self.p.consume(TEXT, ABORT)
        now = time.monotonic()
        self.assertFalse(self.p.expired(now=now + 1))
        self.assertTrue(self.p.expired(now=now + 301))
        self.p.consume(TEXT, READY)
        self.assertFalse(self.p.expired(now=now + 301))


class BridgeReplayTests(unittest.TestCase):
    """Use the production receivers synchronously; sockets and SSH channels are mocks."""

    def make_bridge(self, mode):
        # These independent replays intentionally use the same wire request ID.
        config = AgentConfig(base_url=f"https://panel.invalid/{uuid4().hex}")
        socket = Mock()
        if mode == "mcp":
            bridge = TerminalSession(Mock(), {"uuid": "test-node"}, config, "", "test", 1, 120, 36)
            bridge._ws = socket
            receive = bridge._receive_loop
        else:
            bridge = TerminalBridge(config, "test-node", 120, 36, Mock())
            bridge.ws = socket
            bridge.channel = Mock()
            receive = bridge._ws_to_ssh
        return bridge, socket, receive

    @staticmethod
    def output(bridge, mode):
        if mode == "mcp":
            return bytes(bridge.output.data)
        return b"".join(call.args[0] for call in bridge.channel.sendall.call_args_list)

    def test_both_paths_filter_controls_and_never_reattach_on_terminate(self):
        for mode in ("ssh", "mcp"):
            with self.subTest(mode=mode):
                bridge, ws, receive = self.make_bridge(mode)
                ws.recv_data.side_effect = [
                    (TEXT, ASSIGNED), (TEXT, READY), (TEXT, b'{"type":"heartbeat"}'),
                    (TEXT, ABORT), (TEXT, READY), (TEXT, b'{"type":"future"}'),
                    (BINARY, END), (BINARY, WAIT), (TEXT, b"old agent error\n"), (TEXT, END),
                ]
                with patch.object(bridge, "_handle_disconnect", return_value=False) as redial:
                    receive()
                redial.assert_not_called()
                expected = END + WAIT + b"old agent error\n"
                self.assertEqual(self.output(bridge, mode), expected)
                self.assertEqual(bridge.remote_request_id, RID)
                if mode == "mcp":
                    self.assertEqual(bridge.bytes_received, len(expected))
                    self.assertEqual(bridge.output.end, len(expected))
                    self.assertTrue(bridge.output.closed)
                    self.assertNotIn(RID, str(bridge.snapshot()))
                else:
                    self.assertTrue(bridge.stop_event.is_set())

    def test_abort_blocks_input_then_ready_restores_same_mcp_socket(self):
        session, ws, receive = self.make_bridge("mcp")
        observations = []

        def script():
            yield TEXT, ASSIGNED
            yield TEXT, READY
            yield TEXT, ABORT
            session.resize(132, 45, actor="test")
            session._send_control({"type": "heartbeat"})
            try:
                session.send(b"must not run\r", actor="test")
            except TerminalError:
                observations.append((session.status, session._ws is ws))
            yield TEXT, READY
            observations.append((session.status, session._ws is ws))
            session.send(b"ok\r", actor="test")
            yield TEXT, END

        ws.recv_data.side_effect = script()
        with patch.object(session, "_handle_disconnect", return_value=False) as redial:
            receive()
        redial.assert_not_called()
        self.assertEqual(observations, [("reconnecting", True), ("connected", True)])
        writes = [c.args[0] for c in ws.send.call_args_list if c.kwargs.get("opcode") == BINARY]
        self.assertEqual(writes, [b"ok\r"])
        frames = [json.loads(c.args[0]) for c in ws.send.call_args_list
                  if c.kwargs.get("opcode") == TEXT]
        self.assertEqual([frame["type"] for frame in frames], [
            "resize", "heartbeat", "heartbeat", "resize", "heartbeat",
        ])
        self.assertEqual(frames[0], {"type": "resize", "cols": 120, "rows": 36})
        self.assertEqual(frames[2], {"type": "heartbeat"})  # Keepalive only while suspended.
        self.assertEqual(frames[3], {"type": "resize", "cols": 132, "rows": 45})
        self.assertNotEqual(frames[1]["id"], frames[4]["id"])

    def test_ssh_input_waits_for_ready_even_when_abort_races_recv(self):
        bridge, ws, _ = self.make_bridge("ssh")
        bridge._protocol.consume(TEXT, ASSIGNED)
        observations = []

        def resume(_timeout):
            # First connect, then the agent disconnects while recv() is in progress.
            observations.append((bridge.channel.recv.call_count, ws.send.call_count))
            bridge._protocol.consume(TEXT, READY)
            return len(observations) > 2  # Bound the loop even on regression.

        def recv(_size):
            if bridge.channel.recv.call_count == 1:
                bridge._protocol.consume(TEXT, ABORT)
                return b"queued\r"
            return b""

        bridge.channel.recv.side_effect = recv
        with patch.object(bridge.stop_event, "wait", side_effect=resume):
            bridge._ssh_to_ws()
        self.assertEqual(observations, [(0, 0), (1, 0)])
        ws.send.assert_called_once_with(b"queued\r", opcode=BINARY)

    def test_disabled_sticky_does_not_open_a_new_websocket(self):
        for mode in ("ssh", "mcp"):
            with self.subTest(mode=mode):
                bridge, ws, receive = self.make_bridge(mode)
                bridge.config.ssh_sticky_minutes = bridge.config.mcp_sticky_minutes = 0
                ws.recv_data.side_effect = [(TEXT, ASSIGNED), (TEXT, READY), (ABNF.OPCODE_CLOSE, b"")]
                with patch.object(bridge, "_reconnect", return_value=False) as redial:
                    receive()
                redial.assert_not_called()
                self.assertEqual(bridge.reconnect_attempts, 0)
                if mode == "mcp":
                    self.assertTrue(bridge.output.closed)
                else:
                    self.assertTrue(bridge.stop_event.is_set())

    def test_expired_attach_may_upgrade_then_terminate_immediately(self):
        for mode in ("ssh", "mcp"):
            with self.subTest(mode=mode):
                bridge, ws, receive = self.make_bridge(mode)
                bridge.remote_request_id = RID
                bridge._protocol.begin_socket(reattached=True)
                ws.recv_data.side_effect = [(TEXT, END), (ABNF.OPCODE_CLOSE, b"")]
                with patch.object(bridge, "_handle_disconnect", return_value=False) as redial:
                    receive()
                redial.assert_not_called()
                self.assertEqual(ws.recv_data.call_count, 1)
                self.assertEqual(self.output(bridge, mode), b"")

    def test_old_panel_first_banner_and_reattach_output(self):
        for mode in ("ssh", "mcp"):
            for reattached in (False, True):
                with self.subTest(mode=mode, reattached=reattached):
                    bridge, ws, receive = self.make_bridge(mode)
                    bridge._protocol.begin_socket(reattached=reattached)
                    ws.recv_data.side_effect = [
                        (TEXT, LEGACY), (TEXT, WAIT), (BINARY, WAIT), (BINARY, b"prompt"),
                        (ABNF.OPCODE_CLOSE, b""),
                    ]
                    with patch.object(bridge, "_handle_disconnect", return_value=False) as redial:
                        receive()
                    redial.assert_called_once()
                    self.assertEqual(bridge.remote_request_id, RID)
                    expected = (b"" if reattached else WAIT) + WAIT + b"prompt"
                    self.assertEqual(self.output(bridge, mode), expected)

    def test_local_stop_uses_one_version_specific_end_message(self):
        for mode in ("ssh", "mcp"):
            for frame, expected in ((LEGACY, "close"), (ASSIGNED, "terminate")):
                with self.subTest(mode=mode, expected=expected):
                    bridge, ws, _ = self.make_bridge(mode)
                    bridge.remote_request_id = RID
                    bridge._protocol.consume(TEXT, frame)
                    close = bridge.close if mode == "mcp" else bridge.stop
                    close()
                    close()
                    messages = [json.loads(c.args[0]) for c in ws.send.call_args_list
                                if c.kwargs.get("opcode") == TEXT]
                    self.assertEqual(messages, [{"type": expected}])

    def test_mcp_reattach_preserves_identity_without_resending_two_factor(self):
        session, _, receive = self.make_bridge("mcp")
        first, second = Mock(), Mock()
        client = session.manager.client_factory.return_value
        client.connect_terminal.side_effect = [first, second]
        with patch("terminal_sessions.threading.Thread") as thread:
            session.connect("123456")
            session.remote_request_id = RID
            session._protocol.consume(TEXT, ASSIGNED)
            session._protocol.consume(TEXT, READY)
            self.assertTrue(session._handle_disconnect("transport", first))
        with patch.object(session._stop, "wait", side_effect=[False, True]):
            restart = thread.call_args.kwargs
            self.assertTrue(restart["target"](*restart["args"]))
        self.assertEqual(session.status, "reconnecting")
        initial, reconnect = client.connect_terminal.call_args_list
        self.assertEqual(initial.args[:2], ("test-node", "123456"))
        self.assertEqual(reconnect.args[:2], ("test-node", ""))
        self.assertEqual(reconnect.kwargs["request_id"], RID)
        self.assertTrue(initial.kwargs["client_id"])
        self.assertEqual(initial.kwargs["client_id"], reconnect.kwargs["client_id"])
        second.recv_data.side_effect = [(TEXT, READY), (TEXT, ASSIGNED), (TEXT, END)]
        with patch.object(session, "_handle_disconnect", return_value=False) as redial:
            receive()
        redial.assert_not_called()
        sizes = [json.loads(c.args[0]) for c in second.send.call_args_list
                 if c.kwargs.get("opcode") == TEXT]
        self.assertEqual(sizes[0], {"type": "resize", "cols": 120, "rows": 36})
        self.assertEqual(sizes[1]["type"], "heartbeat")
        self.assertIsInstance(sizes[1]["id"], str)

    def test_reconnect_query_suppresses_stale_otp_and_encodes_id(self):
        client = KomariClient(AgentConfig(base_url="https://panel.invalid"))
        self.addCleanup(client.session.close)
        fresh = urlsplit(client.terminal_ws_url("node", "123456", client_id="a+b"))
        self.assertEqual(fresh.scheme, "wss")
        self.assertEqual(fresh.path, "/api/admin/client/node/terminal")
        self.assertEqual(parse_qs(fresh.query), {"client_id": ["a+b"], "2fa_code": ["123456"]})
        resume = urlsplit(client.terminal_ws_url("node", "123456", RID, client_id="a+b"))
        self.assertEqual(parse_qs(resume.query), {"client_id": ["a+b"], "request_id": [RID]})

    def test_stale_socket_terminate_cannot_close_replacement(self):
        for mode in ("ssh", "mcp"):
            with self.subTest(mode=mode):
                bridge, stale, receive = self.make_bridge(mode)
                replacement = Mock()
                replacement.recv_data.side_effect = [
                    (TEXT, ASSIGNED), (TEXT, READY), (BINARY, b"alive"), (TEXT, END)
                ]

                def swapped():
                    setattr(bridge, "_ws" if mode == "mcp" else "ws", replacement)
                    return TEXT, END

                stale.recv_data.side_effect = swapped
                with patch.object(bridge, "_handle_disconnect", return_value=False) as redial:
                    receive()
                redial.assert_not_called()
                self.assertEqual(self.output(bridge, mode), b"alive")


if __name__ == "__main__":
    unittest.main()
