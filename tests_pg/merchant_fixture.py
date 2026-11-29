"""Test-only backend and HTTP bridge; never installed in the product wheel.

The MCP subprocess entry below deliberately replaces only network transport.
Both buyer PostgreSQL logic and the authenticated merchant ASGI adapter run.
These quotations are fixtures and have no commercial meaning.
"""
import os

from fastapi.testclient import TestClient

from sourcing_mcp.core import db, merchant_qualification, merchant_sourcing
from sourcing_mcp.core.merchant_protocol import PROTOCOL
from sourcing_mcp.merchant_adapter.app import create_app

CALLER = "fixture-buyer"
TOKEN = "x" * 32
QUOTE = {"quote_id": "fixture-offer-1", "unit_price": "34.25", "currency": "USD", "moq": 100,
         "lead_time_days": 12, "trade_term": "FOB", "valid_until": "2099-01-01T00:00:00Z",
         "payment_terms": "Fixture payment terms", "specification_notes": "Fixture offer for regression testing"}


class Backend:
    def qualify(self, **kwargs):
        return {"status": "match", "evidence": ["Fixture manufacturing evidence"], "questions": []}

    def request_quote(self, **kwargs):
        return {"status": "pending", "quotes": [], "questions": []}


def create_fixture_rpc(path, *, publish_quote=True):
    if os.environ.get("APP_ENV") != "test":
        raise RuntimeError("This fixture is only available to isolated tests")
    app = create_app(agent_id="agent-fixture", db_path=str(path), callers={CALLER: TOKEN}, backend=Backend())
    client = TestClient(app)
    calls = []

    def rpc(agent, operation, request_id, payload):
        calls.append((operation, request_id, payload))
        with db.connect() as conn:
            if operation == "qualify":
                row = conn.execute("SELECT state FROM merchant_qualification WHERE id=%s", (request_id,)).fetchone()
                assert row["state"] == "sending"
            elif operation == "request_quote":
                row = conn.execute("SELECT merchant_state FROM rfq_dispatch WHERE id=%s", (request_id,)).fetchone()
                assert row["merchant_state"] == "sending"
        response = client.post("/procurement", json={"protocol": PROTOCOL, "operation": operation,
                               "request_id": request_id, "payload": payload},
                               headers={"Authorization": "Bearer " + agent["token"],
                                        "Idempotency-Key": f"{request_id}:{operation}"})
        assert response.status_code == 200, response.text
        result = response.json()
        if publish_quote and operation == "request_quote" and result["status"] == "pending":
            # Simulate a merchant worker finishing between dispatch and polling.
            # get_quote itself is a read and never invokes the backend.
            app.state.merchant.publish_snapshot(caller_id=CALLER, request_id=request_id,
                                                expected_revision=result["revision"],
                                                snapshot={"status": "quoted", "quotes": [QUOTE], "questions": []})
        return result

    return rpc, calls


def authorize_quote_fixture(enrolled):
    """Extend isolated qualification fixture with explicit RFQ/follow-up grants."""
    _, _, case_id, _, mandate, grant, permission, *_ = enrolled
    with db.connect() as conn:
        conn.execute("UPDATE project SET sourcing_mode='merchant_agent' WHERE id=%s", (case_id,))
        conn.execute("UPDATE rfq_approval SET supplier_ids='{}', match_details='[]' WHERE rfq_id=(SELECT id FROM rfq WHERE project_id=%s)", (case_id,))
        conn.execute("UPDATE agent_mandate SET scopes='{search_network,share_requirements,send_rfq,follow_up}' WHERE id=%s", (mandate,))
        conn.execute("UPDATE authorization_agreement SET scopes='{contact_supplier,share_buyer_requirements,request_quote,follow_up}' WHERE id=%s", (grant,))
        for purpose in ("rfq", "follow_up"):
            conn.execute("""INSERT INTO party_contact_permission
                (party_id,channel,destination_hash,purpose,verified_at,valid_until)
                SELECT party_id,channel,destination_hash,%s,verified_at,valid_until
                FROM party_contact_permission WHERE id=%s""", (purpose, permission))


if __name__ == "__main__":
    rpc, _ = create_fixture_rpc(os.environ["BUYERMCP_TEST_MERCHANT_DB"])
    merchant_qualification.https_rpc = rpc
    merchant_sourcing.https_rpc = rpc
    from sourcing_mcp.buyer_agent.server import main
    main()
