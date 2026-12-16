import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests
import websocket

from config import AgentConfig
from komari_client import (
    KomariClient, KomariError, KomariRecoveryAuthError, KomariRecoveryOutcomeUnknown,
    KomariUnsupportedError,
)


LIST = "admin:listRecoverableTerminalSessions"
TERMINATE = "admin:terminateTerminalSessions"
NODE = "node-1"
RID = "secretRequestId"
ROW = {"uuid": NODE, "request_id": RID, "agent_connected": True}
ENVELOPE = {"jsonrpc": "2.0", "id": 1}
MISSING = {"code": -32601, "message": "method not found", "data": LIST}


class RecoveryClientTests(unittest.TestCase):
    def setUp(self):
        self.client = KomariClient(AgentConfig(base_url="https://komari.invalid"))
        self.addCleanup(self.client.session.close)
        patcher = patch.object(self.client.session, "request")
        self.request = patcher.start()
        self.addCleanup(patcher.stop)

    def respond(self, payload, status=200):
        response = requests.Response()
        response.status_code = status
        response._content = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        response._content_consumed = True
        self.request.reset_mock()
        self.request.return_value = response

    def assert_rpc(self, method, params):
        self.request.assert_called_once()
        args, kwargs = self.request.call_args
        self.assertEqual(args, ("POST", "https://komari.invalid/api/rpc2"))
        self.assertEqual(kwargs["json"], {**ENVELOPE, "method": method, "params": params})
        self.assertFalse(kwargs["allow_redirects"])

    def assert_failure(self, error_type=KomariError, *, terminate=False):
        with self.assertRaises(KomariError) as caught:
            if terminate:
                self.client.terminate_recoverable_terminal_session(RID)
            else:
                self.client.list_recoverable_terminal_sessions(NODE)
        self.assertIs(type(caught.exception), error_type)
        self.assertNotIn(RID, str(caught.exception))
        self.request.assert_called_once()

    def test_scoped_list_preserves_order_status_and_only_known_fields(self):
        waiting = {**ROW, "request_id": "waiting", "agent_connected": False}
        self.respond({**ENVELOPE, "result": [{**ROW, "extra": "never return"}, waiting]})
        self.assertEqual(self.client.list_recoverable_terminal_sessions(NODE), [ROW, waiting])
        self.assert_rpc(LIST, {"uuid": NODE})
        self.respond({**ENVELOPE, "result": []})
        self.assertEqual(self.client.list_recoverable_terminal_sessions(NODE), [])
        self.assert_rpc(LIST, {"uuid": NODE})

    def test_detached_agent_online_probe_only_accepts_selected_boolean_status(self):
        cases = [
            ({"client": NODE, "online": True}, True),
            ({"client": NODE, "online": False}, False),
            ({"client": "other", "online": True}, None),
            ({"online": True}, None),
            ({NODE: {"client": NODE, "online": True}}, None),
            ({"client": NODE, "online": "true"}, None),
            ({}, None),
        ]
        for result, expected in cases:
            with self.subTest(result=result):
                self.respond({**ENVELOPE, "result": result})
                self.assertIs(self.client.get_terminal_node_online(NODE), expected)
                self.assert_rpc("common:getNodesLatestStatus", {"uuid": NODE})

    def test_invalid_or_multiple_inputs_never_reach_panel(self):
        for value in ("", " ", " padded ", "one,two", "a\nb", None, 1, [RID], {"request_id": RID}):
            with self.subTest(value=value):
                with self.assertRaises(KomariError):
                    self.client.list_recoverable_terminal_sessions(value)
                with self.assertRaises(KomariError):
                    self.client.terminate_recoverable_terminal_session(value)
        self.request.assert_not_called()

    def test_reject_entire_list_on_invalid_or_cross_node_record(self):
        for result in (None, {}, [False], [ROW, ROW], [ROW, {**ROW, "uuid": "other", "request_id": "other"}],
                       [{"uuid": NODE, "request_id": RID}], [{**ROW, "agent_connected": 1}],
                       [{**ROW, "request_id": ""}], [{**ROW, "request_id": [RID]}]):
            with self.subTest(result=result):
                self.respond({**ENVELOPE, "result": result})
                self.assert_failure()

    def test_terminate_exactly_one_with_explicit_ack_or_stale(self):
        for terminated, expected in (([RID], True), ([], False)):
            self.respond({**ENVELOPE, "result": {"terminated": terminated}})
            self.assertIs(self.client.terminate_recoverable_terminal_session(RID), expected)
            self.assert_rpc(TERMINATE, {"request_id": RID})

    def test_invalid_termination_ack_is_not_success_or_stale(self):
        for result in (None, {}, [], {"terminated": None}, {"terminated": RID},
                       {"terminated": ["other"]}, {"terminated": [RID, "other"]}):
            with self.subTest(result=result):
                self.respond({**ENVELOPE, "result": result})
                self.assert_failure(KomariRecoveryOutcomeUnknown, terminate=True)

    def test_only_correlated_method_not_found_signals_unsupported(self):
        self.respond({**ENVELOPE, "error": MISSING})
        self.assert_failure(KomariUnsupportedError)
        self.respond({**ENVELOPE, "error": {**MISSING, "data": TERMINATE}})
        self.assert_failure(KomariUnsupportedError, terminate=True)
        for payload in ({"error": MISSING}, {**ENVELOPE, "error": MISSING, "result": []},
                        {**ENVELOPE, "error": MISSING, "id": True}, {**ENVELOPE, "error": MISSING, "id": 2},
                        {**ENVELOPE, "error": {**MISSING, "data": TERMINATE}},
                        {**ENVELOPE, "error": {**MISSING, "code": "-32601"}},
                        {**ENVELOPE, "error": "method not found"},
                        {**ENVELOPE, "error": {"code": -32603, "message": "method not found " + RID}}):
            with self.subTest(payload=payload):
                self.respond(payload)
                self.assert_failure()

    def test_auth_failures_are_distinct_even_if_body_is_html(self):
        for code in (-32040, -32041):
            self.respond({**ENVELOPE, "error": {"code": code, "message": "method not found " + RID}})
            self.assert_failure(KomariRecoveryAuthError)
        for status in (401, 403):
            self.respond(b"<html>login required</html>", status)
            self.assert_failure(KomariRecoveryAuthError, terminate=True)

    def test_no_retry_or_downgrade_on_bad_http_or_network(self):
        for status in (307, 400, 404, 500):
            self.respond({**ENVELOPE, "error": MISSING}, status)
            self.assert_failure()
        self.respond(b"<html>invalid</html>")
        self.assert_failure()
        self.request.reset_mock()
        self.request.side_effect = requests.Timeout("timeout " + RID)
        self.assert_failure(KomariRecoveryOutcomeUnknown, terminate=True)

    def test_termination_rejections_are_distinct_from_unknown_outcomes(self):
        for status in (307, 400, 404):
            with self.subTest(status=status):
                self.respond(b"<html>not dispatched</html>", status)
                self.assert_failure(terminate=True)
        self.respond({**ENVELOPE, "error": {"code": -32602, "message": RID}})
        self.assert_failure(terminate=True)
        self.request.reset_mock()
        self.request.side_effect = requests.exceptions.ConnectTimeout("timeout " + RID)
        self.assert_failure(terminate=True)

    def test_uncertain_termination_is_never_retried_or_reported_as_stale(self):
        for status in (202, 204, 408, 500, 502, 504):
            with self.subTest(status=status):
                self.respond(b"", status)
                self.assert_failure(KomariRecoveryOutcomeUnknown, terminate=True)
        for payload in (b"<html>invalid</html>", b"", {"result": {"terminated": [RID]}},
                        {**ENVELOPE, "id": 2, "result": {"terminated": [RID]}},
                        {**ENVELOPE, "error": {"code": -32603, "message": RID}},
                        {**ENVELOPE, "error": MISSING}):
            with self.subTest(payload=payload):
                self.respond(payload)
                self.assert_failure(KomariRecoveryOutcomeUnknown, terminate=True)
        for failure in (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError):
            with self.subTest(failure=failure):
                self.request.reset_mock()
                self.request.side_effect = failure(RID)
                self.assert_failure(KomariRecoveryOutcomeUnknown, terminate=True)

    def test_generic_rpc_keeps_legacy_error_contract(self):
        self.respond({**ENVELOPE, "error": MISSING})
        with self.assertRaisesRegex(KomariError, "^method not found$") as caught:
            self.client.rpc_call("common:getNodes")
        self.assertIs(type(caught.exception), KomariError)


class TerminalWebSocketTests(unittest.TestCase):
    def setUp(self):
        self.client = KomariClient(AgentConfig(base_url="https://panel.invalid/komari%20test/",
                                               session_token="test-cookie"))
        self.addCleanup(self.client.session.close)

    def test_preserves_panel_prefix_and_encodes_node_as_single_segment(self):
        uuid = "node/part?#%"
        with patch("komari_client.websocket.create_connection") as connect:
            connect.return_value.getstatus.return_value = 101
            ws = self.client.connect_terminal(uuid, "123456", request_id=RID, client_id="local+1")
        (url,), options = connect.call_args
        endpoint = urlsplit(url)
        self.assertEqual((endpoint.scheme, endpoint.netloc), ("wss", "panel.invalid"))
        self.assertEqual(endpoint.path, "/komari%20test/api/admin/client/node%2Fpart%3F%23%25/terminal")
        self.assertEqual(parse_qs(endpoint.query), {"request_id": [RID], "client_id": ["local+1"]})
        self.assertEqual(options["origin"], "https://panel.invalid")
        self.assertIn("session_token=test-cookie", options["cookie"])
        self.assertEqual(options["redirect_limit"], 0)
        ws.settimeout.assert_called_once_with(None)
        ws.shutdown.assert_not_called()

    def test_http_and_websocket_agree_on_quoted_paths_origin_and_referers(self):
        examples = (
            ("https://面板.invalid:8443/黑 猫/pre%20quoted/%2fliteral//nested/",
             "https", "wss", "xn--msvw97h.invalid:8443",
             "/%E9%BB%91%20%E7%8C%AB/pre%20quoted/%2Fliteral/nested"),
            ("http://panel.invalid:8080/", "http", "ws", "panel.invalid:8080", ""),
        )
        for base_url, http, ws, authority, prefix in examples:
            with self.subTest(base_url=base_url):
                client = KomariClient(AgentConfig(base_url=base_url, session_token="test-cookie"))
                self.addCleanup(client.session.close)
                response = requests.Response()
                response.status_code = 200
                response._content = json.dumps({**ENVELOPE, "result": []}).encode()
                response._content_consumed = True
                with patch.object(client.session, "send", return_value=response) as send:
                    self.assertEqual(client.list_recoverable_terminal_sessions(NODE), [])
                http_request = send.call_args.args[0]
                self.assertEqual(http_request.url, f"{http}://{authority}{prefix}/api/rpc2")
                self.assertEqual(http_request.headers["Referer"], f"{http}://{authority}{prefix}/admin")
                with patch("komari_client.websocket.create_connection") as connect:
                    connect.return_value.getstatus.return_value = 101
                    client.connect_terminal(NODE)
                (url,), options = connect.call_args
                self.assertEqual(url, f"{ws}://{authority}{prefix}/api/admin/client/{NODE}/terminal")
                self.assertEqual(options["origin"], f"{http}://{authority}")
                referrer = next(header for header in options["header"] if header.startswith("Referer: "))
                self.assertEqual(referrer, f"Referer: {http}://{authority}{prefix}/terminal?uuid={NODE}")
                self.assertNotIn("test-cookie", url + referrer + http_request.headers["Referer"])

    def test_invalid_or_unconfigured_terminal_base_never_opens_socket(self):
        for base_url in ("", "https://user:dummy-password@panel.invalid/",
                         "https://panel.invalid:abc/", "https://panel.invalid/?secret-query"):
            with self.subTest(base_url=base_url):
                client = KomariClient(AgentConfig(base_url=base_url))
                self.addCleanup(client.session.close)
                with patch("komari_client.websocket.create_connection") as connect:
                    with self.assertRaises(KomariError) as caught:
                        client.connect_terminal(NODE)
                connect.assert_not_called()
                self.assertNotIn("dummy-password", str(caught.exception))
                self.assertNotIn("secret-query", str(caught.exception))

    def test_redirect_is_not_followed_using_installed_websocket_client(self):
        socket = Mock(_closed=False)
        fake_handshake = SimpleNamespace(status=307, headers={"location": "wss://other.invalid/"})
        with (patch("websocket._core.connect", return_value=(socket, ("panel.invalid", 443, "/"))) as connect,
              patch("websocket._core.handshake", return_value=fake_handshake)):
            with self.assertRaises((KomariError, websocket.WebSocketException)):
                self.client.connect_terminal(NODE)
        connect.assert_called_once()
        self.assertEqual(urlsplit(connect.call_args.args[0]).hostname, "panel.invalid")
        socket.close.assert_called_once()

    def test_rejects_non_upgrade_returned_by_the_client_library(self):
        with patch("komari_client.websocket.create_connection") as connect:
            ws = connect.return_value
            ws.getstatus.return_value = 307
            with self.assertRaises(KomariError):
                self.client.connect_terminal(NODE)
        ws.shutdown.assert_called_once()
        ws.settimeout.assert_not_called()

    def test_closes_partially_set_up_socket_without_masking_original_error(self):
        with patch("komari_client.websocket.create_connection") as connect:
            ws = connect.return_value
            ws.getstatus.return_value = 101
            ws.settimeout.side_effect = OSError("setup failure")
            ws.shutdown.side_effect = OSError("shutdown failure")
            with self.assertRaisesRegex(OSError, "setup failure"):
                self.client.connect_terminal(NODE)
        ws.shutdown.assert_called_once()


if __name__ == "__main__":
    unittest.main()
