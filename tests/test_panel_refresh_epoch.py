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
from ui import MainWindow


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


if __name__ == "__main__":
    unittest.main()
