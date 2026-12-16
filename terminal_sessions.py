"""Independent, shared Komari PTY sessions. No SSH exec emulation is involved."""
from __future__ import annotations

from collections import deque
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from websocket import ABNF, WebSocketTimeoutException

from config import AgentConfig
from komari_client import (
    KomariClient, KomariError, KomariRecoveryAuthError, KomariRecoveryOutcomeUnknown,
    KomariUnsupportedError, normalize_latest_status,
)
from terminal_ownership import TERMINAL_OWNERSHIP, TerminalKey, terminal_key
from terminal_protocol import HEARTBEAT_INTERVAL, RETENTION_SECONDS, TerminalProtocol, reconnect_failure


MAX_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_READ_BYTES = 256 * 1024
MAX_INPUT_BYTES = 64 * 1024
MAX_CONNECTIONS = 32
MAX_HISTORY = 32
ACTIVE_STATES = {"connecting", "connected", "reconnecting"}
RECONNECTING_MESSAGE = "连接断开，正在自动重连..."
STATUS_LABELS = {
    "connecting": "连接中",
    "connected": "已连接",
    "reconnecting": "重连中",
    "disconnected": "已断开",
    "error": "错误",
}
# 关闭原因的中文说明；日志流的 message 字段直接引用，未知原因原样透出。
CLOSE_REASONS = {
    "requested": "用户主动断开",
    "idle_timeout": "空闲超时",
    "remote_closed": "远端关闭会话",
    "recoverable_unavailable": "原会话已过期、已结束或已被其他窗口恢复",
    "disconnect_all": "全部断开",
    "shutdown": "程序退出",
}
KEYS: dict[str, bytes] = {
    "Enter": b"\r", "Tab": b"\t", "Escape": b"\x1b", "Backspace": b"\x7f",
    "Delete": b"\x1b[3~", "Up": b"\x1b[A", "Down": b"\x1b[B",
    "Right": b"\x1b[C", "Left": b"\x1b[D", "Home": b"\x1b[H",
    "End": b"\x1b[F", "PageUp": b"\x1b[5~", "PageDown": b"\x1b[6~",
    "Shift+Tab": b"\x1b[Z",
    **{f"Ctrl+{chr(64 + number)}": bytes([number]) for number in range(1, 27)},
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class TerminalError(RuntimeError):
    """An actionable, credential-free error safe to show to clients."""


class TerminalNotReady(TerminalError):
    """Readiness check failed before any write was attempted."""


class TerminalWindowLimit(TerminalError):
    """The local manager has reached its concurrent window limit."""


class TerminalRecoveryAuthError(TerminalError):
    """An authenticated administrator is required for recovery management."""


class TerminalRecoveryUnsupported(TerminalError):
    """The authenticated panel does not expose the recovery RPCs."""


class TerminalRecoveryNodeOffline(TerminalError):
    """The available node status does not support a safe resume yet."""


class TerminalRecoveryOutcomeUnknown(TerminalError):
    """A termination request was attempted but could not be verified."""


class TerminalRecoveryNodeStatusUnknown(TerminalError):
    """The panel could not confirm the remote node's online state."""


class _RecoveryReservation:
    pass


_ANY_INPUT_GENERATION = object()


def connection_error(exc: Exception) -> str:
    # WebSocket/HTTP exceptions can contain cookies, URLs with 2FA, or response bodies.
    status = getattr(exc, "status_code", None)
    suffix = f", HTTP {status}" if isinstance(status, int) else ""
    return f"远端连接失败 ({type(exc).__name__}{suffix})；请检查节点在线状态、面板凭据、2FA 和网络。"


class OperationLog:
    """A bounded live cursor stream and up to 16 MiB of exportable JSONL history."""

    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "mcp-operations.jsonl"
        self._lock = threading.RLock()
        self._entries: deque[dict[str, Any]] = deque(maxlen=8000)
        self._sequence = 0
        self._closed = False
        self._handler = RotatingFileHandler(
            self.path, maxBytes=4 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        self._handler.setFormatter(logging.Formatter("%(message)s"))

    def add(self, action: str, *, actor: str = "app", connection_id: str = "",
            **details: Any) -> None:
        with self._lock:
            if self._closed:
                return
            self._sequence += 1
            entry = dict(cursor=self._sequence, time=utc_now(), action=action,
                         actor=actor, connection_id=connection_id, **details)
            self._entries.append(entry)
            self._handler.handle(logging.LogRecord(
                "mcp.operations", logging.INFO, "", 0,
                json.dumps(entry, ensure_ascii=False), (), None
            ))

    def read(self, cursor: int = 0, limit: int = 200) -> dict[str, Any]:
        with self._lock:
            first = self._entries[0]["cursor"] if self._entries else self._sequence + 1
            entries = [dict(item) for item in self._entries if item["cursor"] > cursor][:limit]
            return dict(entries=entries, next_cursor=entries[-1]["cursor"] if entries else cursor,
                        dropped_entries=max(0, first - cursor - 1), latest_cursor=self._sequence)

    def export_text(self) -> str:
        with self._lock:
            if not self._closed:
                self._handler.flush()
            paths = [Path(str(self.path) + f".{i}") for i in (3, 2, 1)] + [self.path]
            return "".join(path.read_text(encoding="utf-8") for path in paths if path.exists())

    def export(self, path: Path) -> None:
        path.write_text(self.export_text(), encoding="utf-8")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._handler.close()


class OutputBuffer:
    """Raw byte offsets remain absolute after eviction; readers never consume each other."""

    def __init__(self, capacity: int = MAX_OUTPUT_BYTES):
        self.capacity = capacity
        self.condition = threading.Condition()
        self.data = bytearray()
        self.base = 0
        self.end = 0
        self.closed = False
        self.last_append_at = 0.0

    def append(self, data: bytes) -> None:
        with self.condition:
            if self.closed or not data:
                return
            self.last_append_at = time.monotonic()
            self.end += len(data)
            self.data.extend(data)
            excess = max(0, len(self.data) - self.capacity)
            if excess:
                del self.data[:excess]
                self.base += excess
            self.condition.notify_all()

    def close(self) -> None:
        with self.condition:
            self.closed = True
            self.condition.notify_all()

    def bounds(self) -> dict[str, int]:
        with self.condition:
            return dict(buffer_start=self.base, output_end=self.end,
                        retained_bytes=len(self.data), capacity_bytes=self.capacity)

    def read(self, cursor: int | None = None, *, max_bytes: int = 65536,
             max_lines: int | None = None, tail: bool = False, wait_ms: int = 0) -> dict[str, Any]:
        if not 1 <= max_bytes <= MAX_READ_BYTES:
            raise TerminalError(f"max_bytes 必须为 1 到 {MAX_READ_BYTES}。")
        if max_lines is not None and not 1 <= max_lines <= 10000:
            raise TerminalError("max_lines 必须为 1 到 10000，或 null。")
        if not 0 <= wait_ms <= 30000:
            raise TerminalError("wait_ms 必须为 0 到 30000。")
        if tail and cursor is not None:
            raise TerminalError("tail=true 时请省略 cursor。")
        with self.condition:
            requested = self.base if cursor is None else cursor
            if requested < 0 or requested > self.end:
                raise TerminalError(f"cursor 超出输出范围，请使用 0 到 {self.end} 之间的字节游标。")
            deadline = time.monotonic() + wait_ms / 1000
            while not self.closed and not tail and requested == self.end and wait_ms:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(remaining)
            start = max(self.base, self.end - max_bytes) if tail else max(self.base, requested)
            raw = bytes(self.data[start - self.base:start - self.base + max_bytes])
            if max_lines is not None:
                # LF terminates a PTY line; CR alone is a cursor movement, not a new line.
                if tail:
                    pieces = raw.split(b"\n")
                    line_count = len(pieces) - (1 if raw.endswith(b"\n") else 0)
                    if line_count > max_lines:
                        drop = b"\n".join(pieces[:line_count - max_lines]) + b"\n"
                        start += len(drop)
                        raw = raw[len(drop):]
                else:
                    position = -1
                    for _ in range(max_lines):
                        position = raw.find(b"\n", position + 1)
                        if position < 0:
                            break
                    if position >= 0:
                        raw = raw[:position + 1]
            next_cursor = start + len(raw)
            return dict(data=raw, cursor=start, next_cursor=next_cursor,
                        buffer_start=self.base, output_end=self.end, bytes_returned=len(raw),
                        dropped_bytes=max(0, self.base - requested) if not tail else 0,
                        has_more=next_cursor < self.end, closed=self.closed)


SERVER_FIELDS = (
    "uuid", "name", "os", "arch", "cpu_name", "cpu_cores", "mem_total", "disk_total",
    "ipv4", "ipv6", "region", "version", "virtualization", "group", "created_at",
)
STATUS_FIELDS = (
    "online", "cpu", "ram", "ram_total", "swap", "swap_total", "disk", "disk_total",
    "net_in", "net_out", "net_total_up", "net_total_down", "uptime", "updated_at",
    "load", "load1", "load5", "load15", "connections", "process",
)


def public_fields(data: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    return {name: data[name] for name in names if name in data
            and isinstance(data[name], (str, int, float, bool, type(None)))}


class TerminalSession:
    def __init__(self, manager: "TerminalManager", server: dict[str, Any], config: AgentConfig,
                 label: str, actor: str, number: int, cols: int, rows: int):
        self.manager = manager
        self.server = server
        self.config = config
        self.connection_id = str(uuid4())
        self.label = label or f"{server.get('name') or server['uuid']} · {number}"
        self.number = number
        self.cols, self.rows = cols, rows
        self.created_at = utc_now()
        self.connected_at: str | None = None
        self.disconnected_at: str | None = None
        self.last_input_at: str | None = None
        self.last_output_at: str | None = None
        self.last_heartbeat_at: str | None = None
        self.last_activity = time.monotonic()
        self.created_by = actor
        self.last_input_by: str | None = None
        self.status = "connecting"
        self.close_reason = ""
        self.bytes_sent = 0
        self.bytes_received = 0
        self.output = OutputBuffer()
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._ws: Any = None
        self._protocol = TerminalProtocol()
        self._input_generation = object()
        self._owned_key: TerminalKey | None = None
        self._dialers = 0
        self._late_stop_type: str | None = None
        self._close_complete = False
        self._resize_requested = True
        self._resume_deadline: float | None = None
        self._threads: list[threading.Thread] = []
        self._collaborators: dict[str, dict[str, Any]] = {}
        # 粘性会话：面板在 request_id 存活期内允许重挂同一终端，因此掉线后可以续接。
        self.remote_request_id = ""
        self.resumed_from_panel = False
        self.reconnect_attempts = 0
        self.reconnecting_since: str | None = None

    def connect(self, two_fa_code: str, *, request_id: str = "",
                preflight: Callable[[], AbstractContextManager[None]] | None = None) -> None:
        guard = preflight or nullcontext
        with self._lock:
            if self._stop.is_set():
                raise TerminalError("连接已被用户取消。")
            self._dialers += 1
        client = ws = None
        published = False
        stale_after_upgrade = False
        try:
            client = self.manager.client_factory(self.config)
            options = {"request_id": request_id} if request_id else {}
            with guard(), self._lock:
                if self._stop.is_set():
                    raise TerminalError("连接已被用户取消。")
                if request_id:
                    self._protocol.modern = True  # Explicit resume follows a successful recovery RPC.
            ws = client.connect_terminal(self.server["uuid"], "" if request_id else two_fa_code, timeout=20,
                                         client_id=self._protocol.client_id, **options)
            stale_after_upgrade = preflight is not None
            ws.settimeout(2)
            # Validate publication under the same manager lock that changes the
            # account/epoch, without holding either state lock over the dial.
            with guard(), self._lock:
                stale_after_upgrade = False
                if self._stop.is_set():
                    raise TerminalError("连接已被用户取消。")
                self._ws = ws
                published = True
                self._protocol.begin_socket(reattached=bool(request_id))
                self.status = "connecting"
                self.last_activity = time.monotonic()
                self.remote_request_id = request_id
                self.reconnect_attempts = 0
                self.reconnecting_since = None
            with self._lock:
                if self._stop.is_set():
                    raise TerminalError("连接已被用户取消。")
                for target, name in ((self._receive_loop, "mcp-terminal-output"),
                                     (self._heartbeat_loop, "mcp-terminal-heartbeat")):
                    thread = threading.Thread(target=target, name=name, daemon=True)
                    thread.start()
                    self._threads.append(thread)
            self.manager.changed(self)
        except Exception as exc:
            if ws is not None and not published:
                self._dispose_unpublished_socket(ws, allow_late_stop=not stale_after_upgrade)
            reason = str(exc) if isinstance(exc, TerminalError) else connection_error(exc)
            self.close(reason=reason, error=True, notify_remote=False)
            raise TerminalError(reason) from None
        finally:
            session = getattr(client, "session", None)
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass  # A cleanup error must not override the terminal result.
            # The temporary 2FA argument is never retained in the session's metadata.
            with self._lock:
                self.config = replace(self.config, terminal_2fa_code="")
                self._dialers -= 1
                self._release_ownership_if_idle()

    def _release_ownership_if_idle(self) -> None:
        if self._close_complete and not self._dialers and self._owned_key is not None:
            TERMINAL_OWNERSHIP.release(self._owned_key, self)
            self._owned_key = None

    def _dispose_unpublished_socket(self, ws: Any, *, allow_late_stop: bool = True) -> None:
        with self._lock:
            stop_type = self._late_stop_type if allow_late_stop else None
        self._close_socket(ws, stop_type=stop_type)

    @staticmethod
    def _close_socket(ws: Any, *, stop_type: str | None = None) -> None:
        if stop_type is not None:
            try:
                ws.send(json.dumps({"type": stop_type}), opcode=ABNF.OPCODE_TEXT)
            except Exception:
                pass  # A broken peer may not receive the best-effort termination.
        try:
            ws.abort()
        except Exception:
            pass
        try:
            ws.close(timeout=0)
        except Exception:
            pass
        try:
            # websocket-client's close() returns early after a peer CLOSE frame.
            ws.shutdown()
        except Exception:
            pass

    def _receive_loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                ws = self._ws
                expired = ws is not None and (self._protocol.expired() or
                    (self._resume_deadline is not None and time.monotonic() >= self._resume_deadline))
            if expired:
                if self.close(reason="等待面板终端就绪超时", error=True, notify_remote=False,
                              expected_socket=ws):
                    return
                continue
            if ws is None:
                if self._stop.wait(0.2):
                    return
                continue
            try:
                opcode, data = ws.recv_data()
            except WebSocketTimeoutException:
                continue
            except Exception as exc:
                if not self._handle_disconnect(connection_error(exc), ws):
                    return
                continue
            if opcode == ABNF.OPCODE_CLOSE or data is None:
                if not self._handle_disconnect("remote_closed", ws):
                    return
                continue
            raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
            changed = False
            closed = ""
            conflict = False
            with self._lock:
                if ws is not self._ws or self._stop.is_set():
                    continue
                ready_deadline = self._protocol.readiness_deadline
                deadlines = [x for x in (ready_deadline, self._resume_deadline) if x is not None]
                readiness_expired = bool(deadlines and time.monotonic() >= min(deadlines))
                was_waiting = self._protocol.waiting
                kind, request_id = ("ignore", "") if readiness_expired else self._protocol.consume(opcode, raw)
                if request_id:
                    conflict = not self._remember_request_id(request_id)
                if kind in {"terminate", "legacy_close"}:
                    unavailable = self.resumed_from_panel and self.connected_at is None
                    closed = "recoverable_unavailable" if unavailable else "remote_closed"
                if kind == "abort" and self.status != "reconnecting":
                    self.status = "reconnecting"
                    self._input_generation = object()
                    self.reconnecting_since = utc_now()
                    changed = True
                ready = was_waiting and not self._protocol.waiting
                modern = self._protocol.modern
                if kind == "data":
                    self.bytes_received += len(raw)
                    self.last_output_at = utc_now()
                    self.last_activity = time.monotonic()
                    self.output.append(raw)
            if readiness_expired:
                if self.close(reason="等待面板终端就绪超时", error=True, notify_remote=False,
                              expected_socket=ws):
                    return
                continue
            if conflict or closed:
                if self.close(reason=closed or "该终端会话与当前连接不匹配",
                              error=conflict, notify_remote=False, expected_socket=ws):
                    return
                continue
            if ready:
                try:
                    if not self._send_control({"type": "resize"}, expected_socket=ws, initial_ready=True):
                        continue
                    if modern and not self._send_control(
                        {"type": "heartbeat", "timestamp": utc_now().replace("+00:00", "Z")}, expected_socket=ws,
                    ):
                        continue
                except TerminalError:
                    continue  # Failed writes use the normal disconnect path.
                with self._lock:
                    if ws is not self._ws or self._stop.is_set():
                        continue
                    if deadlines and time.monotonic() >= min(deadlines):
                        self._resume_deadline = min(deadlines)
                        continue
                    previously_connected = self.connected_at is not None
                    self.status = "connected"
                    self._input_generation = object()
                    self.connected_at = self.connected_at or utc_now()
                    self.reconnecting_since = None
                    self._resume_deadline = None
                    self.close_reason = ""
                    self.last_activity = time.monotonic()
                self.manager.log.add("terminal_reconnected" if previously_connected else "terminal_connected",
                                     actor=self.created_by, connection_id=self.connection_id,
                                     server_uuid=self.server["uuid"])
                changed = True
            if changed:
                self.manager.changed(self)

    def _remember_request_id(self, request_id: str) -> bool:
        with self._lock:
            if self.remote_request_id and request_id != self.remote_request_id:
                return False
            if self._owned_key is not None:
                return True
            key = terminal_key(self.config.base_url, self.server["uuid"], request_id)
            if not TERMINAL_OWNERSHIP.claim(key, self):
                return False
            self._owned_key = key
            self.remote_request_id = request_id
        self.manager.log.add("terminal_attached", connection_id=self.connection_id,
                             sticky=bool(getattr(self.config, "mcp_sticky_minutes", 0)),
                             message="已取得面板会话标识，粘性重连已就绪。")
        return True

    def _handle_disconnect(self, reason: str, ws: Any) -> bool:
        """远端掉线后的统一出口：可粘性重连返回 True，否则终止会话并返回 False。"""
        minutes = int(getattr(self.config, "mcp_sticky_minutes", 0) or 0)
        with self._lock:
            if self._stop.is_set():
                return False
            if ws is not self._ws:
                return True  # Another reader/writer already handled this socket.
            request_id = self.remote_request_id
            can_reconnect = bool(minutes and request_id)
            if can_reconnect:
                self.status = "reconnecting"
                self._input_generation = object()
                self.reconnecting_since = self.reconnecting_since or utc_now()
                self.close_reason = reason
                window = min(minutes * 60, RETENTION_SECONDS) if self._protocol.modern else minutes * 60
                if self._resume_deadline is None:
                    self._resume_deadline = time.monotonic() + window
                deadline = self._resume_deadline
                stale, self._ws = self._ws, None
        if not can_reconnect:
            return not self.close(reason=reason, error=True, notify_remote=False, expected_socket=ws)
        self._close_socket(stale)
        self.manager.log.add("terminal_reconnecting", connection_id=self.connection_id,
                             reason=reason, window_minutes=minutes,
                             message=RECONNECTING_MESSAGE)
        self.manager.changed(self)
        thread = threading.Thread(target=self._reconnect, args=(request_id, deadline),
                                  name="mcp-terminal-reconnect", daemon=True)
        with self._lock:
            if self._stop.is_set():
                return False
            self._threads = [worker for worker in self._threads if worker.is_alive()]
            self._dialers += 1
            try:
                thread.start()
            except RuntimeError:
                self._dialers -= 1
            else:
                self._threads.append(thread)
                return True
        self.close(reason="无法启动终端重连线程", error=True, notify_remote=False)
        return False

    def _reconnect(self, request_id: str, deadline: float) -> bool:
        try:
            return self._reconnect_loop(request_id, deadline)
        finally:
            with self._lock:
                self._dialers -= 1
                self._release_ownership_if_idle()

    def _reconnect_loop(self, request_id: str, deadline: float) -> bool:
        """在同一个粘性窗口内退避重连并重挂原终端。"""
        delay = 1.0
        while not self._stop.is_set():
            if time.monotonic() >= deadline:
                self.close(reason="粘性重连超时", error=True, notify_remote=False)
                return False
            if self._stop.wait(min(delay, max(0, deadline - time.monotonic()))):
                return False
            if time.monotonic() >= deadline:
                continue
            delay = min(delay * 2, 15.0)
            client = None
            ws = None
            try:
                client = self.manager.client_factory(self.config)
                with self._lock:
                    if self._stop.is_set():
                        return False
                    remaining = deadline - time.monotonic()
                if remaining <= 0:
                    continue
                ws = client.connect_terminal(self.server["uuid"], "", timeout=min(20, remaining),
                                             request_id=request_id, client_id=self._protocol.client_id)
                ws.settimeout(2)
            except Exception as exc:
                if ws is not None:
                    self._dispose_unpublished_socket(ws)
                with self._lock:
                    self.reconnect_attempts += 1
                failure = reconnect_failure(exc)
                if failure is not None:
                    self.close(reason=failure, error=True, notify_remote=False)
                    return False
                continue
            finally:
                session = getattr(client, "session", None)
                if session is not None:
                    try:
                        session.close()
                    except Exception:
                        pass  # Cleanup must not strand the terminal in reconnecting.
            with self._lock:
                stopped = self._stop.is_set()
                if not stopped and time.monotonic() < deadline:
                    self._ws = ws
                    self._protocol.begin_socket(reattached=True)
                    self.reconnect_attempts += 1
                    return True  # The reader waits for readiness before allowing input.
            self._dispose_unpublished_socket(ws)
            if stopped:
                return False
        return False

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_INTERVAL):
            try:
                self._send_control({"type": "heartbeat", "timestamp": utc_now().replace("+00:00", "Z")})
                with self._lock:
                    self.last_heartbeat_at = utc_now()
            except TerminalError:
                continue

    def _send_control(self, payload: dict[str, Any], *, expected_socket: Any = None,
                      initial_ready: bool = False) -> bool:
        with self._send_lock:
            with self._lock:
                ws = self._ws
                if expected_socket is not None and expected_socket is not ws:
                    return False
                if payload["type"] == "heartbeat":
                    if ws is None or self._stop.is_set():
                        raise TerminalError("没有活动的 WebSocket。")
                    payload = self._protocol.heartbeat(payload.get("timestamp", ""))
                elif initial_ready:
                    if self._protocol.waiting or self._stop.is_set():
                        return False
                else:
                    self._check_connected()
                if payload["type"] == "resize":
                    if initial_ready and not self._resize_requested:
                        return True
                    payload = dict(type="resize", cols=self.cols, rows=self.rows)
            try:
                ws.send(json.dumps(payload), opcode=ABNF.OPCODE_TEXT)
            except Exception as exc:
                if self._handle_disconnect(connection_error(exc), ws):
                    raise TerminalError(RECONNECTING_MESSAGE + " 请等待原连接恢复。") from None
                raise TerminalError("终端控制帧发送失败，连接已断开。") from None
            return True

    def _check_connected(self) -> None:
        with self._lock:
            if self.status == "connecting" and not self._stop.is_set():
                raise TerminalNotReady("正在等待面板终端就绪；请保留 connection_id，待连接后再操作。")
            if self.status == "reconnecting" and not self._stop.is_set():
                raise TerminalNotReady(RECONNECTING_MESSAGE + " 请保留 connection_id，等待恢复后再操作。")
            if self._stop.is_set() or self.status != "connected":
                raise TerminalError(f"终端未连接（{self.status}）；请新建连接后重试。")

    def input_generation(self) -> object | None:
        with self._lock:
            return self._input_generation if self.status == "connected" and not self._stop.is_set() else None

    def send(self, raw: bytes, *, actor: str, key: str | None = None,
             cancel_event: threading.Event | None = None,
             expected_generation: object = _ANY_INPUT_GENERATION) -> dict[str, Any]:
        if not raw or len(raw) > MAX_INPUT_BYTES:
            raise TerminalError(f"输入必须为 1 到 {MAX_INPUT_BYTES} 字节。")
        initial_output = self.output.bounds()["output_end"]
        if expected_generation is _ANY_INPUT_GENERATION:
            expected_generation = self.input_generation()

        def cancelled_receipt():
            return dict(connection_id=self.connection_id, bytes_sent=0, input_output_start=initial_output,
                        appended_enter=False, message="输入已取消，未发送。")

        while not self._send_lock.acquire(timeout=0.025):
            if cancel_event is not None and cancel_event.is_set():
                return cancelled_receipt()
        try:
            if cancel_event is not None and cancel_event.is_set():
                return cancelled_receipt()
            with self._lock:
                self._check_connected()
                if expected_generation is not self._input_generation:
                    raise TerminalNotReady("终端连接状态已改变；本次输入未发送，请检查输出后再操作。")
                ws = self._ws
                output_start = self.output.bounds()["output_end"]
            # The send lock serializes writers. State changes can proceed once the
            # write is admitted; an in-flight write is never retried on a new socket.
            try:
                ws.send(raw, opcode=ABNF.OPCODE_BINARY)
            except Exception as exc:
                if self._handle_disconnect(connection_error(exc), ws):
                    raise TerminalError(RECONNECTING_MESSAGE + " 本次输入未自动重放；恢复后请先检查输出。") from None
                raise TerminalError("输入发送失败，连接已断开；请检查输出后再决定是否重试。") from None
            with self._lock:
                self.bytes_sent += len(raw)
                self.last_input_at = utc_now()
                self.last_input_by = actor
                self.last_activity = time.monotonic()
        finally:
            self._send_lock.release()
        details: dict[str, Any] = {"bytes": len(raw)}
        if key is not None:
            details["key"] = key
        self.manager.log.add("send_key" if key else "send_input", actor=actor,
                             connection_id=self.connection_id, **details)
        return dict(connection_id=self.connection_id, bytes_sent=len(raw),
                    input_output_start=output_start,
                    appended_enter=False, message="已发送指定输入，未自动追加回车。")

    def resize(self, cols: int, rows: int, *, actor: str) -> dict[str, Any]:
        if not 20 <= cols <= 500 or not 8 <= rows <= 300:
            raise TerminalError("终端尺寸范围：cols 20–500，rows 8–300。")
        with self._lock:
            if self._stop.is_set() or self.status not in ACTIVE_STATES:
                self._check_connected()
            self.cols, self.rows = cols, rows
            self._resize_requested = True
            ws = self._ws if not self._protocol.waiting else None
        pending = ws is None
        if ws is not None:
            pending = not self._send_control({"type": "resize"}, expected_socket=ws, initial_ready=True)
        self.manager.log.add("resize_terminal", actor=actor, connection_id=self.connection_id,
                             cols=cols, rows=rows)
        return dict(connection_id=self.connection_id, cols=cols, rows=rows, pending=pending)

    def close(self, *, reason: str = "disconnected", actor: str = "app", error: bool = False,
              notify_remote: bool = True, expected_socket: Any = None,
              allow_late_stop: bool = True) -> bool:
        with self._lock:
            if self._stop.is_set() or (expected_socket is not None and self._ws is not expected_socket):
                return False
            self._stop.set()
            self.status = "error" if error else "disconnected"
            self.close_reason = reason
            self.disconnected_at = utc_now()
            self.reconnecting_since = None
            ws = self._ws
            self._ws = None
            stop_type = self._protocol.stop_type if notify_remote and not error else None
            if (ws is None and self._dialers and allow_late_stop and stop_type is not None
                    and (self._resume_deadline is None or time.monotonic() < self._resume_deadline)):
                # The exact in-flight handshake may still attach this session. A
                # later dial is refused before it sends its request.
                self._late_stop_type = stop_type
        self.output.close()
        if ws is not None:
            self._close_socket(ws, stop_type=stop_type)
        with self._lock:
            self._close_complete = True
            self._release_ownership_if_idle()
        self.manager.log.add("terminal_closed", actor=actor, connection_id=self.connection_id,
                             reason=reason, status=self.status,
                             message=f"会话已结束（{CLOSE_REASONS.get(reason, reason)}）。")
        self.manager.changed(self)
        return True

    def add_collaborator(self, identity: str, details: dict[str, Any]) -> None:
        with self._lock:
            self._collaborators[identity] = details
        self.manager.changed(self)

    def remove_collaborator(self, identity: str) -> None:
        with self._lock:
            self._collaborators.pop(identity, None)
        self.manager.changed(self)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            parsed = urlsplit(self.config.base_url)
            host = parsed.hostname or ""
            if ":" in host:
                host = f"[{host}]"
            if parsed.port:
                host += f":{parsed.port}"
            endpoint = urlunsplit(("wss" if parsed.scheme == "https" else "ws", host,
                                   f"/api/admin/client/{self.server['uuid']}/terminal", "", ""))
            result = dict(
                connection_id=self.connection_id, window_number=self.number, label=self.label,
                server=dict(self.server), status=self.status, transport="komari-websocket-pty",
                status_message=RECONNECTING_MESSAGE if self.status == "reconnecting" else STATUS_LABELS.get(self.status, self.status),
                remote_endpoint=endpoint, created_by=self.created_by, created_at=self.created_at,
                connected_at=self.connected_at, disconnected_at=self.disconnected_at,
                last_input_at=self.last_input_at, last_output_at=self.last_output_at,
                last_input_by=self.last_input_by, last_heartbeat_at=self.last_heartbeat_at,
                heartbeat_rtt_ms=self._protocol.heartbeat_rtt_ms() if self.status == "connected" else None,
                resumed_from_panel=self.resumed_from_panel,
                idle_seconds=round(time.monotonic() - self.last_activity, 1),
                cols=self.cols, rows=self.rows, bytes_sent=self.bytes_sent,
                bytes_received=self.bytes_received, close_reason=self.close_reason,
                reconnect_attempts=self.reconnect_attempts,
                reconnecting_since=self.reconnecting_since,
                sticky_minutes=int(getattr(self.config, "mcp_sticky_minutes", 0) or 0),
                collaborators=[dict(item) for item in self._collaborators.values()],
            )
        result.update(self.output.bounds())
        return result


class TerminalManager:
    def __init__(self, config: AgentConfig, log: OperationLog,
                 client_factory: Callable = KomariClient):
        self.config = replace(config)
        self.log = log
        self.client_factory = client_factory
        self._lock = threading.RLock()
        self._sessions: dict[str, TerminalSession] = {}
        self._recovery_epoch = 0
        self._servers: dict[str, dict[str, Any]] = {}
        self._status: dict[str, dict[str, Any]] = {}
        self._numbers: dict[str, int] = {}
        self.catalog_updated_at: str | None = None
        self.on_event: Callable[[dict[str, Any]], None] | None = None
        self.accepting_connections = True
        self._shutdown = threading.Event()
        self._reaper = threading.Thread(target=self._reap_idle, name="mcp-idle-check", daemon=True)
        self._reaper.start()

    @staticmethod
    def _config_identity(config: AgentConfig) -> tuple[str, str]:
        origin = terminal_key(config.base_url, "", "")[0]
        return origin, config.cookie_header()

    def update_config(self, config: AgentConfig) -> None:
        with self._lock:
            if self._config_identity(config) != self._config_identity(self.config):
                self._recovery_epoch += 1
                self._servers.clear()
                self._status.clear()
                self.catalog_updated_at = None
            self.config = replace(config)

    def set_accepting_connections(self, enabled: bool) -> None:
        with self._lock:
            if self.accepting_connections != enabled:
                self._recovery_epoch += 1
            self.accepting_connections = enabled

    def update_catalog(self, config: AgentConfig, clients: list[dict[str, Any]],
                       statuses: dict[str, dict[str, Any]]) -> None:
        with self._lock:
            self.update_config(config)
            self._servers = {str(item["uuid"]): public_fields(item, SERVER_FIELDS)
                             for item in clients if item.get("uuid")}
            self._status = {key: public_fields(value, STATUS_FIELDS) for key, value in statuses.items()}
            self.catalog_updated_at = utc_now()

    def refresh_catalog(self) -> None:
        with self._lock:
            config = replace(self.config)
            epoch = self._recovery_epoch
        client = self.client_factory(config)
        try:
            clients = client.get_clients()
            status = normalize_latest_status(client.get_latest_status())
        except Exception as exc:
            raise TerminalError(connection_error(exc)) from None
        finally:
            session = getattr(client, "session", None)
            if session is not None:
                session.close()
        with self._lock:
            if epoch != self._recovery_epoch or self._config_identity(config) != self._config_identity(self.config):
                raise TerminalError("面板或登录状态已改变，请重新刷新目录。")
            self.update_catalog(self.config, clients, status)

    def list_terminals(self, query: str = "") -> dict[str, Any]:
        with self._lock:
            servers = []
            terms = query.casefold().split()
            for uuid, server in self._servers.items():
                summary = public_fields(server, ("uuid", "name", "ipv4", "ipv6", "os", "group", "region"))
                searchable = " ".join(str(value) for value in summary.values()).casefold()
                if terms and not any(term in searchable for term in terms):
                    continue
                ids = [key for key, value in self._sessions.items()
                       if value.server["uuid"] == uuid and value.status in ACTIVE_STATES]
                servers.append(dict(summary, online=self._status.get(uuid, {}).get("online"),
                                    open_window_count=len(ids), connection_ids=ids))
            return dict(terminals=servers, total=len(servers), catalog_updated_at=self.catalog_updated_at,
                        status_note="节点在线状态为最近一次面板快照；refresh=true 可刷新。")

    def sessions(self) -> list[TerminalSession]:
        with self._lock:
            return list(self._sessions.values())

    def get_terminal(self, server_uuid: str) -> dict[str, Any]:
        with self._lock:
            server = self._servers.get(server_uuid)
            if server is None:
                raise TerminalError("找不到服务器 UUID；请先调用 list_terminals。")
            ids = [key for key, value in self._sessions.items()
                   if value.server["uuid"] == server_uuid and value.status in ACTIVE_STATES]
            return dict(server=dict(server), status=dict(self._status.get(server_uuid, {})),
                        connection_ids=ids, open_window_count=len(ids),
                        catalog_updated_at=self.catalog_updated_at)

    def get(self, connection_id: str) -> TerminalSession:
        with self._lock:
            value = self._sessions.get(connection_id)
        if value is None:
            raise TerminalError("找不到 connection_id；请调用 list_connections 获取当前窗口 ID。")
        return value

    def list_connections(self, include_closed: bool = False) -> dict[str, Any]:
        values = [session.snapshot() for session in self.sessions()
                  if include_closed or session.status in ACTIVE_STATES]
        return dict(connections=values, total=len(values),
                    open_window_count=sum(item["status"] in ACTIVE_STATES for item in values))

    def purge_closed(self) -> int:
        """清除已断开/出错的窗口记录，避免界面列表无限堆积。"""
        with self._lock:
            closed = [key for key, value in self._sessions.items()
                      if value.status not in ACTIVE_STATES]
            for key in closed:
                self._sessions.pop(key, None)
        return len(closed)

    def recovery_generation(self) -> int:
        with self._lock:
            return self._recovery_epoch

    def _recovery_config(self, server_uuid: str, expected_epoch: int | None = None) -> tuple[AgentConfig, int]:
        with self._lock:
            if self._shutdown.is_set() or not self.accepting_connections:
                raise TerminalError("MCP 已停止或正在退出。")
            if expected_epoch is not None and expected_epoch != self._recovery_epoch:
                raise TerminalError("面板或登录状态已改变，或 MCP 服务已重启；请关闭并重新打开恢复列表。")
            if server_uuid not in self._servers:
                raise TerminalError("请先选择已加载的服务器。")
            return replace(self.config), self._recovery_epoch

    def _validate_recovery_config(self, server_uuid: str, config: AgentConfig, epoch: int) -> None:
        current, _ = self._recovery_config(server_uuid, epoch)
        if self._config_identity(current) != self._config_identity(config):
            raise TerminalError("面板或登录状态已改变，或 MCP 服务已重启；请关闭并重新打开恢复列表。")

    def _recovery_rpc(self, config: AgentConfig, method: str, value: str, *,
                      preflight: Callable[[], None] | None = None, destructive: bool = False):
        client = None
        attempted = False
        try:
            client = self.client_factory(config)
            rpc = getattr(client, method)
            if preflight is not None:
                preflight()
            attempted = True
            return rpc(value)
        except KomariRecoveryAuthError:
            raise TerminalRecoveryAuthError("当前登录无权管理恢复会话；请确认使用面板管理员账号。") from None
        except KomariUnsupportedError:
            raise TerminalRecoveryUnsupported("这个面板版本不支持恢复会话管理；本地自动续接不受影响。") from None
        except KomariRecoveryOutcomeUnknown:
            raise TerminalRecoveryOutcomeUnknown("终止结果未确认，请先刷新列表核对，不要直接重试。") from None
        except KomariError as exc:
            raise TerminalError(str(exc)) from None  # Recovery client emits credential-free diagnostics.
        except TerminalError:
            raise
        except Exception as exc:
            if destructive and attempted:
                raise TerminalRecoveryOutcomeUnknown("终止结果未确认，请先刷新列表核对，不要直接重试。") from None
            raise TerminalError(connection_error(exc)) from None
        finally:
            session = getattr(client, "session", None)
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass  # The request result takes priority over HTTP cleanup.

    def list_recoverable(self, server_uuid: str, *, expected_epoch: int | None = None) -> list[dict[str, Any]]:
        config, epoch = self._recovery_config(server_uuid, expected_epoch)

        def preflight():
            self._validate_recovery_config(server_uuid, config, epoch)
        rows = self._recovery_rpc(config, "list_recoverable_terminal_sessions", server_uuid, preflight=preflight)
        with self._lock:
            preflight()
            return [row for row in rows
                    if not TERMINAL_OWNERSHIP.occupied(terminal_key(config.base_url, server_uuid, row["request_id"]))]

    @contextmanager
    def _selected_recovery(self, server_uuid: str, request_id: str, expected_epoch: int | None):
        config, epoch = self._recovery_config(server_uuid, expected_epoch)
        key = terminal_key(config.base_url, server_uuid, request_id)
        reservation = _RecoveryReservation()
        if not TERMINAL_OWNERSHIP.claim(key, reservation):
            raise TerminalError("该会话正在被本程序恢复或使用，请查看打开的终端窗口。")
        try:
            def preflight():
                self._validate_recovery_config(server_uuid, config, epoch)
            rows = self._recovery_rpc(config, "list_recoverable_terminal_sessions", server_uuid, preflight=preflight)
            row = next((row for row in rows if row["request_id"] == request_id), None)
            if row is None:
                raise TerminalError("该会话已过期、已被恢复或已结束，请刷新列表。")
            preflight()
            yield config, epoch, key, reservation, row, preflight
        finally:
            TERMINAL_OWNERSHIP.release(key, reservation)

    def resume_recoverable(self, server_uuid: str, request_id: str, *, label: str = "",
                           actor: str = "gui", expected_epoch: int | None = None) -> dict[str, Any]:
        with self._selected_recovery(server_uuid, request_id, expected_epoch) as (
                config, epoch, key, reservation, row, preflight):
            if row["agent_connected"] is False:
                # A detached Agent requires a fresh dispatch. An offline node
                # makes Komari close the retained session, so unknown is not a go-ahead.
                try:
                    online = self._recovery_rpc(config, "get_terminal_node_online", server_uuid, preflight=preflight)
                except (TerminalRecoveryAuthError, TerminalRecoveryUnsupported):
                    raise
                except TerminalError:
                    preflight()  # Preserve a specific stale-account/service diagnostic, if applicable.
                    raise TerminalRecoveryNodeStatusUnknown("无法确认节点在线，已保留原会话，请刷新服务器状态。") from None
                preflight()
                if online is False:
                    raise TerminalRecoveryNodeOffline("节点当前离线，请刷新服务器状态并等它上线后再恢复。")
                if online is not True:
                    raise TerminalRecoveryNodeStatusUnknown("无法确认节点在线，已保留原会话，请刷新服务器状态。")
            return self._open(server_uuid, label=label, cols=120, rows=36, two_fa_code="",
                              actor=actor, request_id=request_id, recovery=(config, epoch, key, reservation))

    def terminate_recoverable(self, server_uuid: str, request_id: str, *, actor: str = "gui",
                              expected_epoch: int | None = None) -> bool:
        with self._selected_recovery(server_uuid, request_id, expected_epoch) as (config, _, _, _, _, preflight):
            try:
                terminated = self._recovery_rpc(config, "terminate_recoverable_terminal_session", request_id,
                                                preflight=preflight, destructive=True)
            except TerminalRecoveryOutcomeUnknown:
                self.log.add("recoverable_session_termination_unknown", actor=actor, server_uuid=server_uuid)
                raise
        self.log.add("recoverable_session_termination", actor=actor, server_uuid=server_uuid,
                     terminated=terminated)
        return terminated

    def connect(self, server_uuid: str, *, label: str = "", cols: int = 120, rows: int = 36,
                two_fa_code: str = "", actor: str = "mcp", expected_epoch: int | None = None) -> dict[str, Any]:
        return self._open(server_uuid, label=label, cols=cols, rows=rows,
                          two_fa_code=two_fa_code, actor=actor, expected_epoch=expected_epoch)

    def _open(self, server_uuid: str, *, label: str, cols: int, rows: int, two_fa_code: str,
              actor: str, request_id: str = "",
              recovery: tuple[AgentConfig, int, TerminalKey, _RecoveryReservation] | None = None,
              expected_epoch: int | None = None) -> dict[str, Any]:
        if not 20 <= cols <= 500 or not 8 <= rows <= 300:
            raise TerminalError("终端尺寸范围：cols 20–500，rows 8–300。")
        with self._lock:
            if self._shutdown.is_set() or not self.accepting_connections:
                raise TerminalError("MCP 正在停止，暂不接受新终端。")
            server = self._servers.get(server_uuid)
            if server is None:
                raise TerminalError("找不到服务器 UUID；请先调用 list_terminals（需要时 refresh=true）。")
            active = [value for value in self._sessions.values() if value.status in ACTIVE_STATES]
            if len(active) >= MAX_CONNECTIONS:
                raise TerminalWindowLimit(f"已达到 {MAX_CONNECTIONS} 个活动窗口上限，请先断开不用的窗口。")
            before = sum(item.server["uuid"] == server_uuid for item in active)
            self._numbers[server_uuid] = self._numbers.get(server_uuid, 0) + 1
            if recovery is not None:
                connection_config, epoch, key, reservation = recovery
                self._validate_recovery_config(server_uuid, connection_config, epoch)
            else:
                connection_config, epoch = self._recovery_config(server_uuid, expected_epoch)
            session = TerminalSession(self, dict(server), connection_config, label, actor,
                                      self._numbers[server_uuid], cols, rows)
            if recovery is not None:
                if not TERMINAL_OWNERSHIP.claim(key, session, transfer_from=reservation):
                    raise TerminalError("该终端已被本程序使用，请刷新列表。")
                session._owned_key = key
                session.resumed_from_panel = True
                session._resize_requested = False  # Preserve the original PTY's size until user resizes.
            self._sessions[session.connection_id] = session
        @contextmanager
        def preflight():
            with self._lock:
                self._validate_recovery_config(server_uuid, connection_config, epoch)
                yield

        try:
            self.changed(session)
            self.log.add("terminal_connecting", actor=actor, connection_id=session.connection_id,
                         server_uuid=server_uuid, existing_windows=before)
            session.connect(two_fa_code, request_id=request_id, preflight=preflight)
        except Exception:
            session.close(reason="终端未能打开", error=True, notify_remote=False)
            raise
        current = sum(item.server["uuid"] == server_uuid and item.status in ACTIVE_STATES
                      for item in self.sessions())
        return dict(connection=session.snapshot(), already_open_windows=before,
                    open_window_count=current,
                    message=("已请求恢复原终端；请等待远端就绪，不会改为新建会话。" if request_id else
                             f"已新建独立终端窗口，该服务器当前已打开 {current} 个窗口（连接前 {before} 个）。已有窗口继续运行。"))

    def disconnect(self, connection_id: str, *, actor: str = "mcp") -> dict[str, Any]:
        session = self.get(connection_id)
        session.close(reason="requested", actor=actor)
        return dict(connection=session.snapshot())

    def disconnect_all(self, *, actor: str = "app") -> None:
        with self._lock:
            allow_late_stop = self.accepting_connections and not self._shutdown.is_set()
        for session in self.sessions():
            session.close(reason="disconnect_all", actor=actor, allow_late_stop=allow_late_stop)

    def changed(self, session: TerminalSession) -> None:
        if session.status not in ACTIVE_STATES:
            with self._lock:
                closed = sorted((value for value in self._sessions.values() if value.status not in ACTIVE_STATES),
                                key=lambda value: value.disconnected_at or value.created_at)
                for expired in closed[:-MAX_HISTORY]:
                    self._sessions.pop(expired.connection_id, None)
        callback = self.on_event
        if callback is not None and not self._shutdown.is_set():
            try:
                callback(session.snapshot())
            except RuntimeError:
                pass  # The Qt receiver can have been destroyed during application exit.

    def _reap_idle(self) -> None:
        while not self._shutdown.wait(2):
            minutes = getattr(self.config, "mcp_idle_minutes", 0)
            if minutes:
                for session in self.sessions():
                    if session.status == "connected" and time.monotonic() - session.last_activity > minutes * 60:
                        session.close(reason="idle_timeout")

    def shutdown(self) -> None:
        self.set_accepting_connections(False)
        self._shutdown.set()
        self.disconnect_all()
        deadline = time.monotonic() + 3
        threads = [self._reaper] + [thread for session in self.sessions() for thread in session._threads]
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(timeout=max(0, deadline - time.monotonic()))
