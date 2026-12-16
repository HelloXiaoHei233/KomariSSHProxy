from __future__ import annotations

from contextlib import suppress
from http import HTTPStatus
import re
import ssl
from typing import Any
from urllib.parse import quote, urlencode, urljoin, urlparse, urlsplit, urlunsplit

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


class KomariRecoveryOutcomeUnknown(KomariError):
    """Termination may have taken effect, but no reliable receipt was returned."""


class KomariResponseError(KomariError):
    """Safe response diagnostics: never include response bodies or URL queries."""

    def __init__(self, path: str, status_code: int, content_type: str):
        self.status_code = status_code
        endpoint = urlparse(path).path
        kind = "HTML 页面" if content_type.split(";", 1)[0].strip().lower() == "text/html" else "非 JSON 响应"
        super().__init__(f"面板接口 {endpoint} 返回了{kind}（HTTP {status_code}）；请检查面板版本或站点访问限制。")


def terminal_panel_base_url(value: str) -> str:
    """Canonical panel base for WebSocket, HTTP routing, and session ownership."""
    base_url = normalize_base_url(value)
    invalid = "请设置有效的 HTTP 或 HTTPS 面板基础地址。"
    try:
        parsed = urlsplit(base_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.query or parsed.fragment):
            raise KomariError(invalid)
        # Prepare without sending. Match the HTTP client's path joining and URL
        # quoting, including existing reserved escapes such as %2F and IDNA hosts.
        prepared = requests.Request("GET", urljoin(base_url + "/", ".")).prepare()
    except (ValueError, requests.RequestException):
        raise KomariError(invalid) from None
    return prepared.url.rstrip("/")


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

    def _recovery_rpc(self, method: str, params: dict[str, str], action: str, *, mutating: bool = False) -> Any:
        # Inspect the HTTP status before decoding even an HTML login response.
        # Never replay a termination POST on redirect or echo an opaque request_id
        # from a backend error. Other RPC consumers retain their original errors.
        def uncertain(detail: str) -> KomariError:
            if mutating:
                return KomariRecoveryOutcomeUnknown(f"{action}结果不明：{detail}；请刷新列表核对。")
            return KomariError(f"{action}失败：{detail}")

        body = {"jsonrpc": "2.0", "method": method, "id": 1, "params": params}
        try:
            with self.raw_request("POST", "/api/rpc2", json_body=body, allow_redirects=False) as response:
                status = response.status_code
                if status in (401, 403):
                    raise KomariRecoveryAuthError(f"{action}失败：请检查登录状态和管理员权限（HTTP {status}）")
                if status != 200:
                    # Most 3xx/4xx are explicit rejections. 408, 5xx, or a
                    # success status without a receipt cannot confirm no change.
                    if 300 <= status < 500 and status != HTTPStatus.REQUEST_TIMEOUT:
                        raise KomariError(f"{action}失败（HTTP {status}）")
                    raise uncertain(f"HTTP {status}")
                payload = self._read_json(response, path="/api/rpc2")
        except KomariResponseError:
            raise uncertain("面板未返回 JSON") from None
        except (requests.exceptions.ConnectTimeout, requests.exceptions.InvalidURL,
                requests.exceptions.InvalidHeader, requests.exceptions.InvalidSchema,
                requests.exceptions.MissingSchema):
            raise KomariError(f"{action}失败：未能发出请求") from None
        except requests.RequestException:
            raise uncertain("网络请求异常") from None

        if (not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0"
                or type(payload.get("id")) is not int or payload["id"] != body["id"]
                or ("result" in payload) == ("error" in payload)):
            raise uncertain("RPC2 响应格式不正确")
        if "result" in payload:
            return payload["result"]
        error = payload["error"]
        if (not isinstance(error, dict) or type(error.get("code")) is not int
                or not isinstance(error.get("message"), str)):
            raise uncertain("RPC2 错误格式不正确")
        code = error["code"]
        # Komari 1.6.1 pkg/rpc/invoke.go returns the missing method as data.
        if code == -32601 and error.get("data", method) == method:
            raise KomariUnsupportedError(f"当前面板不支持{action}")
        if code in (-32040, -32041):
            raise KomariRecoveryAuthError(f"{action}失败：请检查登录状态和管理员权限（RPC {code}）")
        # Standard parse/request/param errors are known rejections. Other
        # execution errors may occur after the panel has applied the change.
        if code in (-32700, -32600, -32602):
            raise KomariError(f"{action}失败（RPC {code}）")
        raise uncertain(f"RPC {code}")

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
        """Return whether one selected session was ended, or raise on an unconfirmed outcome."""
        if not _valid_recovery_key(request_id):
            raise KomariError("请选择一个有效的终端会话")
        result = self._recovery_rpc("admin:terminateTerminalSessions", {"request_id": request_id},
                                    "终止可恢复终端", mutating=True)
        terminated = result.get("terminated") if isinstance(result, dict) else None
        if terminated == []:
            return False
        if terminated != [request_id]:
            raise KomariRecoveryOutcomeUnknown("终止结果不明：面板回执与所选会话不匹配；请刷新列表核对。")
        return True

    def get_terminal_node_online(self, uuid: str) -> bool | None:
        """Check only the selected node before reviving a detached Agent's session."""
        if not _valid_recovery_key(uuid):
            raise KomariError("请选择有效的节点")
        result = self._recovery_rpc("common:getNodesLatestStatus", {"uuid": uuid}, "查询节点在线状态")
        # Komari 1.6.2 returns the record directly for a singular "uuid"
        # argument, and a keyed map only for an unscoped or plural query.
        if not isinstance(result, dict) or result.get("client") != uuid:
            return None
        online = result.get("online")
        return online if isinstance(online, bool) else None

    def get_nodes(self) -> dict[str, Any]:
        result = self.rpc_call("common:getNodes")
        return result if isinstance(result, dict) else {}

    def get_latest_status(self) -> dict[str, Any]:
        result = self.rpc_call("common:getNodesLatestStatus")
        return result if isinstance(result, dict) else {}

    def connect_terminal(self, uuid: str, two_fa_code: str = "", timeout: float = 20,
                         request_id: str = "", *, client_id: str = ""):
        url, origin, referer = self._terminal_routes(uuid, two_fa_code, request_id, client_id)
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
            origin=origin,
            sslopt={"cert_reqs": ssl.CERT_REQUIRED},
            enable_multithread=True,
            redirect_limit=0,
        )
        ready = False
        try:
            # Some websocket-client versions return a socket with an unhandled
            # redirect instead of raising when the redirect limit is zero.
            if ws.getstatus() != HTTPStatus.SWITCHING_PROTOCOLS:
                raise KomariError("面板未完成 WebSocket 升级；请检查配置的面板地址或反向代理。")
            ws.settimeout(None)
            ready = True
            return ws
        finally:
            if not ready:
                # Close immediately, without trying to send WebSocket frames
                # on a socket that may not have completed the upgrade.
                with suppress(OSError):
                    ws.shutdown()

    def terminal_ws_url(self, uuid: str, two_fa_code: str = "", request_id: str = "",
                        *, client_id: str = "") -> str:
        return self._terminal_routes(uuid, two_fa_code, request_id, client_id)[0]

    def _terminal_routes(self, uuid: str, two_fa_code: str, request_id: str,
                         client_id: str) -> tuple[str, str, str]:
        if uuid in {"", ".", ".."}:
            raise KomariError("请选择有效的节点。")
        base_url = terminal_panel_base_url(self.base_url)
        parsed = urlsplit(base_url)
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        path = f"{parsed.path}/api/admin/client/{quote(uuid, safe='')}/terminal"
        # 带 request_id 时面板会把连接重挂到既有会话，且不再要求新的 2FA 验证码。
        query: dict[str, str] = {}
        if two_fa_code.strip() and not request_id.strip():
            query["2fa_code"] = two_fa_code.strip()
        if request_id.strip():
            query["request_id"] = request_id.strip()
        if client_id.strip():
            query["client_id"] = client_id.strip()
        url = urlunsplit((ws_scheme, parsed.netloc, path, urlencode(query), ""))
        origin = f"{parsed.scheme}://{parsed.netloc}"
        referer = f"{base_url}/terminal?{urlencode({'uuid': uuid})}"
        return url, origin, referer

    def _http_headers(self, referer: str | None = None) -> dict[str, str]:
        referer_url = referer or urljoin(self.base_url + "/", "admin")
        headers = {
            "Accept": "*/*",
            "Accept-Language": f"{self.config.language},zh;q=0.9,en;q=0.6",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "DNT": "1",
            # Requests prepares the endpoint URL, but does not quote Referer.
            "Referer": requests.Request("GET", referer_url).prepare().url,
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
        except requests.exceptions.JSONDecodeError as exc:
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
