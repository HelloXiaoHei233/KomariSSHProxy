"""Cross-layer checks that queued recovery writes do not survive a runtime change."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from config import AgentConfig
from mcp_server import McpRuntime
from terminal_sessions import TerminalError


class McpRecoveryLifecycleTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.config = AgentConfig(base_url="https://fixture.invalid", session_token="local-fixture")
        self.client = Mock()
        self.runtime = McpRuntime(self.config, Path(directory), client_factory=Mock(return_value=self.client))
        self.runtime.http = Mock()
        self.addCleanup(self.runtime.close)
        self.runtime.start(self.config)
        self.manager = self.runtime.manager
        self.manager.update_catalog(self.config, [{"uuid": "fixture"}], {})
        self.detached = [{"uuid": "fixture", "request_id": "session", "agent_connected": True}]

    def _assert_stale_operation(self, during_preflight):
        def preflight(_uuid):
            during_preflight()
            return self.detached

        self.client.list_recoverable_terminal_sessions.side_effect = preflight
        with self.assertRaises(TerminalError):
            self.manager.terminate_recoverable("fixture", "session")
        self.client.terminate_recoverable_terminal_session.assert_not_called()

    def test_explicit_stop_invalidates_recovery_preflight(self):
        self._assert_stale_operation(self.runtime.stop)

    def test_stop_and_restart_same_account_does_not_revive_old_intent(self):
        def restart():
            self.runtime.stop()
            self.runtime.start(self.config)
        self._assert_stale_operation(restart)

    def test_queued_intent_from_previous_service_epoch_does_not_reach_panel(self):
        epoch = self.manager.recovery_generation()
        self.runtime.stop()
        self.runtime.start(self.config)
        with self.assertRaises(TerminalError):
            self.manager.terminate_recoverable("fixture", "session", expected_epoch=epoch)
        self.client.list_recoverable_terminal_sessions.assert_not_called()
        self.client.terminate_recoverable_terminal_session.assert_not_called()

    def test_accounts_changed_during_catalog_refresh_are_not_restored_from_stale_reply(self):
        new = replace(self.config, session_token="other-fixture")

        def old_clients():
            self.runtime.update_config(new)
            return [{"uuid": "old-credentials-node"}]

        self.client.get_clients.side_effect = old_clients
        self.client.get_latest_status.return_value = {}
        # A stale read may be discarded, or surfaced as a stable local error.
        try:
            self.manager.refresh_catalog()
        except TerminalError:
            pass
        self.assertEqual(self.manager.config.session_token, new.session_token)
        self.assertNotIn("old-credentials-node",
                         [row["uuid"] for row in self.manager.list_terminals()["terminals"]])

    def test_login_change_and_change_back_does_not_revive_old_intent(self):
        def switch_account():
            self.runtime.update_config(replace(self.config, session_token="other-fixture"))
            self.runtime.update_config(self.config)
        self._assert_stale_operation(switch_account)


if __name__ == "__main__":
    unittest.main()
