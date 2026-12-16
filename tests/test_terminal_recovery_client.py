import json
import unittest
from unittest.mock import patch

import requests

from config import AgentConfig
from komari_client import KomariClient, KomariError, KomariRecoveryAuthError, KomariUnsupportedError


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
                self.assert_failure(terminate=True)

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
        self.assert_failure(terminate=True)

    def test_generic_rpc_keeps_legacy_error_contract(self):
        self.respond({**ENVELOPE, "error": MISSING})
        with self.assertRaisesRegex(KomariError, "^method not found$") as caught:
            self.client.rpc_call("common:getNodes")
        self.assertIs(type(caught.exception), KomariError)


if __name__ == "__main__":
    unittest.main()
