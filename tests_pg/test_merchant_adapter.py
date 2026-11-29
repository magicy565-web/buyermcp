"""Offline adapter contract tests; fixtures are not real merchant supply."""

import copy
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from sourcing_mcp.merchant_adapter import MerchantService, RevisionConflict, configured_app, create_app
from sourcing_mcp.core.merchant_protocol import PROTOCOL, requirements_field, validate_snapshot

TOKEN_A = "a" * 40
TOKEN_B = "b" * 40


def quoted(price="12.50"):
    return {
        "status": "quoted", "questions": [], "quotes": [{
            "quote_id": "fixture-quote-1", "unit_price": price, "currency": "USD",
            "moq": 100, "lead_time_days": 20, "trade_term": "FOB",
            "valid_until": "2099-01-01T00:00:00Z",
        }],
    }


class FixtureBackend:
    """Deliberately test-only provider with observable handoff count."""

    def __init__(self):
        self.qualifications = []
        self.requests = []
        self.initial = {"status": "pending"}

    def qualify(self, **kwargs):
        self.qualifications.append(copy.deepcopy(kwargs))
        return {"status": "match", "evidence": ["Test fixture catalogue reference A1"]}

    def request_quote(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        return copy.deepcopy(self.initial)


class MerchantAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = str(Path(self.temp.name) / "merchant.db")
        self.backend = FixtureBackend()
        self.app = create_app(agent_id="merchant-a", db_path=self.db_path,
                              callers={"buyer-a": TOKEN_A, "buyer-b": TOKEN_B}, backend=self.backend)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.service = self.app.state.merchant
        self.rfq = {
            "case_id": "case-1", "product_description": "定制玄武岩纤维外壳",
            "requirements": {"material": "basalt fiber", "color": "gray"}, "quantity": "200",
        }

    def rpc(self, operation, request_id="request-1", payload=None, token=TOKEN_A):
        return self.client.post("/procurement", json={
            "protocol": PROTOCOL, "operation": operation,
            "request_id": request_id, "payload": payload if payload is not None else {},
        }, headers={"Authorization": "Bearer " + token,
                    "Idempotency-Key": request_id + ":" + operation})

    def test_authentication_happens_before_backend_calls(self):
        denied = self.rpc("request_quote", payload=self.rfq, token="wrong")
        self.assertEqual(401, denied.status_code)
        self.assertEqual("no-store", denied.headers["cache-control"])
        self.assertEqual(401, self.client.post("/procurement", json={}).status_code)
        self.assertEqual([], self.backend.requests)
        self.assertEqual([], self.backend.qualifications)

    def test_strict_contract_and_request_size(self):
        body = {"protocol": PROTOCOL, "operation": "request_quote", "request_id": "request-1", "payload": self.rfq}
        headers = {"Authorization": "Bearer " + TOKEN_A, "Idempotency-Key": "request-1:request_quote"}
        for change in ({"protocol": "unknown"}, {"operation": "place_order"}, {"extra": "field"}):
            with self.subTest(change=change):
                self.assertEqual(400, self.client.post("/procurement", json={**body, **change}, headers=headers).status_code)
        self.assertEqual(400, self.rpc("request_quote", payload={**self.rfq, "quantity": True}).status_code)
        self.assertEqual(400, self.rpc("request_quote", payload={**self.rfq, "product_description": "  "}).status_code)
        self.assertEqual(400, self.rpc("get_quote", payload={"mutate": True}).status_code)
        self.assertEqual(400, self.client.post("/procurement", json=body, headers={**headers, "Idempotency-Key": "wrong"}).status_code)
        self.assertEqual(413, self.client.post("/procurement", content=b"x" * 65537,
                         headers={**headers, "Content-Type": "application/json"}).status_code)
        self.assertEqual(415, self.client.post("/procurement", content=b"{}", headers=headers).status_code)
        self.assertEqual([], self.backend.requests)

    def test_qualification_preserves_intent_and_requires_evidence(self):
        payload = {key: self.rfq[key] for key in ("product_description", "requirements")}
        response = self.rpc("qualify", payload=payload)
        self.assertEqual(200, response.status_code)
        self.assertEqual("match", response.json()["status"])
        self.assertEqual(payload, self.backend.qualifications[0]["payload"])
        with patch.object(self.backend, "qualify", return_value={"status": "match"}):
            self.assertEqual(503, self.rpc("qualify", payload=payload).status_code)

    def test_utf8_requirements_limit_matches_buyer(self):
        requirements = {"备注": "汉" * 3000}
        self.assertGreater(len(json.dumps(requirements)), 16000)
        self.assertLess(len(json.dumps(requirements, ensure_ascii=False).encode("utf-8")), 16000)
        self.assertEqual(requirements, requirements_field(requirements))
        payload = {"product_description": self.rfq["product_description"], "requirements": requirements}
        self.assertEqual(200, self.rpc("qualify", payload=payload).status_code)
        self.assertEqual(200, self.rpc("request_quote", payload={**self.rfq, "requirements": requirements}).status_code)
        self.assertEqual(requirements, self.backend.requests[0]["payload"]["requirements"])
        oversized = {"备注": "汉" * 6000}
        with self.assertRaises(ValueError):
            requirements_field(oversized)
        self.assertEqual(400, self.rpc("qualify", payload={**payload, "requirements": oversized}).status_code)

    def test_durable_replay_and_changed_payload_rejection(self):
        initial = self.rpc("request_quote", payload=self.rfq)
        self.assertEqual(200, initial.status_code)
        self.assertEqual("no-store", initial.headers["cache-control"])
        self.assertEqual(0, initial.json()["revision"])
        reordered = {**self.rfq, "requirements": {"color": "gray", "material": "basalt fiber"}}
        replay = self.rpc("request_quote", payload=reordered)
        self.assertEqual(initial.json(), replay.json())
        self.assertEqual(1, len(self.backend.requests))
        changed = self.rpc("request_quote", payload={**self.rfq, "quantity": 201})
        self.assertEqual(409, changed.status_code)
        self.assertEqual(1, len(self.backend.requests))
        restarted_backend = FixtureBackend()
        restarted = MerchantService(agent_id="merchant-a", db_path=self.db_path, backend=restarted_backend)
        self.assertEqual(initial.json(), restarted.request_quote("buyer-a", "request-1", self.rfq))
        self.assertEqual([], restarted_backend.requests)

    def test_caller_scope_and_token_rotation(self):
        self.rpc("request_quote", payload=self.rfq)
        self.assertEqual("not_found", self.rpc("get_quote", token=TOKEN_B).json()["status"])
        self.assertEqual(200, self.rpc("request_quote", payload={**self.rfq, "quantity": 400}, token=TOKEN_B).status_code)
        self.assertEqual(2, len(self.backend.requests))
        rotated = create_app(agent_id="merchant-a", db_path=self.db_path,
                             callers={"buyer-a": "c" * 40}, backend=self.backend)
        with TestClient(rotated) as client:
            body = {"protocol": PROTOCOL, "operation": "get_quote", "request_id": "request-1", "payload": {}}
            headers = {"Authorization": "Bearer " + "c" * 40, "Idempotency-Key": "request-1:get_quote"}
            self.assertEqual("pending", client.post("/procurement", json=body, headers=headers).json()["status"])

    def test_monotonic_revisions_and_read_only_poll(self):
        self.rpc("request_quote", payload=self.rfq)
        first = self.service.publish_snapshot(caller_id="buyer-a", request_id="request-1", snapshot=quoted(), expected_revision=0)
        self.assertEqual(1, first["revision"])
        repeat = self.service.publish_snapshot(caller_id="buyer-a", request_id="request-1", snapshot=quoted(), expected_revision=0)
        self.assertEqual(first, repeat)
        with self.assertRaises(RevisionConflict):
            self.service.publish_snapshot(caller_id="buyer-a", request_id="request-1", snapshot=quoted("13.00"), expected_revision=0)
        second = self.service.publish_snapshot(caller_id="buyer-a", request_id="request-1", snapshot=quoted("13.00"), expected_revision=1)
        self.assertEqual(2, second["revision"])
        for _ in range(3):
            response = self.rpc("get_quote")
            self.assertEqual(second, response.json())
            self.assertEqual("no-store", response.headers["cache-control"])
        self.assertEqual(1, len(self.backend.requests))

    def test_invalid_quote_never_overwrites_persisted_snapshot(self):
        self.rpc("request_quote", payload=self.rfq)
        for value in ("0", "-1", "NaN", "Infinity"):
            with self.subTest(price=value), self.assertRaises(ValueError):
                self.service.publish_snapshot(caller_id="buyer-a", request_id="request-1", snapshot=quoted(value), expected_revision=0)
        duplicate = quoted()
        duplicate["quotes"] *= 2
        with self.assertRaises(ValueError):
            self.service.publish_snapshot(caller_id="buyer-a", request_id="request-1", snapshot=duplicate, expected_revision=0)
        oversized = quoted()
        oversized["quotes"] = [{**oversized["quotes"][0], "quote_id": str(i),
                                "payment_terms": "汉" * 2000, "specification_notes": "字" * 4000}
                               for i in range(20)]
        with self.assertRaises(ValueError):
            self.service.publish_snapshot(caller_id="buyer-a", request_id="request-1", snapshot=oversized, expected_revision=0)
        self.assertEqual("pending", self.rpc("get_quote").json()["status"])
        self.assertEqual(0, self.rpc("get_quote").json()["revision"])

    def test_concurrent_retry_dispatches_once(self):
        entered, release = threading.Event(), threading.Event()
        original = self.backend.request_quote

        def blocked(**kwargs):
            original(**kwargs)
            entered.set()
            if not release.wait(timeout=10):
                raise RuntimeError("Test timed out")
            return quoted()

        with patch.object(self.backend, "request_quote", side_effect=blocked), ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(self.service.request_quote, "buyer-a", "request-1", self.rfq)
            try:
                self.assertTrue(entered.wait(timeout=5))
                second = executor.submit(self.service.request_quote, "buyer-a", "request-1", self.rfq).result(timeout=5)
                self.assertEqual("pending", second["status"])
                self.assertEqual(1, len(self.backend.requests))
            finally:
                release.set()
            self.assertEqual("quoted", first.result(timeout=5)["status"])
        self.assertEqual("quoted", self.rpc("get_quote").json()["status"])

    def test_failed_handoff_persists_for_operator_reconciliation(self):
        with patch.object(self.backend, "request_quote", side_effect=RuntimeError("secret provider credential")) as backend:
            failed = self.rpc("request_quote", payload=self.rfq)
            self.assertEqual(503, failed.status_code)
            self.assertNotIn("secret", failed.text)
            self.assertEqual("pending", self.rpc("get_quote").json()["status"])
            self.assertEqual("pending", self.rpc("request_quote", payload=self.rfq).json()["status"])
            self.assertEqual(1, backend.call_count)
        restarted = MerchantService(agent_id="merchant-a", db_path=self.db_path, backend=self.backend)
        queue = restarted.recovery_queue()
        self.assertEqual(1, len(queue))
        self.assertEqual("uncertain", queue[0]["handoff_state"])
        self.assertEqual(self.rfq, queue[0]["payload"])
        restarted.publish_snapshot(caller_id="buyer-a", request_id="request-1", snapshot={"status": "declined"}, expected_revision=0)
        restarted.acknowledge_recovery(caller_id="buyer-a", request_id="request-1")
        self.assertEqual([], restarted.recovery_queue())

    def test_initial_response_cannot_overwrite_background_completion(self):
        def background_completion(**kwargs):
            self.service.publish_snapshot(caller_id=kwargs["caller_id"], request_id=kwargs["request_id"],
                                          snapshot=quoted(), expected_revision=0)
            return {"status": "pending"}

        with patch.object(self.backend, "request_quote", side_effect=background_completion):
            response = self.rpc("request_quote", payload=self.rfq)
        self.assertEqual("quoted", response.json()["status"])
        self.assertEqual(1, response.json()["revision"])

    def test_process_interruption_preserves_intake_without_automatic_replay(self):
        class ProcessInterrupted(BaseException):
            pass

        with patch.object(self.backend, "request_quote", side_effect=ProcessInterrupted):
            with self.assertRaises(ProcessInterrupted):
                self.service.request_quote("buyer-a", "request-1", self.rfq)
        restarted_backend = FixtureBackend()
        restarted = MerchantService(agent_id="merchant-a", db_path=self.db_path, backend=restarted_backend)
        self.assertEqual("processing", restarted.recovery_queue()[0]["handoff_state"])
        self.assertEqual("pending", restarted.request_quote("buyer-a", "request-1", self.rfq)["status"])
        self.assertEqual([], restarted_backend.requests)

    def test_startup_fails_closed_and_database_identity_is_stable(self):
        for callers in ({}, {"buyer": "short"}, {"a": TOKEN_A, "b": TOKEN_A}):
            with self.subTest(callers=list(callers)), self.assertRaises(ValueError):
                create_app(agent_id="merchant-a", db_path=self.db_path, callers=callers, backend=self.backend)
        with self.assertRaises(ValueError):
            MerchantService(agent_id="another-merchant", db_path=self.db_path, backend=self.backend)
        with self.assertRaises(ValueError):
            MerchantService(agent_id="merchant-a", db_path=":memory:", backend=self.backend)
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            configured_app()
        environment = {"MERCHANT_CALLERS_JSON": json.dumps([{"caller_id": "buyer-a", "token_env": "CALLER_TOKEN"}]),
                       "CALLER_TOKEN": TOKEN_A}
        with patch.dict(os.environ, environment, clear=True), self.assertRaises(ValueError):
            configured_app()

    def test_protocol_to_adapter_contract_round_trip(self):
        initial = self.rpc("request_quote", payload=self.rfq)
        snapshot = validate_snapshot(initial.json(), request_id="request-1", agent_id="merchant-a")
        self.assertEqual("pending", snapshot["status"])
        self.service.publish_snapshot(caller_id="buyer-a", request_id="request-1", snapshot=quoted(), expected_revision=0)
        current = validate_snapshot(self.rpc("get_quote").json(), request_id="request-1", agent_id="merchant-a")
        self.assertEqual("quoted", current["status"])
        self.assertEqual("12.50", current["quotes"][0]["unit_price"])
        self.assertIsNone(current["quotes"][0]["tax_included"])
        self.assertEqual(1, len(self.backend.requests))

    def test_fractional_quantities_are_normalized_without_rounding_or_conflict(self):
        payload = {**self.rfq, "quantity": "200.500000",
                   "requirements": {"quantity": "200.5", "unit": "m"}}
        response = self.rpc("request_quote", payload=payload)
        self.assertEqual(200, response.status_code)
        self.assertEqual("200.5", self.backend.requests[0]["payload"]["quantity"])
        self.assertEqual(response.json(), self.rpc("request_quote", payload={**payload, "quantity": "200.5"}).json())
        self.assertEqual(1, len(self.backend.requests))
        conflict = {**payload, "quantity": "200.6"}
        self.assertEqual(400, self.rpc("request_quote", "another-request", payload=conflict).status_code)
        for value in (True, 200.5, "200.0000001"):
            with self.subTest(value=value):
                self.assertEqual(400, self.rpc("request_quote", "another-request", payload={**self.rfq, "quantity": value}).status_code)


if __name__ == "__main__":
    unittest.main()
