from __future__ import annotations

import json
from tempfile import TemporaryDirectory
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from websocket import ABNF

from config import AgentConfig
from komari_client import KomariRecoveryAuthError, KomariUnsupportedError
from terminal_protocol import TerminalProtocol
from terminal_sessions import (
    OperationLog, TerminalError, TerminalManager, TerminalRecoveryAuthError,
    TerminalRecoveryUnsupported,
)


RID = "A-private-recovery-id"
NODE = "node-one"
ROW = {"uuid": NODE, "request_id": RID, "agent_connected": True}


class RecoveryManagerTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.log = OperationLog(Path(directory))
        self.addCleanup(self.log.close)
        self.client = Mock()
        self.client.list_recoverable_terminal_sessions.return_value = [dict(ROW)]
        self.client.terminate_recoverable_terminal_session.return_value = True
        self.config = AgentConfig(base_url="https://panel.invalid", session_token="test-auth-session")
        self.manager = TerminalManager(self.config, self.log, client_factory=Mock(return_value=self.client))
        self.manager.update_catalog(self.config, [{"uuid": NODE, "name": "Test node"}], {})
        self.addCleanup(self.manager.shutdown)

    def test_list_scoped_and_read_only(self):
        self.assertEqual(self.manager.list_recoverable(NODE), [ROW])
        self.client.list_recoverable_terminal_sessions.assert_called_once_with(NODE)
        self.client.terminate_recoverable_terminal_session.assert_not_called()
        self.client.connect_terminal.assert_not_called()

    def test_list_unsupported_is_not_an_empty_or_auth_result(self):
        self.client.list_recoverable_terminal_sessions.side_effect = KomariUnsupportedError("unsupported")
        with self.assertRaises(TerminalRecoveryUnsupported):
            self.manager.list_recoverable(NODE)
        self.client.list_recoverable_terminal_sessions.side_effect = KomariRecoveryAuthError("unauth")
        with self.assertRaises(TerminalRecoveryAuthError):
            self.manager.list_recoverable(NODE)

    def test_refuse_stale_selection_for_both_actions(self):
        self.client.list_recoverable_terminal_sessions.return_value = []
        for method in (self.manager.terminate_recoverable, self.manager.resume_recoverable):
            with self.assertRaisesRegex(TerminalError, "刷新"):
                method(NODE, RID)
        self.client.terminate_recoverable_terminal_session.assert_not_called()
        self.client.connect_terminal.assert_not_called()

    def test_scope_and_single_termination_without_id_in_logs(self):
        self.assertTrue(self.manager.terminate_recoverable(NODE, RID))
        self.client.list_recoverable_terminal_sessions.assert_called_once_with(NODE)
        self.client.terminate_recoverable_terminal_session.assert_called_once_with(RID)
        self.assertNotIn(RID, self.log.export_text())
        self.client.terminate_recoverable_terminal_session.return_value = False
        self.assertFalse(self.manager.terminate_recoverable(NODE, RID))

    def test_credential_change_mid_list_prevents_selected_write(self):
        def switch_account(_uuid):
            self.manager.config = AgentConfig(base_url="https://panel.invalid", session_token="changed")
            return [ROW]
        self.client.list_recoverable_terminal_sessions.side_effect = switch_account
        with self.assertRaisesRegex(TerminalError, "登录状态已改变"):
            self.manager.terminate_recoverable(NODE, RID)
        self.client.terminate_recoverable_terminal_session.assert_not_called()

    def test_resume_reuses_id_no_otp_only_one_socket_and_no_id_in_metadata(self):
        self.client.connect_terminal.return_value = Mock()
        with patch("terminal_sessions.threading.Thread"):
            result = self.manager.resume_recoverable(NODE, RID, label="my terminal")
        conn = result["connection"]
        self.assertEqual(conn["label"], "my terminal")
        self.assertEqual(conn["status"], "connecting")
        self.assertTrue(conn["resumed_from_panel"])
        self.assertNotIn(RID, str(conn))
        call = self.client.connect_terminal.call_args
        self.assertEqual(call.args, (NODE, ""))
        self.assertEqual(call.kwargs["request_id"], RID)
        self.assertTrue(call.kwargs["client_id"])
        self.assertEqual(self.manager.list_recoverable(NODE), [])
        with self.assertRaisesRegex(TerminalError, "本程序"):
            self.manager.terminate_recoverable(NODE, RID)
        self.client.terminate_recoverable_terminal_session.assert_not_called()
        self.assertNotIn(RID, self.log.export_text())

    def test_stale_after_upgrade_is_terminal_and_does_not_open_a_new_shell(self):
        ws = self.client.connect_terminal.return_value
        ws.recv_data.return_value = (ABNF.OPCODE_TEXT, b'{"type":"terminate"}')
        with patch("terminal_sessions.threading.Thread"):
            conn = self.manager.resume_recoverable(NODE, RID)["connection"]
        session = self.manager.get(conn["connection_id"])
        session._receive_loop()
        self.assertEqual(session.snapshot()["close_reason"], "recoverable_unavailable")
        self.assertEqual(session.status, "disconnected")
        self.client.connect_terminal.assert_called_once()
        ws.send.assert_not_called()


class HeartbeatTests(unittest.TestCase):
    def setUp(self):
        self.protocol = TerminalProtocol()

    def ready(self):
        self.protocol.consume(ABNF.OPCODE_TEXT, b'{"type":"ready"}')

    def ack(self, identity, when, opcode=ABNF.OPCODE_TEXT):
        raw = json.dumps({"type": "heartbeat", "id": identity}).encode()
        with patch("terminal_protocol.time.monotonic", return_value=when):
            return self.protocol.consume(opcode, raw)

    def test_legacy_and_initial_wait_keepalive_without_an_rtt_probe(self):
        self.assertEqual(self.protocol.heartbeat("t"), {"type": "heartbeat", "timestamp": "t"})
        self.protocol.consume(ABNF.OPCODE_TEXT, b'{"type":"assigned","request_id":"r"}')
        self.assertNotIn("id", self.protocol.heartbeat("t"))
        self.assertIsNone(self.protocol.heartbeat_rtt_ms())

    def test_ack_only_matches_current_probe_and_is_not_terminal_output(self):
        self.ready()
        probe = self.protocol.heartbeat(now=100)["id"]
        self.assertEqual(self.ack("wrong", 100.04), ("ignore", ""))
        self.assertEqual(self.ack(probe, 100.04, ABNF.OPCODE_BINARY), ("data", ""))
        self.assertEqual(self.ack(probe, 100.04), ("heartbeat_ack", ""))
        self.assertEqual(self.protocol.heartbeat_rtt_ms(now=100.10), 40.0)
        self.assertEqual(self.ack(probe, 100.20), ("ignore", ""))
        self.assertIsNone(self.protocol.heartbeat_rtt_ms(now=131.0))

    def test_abort_and_new_socket_discard_stale_acknowledgements(self):
        self.ready()
        first = self.protocol.heartbeat(now=100)["id"]
        self.protocol.consume(ABNF.OPCODE_TEXT, b'{"type":"abort"}')
        self.assertIsNone(self.protocol.heartbeat_rtt_ms(now=101))
        self.assertNotIn("id", self.protocol.heartbeat())
        self.ready()
        self.assertEqual(self.ack(first, 102), ("ignore", ""))
        second = self.protocol.heartbeat(now=103)["id"]
        self.protocol.begin_socket(reattached=True)
        self.ready()
        self.assertEqual(self.ack(second, 104), ("ignore", ""))
        self.assertIsNone(self.protocol.heartbeat_rtt_ms(now=104))


if __name__ == "__main__":
    unittest.main()
