"""MCP settings, independent terminal windows and shared SSH assistance."""
from __future__ import annotations

import codecs
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import queue
import re
import threading
from typing import Any, Callable
from weakref import ReferenceType, ref

from PyQt6 import QtCore, QtGui, QtWidgets

from config import AgentConfig, generate_mcp_password
from mcp_server import McpRuntime, agent_instructions, validate_password, validate_public_url
from terminal_sessions import (ACTIVE_STATES, CLOSE_REASONS, KEYS, STATUS_LABELS, TerminalError, TerminalManager,
                               TerminalRecoveryAuthError, TerminalRecoveryNodeOffline,
                               TerminalRecoveryNodeStatusUnknown, TerminalRecoveryOutcomeUnknown,
                               TerminalRecoveryUnsupported, TerminalWindowLimit)
from ui_controls import AppCheckBox, AppComboBox, AppLineEdit, AppPlainTextEdit, AppSpinBox, FramelessWindow, TitleBar


def button(text: str, kind: str = "") -> QtWidgets.QPushButton:
    widget = QtWidgets.QPushButton(text)
    widget.setAutoDefault(False)
    if kind:
        widget.setObjectName(kind)
    return widget


def number(value: int, minimum: int, maximum: int) -> QtWidgets.QSpinBox:
    widget = AppSpinBox()
    widget.setRange(minimum, maximum)
    widget.setValue(value)
    return widget


def readonly() -> QtWidgets.QPlainTextEdit:
    widget = AppPlainTextEdit()
    widget.setReadOnly(True)
    font = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)
    font.setPointSize(10)
    widget.setFont(font)
    return widget


def table(headers: list[str]) -> QtWidgets.QTableWidget:
    widget = QtWidgets.QTableWidget(0, len(headers))
    widget.setHorizontalHeaderLabels(headers)
    widget.verticalHeader().hide()
    widget.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
    widget.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
    widget.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
    widget.setAlternatingRowColors(True)
    widget.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
    widget.verticalHeader().setDefaultSectionSize(34)
    return widget


def terminal_tile_rects(area: QtCore.QRect, count: int, minimum: QtCore.QSize) -> list[QtCore.QRect]:
    """Fit the entire visible set or leave it unchanged on an undersized screen."""
    if count < 2:
        return []
    choices = []
    for cols in range(1, count + 1):
        rows = (count + cols - 1) // cols
        width, height = area.width() // cols, area.height() // rows
        if width >= max(1, minimum.width()) and height >= max(1, minimum.height()):
            choices.append((rows * cols - count, abs(width / height - 1.55), cols, rows))
    if not choices:
        return []
    _, _, cols, rows = min(choices)
    result = []
    for n in range(count):
        row, col = divmod(n, cols)
        left, right = area.width() * col // cols, area.width() * (col + 1) // cols
        top, bottom = area.height() * row // rows, area.height() * (row + 1) // rows
        result.append(QtCore.QRect(area.x() + left, area.y() + top, right - left, bottom - top))
    return result


def password_row(value: str):
    edit = AppLineEdit(value)
    edit.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
    edit.setMinimumWidth(160)
    show = button("显示")
    show.setCheckable(True)
    show.toggled.connect(lambda checked: edit.setEchoMode(
        QtWidgets.QLineEdit.EchoMode.Normal if checked else QtWidgets.QLineEdit.EchoMode.Password))
    regenerate = button("随机生成")
    regenerate.clicked.connect(lambda: edit.setText(generate_mcp_password()))
    container = QtWidgets.QWidget()
    layout = QtWidgets.QHBoxLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(edit, 1)
    layout.addWidget(show)
    layout.addWidget(regenerate)
    return container, edit


# 错误标红、重连中标黄；其余状态沿用默认文字颜色。
STATUS_COLORS = {"error": "#ff7d7d", "reconnecting": "#e6b422"}
INPUT_NOTICE_MS = 3500


def fill_table(widget: QtWidgets.QTableWidget, rows: list[list[Any]], *,
               status_column: int | None = None,
               status_values: list[str] | None = None) -> None:
    selected = widget.item(widget.currentRow(), 0)
    identity = selected.data(QtCore.Qt.ItemDataRole.UserRole) if selected else None
    widget.setRowCount(len(rows))
    for index, row in enumerate(rows):
        raw_status = ""
        if status_values is not None and index < len(status_values):
            raw_status = status_values[index]
        for column, value in enumerate(row[1:]):
            item = QtWidgets.QTableWidgetItem(str(value if value is not None else "—"))
            item.setToolTip(item.text())
            item.setData(QtCore.Qt.ItemDataRole.UserRole, row[0])
            if status_column is not None and column == status_column:
                color = STATUS_COLORS.get(raw_status)
                if color:
                    item.setForeground(QtGui.QColor(color))
            widget.setItem(index, column, item)
        if row[0] == identity:
            widget.selectRow(index)


def selected_id(widget: QtWidgets.QTableWidget) -> str | None:
    item = widget.item(widget.currentRow(), 0)
    return item.data(QtCore.Qt.ItemDataRole.UserRole) if item else None


def update_combo(widget: QtWidgets.QComboBox, items: list[tuple[str, str]]) -> None:
    previous_items = [(widget.itemText(i), widget.itemData(i)) for i in range(widget.count())]
    if items == previous_items:
        return
    selected = widget.currentData()
    widget.clear()
    for label, identity in items:
        widget.addItem(label, identity)
    if (index := widget.findData(selected)) >= 0:
        widget.setCurrentIndex(index)


class TerminalPreview(AppPlainTextEdit):
    input_requested = QtCore.pyqtSignal(bytes)
    key_requested = QtCore.pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setMaximumBlockCount(5000)
        self.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_InputMethodEnabled, True)
        self._preedit = QtWidgets.QLabel(self.viewport())
        self._preedit.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self._preedit.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._preedit.setAutoFillBackground(True)
        self._preedit.hide()

    def inputMethodQuery(self, query):
        queries = QtCore.Qt.InputMethodQuery
        if query == queries.ImEnabled:
            return True
        if query in {queries.ImSurroundingText, queries.ImCurrentSelection,
                     queries.ImTextBeforeCursor, queries.ImTextAfterCursor}:
            return ""
        if query in {queries.ImCursorPosition, queries.ImAnchorPosition, queries.ImAbsolutePosition}:
            return 0
        if query == queries.ImCursorRectangle:
            cursor = QtGui.QTextCursor(self.document())
            cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
            return self.cursorRect(cursor).translated(self.viewport().pos())
        return super().inputMethodQuery(query)

    def event(self, event) -> bool:
        if event.type() == QtCore.QEvent.Type.KeyPress and event.key() in {QtCore.Qt.Key.Key_Tab, QtCore.Qt.Key.Key_Backtab}:
            self.keyPressEvent(event)
            return True
        return super().event(event)

    def keyPressEvent(self, event) -> None:
        key = event.key()
        modifiers = event.modifiers()
        ctrl = bool(modifiers & QtCore.Qt.KeyboardModifier.ControlModifier)
        shift = bool(modifiers & QtCore.Qt.KeyboardModifier.ShiftModifier)
        if ctrl and shift and key == QtCore.Qt.Key.Key_C:
            self.copy()
        elif ctrl and key == QtCore.Qt.Key.Key_V:
            text = QtWidgets.QApplication.clipboard().text()
            if text:
                self.input_requested.emit(text.encode("utf-8"))
        elif ctrl and QtCore.Qt.Key.Key_A <= key <= QtCore.Qt.Key.Key_Z:
            self.key_requested.emit("Ctrl+" + chr(key))
        else:
            names = {
                QtCore.Qt.Key.Key_Return: "Enter", QtCore.Qt.Key.Key_Enter: "Enter",
                QtCore.Qt.Key.Key_Tab: "Tab", QtCore.Qt.Key.Key_Backtab: "Shift+Tab",
                QtCore.Qt.Key.Key_Escape: "Escape", QtCore.Qt.Key.Key_Backspace: "Backspace",
                QtCore.Qt.Key.Key_Delete: "Delete", QtCore.Qt.Key.Key_Up: "Up", QtCore.Qt.Key.Key_Down: "Down",
                QtCore.Qt.Key.Key_Left: "Left", QtCore.Qt.Key.Key_Right: "Right",
                QtCore.Qt.Key.Key_Home: "Home", QtCore.Qt.Key.Key_End: "End",
                QtCore.Qt.Key.Key_PageUp: "PageUp", QtCore.Qt.Key.Key_PageDown: "PageDown",
            }
            if key in names:
                self.key_requested.emit(names[key])
            elif event.text():
                prefix = b"\x1b" if modifiers & QtCore.Qt.KeyboardModifier.AltModifier else b""
                self.input_requested.emit(prefix + event.text().encode("utf-8"))
        event.accept()

    def inputMethodEvent(self, event) -> None:
        if event.commitString():
            self.input_requested.emit(event.commitString().encode("utf-8"))
        self._preedit.setText(event.preeditString())
        if event.preeditString():
            palette = self.palette()
            palette.setColor(QtGui.QPalette.ColorRole.Window, palette.color(QtGui.QPalette.ColorRole.Base))
            palette.setColor(QtGui.QPalette.ColorRole.WindowText, palette.color(QtGui.QPalette.ColorRole.Text))
            self._preedit.setPalette(palette)
            self._preedit.setFont(self.font())
            self._preedit.adjustSize()
            rect = self.inputMethodQuery(QtCore.Qt.InputMethodQuery.ImCursorRectangle)
            point = self.viewport().mapFrom(self, rect.topLeft())
            self._preedit.move(max(0, min(point.x(), self.viewport().width() - self._preedit.width())),
                               max(0, min(point.y(), self.viewport().height() - self._preedit.height())))
        self._preedit.setVisible(bool(event.preeditString()))
        event.accept()


class TerminalWindow(FramelessWindow):
    def __init__(self, page: "McpPage", connection_id: str):
        super().__init__()
        self.page = page
        self.connection_id = connection_id
        self.cursor = 0
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._escape_pending = ""
        self.resize(960, 620)
        self.setMinimumSize(680, 440)
        self.setObjectName("McpTerminalWindow")
        self.setWindowIcon(page.window().windowIcon())
        self.title_bar = TitleBar(self, show_theme=False)
        self.windowTitleChanged.connect(self.title_bar.title.setText)
        self.status = QtWidgets.QLabel()
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.output = TerminalPreview()
        self.output.input_requested.connect(lambda raw: page.queue_input(connection_id, raw))
        self.output.key_requested.connect(lambda key: page.queue_input(connection_id, KEYS[key], key))
        details = button("连接详情")
        details.clicked.connect(lambda: page.show_connection_details(connection_id))
        export = button("导出保留的输出")
        export.clicked.connect(self.export_output)
        top = QtWidgets.QHBoxLayout()
        top.addWidget(self.status, 1)
        top.addWidget(details)
        top.addWidget(export)
        content = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(content)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.addLayout(top)
        self.input_notice = QtWidgets.QLabel()
        self.input_notice.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.input_notice.setWordWrap(True)
        self.input_notice.hide()
        self.input_notice_timer = QtCore.QTimer(self)
        self.input_notice_timer.setSingleShot(True)
        self.input_notice_timer.timeout.connect(self.input_notice.hide)
        layout.addWidget(self.input_notice)
        layout.addWidget(self.output, 1)
        shell = QtWidgets.QFrame()
        shell.setObjectName("AppShell")
        shell_layout = QtWidgets.QVBoxLayout(shell)
        shell_layout.setContentsMargins(1, 1, 1, 1)
        shell_layout.setSpacing(0)
        shell_layout.addWidget(self.title_bar)
        shell_layout.addWidget(content, 1)
        root = QtWidgets.QWidget()
        root.setObjectName("Root")
        root_layout = QtWidgets.QVBoxLayout(root)
        root_layout.setContentsMargins(8, 8, 8, 8)
        root_layout.addWidget(shell)
        self.setCentralWidget(root)
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.poll)

    def show_input_notice(self, message: str) -> None:
        self.input_notice.setText(message)
        self.input_notice.show()
        self.input_notice_timer.start(INPUT_NOTICE_MS)

    def poll(self) -> None:
        try:
            session = self.page.runtime.manager.get(self.connection_id)
            state = session.snapshot()
            self.setWindowTitle(f"{state['label']} · {self.connection_id[:8]}")
            label = STATUS_LABELS.get(state["status"], state["status"])
            if state["status"] not in ACTIVE_STATES:
                if reason := CLOSE_REASONS.get(state.get("close_reason")):
                    label += f"（{reason}）"
            rtt = state.get("heartbeat_rtt_ms")
            latency = f" · Agent 往返 {rtt} ms" if rtt is not None else ""
            self.status.setText(f"{label} · {state['server'].get('name', '')} · 协助者 {len(state['collaborators'])} · 收 {state['bytes_received']} B / 发 {state['bytes_sent']} B{latency}")
            self.status.setStyleSheet(f"color: {STATUS_COLORS[state['status']]};"
                                      if state["status"] in STATUS_COLORS else "")
            result = session.output.read(self.cursor, max_bytes=32768)
            if result["dropped_bytes"]:
                self.output.appendPlainText(f"\n[较早的 {result['dropped_bytes']} 字节已滚动淘汰]\n")
                self.decoder.reset()
            self.cursor = result["next_cursor"]
            if result["data"]:
                text = self._escape_pending + self.decoder.decode(result["data"])
                self._escape_pending = ""
                # Preserve incomplete escape sequences across WebSocket/read chunk boundaries.
                last_escape = text.rfind("\x1b")
                if last_escape >= 0 and re.fullmatch(r"\x1b(?:\[[0-?]*[ -/]*|\][^\x07]*|)", text[last_escape:]):
                    self._escape_pending = text[last_escape:][-4096:]
                    text = text[:last_escape]
                text = re.sub(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-_])", "", text)
                text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
                text = text.replace("\r\n", "\n").replace("\r", "\n")
                bar = self.output.verticalScrollBar()
                follow = bar.value() >= bar.maximum() - 5
                cursor = QtGui.QTextCursor(self.output.document())
                cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
                cursor.insertText(text)
                if follow:
                    bar.setValue(bar.maximum())
        except TerminalError as exc:
            self.status.setText(str(exc))
            self.timer.stop()

    def export_output(self) -> None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出保留的终端原始输出", f"terminal-{self.connection_id[:8]}.txt", "Text (*.txt);;Raw bytes (*.bin)")
        if not path:
            return
        try:
            output = self.page.runtime.manager.get(self.connection_id).output
            with output.condition:
                data = bytes(output.data)
            Path(path).write_bytes(data)
            self.page.runtime.log.add("terminal_output_exported", actor="gui", connection_id=self.connection_id, bytes=len(data))
        except (OSError, TerminalError) as exc:
            self.page.show_error(str(exc))

    def showEvent(self, event) -> None:
        self.timer.start()
        self.poll()
        super().showEvent(event)
        self.output.setFocus(QtCore.Qt.FocusReason.OtherFocusReason)

    def closeEvent(self, event) -> None:
        self.timer.stop()
        event.accept()


def recovery_binding(config: AgentConfig) -> bytes:
    """Compare panel/login identity without storing or displaying credentials in the chooser."""
    identity = f"{config.base_url}\0{config.cookie_header()}".encode("utf-8")
    return sha256(identity).digest()


class RecoverableSessionsDialog(QtWidgets.QDialog):
    def __init__(self, page: "McpPage", server_uuid: str, server_name: str):
        super().__init__(page)
        self.page = page
        self.server_uuid = server_uuid
        self._server_name = server_name
        self._manager = page.runtime.manager
        self._binding = recovery_binding(page.config)
        self._epoch = self._manager.recovery_generation()
        self._active = True
        self._busy = False
        self._unsupported = False
        self._action_status_token = None
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("可恢复的终端会话")
        self.resize(540, 360)
        self.finished.connect(self._finish)
        layout = QtWidgets.QVBoxLayout(self)
        heading = QtWidgets.QLabel(f"服务器：{server_name}")
        heading.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        heading.setWordWrap(True)
        self.list_status = QtWidgets.QLabel("点击「刷新列表」查看此服务器上由当前账号保留的会话。")
        self.status = QtWidgets.QLabel()
        self.status.hide()
        for label in (self.list_status, self.status):
            label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
            label.setWordWrap(True)
        self.sessions = table(["会话标识（缩写）", "Agent 状态"])
        self.sessions.itemSelectionChanged.connect(self._update_buttons)
        self.refresh_btn = button("刷新列表")
        self.refresh_btn.clicked.connect(self.refresh_list)
        self.resume_btn = button("恢复选中", "Primary")
        self.resume_btn.clicked.connect(self.resume_selected)
        self.terminate_btn = button("终止选中", "Danger")
        self.terminate_btn.clicked.connect(self.terminate_selected)
        close_btn = button("关闭")
        close_btn.clicked.connect(self.reject)
        actions = QtWidgets.QHBoxLayout()
        for widget in (self.refresh_btn, self.resume_btn, self.terminate_btn):
            actions.addWidget(widget)
        actions.addStretch(1)
        actions.addWidget(close_btn)
        layout.addWidget(heading)
        layout.addWidget(self.status)
        layout.addWidget(self.list_status)
        layout.addWidget(self.sessions, 1)
        layout.addLayout(actions)
        self._update_buttons()

    def _finish(self) -> None:
        self._active = False

    def _same_page_account(self) -> bool:
        return (not self.page._closed and self.page.runtime.manager is self._manager
                and recovery_binding(self.page.config) == self._binding)

    def _current(self) -> bool:
        return (self._active and self._same_page_account() and self.page.runtime.http.running
                and self.page.servers.currentData() == self.server_uuid
                and self._manager.recovery_generation() == self._epoch)

    def _selection(self) -> str | None:
        return selected_id(self.sessions) if self.sessions.selectionModel().hasSelection() else None

    def _update_buttons(self) -> None:
        usable = not self._busy and not self._unsupported
        selected = usable and bool(self._selection())
        self.refresh_btn.setEnabled(usable)
        self.resume_btn.setEnabled(selected)
        self.terminate_btn.setEnabled(selected)

    def _set_action_status(self, message: str) -> None:
        self.status.setText(message)
        self.status.setVisible(bool(message))

    def _run(self, action: Callable, callback: Callable, *, text: str, modifying: bool = False) -> None:
        if self._busy or self._unsupported or not self._current():
            return
        self._busy = True
        if modifying:
            self._action_status_token = object()
            self._set_action_status(text)
        else:
            self.list_status.setText(text)
        self._update_buttons()
        manager, binding, epoch = self._manager, self._binding, self._epoch

        def work():
            # No widget access on the worker thread. The manager also revalidates the target.
            if recovery_binding(manager.config) != binding:
                return "auth", None
            if manager.recovery_generation() != epoch:
                return "changed", None
            try:
                return "ok", action(epoch)
            except TerminalRecoveryOutcomeUnknown:
                return "unknown", None
            except TerminalRecoveryNodeOffline:
                return "offline", None
            except TerminalRecoveryNodeStatusUnknown:
                return "status_unknown", None
            except TerminalWindowLimit:
                return "capacity", None
            except TerminalRecoveryUnsupported:
                return "unsupported", None
            except TerminalRecoveryAuthError:
                return "auth", None
            except Exception:
                # A panel/proxy error can contain an opaque request ID or URL. Don't render it.
                return "error", None

        def done(result):
            if not self._same_page_account():
                return
            outcome, value = result
            current = self._current()
            if not current and not modifying:
                return
            if recovery_binding(manager.config) != binding:
                outcome, value = "auth", None
            self._busy = False
            if outcome == "ok":
                callback(value)
            else:
                message = {
                    "unsupported": "此面板不支持管理可恢复会话；新建终端仍可使用。",
                    "auth": "没有权限或面板登录已失效。请检查管理员身份或重新登录。",
                    "changed": "MCP 服务状态已改变。请重新打开恢复列表。",
                    "unknown": "终止请求结果不明。先刷新列表核对，不要直接重试。",
                    "offline": "节点当前离线。请到终端页点「刷新服务器」，等节点上线后再恢复。",
                    "status_unknown": "无法确认节点已上线。请到终端页点「刷新服务器」，确认在线后再试。",
                    "capacity": "已达到活动终端窗口上限。请先断开一个不用的窗口，再试。",
                    "error": "面板操作失败。请刷新列表，确认会话是否仍然存在。",
                }[outcome]
                if modifying:
                    self.page.notice.setText(f"{self._server_name}：{message}")
                if current and outcome in {"offline", "status_unknown", "capacity"}:
                    # These local blocks do not invalidate the detached row.
                    self._set_action_status(message)
                elif current:
                    self._unsupported = outcome == "unsupported"
                    self.sessions.clearSelection()
                    self.sessions.setRowCount(0)
                    if modifying:
                        self._set_action_status(message)
                        self.list_status.setText("请刷新列表以核对当前会话。")
                    else:
                        self.list_status.setText(message)
            if current:
                self._update_buttons()

        self.page.run_task(work, done)

    def refresh_list(self) -> None:
        def update(rows):
            entries = []
            # The recovery client validates node scope and rejects duplicate rows.
            for index, item in enumerate(rows, 1):
                identity = item["request_id"]
                abbreviated = f"{identity[:8]}…" if len(identity) > 8 else f"会话 {index}"
                entries.append([identity, abbreviated, "已连接" if item["agent_connected"] else "等待重连"])
            self.sessions.clearSelection()
            self.sessions.setRowCount(0)
            fill_table(self.sessions, entries)
            message = f"有 {len(entries)} 个可恢复会话。" if entries else "此服务器没有可恢复的会话。"
            self.list_status.setText(message)

        self._run(lambda epoch: self._manager.list_recoverable(self.server_uuid, expected_epoch=epoch), update,
                  text="正在查询可恢复的会话…")

    def resume_selected(self) -> None:
        identity = self._selection()
        if not identity or not self._current():
            return
        label = self.page.label.text()

        def restored(result):
            connection_id = result["connection"]["connection_id"]
            current = self._current()
            if current:
                self.page.open_window(connection_id)
            self.page.watch_recovery(connection_id, self._server_name, self._manager,
                                     self._binding, ref(self), self._action_status_token)
            if current:
                self.refresh_list()

        self._run(lambda epoch: self._manager.resume_recoverable(self.server_uuid, identity, label=label,
                                                               actor="gui", expected_epoch=epoch),
                  restored, text="正在重新连接选中的终端…", modifying=True)

    def _confirm_termination(self, abbreviated: str) -> bool:
        prompt = QtWidgets.QMessageBox(self)
        prompt.setWindowTitle("终止会话")
        prompt.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        prompt.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        prompt.setText(f"终止服务器「{self._server_name}」上的会话 {abbreviated}？未保存的工作可能丢失。")
        yes, no = QtWidgets.QMessageBox.StandardButton.Yes, QtWidgets.QMessageBox.StandardButton.No
        prompt.setStandardButtons(yes | no)
        prompt.setDefaultButton(no)
        return prompt.exec() == yes

    def terminate_selected(self) -> None:
        identity = self._selection()
        if self._busy or self._unsupported or not identity or not self._current():
            return
        abbreviated = self.sessions.item(self.sessions.currentRow(), 0).text()
        if not self._confirm_termination(abbreviated) or not self._current() or self._selection() != identity:
            return

        def finished(terminated):
            message = ("面板已终止选中的会话。" if terminated
                       else "未终止任何会话；选中的会话可能已恢复或过期。")
            self.page.notice.setText(f"{self._server_name}：{message}")
            if self._current():
                self._set_action_status(message)
                self.refresh_list()

        self._run(lambda epoch: self._manager.terminate_recoverable(self.server_uuid, identity, actor="gui",
                                                                  expected_epoch=epoch),
                  finished, text="正在终止选中的终端…", modifying=True)


class McpPage(QtWidgets.QWidget):
    back_requested = QtCore.pyqtSignal()
    refresh_requested = QtCore.pyqtSignal()
    session_changed = QtCore.pyqtSignal(object)
    task_done = QtCore.pyqtSignal(object, object)
    task_failed = QtCore.pyqtSignal(str)
    input_failed = QtCore.pyqtSignal(str, str)

    def __init__(self, runtime: McpRuntime, config: AgentConfig, save_config: Callable[[AgentConfig], None]):
        super().__init__()
        self.runtime = runtime
        self.config = config
        self.save_config = save_config
        self.windows: dict[str, TerminalWindow] = {}
        self._recovery_dialog: RecoverableSessionsDialog | None = None
        self._recovery_watches: dict[str, Callable[[], bool]] = {}
        self._shown: set[str] = set()
        self._closed = False
        self._busy = False
        self._log_cursor = 0
        self._inputs: queue.Queue = queue.Queue(maxsize=1024)
        self.task_done.connect(self._task_done)
        self.task_failed.connect(self.show_error)
        self.input_failed.connect(self._show_input_failure)
        self.session_changed.connect(self.on_session_changed)
        runtime.manager.on_event = self.session_changed.emit
        self._build()
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        threading.Thread(target=self._input_worker, name="mcp-gui-input", daemon=True).start()
        self.refresh()

    def _build(self) -> None:
        title = QtWidgets.QLabel("MCP协助")
        title.setObjectName("PageTitle")
        back = button("返回服务器")
        back.clicked.connect(self._close_recovery_dialog)
        back.clicked.connect(self.back_requested.emit)
        header = QtWidgets.QHBoxLayout()
        header.addWidget(title)
        header.addStretch(1)
        header.addWidget(back)
        self.notice = QtWidgets.QLabel("MCP 已关闭 · 默认仅允许本机访问")
        self.notice.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.notice.setWordWrap(True)
        card = QtWidgets.QFrame()
        card.setObjectName("Card")
        grid = QtWidgets.QGridLayout(card)
        self.port = number(self.config.mcp_port, 1, 65535)
        self.password_container, self.password = password_row(self.config.mcp_password)
        self.start_btn = button("启动 MCP", "Primary")
        self.start_btn.clicked.connect(self.toggle_mcp)
        self.public = AppCheckBox("允许公网访问")
        self.public.setChecked(False)
        self.public_url = AppLineEdit(self.config.mcp_public_url)
        self.public_url.setPlaceholderText("远程连接地址，例如 https://mcp.example.com/mcp")
        self.copy_btn = button("复制 Agent 连接指令")
        self.copy_btn.clicked.connect(self.copy_agent_instructions)
        self.idle = number(self.config.mcp_idle_minutes, 0, 10080)
        self.idle.setSuffix(" 分钟")
        self.idle.setSpecialValueText("不自动断开")
        self.sticky = number(self.config.mcp_sticky_minutes, 0, 10080)
        self.sticky.setSuffix(" 分钟")
        self.sticky.setSpecialValueText("关闭粘性重连")
        grid.addWidget(QtWidgets.QLabel("MCP 端口"), 0, 0)
        grid.addWidget(self.port, 0, 1)
        grid.addWidget(QtWidgets.QLabel("鉴权密码"), 0, 2)
        grid.addWidget(self.password_container, 0, 3)
        grid.addWidget(self.start_btn, 0, 4)
        grid.addWidget(self.public, 1, 0, 1, 2)
        grid.addWidget(QtWidgets.QLabel("对外 URL"), 1, 2)
        grid.addWidget(self.public_url, 1, 3)
        grid.addWidget(self.copy_btn, 1, 4)
        grid.addWidget(QtWidgets.QLabel("空闲断开"), 2, 0)
        grid.addWidget(self.idle, 2, 1)
        grid.addWidget(QtWidgets.QLabel("粘性重连"), 3, 0)
        grid.addWidget(self.sticky, 3, 1)
        self.endpoint = QtWidgets.QLabel()
        self.endpoint.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.endpoint.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        self.endpoint.setWordWrap(True)
        grid.addWidget(self.endpoint, 2, 2, 1, 3)
        self.tabs = QtWidgets.QTabWidget()
        self._build_terminals()
        self._build_assistance()
        self._build_logs()
        self.service_details = readonly()
        self.tabs.addTab(self.service_details, "连接详情")
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(24, 18, 24, 18)
        layout.addLayout(header)
        layout.addWidget(self.notice)
        layout.addWidget(card)
        layout.addWidget(self.tabs, 1)

    def _build_terminals(self) -> None:
        page = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(page)
        row = QtWidgets.QHBoxLayout()
        self.servers = AppComboBox()
        self.servers.setMinimumWidth(180)
        self.label = AppLineEdit()
        self.label.setPlaceholderText("窗口备注（可选）")
        self.two_fa = AppLineEdit()
        self.two_fa.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.two_fa.setPlaceholderText("终端 2FA（可选）")
        self.two_fa.setMaximumWidth(180)
        self.connect_btn = button("新建终端窗口", "Primary")
        self.connect_btn.clicked.connect(self.connect_terminal)
        refresh = button("刷新服务器")
        refresh.clicked.connect(self.refresh_requested.emit)
        self.recovery_btn = button("可恢复会话")
        self.recovery_btn.clicked.connect(self.show_recoverable_sessions)
        self.servers.activated.connect(self._check_recovery_dialog)
        for widget in (self.servers, self.label, self.two_fa, self.connect_btn, refresh):
            row.addWidget(widget)
        self.connections = table(["状态", "服务器", "窗口备注", "窗口 ID", "连接时间", "最近输入", "协助者"])
        self.connections.doubleClicked.connect(lambda: self.open_selected())
        actions = QtWidgets.QHBoxLayout()
        actions.addWidget(self.recovery_btn)
        tile = button("平铺窗口")
        tile.clicked.connect(self.tile_terminal_windows)
        actions.addWidget(tile)
        # 双击列表行即可打开窗口；“连接详情”与选项卡功能重复，因此不再单独放置按钮。
        for caption, handler, kind in (
            ("Ctrl+C 中断", self.interrupt_selected, "Warning"),
            ("断开选中终端", self.disconnect_selected, "Danger"),
            ("断开全部终端", lambda: self.run_task(lambda: self.runtime.manager.disconnect_all(actor="gui")), "Danger"),
            ("清除已断开", self.purge_closed, ""),
        ):
            control = button(caption, kind)
            control.clicked.connect(handler)
            actions.addWidget(control)
        actions.addStretch(1)
        self.auto_open = AppCheckBox("新连接自动显示窗口")
        self.auto_open.setChecked(self.config.mcp_auto_open)
        self.auto_open.toggled.connect(self.save_auto_open)
        actions.addWidget(self.auto_open)
        self.counts = QtWidgets.QLabel()
        self.counts.setObjectName("Muted")
        layout.addLayout(row)
        layout.addWidget(self.connections, 1)
        layout.addLayout(actions)
        layout.addWidget(self.counts)
        self.tabs.addTab(page, "终端窗口")

    def _build_assistance(self) -> None:
        page = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(page)
        grid = QtWidgets.QGridLayout()
        self.assist_target = AppComboBox()
        self.assist_port = number(self.config.assist_port, 1, 65535)
        self.assist_user = AppLineEdit(self.config.assist_username)
        self.assist_password_container, self.assist_password = password_row(self.config.assist_password)
        self.assist_btn = button("启用协助模式", "Primary")
        self.assist_btn.clicked.connect(self.toggle_assist)
        copy = button("复制 SSH 连接命令")
        copy.clicked.connect(self.copy_ssh_command)
        grid.addWidget(QtWidgets.QLabel("共享终端窗口"), 0, 0)
        grid.addWidget(self.assist_target, 0, 1, 1, 3)
        grid.addWidget(self.assist_btn, 0, 4)
        grid.addWidget(QtWidgets.QLabel("本机端口"), 1, 0)
        grid.addWidget(self.assist_port, 1, 1)
        grid.addWidget(QtWidgets.QLabel("用户名"), 1, 2)
        grid.addWidget(self.assist_user, 1, 3)
        grid.addWidget(copy, 1, 4)
        grid.addWidget(QtWidgets.QLabel("协助 SSH 密码"), 2, 0)
        grid.addWidget(self.assist_password_container, 2, 1, 1, 4)
        note = QtWidgets.QLabel("协助 SSH 仅监听 127.0.0.1，与选中窗口共享输入和输出。退出 SSH 连接只退出协助；在共享 shell 输入 exit / Ctrl+D 可能关闭 AI 终端。新协助者会收到最近 64 KiB 输出。")
        note.setWordWrap(True)
        self.assist_status = QtWidgets.QLabel()
        self.assist_status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.assist_status.setWordWrap(True)
        self.assist_connections = table(["用户", "来源", "SSH 客户端", "连接时间", "输入字节", "输出字节"])
        layout.addLayout(grid)
        layout.addWidget(note)
        layout.addWidget(self.assist_status)
        layout.addWidget(self.assist_connections, 1)
        self.tabs.addTab(page, "协助 SSH")

    def _build_logs(self) -> None:
        page = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(page)
        actions = QtWidgets.QHBoxLayout()
        export = button("导出操作日志")
        export.clicked.connect(self.export_logs)
        clear = button("清空显示")
        clear.clicked.connect(lambda: self.logs.clear())
        self.pause_logs = AppCheckBox("暂停滚动")
        actions.addWidget(QtWidgets.QLabel("记录动作与数据量；不记录输入正文、密码、Cookie 或 2FA。"), 1)
        actions.addWidget(self.pause_logs)
        actions.addWidget(clear)
        actions.addWidget(export)
        self.logs = readonly()
        self.logs.setMaximumBlockCount(4000)
        layout.addLayout(actions)
        layout.addWidget(self.logs, 1)
        layout.addWidget(QtWidgets.QLabel("导出包含保留的完整操作日志（最多 16 MiB）；退出程序后临时日志会清理，请提前导出。"))
        self.tabs.addTab(page, "操作日志流")

    def collect_config(self) -> AgentConfig:
        config = replace(self.config)
        config.mcp_port = self.port.value()
        config.mcp_password = self.password.text()
        config.mcp_public_access = self.public.isChecked()
        config.mcp_public_url = validate_public_url(self.public_url.text().strip())
        config.mcp_idle_minutes = self.idle.value()
        config.mcp_sticky_minutes = self.sticky.value()
        config.mcp_auto_open = self.auto_open.isChecked()
        config.assist_port = self.assist_port.value()
        config.assist_username = self.assist_user.text().strip()
        config.assist_password = self.assist_password.text()
        validate_password(config.mcp_password)
        validate_password(config.assist_password)
        return config

    def persist_settings(self) -> AgentConfig:
        config = self.collect_config()
        self.save_config(config)
        self.config = config
        self.runtime.update_config(config)
        return config

    def load_config(self, config: AgentConfig) -> None:
        if recovery_binding(self.config) != recovery_binding(config):
            self.two_fa.clear()  # An unsent code belongs to the previous panel/login.
            self._recovery_watches.clear()
            self.notice.clear()
        self.config = config
        self._check_recovery_dialog()
        with QtCore.QSignalBlocker(self.auto_open):
            self.auto_open.setChecked(config.mcp_auto_open)
        if not self.runtime.http.running:
            self.password.setText(config.mcp_password)
            self.port.setValue(config.mcp_port)
            self.public_url.setText(config.mcp_public_url)
            self.idle.setValue(config.mcp_idle_minutes)
            self.sticky.setValue(config.mcp_sticky_minutes)
        if not self.runtime.assist or not self.runtime.assist.running:
            self.assist_port.setValue(config.assist_port)
            self.assist_user.setText(config.assist_username)
            self.assist_password.setText(config.assist_password)

    def save_auto_open(self, enabled: bool) -> None:
        # Save this preference independently of unfinished service settings.
        config = replace(self.config, mcp_auto_open=enabled)
        try:
            self.save_config(config)
        except OSError:
            with QtCore.QSignalBlocker(self.auto_open):
                self.auto_open.setChecked(self.config.mcp_auto_open)
            self.show_error("无法保存窗口显示设置，请检查程序目录的写入权限。")
            return
        self.config = config
        self.runtime.update_config(config)

    def toggle_mcp(self) -> None:
        if self._busy:
            return
        if self.runtime.http.running:
            self._busy = True
            self.run_task(self.runtime.stop, lambda _: self._release_busy("MCP 已关闭，终端与协助连接已断开。"))
        else:
            try:
                config = self.persist_settings()
            except (TerminalError, OSError) as exc:
                self.show_error(str(exc))
                return
            self._busy = True
            self.run_task(lambda: self.runtime.start(config), lambda _: self._release_busy("MCP 已启动。"))
        self.refresh()

    def _release_busy(self, text: str) -> None:
        self._busy = False
        self.notice.setText(text)
        self.refresh()

    def toggle_assist(self) -> None:
        if self._busy:
            return
        if self.runtime.assist and self.runtime.assist.running:
            self._busy = True
            self.run_task(self.runtime.stop_assist, lambda _: self._release_busy("协助模式已关闭，AI 终端继续运行。"))
        else:
            connection_id = self.assist_target.currentData()
            if not connection_id:
                self.show_error("请先选择一个已连接的终端窗口。")
                return
            try:
                config = self.persist_settings()
            except (TerminalError, OSError) as exc:
                self.show_error(str(exc))
                return
            self._busy = True
            self.run_task(lambda: self.runtime.start_assist(connection_id, config), lambda _: self._release_busy("协助模式已启用。"))

    def connect_terminal(self) -> None:
        if self._closed or self._busy or not self.runtime.http.running:
            return
        server_uuid = self.servers.currentData()
        if not server_uuid:
            self.show_error("请先加载并选择服务器。")
            return
        manager = self.runtime.manager
        binding = recovery_binding(self.config)
        epoch = manager.recovery_generation()
        code, label = self.two_fa.text(), self.label.text()
        self.two_fa.clear()

        def current_manager() -> bool:
            return (not self._closed and self.runtime.http.running and self.runtime.manager is manager
                    and recovery_binding(manager.config) == binding and manager.recovery_generation() == epoch)

        def work() -> str | None:
            if not current_manager():
                return None
            try:
                result = manager.connect(server_uuid, label=label, two_fa_code=code, actor="gui",
                                         expected_epoch=epoch)
            except TerminalWindowLimit:
                return "已达到活动终端窗口上限。请先断开一个不用的窗口，再试。"
            except (TerminalError, OSError):
                return "未能打开终端。请查看连接详情，并检查节点状态、面板登录和 2FA。"
            return result["message"]

        def done(message: str | None) -> None:
            if (message is not None and current_manager() and recovery_binding(self.config) == binding
                    and self.servers.currentData() == server_uuid):
                self.notice.setText(message)

        self.run_task(work, done)

    def show_recoverable_sessions(self) -> None:
        server_uuid = self.servers.currentData()
        if self._closed or not self.runtime.http.running or not server_uuid:
            return
        self._check_recovery_dialog()
        if self._recovery_dialog is None:
            server_name = self.servers.currentText().rsplit(" · ", 1)[0]
            dialog = RecoverableSessionsDialog(self, server_uuid, server_name)
            self._recovery_dialog = dialog
            dialog.finished.connect(lambda: self._forget_recovery_dialog(dialog))
        self._recovery_dialog.show()
        self._recovery_dialog.raise_()
        self._recovery_dialog.activateWindow()

    def _forget_recovery_dialog(self, dialog: RecoverableSessionsDialog) -> None:
        if self._recovery_dialog is dialog:
            self._recovery_dialog = None

    def _check_recovery_dialog(self) -> None:
        if self._recovery_dialog is not None and not self._recovery_dialog._current():
            self._close_recovery_dialog()

    def _close_recovery_dialog(self) -> None:
        dialog, self._recovery_dialog = self._recovery_dialog, None
        if dialog is not None:
            dialog.reject()

    def watch_recovery(self, identity: str, server_name: str, manager: TerminalManager, binding: bytes,
                       dialog_ref: ReferenceType[RecoverableSessionsDialog], action_token: object) -> None:
        """Track the managed session, independently of the chooser's list refresh or lifetime."""
        def watch() -> bool:
            if (self._closed or self.runtime.manager is not manager
                    or recovery_binding(self.config) != binding
                    or recovery_binding(manager.config) != binding):
                return True
            try:
                state = manager.get(identity).snapshot()
            except TerminalError:
                message, finished = "无法查看恢复状态，请核对终端窗口列表。", True
            else:
                status = state["status"]
                finished = status == "connected" or status not in ACTIVE_STATES
                if status == "connected":
                    message = "已恢复原终端，可从终端窗口列表打开。"
                elif not finished:
                    message = "正在等待原终端就绪。"
                elif state.get("close_reason") == "recoverable_unavailable":
                    message = "原终端已过期、已结束或已被其他窗口恢复。未新建终端。"
                else:
                    message = "未能恢复原终端，请查看连接详情。"
            self.notice.setText(f"{server_name} · {identity[:8]}：{message}")
            dialog = dialog_ref()
            if dialog is not None and dialog._current() and dialog._action_status_token is action_token:
                dialog._set_action_status(message)
            return finished

        if not watch():
            self._recovery_watches[identity] = watch

    def purge_closed(self) -> None:
        """清除列表里已断开/出错的记录，避免窗口历史无限堆积。"""
        removed = self.runtime.manager.purge_closed()
        self.notice.setText(f"已清除 {removed} 条已断开记录。" if removed else "没有可清除的已断开记录。")
        self.refresh()

    def require_selected(self) -> str | None:
        identity = selected_id(self.connections)
        if not identity:
            self.show_error("请先选择一个终端窗口。")
        return identity

    def open_selected(self) -> None:
        if identity := self.require_selected():
            self.open_window(identity)

    def open_window(self, identity: str) -> None:
        if identity not in self.windows:
            self.windows[identity] = TerminalWindow(self, identity)
        window = self.windows[identity]
        window.show()
        window.raise_()
        window.activateWindow()
        window.output.setFocus(QtCore.Qt.FocusReason.OtherFocusReason)

    def tile_terminal_windows(self) -> None:
        screen = self.window().screen()
        if screen is None or QtGui.QGuiApplication.platformName().casefold().startswith("wayland"):
            self.notice.setText("无法自动平铺，请使用系统的窗口布局功能。")
            return
        active = {item["connection_id"] for item in
                  self.runtime.manager.list_connections()["connections"] if item["status"] in ACTIVE_STATES}
        windows = [window for identity, window in self.windows.items()
                   if identity in active and window.isVisible() and not window.isMinimized()
                   and not window.isFullScreen() and window.screen() == screen]
        if len(windows) < 2:
            self.notice.setText("当前屏幕至少需要有两个可见的活动终端窗口。")
            return
        minimum = QtCore.QSize(1, 1)
        for window in windows:
            minimum = minimum.expandedTo(window.minimumSize()).expandedTo(window.minimumSizeHint())
        rectangles = terminal_tile_rects(screen.availableGeometry(), len(windows), minimum)
        if not rectangles:
            self.notice.setText("当前屏幕放不下所有活动窗口；请先最小化不需要平铺的窗口。")
            return
        for window, rectangle in zip(windows, rectangles):
            if window.isMaximized():
                window.showNormal()
            window.setGeometry(rectangle)
        self.notice.setText(f"已平铺当前屏幕上 {len(windows)} 个可见的活动终端窗口。")

    def interrupt_selected(self) -> None:
        if identity := self.require_selected():
            self.queue_input(identity, KEYS["Ctrl+C"], "Ctrl+C")

    def disconnect_selected(self) -> None:
        if identity := self.require_selected():
            self.run_task(lambda: self.runtime.manager.disconnect(identity, actor="gui"))

    def show_connection_details(self, identity: str | None) -> None:
        if not identity:
            return
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle("终端连接详情")
        dialog.resize(820, 620)
        layout = QtWidgets.QVBoxLayout(dialog)
        view = readonly()
        layout.addWidget(view)
        timer = QtCore.QTimer(dialog)
        def update() -> None:
            try:
                text = json.dumps(self.runtime.manager.get(identity).snapshot(), ensure_ascii=False, indent=2)
                if view.toPlainText() != text:
                    scroll = view.verticalScrollBar().value()
                    view.setPlainText(text)
                    view.verticalScrollBar().setValue(scroll)
            except TerminalError as exc:
                view.setPlainText(str(exc))
                timer.stop()
        timer.timeout.connect(update)
        timer.start(1000)
        update()
        dialog.exec()

    def copy_agent_instructions(self) -> None:
        if not self.runtime.http.running:
            self.show_error("请先启动 MCP，再复制可用的连接指令。")
            return
        QtWidgets.QApplication.clipboard().setText(agent_instructions(self.runtime.http.url, self.config.mcp_password))
        self.notice.setText("已复制 Agent 连接配置（含鉴权密码）；公网连接请使用设置中的对外 URL。")

    def copy_ssh_command(self) -> None:
        if not self.runtime.assist or not self.runtime.assist.running:
            self.show_error("请先启用协助模式。")
            return
        info = self.runtime.assist.info()
        # Password stays out of the command line and shell history.
        QtWidgets.QApplication.clipboard().setText(f"ssh -tt -p {info['port']} {info['username']}@127.0.0.1")
        self.notice.setText("已复制 SSH 命令；连接时输入协助 SSH 密码。")

    def export_logs(self) -> None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出 MCP 操作日志", "mcp-operations.jsonl", "JSON Lines (*.jsonl);;Text (*.txt)")
        if path:
            try:
                self.runtime.log.add("logs_exported", actor="gui")
                self.runtime.log.export(Path(path))
                self.notice.setText("操作日志已导出。")
            except OSError as exc:
                self.show_error(str(exc))

    def queue_input(self, identity: str, raw: bytes, key: str | None = None) -> None:
        try:
            session = self.runtime.manager.get(identity)
            generation = session.input_generation()
            if generation is None:
                self._show_input_failure(identity, "终端尚未就绪，本次输入未发送。")
                return
            self._inputs.put_nowait((session, generation, raw, key))
        except TerminalError as exc:
            self._show_input_failure(identity, str(exc))
        except queue.Full:
            self._show_input_failure(identity, "输入队列已满，请等待终端响应后重试。")

    def _show_input_failure(self, identity: str, message: str) -> None:
        if self._closed:
            return
        self.notice.setText(message)
        if (window := self.windows.get(identity)) is not None and window.isVisible():
            window.show_input_notice(message)

    def _input_worker(self) -> None:
        while not self._closed:
            try:
                session, generation, raw, key = self._inputs.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                session.send(raw, actor="gui", key=key, expected_generation=generation)
            except TerminalError as exc:
                self.input_failed.emit(session.connection_id, str(exc))
            finally:
                self._inputs.task_done()

    def run_task(self, function: Callable, callback: Callable | None = None) -> None:
        def work() -> None:
            try:
                result = function()
                if not self._closed:
                    self.task_done.emit(callback, result)
            except Exception as exc:
                if not self._closed:
                    self.task_failed.emit(str(exc) if isinstance(exc, (TerminalError, OSError)) else f"操作失败（{type(exc).__name__}）。")
        threading.Thread(target=work, name="mcp-gui-task", daemon=True).start()

    def _task_done(self, callback, result) -> None:
        if callback and not self._closed:
            callback(result)
        if not self._closed:
            self.refresh()

    def show_error(self, message: str) -> None:
        self._busy = False
        self.notice.setText(message)

    def on_session_changed(self, session: dict) -> None:
        identity = session["connection_id"]
        if (watch := self._recovery_watches.get(identity)) is not None and watch():
            self._recovery_watches.pop(identity, None)
        if session["status"] == "connected" and identity not in self._shown:
            self._shown.add(identity)
            if self.auto_open.isChecked() and not self._closed and not session.get("resumed_from_panel"):
                self.open_window(identity)
        if not self._closed:
            self.refresh()

    def refresh(self) -> None:
        if self._closed:
            return
        running = self.runtime.http.running
        assisting = bool(self.runtime.assist and self.runtime.assist.running)
        self.start_btn.setText("处理中…" if self._busy else "停止 MCP 并断开终端" if running else "启动 MCP")
        self.start_btn.setEnabled(not self._busy)
        self.assist_btn.setText("关闭协助模式" if assisting else "启用协助模式")
        self.assist_btn.setEnabled(running and not self._busy)
        for widget in (self.port, self.password_container, self.public, self.public_url, self.idle,
                       self.sticky):
            widget.setEnabled(not running and not self._busy)
        for widget in (self.assist_target, self.assist_port, self.assist_user, self.assist_password_container):
            widget.setEnabled(not assisting and not self._busy)
        self.copy_btn.setEnabled(running)
        host = "0.0.0.0" if self.runtime.http.public_access else "127.0.0.1"
        self.endpoint.setText(f"监听 {host}:{self.runtime.http.port} · {self.runtime.http.url}" if running
                              else "服务已关闭 · 公网访问默认关闭 · 跨公网建议使用 HTTPS")
        catalog = self.runtime.manager.list_terminals()["terminals"]
        update_combo(self.servers, [(f"{item.get('name') or item['uuid']} · {item['open_window_count']} 个窗口", item["uuid"]) for item in catalog])
        self._check_recovery_dialog()
        node_available = bool(self.servers.currentData())
        self.connect_btn.setEnabled(running and node_available and not self._busy)
        self.recovery_btn.setEnabled(running and node_available and not self._busy)
        sessions = self.runtime.manager.list_connections(include_closed=True)["connections"]
        retained_ids = {item["connection_id"] for item in sessions}
        for identity in list(self.windows):
            if identity not in retained_ids:
                expired = self.windows.pop(identity)
                expired.close()
                expired.deleteLater()
        self._shown.intersection_update(retained_ids)
        ordered = list(reversed(sessions))
        rows = [[item["connection_id"], STATUS_LABELS.get(item["status"], item["status"]),
                 item["server"].get("name", ""), item["label"],
                 item["connection_id"][:8], item["connected_at"] or item["created_at"],
                 item["last_input_at"], len(item["collaborators"])] for item in ordered]
        fill_table(self.connections, rows, status_column=0,
                   status_values=[item["status"] for item in ordered])
        active = [item for item in sessions if item["status"] in ACTIVE_STATES]
        self.counts.setText(f"活动窗口 {len(active)} / 32 · 历史记录 {len(sessions) - len(active)} · 时间以 UTC 显示 · 重复连接始终新建窗口")
        update_combo(self.assist_target, [(f"{item['label']} · {item['connection_id'][:8]}", item["connection_id"])
                                         for item in active if item["status"] == "connected"])
        info = self.runtime.info()
        assist = info["assist"]
        self.assist_status.setText(f"共享 {assist['connection_id'][:8]} · 127.0.0.1:{assist['port']} · 主机指纹 {assist['host_key_fingerprint']}" if assisting else "协助模式未启用")
        fill_table(self.assist_connections, [[item["id"], item["username"], f"{item['peer_host']}:{item['peer_port']}",
                    item["client_version"], item["connected_at"], item["bytes_sent"], item["bytes_received"]]
                   for item in assist.get("collaborators", [])])
        if self.tabs.currentWidget() is self.service_details:
            scroll = self.service_details.verticalScrollBar().value()
            self.service_details.setPlainText(json.dumps(info, ensure_ascii=False, indent=2))
            self.service_details.verticalScrollBar().setValue(scroll)
        if not self.pause_logs.isChecked():
            result = self.runtime.log.read(self._log_cursor, 500)
            if result["dropped_entries"]:
                self.logs.appendPlainText(f"[较早的 {result['dropped_entries']} 条记录已从实时缓存淘汰，可导出保留的日志文件]")
            if result["entries"]:
                self.logs.appendPlainText("\n".join(json.dumps(item, ensure_ascii=False) for item in result["entries"]))
                self._log_cursor = result["next_cursor"]

    def shutdown(self) -> None:
        self._closed = True
        self._recovery_watches.clear()
        self._close_recovery_dialog()
        self.timer.stop()
        self.runtime.manager.on_event = None
        for window in self.windows.values():
            window.close()
            window.deleteLater()
        self.windows.clear()
