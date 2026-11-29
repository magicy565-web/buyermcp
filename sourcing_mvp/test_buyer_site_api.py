"""Authenticated Site bridge integration, using injected merchant test doubles."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from .buyer_site_mcp.api import create_app
from .buyer_site_mcp.auth import BuyerPrincipals, load_principals
from .buyer_site_mcp.tools import TOOL_NAMES
from .merchant_agents import AgentProcurement, PROTOCOL

ALICE_TOKEN = "alice-test-credential-" + "a" * 32
BOB_TOKEN = "bob-test-credential-" + "b" * 32


class BuyerSiteAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = str(Path(self.temp.name) / "buyer.sqlite")
        self.calls = []
        self.principals = BuyerPrincipals({ALICE_TOKEN: "alice", BOB_TOKEN: "bob"})
        self.agent = {"agent_id": "a", "merchant_name": "Injected test merchant", "endpoint": "https://merchant.example/rpc", "token": "unused-test-token"}

        def factory(buyer):
            def transport(agent, operation, request_id, payload):
                self.calls.append((buyer, operation, request_id, payload))
                envelope = {"protocol": PROTOCOL, "request_id": request_id, "agent_id": "a"}
                if operation == "qualify":
                    return {**envelope, "status": "match", "evidence": ["Test fixture catalog item T-1"], "questions": []}
                if operation == "request_quote":
                    return {**envelope, "status": "pending", "revision": 0, "quotes": [], "questions": []}
                return {**envelope, "status": "quoted", "revision": 1, "quotes": [{
                    "quote_id": "test-quote-1", "unit_price": "12.50", "currency": "USD", "moq": 100,
                    "lead_time_days": 20, "trade_term": "FOB", "valid_until": "2099-01-01T00:00:00Z",
                }], "questions": []}
            return AgentProcurement(self.database, buyer, registry=lambda: {"a": self.agent}, transport=transport)

        self.factory = factory
        self.client = TestClient(create_app(procurement_factory=factory, principals=self.principals))

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def call(self, name, arguments, token=ALICE_TOKEN):
        return self.client.post(f"/v1/tools/{name}", json={"arguments": arguments}, headers={"Authorization": "Bearer " + token})

    def test_authenticated_full_flow_restart_and_buyer_isolation(self):
        created = self.call("create_sourcing_case", {"product_description": "玄武岩纤维面料", "idempotency_key": "create-1"})
        self.assertEqual(created.status_code, 200, created.text)
        case_id = created.json()["case_id"]
        duplicate = self.call("create_sourcing_case", {"product_description": "玄武岩纤维面料", "idempotency_key": "create-1"})
        self.assertEqual(duplicate.json()["case_id"], case_id)
        denied = self.call("get_sourcing_case", {"case_id": case_id}, token=BOB_TOKEN)
        self.assertEqual(denied.status_code, 400)

        unconfirmed = self.call("discover_merchant_agents", {"case_id": case_id, "confirm": False})
        self.assertEqual(unconfirmed.status_code, 400)
        self.assertEqual(self.calls, [])
        discovered = self.call("discover_merchant_agents", {"case_id": case_id, "confirm": True})
        self.assertEqual(discovered.status_code, 200, discovered.text)
        self.assertEqual(discovered.json()["matches"][0]["agent_id"], "a")
        rfq = {"case_id": case_id, "agent_id": "a", "quantity": 100, "confirm": True}
        requested = self.call("request_merchant_quote", rfq)
        self.assertEqual(requested.status_code, 200, requested.text)
        inquiry_id = requested.json()["inquiry_id"]
        replay = self.call("request_merchant_quote", rfq)
        self.assertEqual(replay.json()["inquiry_id"], inquiry_id)
        self.assertEqual(sum(call[1] == "request_quote" for call in self.calls), 1)
        tracking = self.call("track_merchant_quote", {"inquiry_id": inquiry_id})
        self.assertEqual(tracking.status_code, 200, tracking.text)
        self.assertEqual(tracking.json()["status"], "quoted")
        self.assertFalse(tracking.json()["quotes"][0]["expired"])
        self.assertTrue(tracking.json()["quotes"][0]["quantity_meets_moq"])

        denied_track = self.call("track_merchant_quote", {"inquiry_id": inquiry_id}, token=BOB_TOKEN)
        self.assertEqual(denied_track.status_code, 400)
        self.assertTrue(all(call[0] == "alice" for call in self.calls))
        with TestClient(create_app(procurement_factory=self.factory, principals=self.principals)) as restarted:
            saved = restarted.post("/v1/tools/get_sourcing_case", json={"arguments": {"case_id": case_id}}, headers={"Authorization": "Bearer " + ALICE_TOKEN})
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["inquiries"][0]["inquiry_id"], inquiry_id)
            self.assertEqual(saved.json()["inquiries"][0]["status"], "quoted")
            self.assertTrue(saved.json()["history"])

    def test_authentication_schemas_and_strict_inputs(self):
        self.assertEqual(self.client.get("/v1/tools").status_code, 401)
        self.assertEqual(self.client.get("/v1/tools", headers={"Authorization": "Bearer incorrect"}).status_code, 401)
        denied = self.client.post("/v1/tools/discover_merchant_agents", json={"arguments": {"case_id": "x", "confirm": True}})
        self.assertEqual(denied.status_code, 401)
        self.assertEqual(self.calls, [])
        tools = self.client.get("/v1/tools", headers={"Authorization": "Bearer " + ALICE_TOKEN})
        self.assertEqual({tool["name"] for tool in tools.json()["tools"]}, set(TOOL_NAMES))
        self.assertEqual(tools.headers["Cache-Control"], "no-store")
        identity = self.call("create_sourcing_case", {"product_description": "fabric", "buyer_id": "bob"})
        self.assertEqual(identity.status_code, 400)
        wrong_bool = self.call("discover_merchant_agents", {"case_id": "unknown", "confirm": "true"})
        self.assertEqual(wrong_bool.status_code, 400)
        wrong_quantity = self.call("request_merchant_quote", {"case_id": "unknown", "agent_id": "a", "quantity": True, "confirm": True})
        self.assertEqual(wrong_quantity.status_code, 400)
        self.assertEqual(self.call("discover_suppliers", {}).status_code, 404)
        self.assertEqual(self.client.post("/v1/tools/create_sourcing_case", json={"arguments": {}, "buyer_id": "bob"}, headers={"Authorization": "Bearer " + ALICE_TOKEN}).status_code, 422)
        self.assertEqual(self.calls, [])

    def test_site_bridge_to_reference_merchant_adapter(self):
        from .merchant_adapter import create_app as create_merchant_app
        from .test_merchant_adapter import FixtureBackend, quoted

        backend = FixtureBackend()
        merchant_token = "merchant-caller-test-" + "m" * 32
        merchant_app = create_merchant_app(
            agent_id="merchant-a", db_path=str(Path(self.temp.name) / "merchant.sqlite"),
            callers={"site-alice": merchant_token}, backend=backend,
        )
        with TestClient(merchant_app) as merchant:
            agent = {"agent_id": "merchant-a", "merchant_name": "Test merchant adapter", "endpoint": "https://merchant.example/procurement", "token": merchant_token}

            def rpc(agent, operation, request_id, payload):
                response = merchant.post("/procurement", json={
                    "protocol": PROTOCOL, "operation": operation, "request_id": request_id, "payload": payload,
                }, headers={"Authorization": "Bearer " + agent["token"], "Idempotency-Key": request_id + ":" + operation})
                response.raise_for_status()
                return response.json()

            factory = lambda buyer: AgentProcurement(self.database, buyer, registry=lambda: {"merchant-a": agent}, transport=rpc)
            with TestClient(create_app(procurement_factory=factory, principals=self.principals)) as site:
                def invoke(name, arguments):
                    response = site.post("/v1/tools/" + name, json={"arguments": arguments}, headers={"Authorization": "Bearer " + ALICE_TOKEN})
                    self.assertEqual(response.status_code, 200, response.text)
                    return response.json()

                case = invoke("create_sourcing_case", {"product_description": "玄武岩纤维户外面料", "requirements": {"color": "灰色"}})
                discovery = invoke("discover_merchant_agents", {"case_id": case["case_id"], "confirm": True})
                self.assertEqual(discovery["matches"][0]["agent_id"], "merchant-a")
                arguments = {"case_id": case["case_id"], "agent_id": "merchant-a", "quantity": 200, "confirm": True}
                inquiry = invoke("request_merchant_quote", arguments)
                self.assertEqual(inquiry["status"], "pending")
                self.assertEqual(backend.requests[0]["caller_id"], "site-alice")
                self.assertEqual(backend.requests[0]["payload"]["product_description"], "玄武岩纤维户外面料")
                merchant_app.state.merchant.publish_snapshot(
                    caller_id="site-alice", request_id=inquiry["inquiry_id"], snapshot=quoted(), expected_revision=0,
                )
                current = invoke("track_merchant_quote", {"inquiry_id": inquiry["inquiry_id"]})
                self.assertEqual(current["quotes"][0]["unit_price"], "12.50")
                self.assertEqual(current["revision"], 1)
                invoke("request_merchant_quote", arguments)
                self.assertEqual(len(backend.requests), 1)
                saved = invoke("get_sourcing_case", {"case_id": case["case_id"]})
                self.assertEqual(saved["inquiries"][0]["status"], "quoted")

    def test_request_size_and_internal_error_redaction(self):
        oversized = self.client.post("/v1/tools/create_sourcing_case", content=(b"x" * 1000 for _ in range(40)), headers={"Authorization": "Bearer " + ALICE_TOKEN, "Content-Type": "application/json"})
        self.assertEqual(oversized.status_code, 413)

        def broken_factory(buyer):
            raise RuntimeError("database failure with credential " + ALICE_TOKEN)
        with TestClient(create_app(procurement_factory=broken_factory, principals=self.principals)) as broken:
            response = broken.post("/v1/tools/get_sourcing_case", json={"arguments": {"case_id": "x"}}, headers={"Authorization": "Bearer " + ALICE_TOKEN})
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json()["error"]["code"], "operation_failed")
            self.assertNotIn(ALICE_TOKEN, response.text)

    def test_configuration_fails_closed(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(ValueError, "BUYER_SITE_TOKENS_JSON"):
                create_app()
        with self.assertRaises(ValueError):
            BuyerPrincipals({"weak": "alice"})
        with patch.dict("os.environ", {"BUYER_SITE_TOKENS_JSON": '[{"buyer_id":"alice","token_env":"SITE_TOKEN"},{"buyer_id":"bob","token_env":"SITE_TOKEN"}]', "SITE_TOKEN": ALICE_TOKEN}, clear=True):
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                load_principals()
        with patch.dict("os.environ", {"BUYER_SITE_TOKENS_JSON": '[{"buyer_id":"alice","token_env":"SITE_TOKEN"}]', "SITE_TOKEN": ALICE_TOKEN}, clear=True):
            configured = load_principals()
            self.assertEqual(configured.authenticate("Bearer " + ALICE_TOKEN), "alice")
            self.assertIsNone(configured.authenticate("Basic " + ALICE_TOKEN))


if __name__ == "__main__":
    unittest.main()
