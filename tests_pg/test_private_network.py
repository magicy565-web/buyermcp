import uuid

import pytest

from sourcing_mcp.core import db, network
from sourcing_mcp.core.events import AgentError


def _party(cur, name):
    cur.execute("INSERT INTO party (party_type, legal_name, country) VALUES ('company', %s, 'CN') RETURNING id", (name,))
    return str(cur.fetchone()["id"])


def _buyer():
    with db.connect() as conn:
        return str(conn.execute(
            "INSERT INTO buyer_org (legal_name, country) VALUES ('Buyer Ltd', 'US') RETURNING id"
        ).fetchone()["id"])


def test_supplier_party_link_and_relationship_authorization(harness):
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO supplier (legal_name_zh, name_en, supplier_type)
               VALUES ('授权工厂', 'Authorized Factory', 'factory') RETURNING id""")
        supplier_id = str(cur.fetchone()["id"])
        manager_id = _party(cur, "Platform Operator")
        supplier_party_id = network.link_supplier_party(cur, supplier_id)
        relationship_id = network.add_network_relationship(
            cur, manager_id, supplier_party_id, "authorized", agreement_reference="AGR-2026-001")
        agreement_id = network.create_authorization(
            cur, relationship_id, supplier_party_id, manager_id,
            ["view_supplier_profile", "share_buyer_requirements", "contact_supplier", "request_quote", "follow_up"],
            data_sharing={"buyer_identity": "masked", "product_specs": True}, activate=True)
        assert uuid.UUID(agreement_id)
        assert network.eligible_supplier(cur, supplier_id, manager_id, "request_quote") is True
        assert network.eligible_supplier(cur, supplier_id, manager_id, "negotiate_within_policy") is False


def test_buyer_mandate_is_scope_bound_and_revocable(harness):
    buyer_id = _buyer()
    with db.connect() as conn, conn.cursor() as cur:
        mandate_id = network.activate_mandate(
            cur, buyer_id, ["search_network", "share_requirements", "send_rfq", "follow_up"],
            supplier_limit=3, max_negotiation_rounds=0, policy={"target_market": "US"})
        mandate = network.require_mandate(cur, mandate_id, buyer_id, "send_rfq")
        assert mandate["supplier_limit"] == 3
        with pytest.raises(AgentError) as exc:
            network.require_mandate(cur, mandate_id, buyer_id, "negotiate_within_policy")
        assert exc.value.code == "MANDATE_REQUIRED"
        network.revoke_mandate(cur, mandate_id, buyer_id, "buyer", "buyer-contact")
        with pytest.raises(AgentError):
            network.require_mandate(cur, mandate_id, buyer_id, "send_rfq")


def test_mandate_cannot_be_granted_for_another_buyers_project(harness):
    buyer_id, other_buyer_id = _buyer(), _buyer()
    with db.connect() as conn, conn.cursor() as cur:
        project_id = conn.execute(
            "INSERT INTO project (buyer_org_id, title) VALUES (%s, 'Private project') RETURNING id",
            (other_buyer_id,)).fetchone()["id"]
        with pytest.raises(AgentError) as exc:
            network.activate_mandate(cur, buyer_id, ["send_rfq"], project_id=str(project_id))
        assert exc.value.code == "PROJECT_NOT_FOUND"


def test_invalid_or_unknown_scope_fails_closed(harness):
    buyer_id = _buyer()
    with db.connect() as conn, conn.cursor() as cur:
        with pytest.raises(AgentError) as exc:
            network.activate_mandate(cur, buyer_id, ["send_rfq", "pay_invoice"])
        assert exc.value.code == "INVALID_SCOPES"
        with pytest.raises(AgentError):
            network.require_mandate(cur, str(uuid.uuid4()), buyer_id, "pay_invoice")
