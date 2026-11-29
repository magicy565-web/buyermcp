"""Regression tests for durable, versioned buyer procurement.

These exercise SQLite persistence and concurrent callers with an injected
merchant transport. They never contact a merchant or claim live acceptance.
"""
import copy
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from sourcing_mvp.merchant_agents import AgentProcurement, PROTOCOL


CANONICAL_SCHEMA = """
CREATE TABLE sourcing_case (
    id TEXT PRIMARY KEY, buyer_id TEXT NOT NULL, initial_query TEXT NOT NULL,
    product_description TEXT, requirements TEXT, status TEXT NOT NULL,
    discovered_suppliers TEXT, message_count INTEGER DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
"""

OLD_SCHEMA = """
CREATE TABLE merchant_agent_case (
    id TEXT PRIMARY KEY, buyer_id TEXT NOT NULL, intent TEXT NOT NULL,
    requirements TEXT NOT NULL, matches TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE merchant_agent_inquiry (
    id TEXT PRIMARY KEY, case_id TEXT NOT NULL, agent_id TEXT NOT NULL,
    quantity INTEGER NOT NULL, status TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT -1, remote_result TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(case_id, agent_id),
    FOREIGN KEY(case_id) REFERENCES merchant_agent_case(id)
);
"""

STAMP = "2026-11-29T06:00:00+00:00"


class AgenticRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "procurement.sqlite")
        self.agents = {"a": {"agent_id": "a", "merchant_name": "Merchant A"}}
        self.calls = []
        self.revision = 1
        self.price = "12.50"
        self.fail_dispatch = False

    def service(self, buyer="buyer-a", transport=None):
        return AgentProcurement(self.path, buyer, lambda: self.agents,
                                transport or self.rpc)

    def rpc(self, agent, operation, request_id, payload):
        self.calls.append((operation, request_id, copy.deepcopy(payload)))
        identity = {"protocol": PROTOCOL, "agent_id": agent["agent_id"],
                    "request_id": request_id}
        if operation == "qualify":
            return {**identity, "status": "match", "evidence": ["Catalog SKU A1"]}
        if operation == "request_quote":
            if self.fail_dispatch:
                raise TimeoutError("injected timeout")
            return {**identity, "status": "pending", "revision": 0}
        return {**identity, "status": "quoted", "revision": self.revision,
                "quotes": [self.quote()]}

    def quote(self):
        return {"quote_id": "q1", "unit_price": self.price, "currency": "USD",
                "moq": 100, "lead_time_days": 20, "trade_term": "FOB",
                "valid_until": "2099-01-01T00:00:00+00:00"}

    def create(self, service, **extra):
        return service.create_case({"product_description": "玄武岩纤维布",
                                    "requirements": {"width_mm": 1200}, **extra})

    def discover(self, service, case):
        return service.discover({"case_id": case, "confirm": True})

    def request(self, service, case, **extra):
        return service.request_quote({"case_id": case, "agent_id": "a",
                                      "quantity": 100, "confirm": True, **extra})

    def seed_old_database(self, collision=None):
        with sqlite3.connect(self.path) as conn:
            conn.executescript(CANONICAL_SCHEMA + OLD_SCHEMA)
            conn.execute("INSERT INTO sourcing_case VALUES (?,?,?,?,?,?,?,?,?,?)",
                         ("legacy-case", "buyer-legacy", "Legacy enquiry", "Legacy enquiry",
                          "{}", "discovering", '["legacy-supplier"]', 2, STAMP, STAMP))
            if collision:
                conn.execute("INSERT INTO sourcing_case VALUES (?,?,?,?,?,?,?,?,?,?)",
                             ("old-case", collision[0], collision[1], collision[1],
                              "{}", "discovering", "[]", 0, STAMP, STAMP))
            matches = [{"agent_id": "a", "merchant_name": "Merchant A", "status": "match",
                        "evidence": ["Catalog SKU A1"], "questions": [],
                        "evidence_source": "merchant_self_reported"}]
            conn.execute("INSERT INTO merchant_agent_case VALUES (?,?,?,?,?,?)",
                         ("old-case", "buyer-a", "Original intent", "{}",
                          json.dumps(matches), STAMP))
            conn.execute("INSERT INTO merchant_agent_inquiry VALUES (?,?,?,?,?,?,?,?,?)",
                         ("old-inquiry", "old-case", "a", 100, "quoted", 4,
                          json.dumps({"quotes": [self.quote()], "questions": []}), STAMP, STAMP))

    def test_migration_preserves_cases_inquiries_quotes_and_foreign_keys(self):
        self.seed_old_database()
        service = self.service()
        view = service.get_case({"case_id": "old-case"})
        self.assertEqual(view["case_id"], "old-case")
        self.assertEqual(view["product_description"], "Original intent")
        self.assertEqual(view["version"], 1)
        self.assertEqual(view["matches"][0]["agent_id"], "a")
        self.assertEqual(view["inquiries"][0]["inquiry_id"], "old-inquiry")
        self.assertEqual(view["inquiries"][0]["revision"], 4)
        self.assertEqual(view["inquiries"][0]["quotes"][0]["unit_price"], "12.50")
        first_history = view["history"]
        restarted = self.service()
        self.assertEqual(restarted.get_case({"case_id": "old-case"})["history"], first_history)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM sourcing_case").fetchone()[0], 2)
            legacy = conn.execute("SELECT buyer_id,discovered_suppliers,message_count FROM sourcing_case WHERE id='legacy-case'").fetchone()
            self.assertEqual(legacy, ("buyer-legacy", '["legacy-supplier"]', 2))
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            parents = {row[2] for row in conn.execute("PRAGMA foreign_key_list(merchant_agent_inquiry)")}
            self.assertIn("sourcing_case", parents)
            self.assertNotIn("merchant_agent_case", parents)
        other = self.service("buyer-other")
        with self.assertRaises(ValueError):
            other.get_case({"case_id": "old-case"})

    def test_migration_collision_rejects_without_changing_existing_data(self):
        self.seed_old_database(collision=("buyer-other", "Different intent"))
        with self.assertRaises(ValueError):
            self.service()
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT buyer_id,product_description FROM sourcing_case WHERE id='old-case'").fetchone(),
                             ("buyer-other", "Different intent"))
            self.assertEqual(conn.execute("SELECT id FROM merchant_agent_case").fetchall(), [("old-case",)])
            self.assertEqual(conn.execute("SELECT id,revision FROM merchant_agent_inquiry").fetchall(), [("old-inquiry", 4)])
            self.assertEqual(conn.execute("SELECT count(*) FROM sourcing_case").fetchone()[0], 2)

    def test_migration_same_buyer_collision_with_different_intent_is_rejected(self):
        self.seed_old_database(collision=("buyer-a", "Different intent"))
        with self.assertRaises(ValueError):
            self.service()
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT product_description FROM sourcing_case WHERE id='old-case'").fetchone()[0],
                             "Different intent")
            self.assertEqual(conn.execute("SELECT intent FROM merchant_agent_case WHERE id='old-case'").fetchone()[0],
                             "Original intent")

    def test_migrated_inquiry_binds_endpoint_on_first_tracking(self):
        self.seed_old_database()
        self.agents["a"]["endpoint"] = "https://original.example.com/procurement"
        service = self.service()
        service.track({"inquiry_id": "old-inquiry"})
        before = copy.deepcopy(self.calls)
        self.agents["a"]["endpoint"] = "https://replacement.example.com/procurement"
        refused = service.track({"inquiry_id": "old-inquiry"})
        self.assertIn("sync_error", refused)
        self.assertEqual(self.calls, before)

    def test_create_idempotency_is_durable_buyer_scoped_and_payload_bound(self):
        service = self.service()
        first = self.create(service, idempotency_key="browser-submit-1")
        replay = self.create(self.service(), idempotency_key="browser-submit-1")
        self.assertEqual(first["case_id"], replay["case_id"])
        with self.assertRaises(ValueError):
            self.create(service, idempotency_key="browser-submit-1", product_description="Changed intent")
        other = self.create(self.service("buyer-b"), idempotency_key="browser-submit-1")
        self.assertNotEqual(other["case_id"], first["case_id"])
        self.assertEqual(self.calls, [])

    def test_concurrent_case_creation_with_same_key_creates_one_case(self):
        service = self.service()
        with ThreadPoolExecutor(max_workers=5) as pool:
            attempts = list(pool.map(lambda _: self.create(service, idempotency_key="same-submit"), range(5)))
        self.assertEqual(len({item["case_id"] for item in attempts}), 1)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM sourcing_case").fetchone()[0], 1)

    def test_optimistic_update_prevents_lost_edit_and_invalidates_matches(self):
        service = self.service()
        case = self.create(service)
        self.discover(service, case["case_id"])
        changed = service.update_case({"case_id": case["case_id"], "expected_version": 1,
                                       "requirements": {"width_mm": 1500}})
        self.assertEqual(changed["version"], 2)
        self.assertEqual(changed["matches"], [])
        with self.assertRaises(ValueError):
            service.update_case({"case_id": case["case_id"], "expected_version": 1,
                                 "requirements": {"width_mm": 999}})
        with self.assertRaises(ValueError):
            self.request(service, case["case_id"])
        self.assertEqual(service.get_case({"case_id": case["case_id"]})["requirements"], {"width_mm": 1500})

    def test_initial_payload_remains_auditable_when_edited_before_discovery(self):
        service = self.service()
        case = self.create(service)
        changed = service.update_case({"case_id": case["case_id"], "expected_version": 1,
                                       "product_description": "Different fabric",
                                       "requirements": {"width_mm": 1500}})
        created = [event for event in changed["history"] if event["event_type"] == "case_created"]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["data"]["version"], 1)
        self.assertEqual(created[0]["data"]["product_description"], "玄武岩纤维布")
        self.assertEqual(created[0]["data"]["requirements"], {"width_mm": 1200})
        self.assertEqual(changed["requirements"], {"width_mm": 1500})
        self.assertEqual(self.calls, [])

    def test_legacy_helper_cannot_bypass_agent_case_versioning(self):
        service = self.service()
        case = self.create(service)
        # Legacy database.py creates a singleton when first imported. Confine
        # that initialization to this disposable test database, never the
        # caller's configured database or repository working directory.
        with patch.dict(os.environ, {"DATABASE_PATH": self.path}):
            from sourcing_mvp.database import Database
        legacy = Database(self.path)
        with self.assertRaises(ValueError):
            legacy.update_case(case["case_id"], {"requirements": {"width_mm": 999}})
        with self.assertRaises(ValueError):
            legacy.update_case(case["case_id"], {"buyer_id": "buyer-other"})
        saved = service.get_case({"case_id": case["case_id"]})
        self.assertEqual(saved["requirements"], {"width_mm": 1200})
        self.assertEqual(saved["version"], 1)
        legacy.create_case({"id": "legacy-only", "buyer_id": "buyer-a", "initial_query": "Old enquiry",
                            "product_description": "Old enquiry", "requirements": {},
                            "status": "discovering", "created_at": STAMP, "updated_at": STAMP})
        legacy.update_case("legacy-only", {"status": "inquiring"})
        self.assertEqual(legacy.get_case("legacy-only")["status"], "inquiring")

    def test_inflight_qualification_cannot_reintroduce_stale_matches(self):
        entered = threading.Event()
        release = threading.Event()

        def slow_transport(agent, operation, request_id, payload):
            if operation == "qualify":
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("test did not release qualification")
            return self.rpc(agent, operation, request_id, payload)

        service = self.service(transport=slow_transport)
        case = self.create(service)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.discover, service, case["case_id"])
            try:
                self.assertTrue(entered.wait(5))
                service.update_case({"case_id": case["case_id"], "expected_version": 1,
                                     "requirements": {"width_mm": 1500}})
            finally:
                release.set()
            with self.assertRaises(ValueError):
                future.result(timeout=5)
        view = service.get_case({"case_id": case["case_id"]})
        self.assertEqual(view["version"], 2)
        self.assertEqual(view["matches"], [])
        self.assertTrue(any("stale" in item["event_type"] for item in view["history"]))

    def test_each_qualification_run_has_a_new_request_id(self):
        service = self.service()
        case = self.create(service)
        self.discover(service, case["case_id"])
        service.update_case({"case_id": case["case_id"], "expected_version": 1,
                             "requirements": {"width_mm": 1500}})
        self.discover(service, case["case_id"])
        ids = [request_id for operation, request_id, _ in self.calls if operation == "qualify"]
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(ids[0], ids[1])

    def test_new_case_version_gets_new_rfq_but_preserves_previous_inquiry(self):
        service = self.service()
        case = self.create(service)
        case_id = case["case_id"]
        self.discover(service, case_id)
        old = self.request(service, case_id)
        service.update_case({"case_id": case_id, "expected_version": 1,
                             "requirements": {"width_mm": 1500}})
        self.discover(service, case_id)
        new = self.request(service, case_id)
        self.assertNotEqual(old["inquiry_id"], new["inquiry_id"])
        sent = [(rid, payload) for operation, rid, payload in self.calls if operation == "request_quote"]
        self.assertEqual(sent[0][1]["requirements"], {"width_mm": 1200})
        self.assertEqual(sent[1][1]["requirements"], {"width_mm": 1500})
        saved = self.service().get_case({"case_id": case_id})["inquiries"]
        self.assertEqual({item["inquiry_id"] for item in saved}, {old["inquiry_id"], new["inquiry_id"]})
        self.assertEqual({item["case_version"] for item in saved}, {1, 2})

    def test_timeout_replay_reuses_frozen_request_and_id(self):
        service = self.service()
        case = self.create(service)
        self.discover(service, case["case_id"])
        self.fail_dispatch = True
        first = self.request(service, case["case_id"])
        self.assertEqual(first["status"], "delivery_unknown")
        self.fail_dispatch = False
        retry = self.request(self.service(), case["case_id"])
        self.assertEqual(first["inquiry_id"], retry["inquiry_id"])
        sent = [(rid, payload) for operation, rid, payload in self.calls if operation == "request_quote"]
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])

    def test_explicit_historical_replay_uses_original_intent_after_edit(self):
        service = self.service()
        case = self.create(service)
        self.discover(service, case["case_id"])
        self.fail_dispatch = True
        first = self.request(service, case["case_id"])
        service.update_case({"case_id": case["case_id"], "expected_version": 1,
                             "product_description": "Different fabric",
                             "requirements": {"width_mm": 1500}})
        self.fail_dispatch = False
        retry = self.request(self.service(), case["case_id"], inquiry_id=first["inquiry_id"])
        self.assertEqual(retry["inquiry_id"], first["inquiry_id"])
        self.assertEqual(retry["case_version"], 1)
        sent = [(rid, payload) for operation, rid, payload in self.calls if operation == "request_quote"]
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])
        self.assertEqual(retry["request_payload"]["requirements"], {"width_mm": 1200})
        with self.assertRaises(ValueError):
            self.request(service, case["case_id"], inquiry_id=first["inquiry_id"], quantity=200)

    def test_same_revision_conflict_and_invalid_quote_preserve_last_good_snapshot(self):
        service = self.service()
        case = self.create(service)
        self.discover(service, case["case_id"])
        inquiry = self.request(service, case["case_id"])
        args = {"inquiry_id": inquiry["inquiry_id"]}
        quoted = service.track(args)
        self.assertEqual(quoted["quotes"][0]["unit_price"], "12.50")
        replay = service.track(args)
        self.assertEqual(replay["revision"], quoted["revision"])
        self.price = "99.99"
        conflict = service.track(args)
        self.assertIn("sync_error", conflict)
        self.assertEqual(conflict["quotes"][0]["unit_price"], "12.50")
        self.revision = 2
        self.price = "NaN"
        invalid = service.track(args)
        self.assertIn("sync_error", invalid)
        self.assertEqual(invalid["revision"], 1)
        self.assertEqual(invalid["quotes"][0]["unit_price"], "12.50")
        snapshots = self.service().get_case({"case_id": case["case_id"]})["inquiries"][0]["snapshots"]
        self.assertEqual([snapshot["revision"] for snapshot in snapshots], [0, 1])

    def test_every_case_entrypoint_denies_another_buyer_before_network(self):
        service = self.service()
        case = self.create(service)
        self.discover(service, case["case_id"])
        inquiry = self.request(service, case["case_id"])
        other = self.service("buyer-b")
        before = copy.deepcopy(self.calls)
        denied = [
            lambda: other.get_case({"case_id": case["case_id"]}),
            lambda: other.update_case({"case_id": case["case_id"], "expected_version": 1,
                                       "requirements": {"width_mm": 1}}),
            lambda: self.discover(other, case["case_id"]),
            lambda: self.request(other, case["case_id"]),
            lambda: other.track({"inquiry_id": inquiry["inquiry_id"]}),
        ]
        for attempt in denied:
            with self.subTest(attempt=attempt):
                with self.assertRaises(ValueError):
                    attempt()
        self.assertEqual(self.calls, before)


if __name__ == "__main__":
    unittest.main()
