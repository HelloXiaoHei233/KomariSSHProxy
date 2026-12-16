"""Process-wide exclusion between SSH ownership and detached-terminal management."""
from __future__ import annotations

from threading import Lock
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from config import normalize_base_url
from komari_client import KomariError, terminal_panel_base_url


TerminalKey = tuple[str, str, str]


def terminal_key(panel: str, node: str, request_id: str) -> TerminalKey:
    try:
        parsed = urlsplit(terminal_panel_base_url(panel))
        port = parsed.port
    except (KomariError, ValueError):
        return normalize_base_url(panel), node, request_id  # Undialed invalid config can be stored.
    if port == {"http": 80, "https": 443}.get(parsed.scheme):
        port = None
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    authority = f"{host}:{port}" if port is not None else host
    return f"{parsed.scheme}://{authority}{parsed.path.rstrip('/')}", node, request_id


class TerminalOwnership:
    def __init__(self) -> None:
        self._lock = Lock()
        self._owners: WeakValueDictionary = WeakValueDictionary()

    def occupied(self, key: TerminalKey) -> bool:
        with self._lock:
            return self._owners.get(key) is not None

    def claim(self, key: TerminalKey, owner: object, *, transfer_from: object | None = None) -> bool:
        with self._lock:
            current = self._owners.get(key)
            if transfer_from is not None:
                if current is not transfer_from:
                    return False
            elif current is not None and current is not owner:
                return False
            self._owners[key] = owner
            return True

    def release(self, key: TerminalKey, owner: object) -> None:
        with self._lock:
            if self._owners.get(key) is owner:
                self._owners.pop(key, None)


TERMINAL_OWNERSHIP = TerminalOwnership()
