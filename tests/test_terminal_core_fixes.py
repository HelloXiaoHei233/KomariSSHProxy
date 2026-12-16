"""Regression tests for terminal lifecycle and wire races; no real sockets."""
from __future__ import annotations

import json
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

from websocket import ABNF, WebSocketBadStatusException

from config import AgentConfig
from komari_client import KomariError, KomariRecoveryOutcomeUnknown
from ssh_bridge import TerminalBridge
from terminal_ownership import terminal_key
from terminal_protocol import TerminalProtocol, reconnect_failure
from terminal_sessions import TerminalError, TerminalManager, TerminalNotReady, TerminalRecoveryOutcomeUnknown


TEXT = ABNF.OPCODE_TEXT
READY = b'{"type":"ready"}'
END = b'{"type":"terminate"}'
NODE = "node"
RID = "core-test-request"
PANEL = "https://panel.invalid/komari"


class CoreFixTests(unittest.TestCase):
    def setUp(self):
        self.config = AgentConfig(base_url=PANEL, session_token="test")
        self.client = Mock()
        self.client.list_recoverable_terminal_sessions.return_value = [
            {"uuid": NODE, "request_id": RID, "agent_connected": True},
        ]
        self.manager = TerminalManager(self.config, Mock(), client_factory=Mock(return_value=self.client))
        self.manager.update_catalog(self.config, [{"uuid": NODE}], {})
        self.addCleanup(self.manager.shutdown)

    def mcp_session(self, *, resume=False):
        with patch("terminal_sessions.threading.Thread"):
            data = (self.manager.resume_recoverable(NODE, RID) if resume else self.manager.connect(NODE))
        return self.manager.get(data["connection"]["connection_id"]), self.client.connect_terminal.return_value

    def ssh_bridge(self):
        bridge = TerminalBridge(self.config, NODE, 120, 36, Mock())
        bridge.ws = Mock()
        bridge.channel = Mock()
        self.addCleanup(bridge.stop, notify_remote=False)
        return bridge

    def test_ownership_matches_deployment_not_cookie(self):
        self.assertEqual(terminal_key("https://PANEL.invalid:443/中 文/", NODE, RID),
                         terminal_key("https://panel.invalid/%E4%B8%AD%20%E6%96%87", NODE, RID))
        self.assertNotEqual(terminal_key(PANEL, NODE, RID), terminal_key("https://panel.invalid/other", NODE, RID))
        bridge = self.ssh_bridge()
        bridge.config = AgentConfig(base_url="https://PANEL.invalid:443/komari/", session_token="different")
        self.assertTrue(bridge._remember_request_id(RID))
        bridge.ws = None  # The upstream panel may now list it as recoverable.
        self.assertFalse(self.manager.list_recoverable(NODE))
        with self.assertRaisesRegex(TerminalError, "本程序"):
            self.manager.terminate_recoverable(NODE, RID)
        self.client.terminate_recoverable_terminal_session.assert_not_called()
        bridge.stop(notify_remote=False)
        self.assertEqual(len(self.manager.list_recoverable(NODE)), 1)

    def test_late_ssh_ready_is_detached_not_terminated(self):
        bridge = self.ssh_bridge()
        ws = bridge.ws
        bridge._protocol.modern = True
        bridge._resume_deadline = 2.0
        with patch("ssh_bridge.time.monotonic", side_effect=[1.0, 1.0, 3.0]):
            ws.recv_data.return_value = (TEXT, READY)
            bridge._ws_to_ssh()
        self.assertTrue(bridge.stop_event.is_set())
        ws.send.assert_not_called()
        ws.shutdown.assert_called_once()

    def test_late_mcp_ready_is_detached_not_terminated(self):
        session, ws = self.mcp_session()
        session._protocol.modern = True
        session._resume_deadline = 2.0
        with patch("terminal_sessions.time.monotonic", side_effect=[1.0, 3.0]):
            ws.recv_data.return_value = (TEXT, READY)
            session._receive_loop()
        self.assertEqual(session.status, "error")
        self.assertIsNone(session.connected_at)
        ws.send.assert_not_called()

    def test_initial_ssh_resize_failure_never_commits_ready(self):
        bridge = self.ssh_bridge()
        ws = bridge.ws
        ws.recv_data.return_value = (TEXT, READY)
        ws.send.side_effect = TimeoutError
        with patch.object(bridge, "_handle_disconnect", return_value=False) as redial:
            bridge._ws_to_ssh()
        redial.assert_called_once_with("终端就绪后的控制帧发送失败", ws)
        self.assertNotIn("远端终端已就绪", [call.args[0] for call in bridge.log.call_args_list])

    def test_blocked_write_does_not_block_status_or_stale_token(self):
        session, ws = self.mcp_session()
        session.status = "connected"
        original = session.input_generation()
        writer_admitted, release_writer, observer_done = Event(), Event(), Event()

        def write(*_args, **_kwargs):
            writer_admitted.set()
            release_writer.wait(2)

        def observe():
            self.assertEqual(session.snapshot()["status"], "connected")
            # Emulate abort followed by ready whilst a writer is in flight.
            with session._lock:
                session._input_generation = object()
            observer_done.set()

        ws.send.side_effect = write
        writer = Thread(target=session.send, args=(b"benign",), kwargs={"actor": "test"})
        observer = Thread(target=observe)
        writer.start()
        try:
            self.assertTrue(writer_admitted.wait(1))
            observer.start()
            self.assertTrue(observer_done.wait(1))
        finally:
            release_writer.set()
            writer.join(2)
            if observer.ident:
                observer.join(2)
        with self.assertRaises(TerminalNotReady):
            session.send(b"stale", actor="test", expected_generation=original)
        self.assertEqual(ws.send.call_count, 1)

    def test_resize_during_initial_heartbeat_keeps_latest_geometry(self):
        session, ws = self.mcp_session()
        heartbeat_started, release_heartbeat, resized = Event(), Event(), Event()

        def send(payload, **_kwargs):
            if json.loads(payload)["type"] == "heartbeat":
                heartbeat_started.set()
                release_heartbeat.wait(2)

        def incoming():
            yield TEXT, READY
            resized.wait(2)
            yield TEXT, END

        ws.send.side_effect = send
        ws.recv_data.side_effect = incoming()
        reader = Thread(target=session._receive_loop)
        reader.start()
        resize_result = []

        def resize():
            try:
                resize_result.append(session.resize(132, 45, actor="gui"))
            finally:
                resized.set()

        writer = Thread(target=resize)
        try:
            self.assertTrue(heartbeat_started.wait(1))
            writer.start()
            deadline = monotonic() + 1
            while session.snapshot()["cols"] == 120 and monotonic() < deadline:
                sleep(.001)
            self.assertEqual(session.snapshot()["cols"], 132)
        finally:
            release_heartbeat.set()
            if writer.ident:
                writer.join(2)
            reader.join(2)
        self.assertEqual(resize_result[0]["pending"], False)
        frames = [json.loads(call.args[0]) for call in ws.send.call_args_list]
        self.assertEqual([frame["cols"] for frame in frames if frame["type"] == "resize"], [120, 132])

    def test_resume_keeps_existing_geometry_until_resize_requested(self):
        session, ws = self.mcp_session(resume=True)

        def incoming():
            yield TEXT, READY
            session.resize(132, 45, actor="gui")
            yield TEXT, END

        ws.recv_data.side_effect = incoming()
        session._receive_loop()
        kinds = [json.loads(call.args[0]) for call in ws.send.call_args_list]
        self.assertEqual([frame["type"] for frame in kinds], ["heartbeat", "resize"])
        self.assertEqual(kinds[-1], {"type": "resize", "cols": 132, "rows": 45})

    def test_abort_ready_rejects_stale_input_generation(self):
        session, ws = self.mcp_session()

        def incoming():
            yield TEXT, READY
            old = session.input_generation()
            self.assertIsNotNone(old)
            yield TEXT, b'{"type":"abort"}'
            self.assertIsNone(session.input_generation())
            yield TEXT, READY
            with self.assertRaises(TerminalNotReady):
                session.send(b"old", actor="gui", expected_generation=old)
            session.send(b"current", actor="gui", expected_generation=session.input_generation())
            yield TEXT, END

        ws.recv_data.side_effect = incoming()
        session._receive_loop()
        binaries = [call.args[0] for call in ws.send.call_args_list if call.kwargs["opcode"] == ABNF.OPCODE_BINARY]
        self.assertEqual(binaries, [b"current"])

    def test_offline_preflight_only_blocks_when_unattached_and_status_recent(self):
        self.manager.update_catalog(self.config, [{"uuid": NODE}], {NODE: {"online": False}})
        row = self.client.list_recoverable_terminal_sessions.return_value[0]
        row["agent_connected"] = False
        with self.assertRaisesRegex(TerminalError, "离线"):
            self.manager.resume_recoverable(NODE, RID)
        self.client.connect_terminal.assert_not_called()
        row["agent_connected"] = True
        session, _ = self.mcp_session(resume=True)
        self.assertTrue(session.resumed_from_panel)

    def test_stop_restart_refuses_work_using_old_generation(self):
        epoch = self.manager.recovery_generation()
        self.manager.set_accepting_connections(False)
        self.manager.set_accepting_connections(True)
        with self.assertRaises(TerminalError):
            self.manager.terminate_recoverable(NODE, RID, expected_epoch=epoch)
        self.client.list_recoverable_terminal_sessions.assert_not_called()

    def test_explicit_recovery_failure_differs_from_unknown_mutation(self):
        self.client.terminate_recoverable_terminal_session.side_effect = KomariError("explicit rejection")
        with self.assertRaises(TerminalError) as error:
            self.manager.terminate_recoverable(NODE, RID)
        self.assertNotIsInstance(error.exception, TerminalRecoveryOutcomeUnknown)
        self.client.terminate_recoverable_terminal_session.side_effect = KomariRecoveryOutcomeUnknown("unknown")
        with self.assertRaises(TerminalRecoveryOutcomeUnknown):
            self.manager.terminate_recoverable(NODE, RID)
        self.assertEqual(self.client.terminate_recoverable_terminal_session.call_count, 2)

    def test_delayed_heartbeat_does_not_lose_previous_pending_probe(self):
        protocol = TerminalProtocol()
        protocol.consume(TEXT, READY)
        first = protocol.heartbeat(now=100)
        second = protocol.heartbeat(now=110)
        with patch("terminal_protocol.time.monotonic", return_value=112):
            self.assertEqual(protocol.consume(TEXT, json.dumps(first).encode()), ("heartbeat_ack", ""))
            self.assertEqual(protocol.heartbeat_rtt_ms(), 12000.0)
        with patch("terminal_protocol.time.monotonic", return_value=114):
            self.assertEqual(protocol.consume(TEXT, json.dumps(second).encode()), ("heartbeat_ack", ""))
            self.assertEqual(protocol.heartbeat_rtt_ms(), 4000.0)

    def test_reconnect_classifies_origin_errors(self):
        self.assertIsNone(reconnect_failure(TimeoutError()))
        self.assertIsNone(reconnect_failure(WebSocketBadStatusException("mock", 503, "mock")))
        self.assertIn("占用", reconnect_failure(WebSocketBadStatusException("mock", 409, "mock")))
        self.assertIn("TypeError", reconnect_failure(TypeError("private data")))


if __name__ == "__main__":
    unittest.main()
