from __future__ import annotations

import json
import re
import ssl
from typing import Any
from urllib.parse import quote, urlencode, urljoin, urlparse

import requests
import websocket

from config import AgentConfig, normalize_base_url
from terminal_protocol import WAITING_MESSAGE as TERMINAL_WAITING_MESSAGE


class KomariError(RuntimeError):
    pass


class KomariUnsupportedError(KomariError):
    """The panel explicitly reported that the requested RPC method is absent."""


class KomariRecoveryAuthError(KomariError):
    """The panel rejected the caller's identity or terminal permissions."""


class KomariResponseError(KomariError):
    """Safe response diagnostics: never include response bodies or URL queries."""

    def __init__(self, path: str, status_code: int, content_type: str):
        self.status_code = status_code
        endpoint = urlparse(path).path
        kind = "HTML 页面" if content_type.split(";", 1)[0].strip().lower() == "text/html" else "非 JSON 响应"
        super().__init__(f"面板接口 {endpoint} 返回了{kind}（HTTP {status_code}）；请检查面板版本或站点访问限制。")


class KomariClient:
    def __init__(self, config: AgentConfig):
        self.config = config
        self.base_url = normalize_base_url(config.base_url)
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": config.user_agent})

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any | None = None,
        referer: str | None = None,
        timeout: float = 20,
    ) -> Any:
        url = urljoin(self.base_url + "/", path.lstrip("/"))
        headers = self._http_headers(referer=referer)
        response = self.session.request(
            method,
            url,
            headers=headers,
            json=json_body,
            timeout=timeout,
        )
        payload = self._read_json(response, path=path)
        if not response.ok:
            message = _message_from_payload(payload) or f"HTTP {response.status_code}"
            raise KomariError(message)
        return payload

    def raw_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        json_body: Any | None = None,
        stream: bool = False,
        allow_redirects: bool = True,
        referer: str | None = None,
        timeout: float = 20,
    ) -> requests.Response:
        """发送不解析 JSON 的请求，供文件下载/上传等二进制通道使用。

        调用方负责检查状态码并关闭响应；Cookie 与 User-Agent 仍由本客户端统一注入。
        """
        url = urljoin(self.base_url + "/", path.lstrip("/"))
        merged = self._http_headers(referer=referer)
        if headers:
            merged.update(headers)
        return self.session.request(
            method,
            url,
            headers=merged,
            params=params,
            data=data,
            json=json_body,
            timeout=timeout,
            stream=stream,
            allow_redirects=allow_redirects,
        )

    def validate(self) -> list[dict[str, Any]]:
        # Komari 1.5.0–1.5.1 exposed /api/admin/settings/xtermjs. It was
        # removed in 1.6.0 (upstream commit 68c284d); 1.6.x returns SPA HTML
        # for that missing GET route. Terminal preferences are not auth checks.
        # /api/admin/client/list is protected and present in 1.5.0–1.6.2;
        # use it directly on both versions, retaining the administrator check.
        return self.get_clients()

    def get_xterm_settings(self) -> dict[str, Any]:
        """Legacy optional API, verified on Komari 1.5.0–1.5.1, removed in 1.6.0.

        Kept for callers targeting old panels; never required for login.
        New panels use frontend defaults and do not expose a replacement API.
        """
        payload = self.request(
            "GET",
            "/api/admin/settings/xtermjs",
            referer=f"{self.base_url}/terminal",
        )
        if isinstance(payload, dict) and payload.get("status") == "success":
            data = payload.get("data")
            return data if isinstance(data, dict) else {}
        raise KomariError(_message_from_payload(payload) or "无法读取 xtermjs 设置")

    def get_me(self) -> dict[str, Any]:
        payload = self.request("GET", "/api/me")
        return payload if isinstance(payload, dict) else {}

    def get_clients(self) -> list[dict[str, Any]]:
        payload = self.request("GET", "/api/admin/client/list", referer=f"{self.base_url}/admin")
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict) and isinstance(payload.get("data"), list):
            return [item for item in payload["data"] if isinstance(item, dict)]
        raise KomariError("服务器列表响应格式不正确")

    def rpc_call(self, method: str, params: Any | None = None) -> Any:
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "id": 1}
        if params is not None:
            body["params"] = params
        payload = self.request("POST", "/api/rpc2", json_body=body)
        if isinstance(payload, dict):
            if "error" in payload:
                error = payload["error"]
                if isinstance(error, dict):
                    raise KomariError(str(error.get("message") or error))
                raise KomariError(str(error))
            return payload.get("result")
        raise KomariError("RPC2 响应格式不正确")

    def _recovery_rpc(self, method: str, params: dict[str, str], action: str) -> Any:
        # Inspect the HTTP status before decoding even an HTML login response.
        # Never replay a termination POST on redirect or echo an opaque request_id
        # from a backend error. Other RPC consumers retain their original errors.
        body = {"jsonrpc": "2.0", "method": method, "id": 1, "params": params}
        try:
            with self.raw_request("POST", "/api/rpc2", json_body=body, allow_redirects=False) as response:
                status = response.status_code
                if status in (401, 403):
                    raise KomariRecoveryAuthError(f"{action}失败：请检查登录状态和管理员权限（HTTP {status}）")
                if status != 200:
                    raise KomariError(f"{action}失败（HTTP {status}）")
                payload = self._read_json(response, path="/api/rpc2")
        except KomariResponseError:
            raise KomariError(f"{action}失败：面板未返回 JSON") from None
        except requests.RequestException:
            raise KomariError(f"{action}失败：网络请求异常") from None

        if (not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0"
                or type(payload.get("id")) is not int or payload["id"] != body["id"]
                or ("result" in payload) == ("error" in payload)):
            raise KomariError(f"{action}失败：RPC2 响应格式不正确")
        if "result" in payload:
            return payload["result"]
        error = payload["error"]
        if (not isinstance(error, dict) or type(error.get("code")) is not int
                or not isinstance(error.get("message"), str)):
            raise KomariError(f"{action}失败：RPC2 错误格式不正确")
        code = error["code"]
        # Komari 1.6.1 pkg/rpc/invoke.go returns the missing method as data.
        if code == -32601 and error.get("data", method) == method:
            raise KomariUnsupportedError(f"当前面板不支持{action}")
        if code in (-32040, -32041):
            raise KomariRecoveryAuthError(f"{action}失败：请检查登录状态和管理员权限（RPC {code}）")
        raise KomariError(f"{action}失败（RPC {code}）")

    def list_recoverable_terminal_sessions(self, uuid: str) -> list[dict[str, Any]]:
        """List only this node's detached terminals, never the unfiltered admin list."""
        if not _valid_recovery_key(uuid):
            raise KomariError("请选择有效的节点")
        rows = self._recovery_rpc("admin:listRecoverableTerminalSessions", {"uuid": uuid}, "查询可恢复终端")
        if not isinstance(rows, list):
            raise KomariError("可恢复终端列表格式不正确")
        sessions = []
        seen: set[str] = set()
        for row in rows:
            if (not isinstance(row, dict) or row.get("uuid") != uuid
                    or not _valid_recovery_key(row.get("request_id"))
                    or row["request_id"] in seen or not isinstance(row.get("agent_connected"), bool)):
                raise KomariError("可恢复终端列表包含无效、重复或其他节点的会话")
            seen.add(row["request_id"])
            sessions.append({"request_id": row["request_id"], "uuid": uuid, "agent_connected": row["agent_connected"]})
        return sessions

    def terminate_recoverable_terminal_session(self, request_id: str) -> bool:
        """End one explicit session. An empty acknowledgement means it is no longer available."""
        if not _valid_recovery_key(request_id):
            raise KomariError("请选择一个有效的终端会话")
        result = self._recovery_rpc("admin:terminateTerminalSessions", {"request_id": request_id}, "终止可恢复终端")
        terminated = result.get("terminated") if isinstance(result, dict) else None
        if terminated == []:
            return False
        if terminated != [request_id]:
            raise KomariError("终止终端的响应与所选会话不匹配")
        return True

    def get_nodes(self) -> dict[str, Any]:
        result = self.rpc_call("common:getNodes")
        return result if isinstance(result, dict) else {}

    def get_latest_status(self) -> dict[str, Any]:
        result = self.rpc_call("common:getNodesLatestStatus")
        return result if isinstance(result, dict) else {}

    def connect_terminal(self, uuid: str, two_fa_code: str = "", timeout: float = 20,
                         request_id: str = "", *, client_id: str = ""):
        url = self.terminal_ws_url(uuid, two_fa_code, request_id, client_id=client_id)
        referer = f"{self.base_url}/terminal?uuid={quote(uuid)}"
        headers = [
            f"User-Agent: {self.config.user_agent}",
            "Cache-Control: no-cache",
            "Pragma: no-cache",
            f"Accept-Language: {self.config.language},zh;q=0.9,en;q=0.6",
            f"Referer: {referer}",
        ]
        cookie = self.config.cookie_header()
        ws = websocket.create_connection(
            url,
            timeout=timeout,
            header=headers,
            cookie=cookie or None,
            origin=self.config.origin,
            sslopt={"cert_reqs": ssl.CERT_REQUIRED},
            enable_multithread=True,
        )
        ws.settimeout(None)
        return ws

    def terminal_ws_url(self, uuid: str, two_fa_code: str = "", request_id: str = "",
                        *, client_id: str = "") -> str:
        parsed = urlparse(self.base_url)
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        path = f"/api/admin/client/{quote(uuid)}/terminal"
        # 带 request_id 时面板会把连接重挂到既有会话，且不再要求新的 2FA 验证码。
        query: dict[str, str] = {}
        if two_fa_code.strip() and not request_id.strip():
            query["2fa_code"] = two_fa_code.strip()
        if request_id.strip():
            query["request_id"] = request_id.strip()
        if client_id.strip():
            query["client_id"] = client_id.strip()
        suffix = "?" + urlencode(query) if query else ""
        return f"{ws_scheme}://{parsed.netloc}{path}{suffix}"

    def _http_headers(self, referer: str | None = None) -> dict[str, str]:
        headers = {
            "Accept": "*/*",
            "Accept-Language": f"{self.config.language},zh;q=0.9,en;q=0.6",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "DNT": "1",
            "Referer": referer or f"{self.base_url}/admin",
        }
        cookie = self.config.cookie_header()
        if cookie:
            headers["Cookie"] = cookie
        return headers

    @staticmethod
    def _read_json(response: requests.Response, *, path: str = "") -> Any:
        if not response.content:
            return None
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            raise KomariResponseError(path, response.status_code,
                                      response.headers.get("Content-Type", "")) from exc


def _valid_recovery_key(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9._-]+", value) is not None


def normalize_latest_status(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    normalized: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        uuid = str(value.get("client") or key)
        normalized[uuid] = value
    return normalized


def _message_from_payload(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ("message", "error", "msg"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
    return ""
