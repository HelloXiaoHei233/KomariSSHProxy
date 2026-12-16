"""Wire-level compatibility with legacy Komari and the 1.6.2 terminal protocol."""
from __future__ import annotations

import json
import time
from uuid import uuid4

from websocket import ABNF


WAITING_MESSAGE = "等待被控端连接 waiting for agent...\n".encode("utf-8")
LEGACY_EXPIRED = "Terminal session expired\n终端会话已过期\n".encode("utf-8")
RETENTION_SECONDS = 300
HEARTBEAT_SAMPLE_TTL = 30


class TerminalProtocol:
    """One logical terminal; callers serialize accesses with their state lock."""

    def __init__(self) -> None:
        self.client_id = str(uuid4())
        self.modern = False
        self.begin_socket()

    def begin_socket(self, reattached: bool = False) -> None:
        self.reattached = reattached
        self._reset_heartbeat()
        self.waiting = True
        self._deadline = time.monotonic() + RETENTION_SECONDS

    def _reset_heartbeat(self) -> None:
        self._pending_heartbeat: tuple[str, float] | None = None
        self._heartbeat_sample: tuple[float, float] | None = None

    def heartbeat(self, timestamp: str = "", *, now: float | None = None) -> dict[str, str]:
        payload = {"type": "heartbeat"}
        if timestamp:
            payload["timestamp"] = timestamp
        if self.modern and not self.waiting:
            identity = uuid4().hex
            payload["id"] = identity
            self._pending_heartbeat = (identity, time.monotonic() if now is None else now)
        return payload

    def heartbeat_rtt_ms(self, *, now: float | None = None) -> float | None:
        if self.waiting or self._heartbeat_sample is None:
            return None
        at, rtt = self._heartbeat_sample
        elapsed = (time.monotonic() if now is None else now) - at
        return rtt if 0 <= elapsed <= HEARTBEAT_SAMPLE_TTL else None

    def _acknowledge_heartbeat(self, identity: object) -> bool:
        pending = self._pending_heartbeat
        if not isinstance(identity, str) or pending is None or self.waiting or identity != pending[0]:
            return False
        self._pending_heartbeat = None
        now = time.monotonic()
        elapsed = now - pending[1]
        if not 0 <= elapsed <= HEARTBEAT_SAMPLE_TTL:
            return False
        self._heartbeat_sample = (now, round(elapsed * 1000, 1))
        return True

    @property
    def stop_type(self) -> str:
        # 1.6.2 also accepts legacy "close" before the first capability frame.
        return "terminate" if self.modern else "close"

    def expired(self, now: float | None = None) -> bool:
        return self.waiting and (time.monotonic() if now is None else now) >= self._deadline

    def consume(self, opcode: int, raw: bytes) -> tuple[str, str]:
        if opcode not in {ABNF.OPCODE_TEXT, ABNF.OPCODE_BINARY} or not raw:
            return "ignore", ""
        if opcode == ABNF.OPCODE_BINARY:
            # Bytes from the PTY are never control (not even JSON-looking bytes).
            if not self.modern:
                self.waiting = False
            return "data", ""
        if raw == WAITING_MESSAGE:
            return ("wait" if self.reattached or self.modern else "data"), ""
        if self.reattached and raw == LEGACY_EXPIRED:
            return "terminate", ""
        try:
            frame = json.loads(raw.decode("utf-8")) if raw.lstrip().startswith(b"{") else None
        except (ValueError, RecursionError):
            frame = None
        if isinstance(frame, dict):
            request_id = frame.get("request_id")
            request_id = request_id.strip() if isinstance(request_id, str) else ""
            if frame.keys() == {"request_id"}:
                if not request_id:
                    return "ignore", ""
                if not self.modern:
                    self.waiting = False
                return "assigned", request_id
            kind = frame.get("type")
            if isinstance(kind, str) and kind:
                if kind in {"assigned", "ready", "abort", "terminate"}:
                    self.modern = True
                    if kind == "ready":
                        self.waiting = False
                    elif kind == "abort" and not self.waiting:
                        self.waiting = True
                        self._reset_heartbeat()
                        self._deadline = time.monotonic() + RETENTION_SECONDS
                    if kind == "assigned" and not request_id:
                        return "ignore", ""
                    return kind, request_id if kind == "assigned" else ""
                if kind == "heartbeat" and self._acknowledge_heartbeat(frame.get("id")):
                    return "heartbeat_ack", ""
                if kind == "close":
                    return "legacy_close", ""
                return "ignore", ""
        if not self.modern:
            self.waiting = False
        return "data", ""
