"""Offline Qt checks for the panel's recoverable-session chooser."""
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtWidgets

from config import AgentConfig
from mcp_ui import RecoverableSessionsDialog, terminal_tile_rects
from terminal_sessions import TerminalRecoveryAuthError, TerminalRecoveryUnsupported


ID = "abcdef01should-never-be-rendered"
OTHER_ID = "abcdefghother-disconnected-session"


class FakePage(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self._closed = False
        self.config = AgentConfig(base_url="https://panel.example", session_token="local-test-session")
        self.servers = QtWidgets.QComboBox(self)
        self.servers.addItem("甲", "node-1")
        self.servers.addItem("乙", "node-2")
        self.label = QtWidgets.QLineEdit("保留这个备注", self)
        self.notice = QtWidgets.QLabel(self)
        self._shown = set()
        self.pending = []
        self.open_window = Mock()
        self.runtime = SimpleNamespace(
            http=SimpleNamespace(running=True),
            manager=SimpleNamespace(config=self.config,
                                    list_recoverable=Mock(return_value=[]),
                                    resume_recoverable=Mock(),
                                    terminate_recoverable=Mock(return_value=True)),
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
        self.assertIn("没有可恢复", self.dialog.status.text())
        self.manager.list_recoverable.side_effect = TerminalRecoveryAuthError(ID)
        self.dialog.refresh_btn.click()
        self.page.finish_task()
        self.assertIn("没有权限", self.dialog.status.text())
        self.assertNotIn(ID, self.dialog.status.text())
        self.assertTrue(self.dialog.refresh_btn.isEnabled())
        self.manager.list_recoverable.side_effect = TerminalRecoveryUnsupported()
        self.dialog.refresh_btn.click()
        self.page.finish_task()
        self.assertIn("不支持", self.dialog.status.text())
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
            "node-1", ID, label="保留这个备注", actor="gui",
        )
        self.page.open_window.assert_called_once_with("local-window-id")
        self.assertIn("等待原终端", self.page.notice.text())
        self.manager.list_recoverable.return_value = []
        self.page.finish_task()
        self.assertEqual(self.manager.list_recoverable.call_count, 2)
        self.assertEqual(table.rowCount(), 0)
        self.assertIn("等待原终端", self.dialog.status.text())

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
        self.manager.terminate_recoverable.assert_called_once_with("node-1", ID, actor="gui")
        self.page.finish_task()
        self.assertIn("未终止任何", self.dialog.status.text())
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
        self.manager.list_recoverable.assert_called_once_with("node-1")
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

    def test_closed_dialog_does_not_open_window_after_pending_resume(self):
        self.populate()
        self.manager.resume_recoverable.return_value = {
            "connection": {"connection_id": "local-window-id", "status": "connecting"},
        }
        self.dialog.resume_btn.click()
        self.dialog.reject()
        self.page.finish_task()
        self.page.open_window.assert_not_called()
        self.assertFalse(self.page.pending)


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
