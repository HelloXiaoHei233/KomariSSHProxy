"""Replay delayed panel refreshes through the real desktop Qt signals."""
from dataclasses import replace
import os
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from config import AgentConfig
from komari_client import KomariError
from ui import MainWindow, ProxyRuntime


NODE = "shared-node"


class PanelRefreshEpochTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        directory = Path(__file__).with_name("unused-refresh-fixture")
        with (patch("ui.CONFIG_PATH", directory / "unused.ini"),
              patch("ui.prepare_log_root", return_value=directory / "logs"),
              patch("mcp_server.OperationLog") as log,
              patch.object(MainWindow, "ensure_local_config"),
              patch.object(MainWindow, "_sync_oauth_callback")):
            log.return_value.read.return_value = {"dropped_entries": 0, "entries": [], "next_cursor": 0}
            window = self.window = MainWindow()
        self.addCleanup(self.close_window)
        window.oauth_timer.stop()
        self.old = AgentConfig(base_url="https://same-panel.invalid", session_token="test-old")
        self.new = replace(self.old, session_token="test-new")
        self.login(self.old, "Old catalog", True)

    def close_window(self):
        with patch("ui.shutil.rmtree"):
            self.window.close()

    def login(self, config, name, online):
        self.window.on_login_success(replace(config), {
            "clients": [{"uuid": NODE, "name": name}],
            "status": {NODE: {"online": online}},
        })

    def enqueue(self, action):
        with patch("ui.threading.Thread") as thread:
            action()
        return thread.call_args.kwargs["target"]

    def deliver(self, task, *, name="Delayed", online=True, error=None, status_error=None):
        client = MagicMock()
        client.get_clients.return_value = [{"uuid": NODE, "name": name}]
        client.get_clients.side_effect = error
        client.get_latest_status.return_value = {NODE: {"online": online}}
        client.get_latest_status.side_effect = status_error
        with patch("ui.KomariClient", return_value=client) as factory:
            task()
        client.session.__exit__.assert_called_once()
        return factory.call_args.args[0]

    def check_catalog(self, name, online):
        state = self.window.mcp_runtime.manager.get_terminal(NODE)
        self.assertEqual(state["server"]["name"], name)
        self.assertIs(state["status"]["online"], online)
        self.assertIs(self.window.status_by_uuid[NODE]["online"], online)

    def test_account_switch_ignores_old_success_error_and_poll_for_same_node(self):
        status = self.enqueue(self.window.refresh_status)
        success = self.enqueue(self.window.refresh_clients)
        error = self.enqueue(self.window.refresh_clients)
        self.login(self.new, "New catalog", False)
        for task, failure in ((status, None), (success, None), (error, KomariError("old error"))):
            used = self.deliver(task, error=failure)
            self.assertEqual(used.session_token, self.old.session_token)
        self.check_catalog("New catalog", False)
        self.assertEqual(self.window.server_page.subtitle.text(), "已加载 1 台服务器")

    def test_relogging_with_identical_credentials_invalidates_pending_poll(self):
        old_poll = self.enqueue(self.window.refresh_status)
        self.login(self.old, "New login", False)
        self.deliver(old_poll, online=True)
        self.check_catalog("New login", False)

    def test_newer_poll_does_not_discard_list_or_allow_its_older_status(self):
        refresh = self.enqueue(self.window.refresh_clients)
        poll = self.enqueue(self.window.refresh_status)
        self.deliver(poll, online=False)
        self.deliver(refresh, name="Updated catalog", online=True)
        self.check_catalog("Updated catalog", False)

    def test_old_poll_and_list_cannot_overwrite_newer_manual_refresh(self):
        old_poll = self.enqueue(self.window.refresh_status)
        old_list = self.enqueue(self.window.refresh_clients)
        new_list = self.enqueue(self.window.refresh_clients)
        self.deliver(new_list, name="Newest catalog", online=False)
        self.deliver(old_list, name="Stale catalog", online=True)
        self.deliver(old_poll, online=True)
        self.check_catalog("Newest catalog", False)

    def test_current_list_keeps_latest_status_when_metrics_request_fails(self):
        refresh = self.enqueue(self.window.refresh_clients)
        self.deliver(refresh, name="Updated catalog", status_error=KomariError("no metrics"))
        self.check_catalog("Updated catalog", True)

    def test_failed_login_is_not_overwritten_by_prior_refresh(self):
        old_list = self.enqueue(self.window.refresh_clients)
        self.enqueue(lambda: self.window.try_login(self.new, save=False))
        with patch.object(MainWindow, "_sync_oauth_callback"):
            self.window.on_login_failed("新账号未登录")
        self.deliver(old_list, name="Stale catalog", online=False)
        self.check_catalog("Old catalog", True)
        self.assertIn("新账号未登录", self.window.server_page.subtitle.text())

    def open_proxy(self):
        with (patch.object(self.window, "filtered_logs", return_value=[]),
              patch.object(self.window, "refresh_status")):
            self.window.open_proxy_page(self.window.server_page.clients[0])

    def test_account_switch_clears_draft_and_visible_otp_before_cloned_node_starts(self):
        self.open_proxy()
        page = self.window.proxy_page
        page.port.setValue(24680)
        page.two_fa_code.setText("123456")
        self.assertEqual(self.window.draft_configs[NODE].terminal_2fa_code, "123456")
        self.login(replace(self.new, terminal_2fa_code="654321"), "Same UUID, new login", True)
        self.assertEqual(self.window.config.terminal_2fa_code, "")
        self.assertEqual(self.window.draft_configs[NODE].terminal_2fa_code, "")
        self.assertEqual(page.two_fa_code.text(), "")
        self.assertFalse(page.two_fa_code.isUndoAvailable())
        self.open_proxy()
        self.assertEqual(page.port.value(), 24680)
        self.assertEqual(page.two_fa_code.text(), "")
        with (patch("ui.LocalSSHProxyServer") as server,
              patch.object(self.window, "proxy_log_store"),
              patch.object(self.window, "record_proxy_log"),
              patch.object(self.window, "persist_ssh_password_default")):
            page.action_btn.click()
        server.assert_called_once()
        started = server.call_args.args[0]
        self.assertEqual(started.session_token, self.new.session_token)
        self.assertEqual(started.terminal_2fa_code, "")

    def test_runtime_fallback_keeps_old_proxy_but_never_refills_its_code_after_switch(self):
        runtime = ProxyRuntime(MagicMock(), {"uuid": NODE, "name": "Old proxy"},
                               replace(self.old, terminal_2fa_code="123456"), running=True)
        self.window.proxy_servers[NODE] = runtime
        self.login(self.new, "Same UUID, new login", True)
        self.open_proxy()
        self.assertEqual(self.window.proxy_page.two_fa_code.text(), "")
        self.assertIs(self.window.proxy_servers[NODE], runtime)
        self.assertEqual(runtime.config.terminal_2fa_code, "123456")
        runtime.server.stop.assert_not_called()

    def test_login_during_port_confirmation_prevents_old_code_and_proxy_changes(self):
        self.open_proxy()
        page = self.window.proxy_page
        page.two_fa_code.setText("123456")
        port = page.port.value()
        other = ProxyRuntime(MagicMock(), {"uuid": "other", "name": "Existing proxy"},
                             replace(self.old, ssh_port=port), running=True)
        self.window.proxy_servers["other"] = other

        def reenter_gui(*args):
            self.login(self.new, "New login during confirmation", True)
            self.open_proxy()
            return True

        with (patch.object(self.window, "confirm_port_conflict", side_effect=reenter_gui) as confirm,
              patch("ui.LocalSSHProxyServer") as server):
            page.action_btn.click()
        confirm.assert_called_once()
        server.assert_not_called()
        other.server.stop.assert_not_called()
        self.assertEqual(page.two_fa_code.text(), "")

    def test_same_binding_preserves_unsubmitted_proxy_code(self):
        self.open_proxy()
        self.window.proxy_page.two_fa_code.setText("123456")
        self.login(replace(self.old, app_theme="dark"), "Same login, unrelated setting", True)
        self.open_proxy()
        self.assertEqual(self.window.proxy_page.two_fa_code.text(), "123456")


if __name__ == "__main__":
    unittest.main()
