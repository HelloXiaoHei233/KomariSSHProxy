from __future__ import annotations

import io
import json
import socket
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

try:
    import paramiko
except ImportError:  # pragma: no cover - handled at runtime in the UI.
    paramiko = None

try:
    from websocket import ABNF, WebSocketTimeoutException
except ImportError:  # pragma: no cover
    ABNF = None
    WebSocketTimeoutException = None

from config import AgentConfig, CONFIG_PATH
from komari_client import KomariClient
from terminal_ownership import TERMINAL_OWNERSHIP, TerminalKey, terminal_key
from terminal_protocol import HEARTBEAT_INTERVAL, RETENTION_SECONDS, TerminalProtocol, reconnect_failure
from sftp_backend import sftp_subsystem_args


LogCallback = Callable[[str], None]
StateCallback = Callable[[str, bool], None]


def require_paramiko() -> None:
    if paramiko is None:
        raise RuntimeError("缺少 paramiko，请先运行: pip install -r requirements.txt")
    if ABNF is None:
        raise RuntimeError("缺少 websocket-client，请先运行: pip install -r requirements.txt")


def bridge_error(exc: Exception) -> str:
    """把底层异常收敛成不含 Cookie、URL 与 2FA 的简短原因。"""
    status = getattr(exc, "status_code", None)
    suffix = f"，HTTP {status}" if isinstance(status, int) else ""
    return f"{type(exc).__name__}{suffix}"


class TerminalBridge:
    """把本地 SSH shell 桥接到面板 WebSocket PTY。

    与 MCP 终端一致，这里同样支持粘性会话：面板在终端建立后会下发 ``request_id``，
    掉线时用它在粘性窗口内重挂同一个终端，期间本地 SSH 通道保持不动。
    """

    def __init__(
        self,
        config: AgentConfig,
        uuid: str,
        cols: int,
        rows: int,
        log: LogCallback,
    ):
        self.config = config
        self.uuid = uuid
        self.cols = cols
        self.rows = rows
        self.log = log
        self.stop_event = threading.Event()
        self.ws = None
        self._protocol = TerminalProtocol()
        self._resume_deadline: float | None = None
        self._reported_rtt = False
        self.channel = None
        self._ws_lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._owned_key: TerminalKey | None = None
        self._reconnect_workers = 0
        self._closing_sockets = 0
        self._terminate_on_late_attach = False
        self._initializing = False
        self.remote_request_id = ""
        self.reconnect_attempts = 0
        self._close_notified = False

    def _connect_socket(self, code: str, **options: Any):
        client = KomariClient(self.config)
        ws = None
        try:
            ws = client.connect_terminal(
                self.uuid, code, client_id=self._protocol.client_id, **options
            )
            ws.settimeout(2)
            return ws
        except Exception:
            self._close_socket(ws)
            raise
        finally:
            session = getattr(client, "session", None)
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass  # HTTP 清理失败不应让已打开的 WebSocket 失去接管者。

    def run(self, channel) -> None:
        self.channel = channel
        self.log(f"连接远端终端: {self.uuid}")
        if self.stop_event.is_set():
            return
        ws = self._connect_socket(self.config.terminal_2fa_code)
        with self._ws_lock:
            stopped = self.stop_event.is_set()
            stop_type = self._protocol.stop_type if self._terminate_on_late_attach else None
            if not stopped:
                self._protocol.begin_socket()
                self.ws = ws
        if stopped:
            self._close_socket(ws, stop_type=stop_type)
            return
        self.log("远端 WebSocket 已连接，等待终端就绪")

        ws_thread = threading.Thread(target=self._ws_to_ssh, name="ws-to-ssh", daemon=True)
        heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop, name="terminal-heartbeat", daemon=True
        )
        ws_thread.start()
        heartbeat_thread.start()
        try:
            self._ssh_to_ws()
        finally:
            self.stop(notify_remote=False)
            ws_thread.join(timeout=2)
            heartbeat_thread.join(timeout=2)
            self.log("终端桥接已断开")

    def stop(self, *, notify_remote: bool = True) -> None:
        self.stop_event.set()
        with self._ws_lock:
            ws, self.ws = self.ws, None
            stop_type = self._protocol.stop_type if notify_remote and not self._close_notified else None
            self._terminate_on_late_attach |= stop_type is not None
            self._close_notified = True
            self._closing_sockets += int(ws is not None)
        self._close_socket(ws, stop_type=stop_type)
        with self._ws_lock:
            self._closing_sockets -= int(ws is not None)
            if not self._reconnect_workers and not self._closing_sockets:
                self._release_ownership()
        channel = self.channel
        if channel is not None:
            try:
                channel.close()
            except Exception:
                pass

    def _release_ownership(self) -> None:
        if self._owned_key is not None:
            TERMINAL_OWNERSHIP.release(self._owned_key, self)
            self._owned_key = None

    @staticmethod
    def _close_socket(ws, *, stop_type: str | None = None) -> None:
        if ws is None:
            return
        if stop_type is not None:
            # 本地主动停止时即使尚未收到 request_id，也要通知面板结束会话。
            try:
                ws.send(json.dumps({"type": stop_type}), opcode=ABNF.OPCODE_TEXT)
            except Exception:
                pass
        try:
            ws.abort()
        except Exception:
            pass
        try:
            ws.close(timeout=0)
        except Exception:
            pass
        try:
            # websocket-client 收到对端 CLOSE 后会提前返回，需要再 shutdown 一次。
            ws.shutdown()
        except Exception:
            pass

    def send_resize(self, cols: int, rows: int) -> None:
        with self._ws_lock:
            self.cols = max(20, int(cols or self.cols))
            self.rows = max(8, int(rows or self.rows))
            ws = self.ws if not self._protocol.waiting else None
        if ws is not None and not self._send_resize(ws):
            self._handle_disconnect("窗口大小同步失败", ws)

    def _send_resize(self, ws) -> bool:
        with self._send_lock:
            with self._ws_lock:
                if self.ws is not ws or self.stop_event.is_set() or self._protocol.waiting:
                    return True  # New size remains saved for the active socket.
                cols, rows = self.cols, self.rows
            sent = self._write(ws, json.dumps({"type": "resize", "cols": cols, "rows": rows}),
                               ABNF.OPCODE_TEXT)
        if sent:
            self.log(f"窗口大小同步: {cols}x{rows}")
        return sent

    def _ssh_to_ws(self) -> None:
        self.channel.settimeout(0.5)
        pending = b""
        while not self.stop_event.is_set():
            with self._ws_lock:
                blocked = self.ws is None or self._protocol.waiting or self._initializing
            if blocked:
                # 不主动消费 SSH 缓冲；若 recv 与 abort 交错，最多保留一块尚未尝试发送的输入。
                eof = getattr(self.channel, "eof_received", False) is True and not self.channel.recv_ready()
                if getattr(self.channel, "closed", False) is True or eof or self.stop_event.wait(0.1):
                    return
                continue
            if not pending:
                try:
                    pending = self.channel.recv(8192)
                except socket.timeout:
                    continue
                except Exception as exc:
                    self.log(f"SSH 读取结束: {exc}")
                    break
                if not pending:
                    break
            with self._ws_lock:
                ws = self.ws
            sent = self._send_binary(pending, expected_socket=ws)
            if sent is None:
                continue  # The chunk was never admitted to a write.
            if sent:
                self.log(f"IN  SSH -> WS  {len(pending)} bytes  {preview_bytes(pending)}")
            else:
                self.log("输入发送失败，状态不确定，不自动重发")
                if not self._handle_disconnect("终端输入发送失败", ws):
                    break
            pending = b""

    def _ws_to_ssh(self) -> None:
        while not self.stop_event.is_set():
            with self._ws_lock:
                ws = self.ws
                resume_expired = (self._resume_deadline is not None
                                  and time.monotonic() >= self._resume_deadline)
                if ws is not None and (self._protocol.expired() or resume_expired):
                    self.stop_event.set()
                    self.log("等待远端终端就绪超时，终端已结束")
                    break
            if ws is None:
                # 重连期间由 _reconnect 持有控制权；这里等待它交接新的连接。
                if self.stop_event.wait(0.2):
                    return
                continue
            try:
                opcode, message = ws.recv_data()
            except WebSocketTimeoutException:
                continue
            except Exception as exc:
                if self.stop_event.is_set():
                    return
                if not self._handle_disconnect(bridge_error(exc), ws):
                    break
                continue
            if opcode == ABNF.OPCODE_CLOSE or message is None:
                if not self._handle_disconnect("远端已关闭会话", ws):
                    break
                continue
            if opcode not in {ABNF.OPCODE_TEXT, ABNF.OPCODE_BINARY} or not message:
                continue
            raw = message.encode("utf-8", errors="replace") if isinstance(message, str) else bytes(message)
            with self._ws_lock:
                if ws is not self.ws or self.stop_event.is_set():
                    continue
                waiting = self._protocol.waiting
                deadlines = [x for x in (self._protocol.readiness_deadline, self._resume_deadline) if x is not None]
                if deadlines and time.monotonic() >= min(deadlines):
                    self.stop_event.set()
                    self.log("等待远端终端就绪超时，终端已结束")
                    break
                kind, request_id = self._protocol.consume(opcode, raw)
                if kind == "terminate":
                    self._close_notified = True  # 终态：不重连，也不向面板回送结束帧。
                    self.stop_event.set()
                    self.log("远端已终止会话")
                    break
                if kind == "assigned" and request_id and not self._remember_request_id(request_id):
                    self._close_notified = True
                    self.stop_event.set()
                    self.log("该终端会话与当前连接不匹配，已停止桥接")
                    break
                if kind == "heartbeat_ack" and not self._reported_rtt:
                    rtt = self._protocol.heartbeat_rtt_ms()
                    if rtt is not None:
                        self.log(f"终端心跳往返：{rtt:g} ms")
                        self._reported_rtt = True
                if kind == "abort":
                    self._reported_rtt = False
                    self.log("远端 Agent 暂时断开，等待原连接恢复")
                ready = waiting and not self._protocol.waiting
                if ready:
                    self._initializing = True
                modern = self._protocol.modern
            if ready:
                if not self._send_resize(ws) or (modern and not self._send_heartbeat(ws)):
                    if not self._handle_disconnect("终端就绪后的控制帧发送失败", ws):
                        break
                    continue
                with self._ws_lock:
                    if ws is not self.ws or self.stop_event.is_set():
                        continue
                    if deadlines and time.monotonic() >= min(deadlines):
                        self.stop_event.set()
                        self.log("等待远端终端就绪超时，终端已结束")
                        break
                    self._initializing = False
                    self._resume_deadline = None
                self.log("远端终端已就绪")
            if kind == "legacy_close" and not self._handle_disconnect("远端已关闭会话", ws):
                break
            if kind != "data":
                continue
            try:
                self.channel.sendall(raw)
                self.log(f"OUT WS  -> SSH {len(raw)} bytes  {preview_bytes(raw)}")
            except Exception as exc:
                self.log(f"SSH 写入结束: {exc}")
                break
        self.stop(notify_remote=False)

    def _remember_request_id(self, request_id: str) -> bool:
        with self._ws_lock:
            if self.remote_request_id and self.remote_request_id != request_id:
                return False
            if self._owned_key is not None:
                return True
            key = terminal_key(self.config.base_url, self.uuid, request_id)
            if not TERMINAL_OWNERSHIP.claim(key, self):
                return False
            self._owned_key = key
            self.remote_request_id = request_id
        if int(getattr(self.config, "ssh_sticky_minutes", 0) or 0):
            self.log("已取得面板会话标识：远端掉线时会自动重挂同一终端")
        return True

    def _handle_disconnect(self, reason: str, ws: Any) -> bool:
        """Invalidate the old socket before scheduling a single reconnect worker."""
        with self._ws_lock:
            if self.stop_event.is_set():
                return False
            if ws is not self.ws:
                return True
            minutes = int(getattr(self.config, "ssh_sticky_minutes", 0) or 0)
            request_id = self.remote_request_id
            if not minutes or not request_id:
                self.stop_event.set()
                self.log(f"远端会话断开: {reason}")
                return False
            if self._resume_deadline is None:
                seconds = minutes * 60
                if self._protocol.modern:
                    seconds = min(seconds, RETENTION_SECONDS)
                self._resume_deadline = time.monotonic() + seconds
            deadline = self._resume_deadline
            self.ws = None
            self._initializing = False
            self._reconnect_workers += 1

        def work():
            try:
                self._close_socket(ws)
                if not self._reconnect(deadline, request_id):
                    self.stop(notify_remote=False)
            finally:
                with self._ws_lock:
                    self._reconnect_workers -= 1
                    if self.stop_event.is_set() and not self._reconnect_workers and not self._closing_sockets:
                        self._release_ownership()

        threading.Thread(target=work, name="ssh-terminal-reconnect", daemon=True).start()
        return True

    def _reconnect(self, deadline: float, request_id: str) -> bool:
        self.log("会话断开，正在重建连接")
        delay = 1.0
        while not self.stop_event.is_set():
            if self.stop_event.wait(min(delay, max(0, deadline - time.monotonic()))):
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.log("会话重建超时，终端已结束")
                return False
            delay = min(delay * 2, 15.0)
            try:
                ws = self._connect_socket("", timeout=min(20, remaining), request_id=request_id)
            except Exception as exc:
                self.reconnect_attempts += 1
                failure = reconnect_failure(exc)
                if failure is not None:
                    self.log(failure)
                    return False
                continue
            with self._ws_lock:
                stopped = self.stop_event.is_set()
                timed_out = time.monotonic() >= deadline
                if not stopped and not timed_out:
                    self._protocol.begin_socket(reattached=True)
                    self._reported_rtt = False
                    self.ws = ws
                    self.reconnect_attempts += 1
                    self.log(f"WebSocket 已重连，等待远端就绪（第 {self.reconnect_attempts} 次尝试）")
                    return True
                stop_type = self._protocol.stop_type if stopped and self._terminate_on_late_attach else None
            self._close_socket(ws, stop_type=stop_type)
            return False
        return False

    def _send_heartbeat(self, ws) -> bool:
        with self._send_lock:
            with self._ws_lock:
                if ws is not self.ws or self.stop_event.is_set():
                    return True
                stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                payload = self._protocol.heartbeat(stamp)
            return self._write(ws, json.dumps(payload), ABNF.OPCODE_TEXT)

    def _heartbeat_loop(self) -> None:
        while not self.stop_event.wait(HEARTBEAT_INTERVAL):
            with self._ws_lock:
                ws = self.ws
            if ws is not None and not self._send_heartbeat(ws) and not self._handle_disconnect("心跳发送失败", ws):
                self.stop_event.set()
                return

    def _send_binary(self, data: bytes, *, expected_socket: Any) -> bool | None:
        with self._send_lock:
            with self._ws_lock:
                ws = self.ws
                if (ws is None or ws is not expected_socket or self._protocol.waiting
                        or self._initializing or self.stop_event.is_set()):
                    return None
            return self._write(ws, data, ABNF.OPCODE_BINARY)

    def _write(self, ws, data: bytes | str, opcode: int) -> bool:
        try:
            ws.send(data, opcode=opcode)
            return True
        except Exception as exc:
            if not self.stop_event.is_set():
                self.log(f"WebSocket 写入失败: {bridge_error(exc)}")
            return False


class LocalSSHProxyServer:
    def __init__(
        self,
        config: AgentConfig,
        uuid: str,
        server_name: str,
        log: LogCallback,
        state: StateCallback,
    ):
        self.config = config
        self.uuid = uuid
        self.server_name = server_name
        self.log = log
        self.state = state
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.listen_socket: socket.socket | None = None
        self.host_key = None
        self.active_bridges: list[TerminalBridge] = []
        self.active_transports = []
        self._lock = threading.Lock()
        self._session_counter = 0

    @property
    def bind_host(self) -> str:
        return "0.0.0.0" if self.config.public_access else "127.0.0.1"

    @property
    def is_running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self) -> None:
        require_paramiko()
        if self.is_running:
            return
        self.stop_event.clear()
        self.host_key = load_or_create_host_key(self.config)
        self.thread = threading.Thread(target=self._serve, name="local-ssh-proxy", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        try:
            if self.listen_socket:
                self.listen_socket.close()
        except Exception:
            pass
        with self._lock:
            for bridge in list(self.active_bridges):
                bridge.stop()
            for transport in list(self.active_transports):
                try:
                    transport.close()
                except Exception:
                    pass
        if self.thread:
            self.thread.join(timeout=2)
        self.state("已停止", False)

    def _serve(self) -> None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.bind_host, int(self.config.ssh_port)))
            sock.listen(64)
            sock.settimeout(0.5)
            self.listen_socket = sock
            url = f"ssh://{self.config.ssh_username}@{self.bind_host}:{self.config.ssh_port}"
            self.log(f"本地 SSH 已监听: {url}")
            self.state(f"运行中 {url}", True)
        except Exception as exc:
            self.log(f"启动 SSH 监听失败: {exc}")
            self.state(f"启动失败: {exc}", False)
            return

        while not self.stop_event.is_set():
            try:
                client, addr = self.listen_socket.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_client,
                args=(client, addr),
                name=f"ssh-client-{addr[0]}:{addr[1]}",
                daemon=True,
            ).start()
        self.log("SSH 监听已退出")

    def _wait_for_shell(self, server, transport, timeout: float = 20) -> bool:
        """等待 shell 请求；纯子系统连接（例如只用 SFTP）不应让线程空转 20 秒。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if server.shell_event.wait(0.2):
                return True
            if self.stop_event.is_set() or not transport.is_active():
                return False
        return False

    def _hold_transport(self, transport) -> None:
        """子系统（例如 SFTP）仍占用连接时保持会话，避免 shell 结束就断开文件传输。"""
        while not self.stop_event.is_set() and transport.is_active():
            time.sleep(0.2)

    def _handle_client(self, client: socket.socket, addr) -> None:
        with self._lock:
            self._session_counter += 1
            session_id = self._session_counter
        address = f"#{session_id} {addr[0]}:{addr[1]}"
        self.log(f"SSH 客户端接入: {address}")
        transport = None
        bridge = None
        try:
            transport = paramiko.Transport(client)
            transport.set_keepalive(15)
            transport.add_server_key(self.host_key)
            # SFTP 子系统在独立通道上运行，与 shell 通道互不影响。
            transport.set_subsystem_handler(
                "sftp", *sftp_subsystem_args(self.config, self.uuid, self.log))
            server = ProxyServerInterface(self, address)
            with self._lock:
                self.active_transports.append(transport)
            transport.start_server(server=server)
            channel = transport.accept(20)
            if channel is None:
                # 没有会话通道时，这条连接仍可能只用于子系统（例如 SFTP）。
                self.log(f"SSH 客户端未打开 channel: {address}")
                self._hold_transport(transport)
                return
            if not self._wait_for_shell(server, transport):
                self.log(f"SSH 客户端未请求 shell: {address}")
                self._hold_transport(transport)
                return
            bridge = TerminalBridge(
                self.config,
                self.uuid,
                server.cols,
                server.rows,
                self.log,
            )
            server.bridge = bridge
            with self._lock:
                self.active_bridges.append(bridge)
            bridge.run(channel)
            # shell 结束后，同一连接上可能仍有 SFTP 在传输文件。
            self._hold_transport(transport)
        except Exception as exc:
            self.log(f"SSH 会话异常 {address}: {exc}")
        finally:
            if bridge:
                bridge.stop(notify_remote=False)
                with self._lock:
                    if bridge in self.active_bridges:
                        self.active_bridges.remove(bridge)
            if transport:
                try:
                    transport.close()
                except Exception:
                    pass
                with self._lock:
                    if transport in self.active_transports:
                        self.active_transports.remove(transport)
            try:
                client.close()
            except Exception:
                pass
            self.log(f"SSH 客户端断开: {address}")


class ProxyServerInterface(paramiko.ServerInterface if paramiko else object):
    def __init__(self, parent: LocalSSHProxyServer, address: str):
        self.parent = parent
        self.address = address
        self.shell_event = threading.Event()
        self.cols = parent.config.terminal_cols
        self.rows = parent.config.terminal_rows
        self.bridge: TerminalBridge | None = None

    def check_auth_password(self, username: str, password: str):
        if username == self.parent.config.ssh_username and password == self.parent.config.ssh_password:
            self.parent.log(f"SSH 登录成功: {self.address} / {username}")
            return paramiko.AUTH_SUCCESSFUL
        self.parent.log(f"SSH 登录失败: {self.address} / {username}")
        return paramiko.AUTH_FAILED

    def get_allowed_auths(self, username: str) -> str:
        return "password"

    def check_channel_request(self, kind: str, chanid: int):
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_pty_request(
        self,
        channel,
        term: bytes,
        width: int,
        height: int,
        pixelwidth: int,
        pixelheight: int,
        modes: bytes,
    ) -> bool:
        self.cols = max(20, int(width or self.cols))
        self.rows = max(8, int(height or self.rows))
        return True

    def check_channel_window_change_request(
        self,
        channel,
        width: int,
        height: int,
        pixelwidth: int,
        pixelheight: int,
    ) -> bool:
        self.cols = max(20, int(width or self.cols))
        self.rows = max(8, int(height or self.rows))
        if self.bridge:
            self.bridge.send_resize(self.cols, self.rows)
        return True

    def check_channel_shell_request(self, channel) -> bool:
        self.shell_event.set()
        return True

    def check_channel_subsystem_request(self, channel, name: str) -> bool:
        subsystem = name.decode("utf-8", errors="replace") if isinstance(name, bytes) else str(name)
        if subsystem.lower() == "sftp":
            # 交给 paramiko 的默认实现启动已注册的子系统处理器。
            self.parent.log(f"SFTP 子系统请求: {self.address}")
            return super().check_channel_subsystem_request(channel, subsystem.lower())
        self.parent.log(f"未知子系统请求已拒绝: {self.address} / {subsystem}")
        return False


def ensure_config_host_key(config: AgentConfig) -> None:
    require_paramiko()
    if config.ssh_host_key_pem.strip():
        return
    key = paramiko.RSAKey.generate(2048)
    output = io.StringIO()
    key.write_private_key(output)
    config.ssh_host_key_pem = output.getvalue().strip() + "\n"
    config.save(CONFIG_PATH)


def load_or_create_host_key(config: AgentConfig):
    require_paramiko()
    if not config.ssh_host_key_pem.strip():
        ensure_config_host_key(config)
    try:
        return paramiko.RSAKey.from_private_key(io.StringIO(config.ssh_host_key_pem))
    except Exception as exc:
        raise RuntimeError("SSH Host Key 解析失败，请删除 ini 中的 ssh_host_key_pem 后重启程序重新生成。") from exc


def preview_bytes(data: bytes, limit: int = 80) -> str:
    text = data[:limit].decode("utf-8", errors="replace")
    text = text.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
    if len(data) > limit:
        text += "..."
    return text
