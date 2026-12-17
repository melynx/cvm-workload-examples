import unittest
from unittest.mock import mock_open, patch

import app


class VerificationTests(unittest.TestCase):
    @patch.object(app, "socket_request", return_value={"body": {}})
    def test_chain(self, request):
        with patch.multiple(app, CHAIN_AUTHORITY_CHAIN_ID="31337",
                            CHAIN_AUTHORITY_RPC_URL="https://rpc.example",
                            CHAIN_AUTHORITY_SESSION_REGISTRY="0x" + "AB" * 20):
            app.collect_verifier("chain", {"evidence_bundle": {}}, "challenge", True)
        socket, path, method, body = request.call_args.args
        self.assertEqual(socket, app.VERIFIER_SOCKET)
        self.assertEqual(path, "/v1/verify/session-bundle/chain")
        self.assertEqual(method, "POST")
        self.assertEqual(body["expected_challenge"], "challenge")
        self.assertNotIn("trust_packs", body)
        self.assertEqual(body["chain"]["chain_id"], 31337)
        self.assertEqual(body["chain"]["session_registry"], "0x" + "ab" * 20)

    @patch.object(app, "socket_request", return_value={"body": {}})
    def test_packs(self, request):
        with patch("builtins.open", mock_open(read_data=bytes([251, 255]))), patch.multiple(
            app, TRUST_PACK_WORKLOAD_PUBLISHER_PUBKEY="workload-key",
            TRUST_PACK_COLLATERAL_PUBLISHER_PUBKEY="root-key"
        ):
            app.collect_verifier("trust-packs", {}, "challenge", True)
        _, path, _, body = request.call_args.args
        self.assertEqual(path, "/v1/verify/session-bundle/trust-packs")
        self.assertNotIn("chain", body)
        self.assertEqual(body["trust_packs"], {
            "workload": {"publisher_pubkey": "workload-key", "data": "-_8"},
            "collateral": [{"publisher_pubkey": "root-key", "data": "-_8"}],
        })
        summary = {"workload": {"kind": "workload-trust"}, "collateral": [{"kind": "collateral-trust"}]}
        self.assertEqual(app.verified_packs({"body": {"trust_packs": summary}}),
                         [summary["collateral"][0], summary["workload"]])

    def test_missing_pack_prevents_submission(self):
        with patch("builtins.open", side_effect=FileNotFoundError), patch.object(
            app, "socket_request", return_value={"body": {}}
        ) as request:
            result = app.collect_verifier("trust-packs", {}, "challenge", True)
        self.assertIsNone(result["verification"]["status"])
        self.assertEqual(request.call_count, 2)  # health and config only

    def test_primary_captures_pre_session_responses_before_listening(self):
        events = []
        with patch.object(app, "SERVICE_ROLE", "primary"), patch.object(
            app, "capture_startup_observations", side_effect=lambda: events.append("probe")
        ), patch.object(app, "ThreadingHTTPServer") as server:
            server.side_effect = lambda *args: events.append("listen") or unittest.mock.Mock()
            app.main()
        self.assertEqual(events, ["probe", "listen"])
