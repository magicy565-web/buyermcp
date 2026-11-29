"""Offline contract tests; no merchant is contacted."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sourcing_mvp.merchant_agents import AgentProcurement, PROTOCOL, load_agents


class ProcurementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "test.sqlite")
        self.agents = {
            "a": {"agent_id": "a", "merchant_name": "Merchant A"},
            "b": {"agent_id": "b", "merchant_name": "Merchant B"},
        }
        self.calls = []
        self.fail = False
        self.revision = 1
        self.proc = AgentProcurement(self.path, "buyer-a", lambda: self.agents, self.rpc)

    def rpc(self, agent, op, rid, payload):
        self.calls.append((agent["agent_id"], op, rid, payload))
        result = {"protocol": PROTOCOL, "agent_id": agent["agent_id"], "request_id": rid}
        if op == "qualify":
            if agent["agent_id"] == "b":
                return {**result, "status": "needs_details", "questions": ["Material?"]}
            return {**result, "status": "match", "evidence": ["Catalog SKU A1"]}
        if self.fail:
            raise TimeoutError()
        if op == "request_quote":
            return {**result, "status": "pending", "revision": 0}
        return {**result, "status": "quoted", "revision": self.revision, "quotes": [{
            "quote_id": "q1", "unit_price": "12.50", "currency": "USD",
            "moq": 100, "lead_time_days": 20, "trade_term": "FOB",
            "valid_until": "2099-01-01T00:00:00+00:00",
        }]}

    def discover(self):
        return self.proc.discover({"product_description": "采购玄武岩纤维布", "confirm": True})

    def request(self, case):
        return self.proc.request_quote({"case_id": case, "agent_id": "a",
                                        "quantity": 100, "confirm": True})

    def test_non_english_and_unseen_category(self):
        result = self.discover()
        self.assertEqual([m["agent_id"] for m in result["matches"]], ["a"])
        self.assertEqual(result["other_results"][0]["status"], "needs_details")
        self.assertTrue(all(c[3]["product_description"] == "采购玄武岩纤维布" for c in self.calls))

    def test_no_consent_no_network(self):
        with self.assertRaises(ValueError):
            self.proc.discover({"product_description": "anything"})
        self.assertEqual(self.calls, [])

    def test_targeted_discovery(self):
        result = self.proc.discover({"product_description": "anything",
                                     "agent_id": "b", "confirm": True})
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result["matches"], [])

    def test_quote_replay_persistence_and_revision(self):
        case = self.discover()["case_id"]
        initial = self.request(case)
        self.assertEqual(initial["status"], "pending")
        self.assertEqual(self.request(case)["inquiry_id"], initial["inquiry_id"])
        self.assertEqual(sum(c[1] == "request_quote" for c in self.calls), 1)
        restarted = AgentProcurement(self.path, "buyer-a", lambda: self.agents, self.rpc)
        result = restarted.track({"inquiry_id": initial["inquiry_id"]})
        self.assertEqual(result["quotes"][0]["unit_price"], "12.50")
        self.assertTrue(result["quotes"][0]["quantity_meets_moq"])
        self.revision = 0
        self.assertEqual(restarted.track({"inquiry_id": initial["inquiry_id"]})["revision"], 1)

    def test_unknown_delivery_reuses_id(self):
        case = self.discover()["case_id"]
        self.fail = True
        failed = self.request(case)
        self.assertEqual(failed["status"], "delivery_unknown")
        self.fail = False
        retry = self.request(case)
        self.assertEqual(failed["inquiry_id"], retry["inquiry_id"])
        self.assertEqual(retry["status"], "pending")

    def test_ownership_and_selected_match(self):
        case = self.discover()["case_id"]
        args = {"case_id": case, "agent_id": "b", "quantity": 100, "confirm": True}
        with self.assertRaises(ValueError):
            self.proc.request_quote(args)
        initial = self.request(case)
        other = AgentProcurement(self.path, "buyer-b", lambda: self.agents, self.rpc)
        with self.assertRaises(ValueError):
            other.track({"inquiry_id": initial["inquiry_id"]})
        with self.assertRaises(ValueError):
            other.request_quote({**args, "agent_id": "a"})

    def test_empty_registry_fails_closed(self):
        self.agents.clear()
        with self.assertRaises(ValueError):
            self.discover()
        self.assertEqual(self.calls, [])

    def test_invalid_identity_is_unavailable(self):
        self.proc.transport = lambda *a: {"protocol": PROTOCOL, "agent_id": "fake"}
        result = self.discover()
        self.assertEqual(result["matches"], [])
        self.assertTrue(all(m["status"] == "unavailable" for m in result["other_results"]))

    def test_registry_rejects_plain_http(self):
        with patch.dict(os.environ, {"BUYER_MERCHANT_AGENTS_JSON":
            '[{"agent_id":"a","merchant_name":"A","endpoint":"http://example.com","token_env":"TOKEN","enabled":true,"verified":true}]',
            "TOKEN": "test"}):
            with self.assertRaises(ValueError):
                load_agents()


if __name__ == "__main__":
    unittest.main()
