"""Offline Qt checks for the panel's recoverable-session chooser."""
from dataclasses import replace
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtWidgets

from config import AgentConfig
from mcp_ui import McpPage, RecoverableSessionsDialog, terminal_tile_rects
from terminal_sessions import (TerminalRecoveryAuthError, TerminalRecoveryNodeOffline,
                               TerminalRecoveryNodeStatusUnknown, TerminalRecoveryOutcomeUnknown,
                               TerminalRecoveryUnsupported)


ID = "abcdef01should-never-be-rendered"
OTHER_ID = "abcdefghother-disconnected-session"


class FakePage(QtWidgets.QWidget):
    watch_recovery = McpPage.watch_recovery
    on_session_changed = McpPage.on_session_changed

    def __init__(self):
        super().__init__()
        self._closed = False
        self._busy = False
        self.config = AgentConfig(base_url="https://panel.example", session_token="local-test-session")
        self.servers = QtWidgets.QComboBox(self)
        self.servers.addItem("甲", "node-1")
        self.servers.addItem("乙", "node-2")
        self.label = QtWidgets.QLineEdit("保留这个备注", self)
        self.two_fa = QtWidgets.QLineEdit(self)
        self.notice = QtWidgets.QLabel(self)
        self.auto_open = QtWidgets.QCheckBox(self)
        self._recovery_watches = {}
        self._shown = set()
        self.pending = []
        self.open_window = Mock()
        self.refresh = Mock()
        self._check_recovery_dialog = Mock()
        self.state = {"connection_id": "local-window-id", "status": "connecting", "resumed_from_panel": True}
        self.runtime = SimpleNamespace(
            http=SimpleNamespace(running=True),
            assist=SimpleNamespace(running=True),
            manager=SimpleNamespace(config=self.config,
                                    recovery_generation=Mock(return_value=4),
                                    connect=Mock(return_value={"message": "连接请求已提交"}),
                                    list_recoverable=Mock(return_value=[]),
                                    resume_recoverable=Mock(),
                                    terminate_recoverable=Mock(return_value=True),
                                    get=Mock(return_value=SimpleNamespace(snapshot=self.state.copy))),
        )

    def run_task(self, work, done):
        self.pending.append((work, done))

    def finish_task(self):
        work, done = self.pending.pop(0)
        done(work())


class RecoveryDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.page = FakePage()
        self.manager = self.page.runtime.manager
        self.dialog = RecoverableSessionsDialog(self.page, "node-1", "甲")
        self.dialog.show()

    def tearDown(self):
        if self.dialog._active:
            self.dialog.reject()
        self.page.deleteLater()
        self.app.processEvents()

    def populate(self, include_other=True):
        self.manager.list_recoverable.return_value = [
            {"uuid": "node-1", "request_id": ID, "agent_connected": True},
            {"uuid": "node-1", "request_id": OTHER_ID, "agent_connected": False},
        ][:2 if include_other else 1]
        self.dialog.refresh_btn.click()
        self.assertEqual(len(self.page.pending), 1)
        self.page.finish_task()
        self.dialog.sessions.selectRow(0)

    def test_explicit_refresh_empty_unsupported_auth_distinct(self):
        self.assertFalse(self.page.pending)
        self.assertFalse(self.dialog.resume_btn.isEnabled())
        self.dialog.refresh_btn.click()
        self.assertFalse(self.dialog.refresh_btn.isEnabled())
        self.page.finish_task()
        self.assertIn("没有可恢复", self.dialog.list_status.text())
        self.manager.list_recoverable.side_effect = TerminalRecoveryAuthError(ID)
        self.dialog.refresh_btn.click()
        self.page.finish_task()
        self.assertIn("没有权限", self.dialog.list_status.text())
        self.assertNotIn(ID, self.dialog.list_status.text())
        self.assertTrue(self.dialog.refresh_btn.isEnabled())
        self.manager.list_recoverable.side_effect = TerminalRecoveryUnsupported()
        self.dialog.refresh_btn.click()
        self.page.finish_task()
        self.assertIn("不支持", self.dialog.list_status.text())
        self.assertFalse(self.dialog.resume_btn.isEnabled())

    def test_resume_existing_window_and_refresh_uses_original_target(self):
        self.populate()
        table = self.dialog.sessions
        item = table.item(0, 0)
        self.assertEqual(item.text(), ID[:8] + "…")
        self.assertEqual(item.toolTip(), item.text())
        self.assertEqual(item.data(QtCore.Qt.ItemDataRole.UserRole), ID)
        self.assertEqual(table.item(0, 1).text(), "已连接")
        self.assertEqual(table.item(1, 1).text(), "等待重连")
        self.manager.resume_recoverable.return_value = {
            "connection": {"connection_id": "local-window-id", "status": "connecting"},
        }
        self.dialog.resume_btn.click()
        self.assertFalse(self.dialog.terminate_btn.isEnabled())
        self.page.finish_task()
        self.manager.resume_recoverable.assert_called_once_with(
            "node-1", ID, label="保留这个备注", actor="gui", expected_epoch=4,
        )
        self.page.open_window.assert_called_once_with("local-window-id")
        self.assertIn("等待原终端", self.page.notice.text())
        self.manager.list_recoverable.return_value = []
        self.page.finish_task()
        self.assertEqual(self.manager.list_recoverable.call_count, 2)
        self.assertEqual(table.rowCount(), 0)
        self.assertIn("等待原终端", self.dialog.status.text())

    def test_terminal_end_during_list_refresh_is_not_overwritten(self):
        self.populate()
        self.manager.resume_recoverable.return_value = {"connection": self.page.state.copy()}
        self.dialog.resume_btn.click()
        self.page.finish_task()
        self.assertIn("等待原终端", self.dialog.status.text())
        self.page.state.update(status="disconnected", close_reason="recoverable_unavailable")
        # A previously queued signal can carry a stale connecting snapshot.
        self.page.on_session_changed(self.manager.resume_recoverable.return_value["connection"])
        self.assertIn("未新建终端", self.page.notice.text())
        self.manager.list_recoverable.return_value = []
        self.page.finish_task()
        self.assertIn("未新建终端", self.dialog.status.text())
        self.assertIn("没有可恢复", self.dialog.list_status.text())
        self.assertFalse(self.page._recovery_watches)

    def test_terminate_only_after_single_confirmation_and_refresh(self):
        self.populate()
        with patch.object(self.dialog, "_confirm_termination", return_value=False) as confirm:
            self.dialog.terminate_btn.click()
        confirm.assert_called_once_with(ID[:8] + "…")
        self.assertFalse(self.page.pending)
        self.manager.terminate_recoverable.assert_not_called()
        self.manager.terminate_recoverable.return_value = False
        with patch.object(self.dialog, "_confirm_termination", return_value=True):
            self.dialog.terminate_btn.click()
        self.page.finish_task()
        self.manager.terminate_recoverable.assert_called_once_with("node-1", ID, actor="gui", expected_epoch=4)
        self.page.finish_task()
        self.assertIn("未终止任何", self.dialog.status.text())
        self.assertNotIn(ID, self.dialog.status.text())

    def test_uncertain_termination_is_not_retried_and_clears_selection(self):
        self.populate()
        self.manager.terminate_recoverable.side_effect = TerminalRecoveryOutcomeUnknown(ID)
        with patch.object(self.dialog, "_confirm_termination", return_value=True):
            self.dialog.terminate_btn.click()
        self.page.finish_task()
        self.manager.terminate_recoverable.assert_called_once_with("node-1", ID, actor="gui", expected_epoch=4)
        self.assertFalse(self.page.pending)
        self.assertFalse(self.dialog.terminate_btn.isEnabled())
        self.assertIn("结果不明", self.dialog.status.text())
        self.assertNotIn(ID, self.dialog.status.text())

    def test_offline_resume_points_to_server_refresh_without_retries_or_fallback(self):
        self.populate()
        self.manager.resume_recoverable.side_effect = TerminalRecoveryNodeOffline(ID)
        self.dialog.resume_btn.click()
        self.page.finish_task()
        self.manager.resume_recoverable.assert_called_once_with(
            "node-1", ID, label="保留这个备注", actor="gui", expected_epoch=4,
        )
        self.manager.list_recoverable.assert_called_once_with("node-1", expected_epoch=4)
        self.page.open_window.assert_not_called()
        self.assertFalse(self.page.pending)
        self.assertEqual(self.dialog._selection(), ID)
        self.assertIn("刷新服务器", self.dialog.status.text())
        self.assertIn("等节点上线", self.page.notice.text())
        self.assertNotIn("刷新列表", self.dialog.status.text())
        self.assertNotIn(ID, self.dialog.status.text())

    def test_unknown_node_status_preserves_selection_and_does_not_retry(self):
        self.populate()
        self.manager.resume_recoverable.side_effect = TerminalRecoveryNodeStatusUnknown(ID)
        self.dialog.resume_btn.click()
        self.page.finish_task()
        self.manager.resume_recoverable.assert_called_once()
        self.manager.list_recoverable.assert_called_once()
        self.manager.connect.assert_not_called()
        self.page.open_window.assert_not_called()
        self.assertFalse(self.page.pending)
        self.assertEqual(self.dialog._selection(), ID)
        self.assertIn("无法确认节点已上线", self.dialog.status.text())
        self.assertIn("刷新服务器", self.page.notice.text())
        self.assertNotIn(ID, self.dialog.status.text())

    def test_local_window_limit_keeps_the_row_and_gives_local_remedy(self):
        from terminal_sessions import TerminalWindowLimit

        self.populate()
        self.manager.resume_recoverable.side_effect = TerminalWindowLimit(ID)
        self.dialog.resume_btn.click()
        self.page.finish_task()
        self.manager.resume_recoverable.assert_called_once()
        self.manager.list_recoverable.assert_called_once()
        self.assertEqual(self.dialog._selection(), ID)
        self.assertIn("窗口上限", self.dialog.status.text())
        self.assertNotIn(ID, self.dialog.status.text())

    def test_switch_during_confirmation_aborts_action(self):
        self.populate()
        def confirm(*_):
            self.page.servers.setCurrentIndex(1)
            return True
        with patch.object(self.dialog, "_confirm_termination", side_effect=confirm):
            self.dialog.terminate_btn.click()
        self.assertFalse(self.page.pending)
        self.manager.terminate_recoverable.assert_not_called()

    def test_ignore_list_result_after_server_changes(self):
        self.manager.list_recoverable.return_value = [{"uuid": "node-1", "request_id": ID, "agent_connected": True}]
        self.dialog.refresh_btn.click()
        self.page.servers.setCurrentIndex(1)
        self.page.finish_task()
        self.manager.list_recoverable.assert_called_once_with("node-1", expected_epoch=4)
        self.assertEqual(self.dialog.sessions.rowCount(), 0)
        self.assertFalse(self.dialog.terminate_btn.isEnabled())

    def test_pending_action_refused_after_account_changes(self):
        self.populate()
        self.dialog.resume_btn.click()
        self.manager.config = AgentConfig(base_url="https://panel.example", session_token="local-test-session",
                                          extra_cookies="auth_context=different-account")
        self.page.finish_task()
        self.manager.resume_recoverable.assert_not_called()
        self.assertIn("没有权限", self.dialog.status.text())

    def test_pre_dispatch_termination_refused_after_service_restart(self):
        self.populate()
        with patch.object(self.dialog, "_confirm_termination", return_value=True):
            self.dialog.terminate_btn.click()
        self.assertEqual(len(self.page.pending), 1)
        self.manager.recovery_generation.return_value += 2
        self.page.finish_task()
        self.manager.terminate_recoverable.assert_not_called()
        self.assertIn("服务状态已改变", self.page.notice.text())

    def test_closed_dialog_reports_ready_without_opening_a_window(self):
        self.populate()
        self.manager.resume_recoverable.return_value = {
            "connection": {"connection_id": "local-window-id", "status": "connecting"},
        }
        self.page.auto_open.setChecked(True)
        self.dialog.resume_btn.click()
        self.dialog.reject()
        self.page.finish_task()
        self.page.open_window.assert_not_called()
        self.assertFalse(self.page.pending)
        self.assertIn("等待原终端", self.page.notice.text())
        self.page.state.update(status="connected")
        self.page.on_session_changed(self.page.state.copy())
        self.page.open_window.assert_not_called()
        self.assertIn("已恢复原终端", self.page.notice.text())
        self.assertFalse(self.page._recovery_watches)

    def test_account_change_hides_pending_result(self):
        self.populate()
        self.manager.resume_recoverable.return_value = {"connection": self.page.state.copy()}
        self.dialog.resume_btn.click()
        self.page.finish_task()
        self.page.notice.clear()
        self.page.config = AgentConfig(base_url="https://different-panel.example")
        self.page.state.update(status="connected")
        self.page.on_session_changed(self.page.state.copy())
        self.assertFalse(self.page.notice.text())
        self.assertFalse(self.page._recovery_watches)


class NewConnectionScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.page = FakePage()
        self.page.two_fa.setText("test-code")
        self.manager = self.page.runtime.manager
        self.addCleanup(self.page.deleteLater)

    def test_queued_fresh_connect_does_not_send_code_to_another_account(self):
        McpPage.connect_terminal(self.page)
        self.assertFalse(self.page.two_fa.text())
        self.assertEqual(len(self.page.pending), 1)
        config = AgentConfig(base_url=self.page.config.base_url, session_token="another-account")
        self.page.config = self.manager.config = config
        self.manager.recovery_generation.return_value += 1
        self.page.finish_task()
        self.manager.connect.assert_not_called()
        self.assertFalse(self.page.notice.text())

    def test_fresh_connect_passes_captured_epoch_and_suppresses_stale_success(self):
        def finish_after_restart(*args, **kwargs):
            self.manager.recovery_generation.return_value += 2
            return {"message": "旧连接不应显示成功"}
        self.manager.connect.side_effect = finish_after_restart
        McpPage.connect_terminal(self.page)
        self.page.finish_task()
        self.manager.connect.assert_called_once_with(
            "node-1", label="保留这个备注", two_fa_code="test-code", actor="gui", expected_epoch=4,
        )
        self.assertFalse(self.page.notice.text())

    def test_unsent_code_is_cleared_on_account_or_panel_change(self):
        for field, value in (("session_token", "new-account"),
                             ("base_url", "https://new-panel.example")):
            with self.subTest(field=field):
                self.manager.connect.reset_mock()
                self.page.two_fa.setText("test-code")
                config = replace(self.page.config, **{field: value})
                self.manager.config = config
                self.manager.recovery_generation.return_value += 1
                McpPage.load_config(self.page, config)
                self.assertFalse(self.page.two_fa.text())
                self.assertEqual(self.page.label.text(), "保留这个备注")
                McpPage.connect_terminal(self.page)
                self.page.finish_task()
                self.manager.connect.assert_called_once_with(
                    "node-1", label="保留这个备注", two_fa_code="", actor="gui",
                    expected_epoch=self.manager.recovery_generation.return_value,
                )

    def test_preference_update_keeps_unsent_code_for_same_login(self):
        config = replace(self.page.config, mcp_auto_open=not self.page.config.mcp_auto_open)
        self.manager.config = config
        McpPage.load_config(self.page, config)
        self.assertEqual(self.page.two_fa.text(), "test-code")
        self.assertEqual(self.page.auto_open.isChecked(), config.mcp_auto_open)

    def test_stopped_service_does_not_schedule_or_consume_code(self):
        self.page.runtime.http.running = False
        McpPage.connect_terminal(self.page)
        self.assertFalse(self.page.pending)
        self.assertEqual(self.page.two_fa.text(), "test-code")


class WindowLayoutTests(unittest.TestCase):
    def test_grid_fits_negative_origin_without_overlap(self):
        area = QtCore.QRect(-1920, 40, 1920, 1040)
        minimum = QtCore.QSize(680, 440)
        rectangles = terminal_tile_rects(area, 4, minimum)
        self.assertEqual(len(rectangles), 4)
        for i, current in enumerate(rectangles):
            self.assertTrue(area.contains(current))
            self.assertGreaterEqual(current.width(), minimum.width())
            self.assertGreaterEqual(current.height(), minimum.height())
            self.assertFalse(any(current.intersects(other) for other in rectangles[:i]))

    def test_too_small_leaves_layout_unchanged(self):
        self.assertEqual(terminal_tile_rects(QtCore.QRect(0, 0, 1280, 720), 2, QtCore.QSize(680, 440)), [])


if __name__ == "__main__":
    unittest.main()
