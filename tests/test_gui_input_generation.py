"""Use real Qt key handling and the input queue with an offline terminal socket."""
import os
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtWidgets
from PyQt6.QtTest import QTest
from websocket import ABNF

from config import AgentConfig
from mcp_ui import McpPage
from terminal_sessions import TerminalManager, TerminalSession


class GuiInputGenerationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_abort_rejects_typing_and_pending_input_cannot_spill_into_next_ready(self):
        config = AgentConfig(base_url="https://panel.invalid", mcp_auto_open=False)
        log = Mock()
        log.read.return_value = {"dropped_entries": 0, "entries": []}
        manager = TerminalManager(config, log)
        self.addCleanup(manager.shutdown)
        manager.update_catalog(config, [{"uuid": "fixture"}], {})
        runtime = SimpleNamespace(manager=manager, log=log, assist=None,
                                  http=SimpleNamespace(running=True, public_access=False, url="fixture", port=1),
                                  info=lambda: {"assist": {"running": False}})
        page = McpPage(runtime, config, Mock())
        self.addCleanup(page.shutdown)
        session = TerminalSession(manager, {"uuid": "fixture"}, config, "", "test", 1, 120, 36)
        manager._sessions[session.connection_id] = session
        ws = Mock()
        session._ws = ws
        ready, first_ready, abort, aborted, resume, resumed, stop = (threading.Event() for _ in range(7))
        blocked, release_input = threading.Event(), threading.Event()

        def replay():
            yield ABNF.OPCODE_TEXT, b'{"type":"assigned","request_id":"fixture-id"}'
            ready.wait(3)
            yield ABNF.OPCODE_TEXT, b'{"type":"ready"}'
            first_ready.set()
            abort.wait(3)
            yield ABNF.OPCODE_TEXT, b'{"type":"abort"}'
            aborted.set()
            resume.wait(3)
            yield ABNF.OPCODE_TEXT, b'{"type":"ready"}'
            resumed.set()
            stop.wait(3)
            yield ABNF.OPCODE_TEXT, b'{"type":"terminate"}'

        ws.recv_data.side_effect = replay()
        reader = threading.Thread(target=session._receive_loop, daemon=True)
        reader.start()
        self.addCleanup(reader.join, 3)
        for event in (ready, abort, resume, release_input, stop):
            self.addCleanup(event.set)
        page.open_window(session.connection_id)
        window = page.windows[session.connection_id]
        # Deliberately keep the visible status stale; admission uses the actual session.
        window.timer.stop()
        self.assertIn("连接中", window.status.text())
        ready.set()
        self.assertTrue(first_ready.wait(2))
        real_send = session.send

        def delayed(raw, **kwargs):
            if raw == b"b":
                blocked.set()
                release_input.wait(3)
            return real_send(raw, **kwargs)

        with patch.object(session, "send", side_effect=delayed):
            QTest.keyClicks(window.output, "ab")
            self.assertTrue(blocked.wait(2))
            abort.set()
            self.assertTrue(aborted.wait(2))
            QTest.keyClicks(window.output, "c")
            page.refresh()
            page.connections.selectRow(0)
            interrupt = next(button for button in page.findChildren(QtWidgets.QPushButton)
                             if button.text() == "Ctrl+C 中断")
            interrupt.click()
            self.assertIn("尚未就绪", window.input_notice.text())
            resume.set()
            self.assertTrue(resumed.wait(2))
            release_input.set()
            QTest.keyClicks(window.output, "d")

            def binary_writes():
                return [call.args[0] for call in ws.send.call_args_list
                        if call.kwargs.get("opcode") == ABNF.OPCODE_BINARY]

            deadline = time.monotonic() + 2
            while len(binary_writes()) < 2 and time.monotonic() < deadline:
                QTest.qWait(5)
            self.assertEqual(binary_writes(), [b"a", b"d"])
            self.assertEqual([call.args[0] for call in session.send.call_args_list], [b"a", b"b", b"d"])


if __name__ == "__main__":
    unittest.main()
