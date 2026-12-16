"""Wire-level compatibility with legacy Komari and the 1.6.2 terminal protocol."""
from __future__ import annotations

import json
import time
from uuid import uuid4

from websocket import ABNF


WAITING_MESSAGE = "等待被控端连接 waiting for agent...\n".encode("utf-8")
LEGACY_EXPIRED = "Terminal session expired\n终端会话已过期\n".encode("utf-8")
RETENTION_SECONDS = 300


class TerminalProtocol:
    """One logical terminal; callers serialize accesses with their state lock."""

    def __init__(self) -> None:
        self.client_id = str(uuid4())
        self.modern = False
        self.begin_socket()

    def begin_socket(self, reattached: bool = False) -> None:
        self.reattached = reattached
        self.waiting = True
        self._deadline = time.monotonic() + RETENTION_SECONDS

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
                        self._deadline = time.monotonic() + RETENTION_SECONDS
                    if kind == "assigned" and not request_id:
                        return "ignore", ""
                    return kind, request_id if kind == "assigned" else ""
                if kind == "close":
                    return "legacy_close", ""
                return "ignore", ""
        if not self.modern:
            self.waiting = False
        return "data", ""
