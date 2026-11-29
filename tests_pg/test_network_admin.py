"""Operator provisioning uses the canonical PostgreSQL identities and grants."""
import json
from datetime import timedelta
from uuid import uuid4

import pytest

from sourcing_mcp import cli
from sourcing_mcp.core import cases, db, merchant_qualification as mq, network, network_admin as admin
from sourcing_mcp.core.events import AgentError
from tests_pg.conftest import SLUG, add_supplier, confirm, count, draft_for, new_session


@pytest.fixture
def setup(harness):
    client, _, _ = harness
    headers = new_session(client)
    case_id = confirm(client, headers, draft_for(client, headers)).json()["case"]["id"]
    supplier_id = add_supplier("reviewed-merchant", "Operator reviewed fixture")
    expiry = cases.iso(cases.now() + timedelta(hours=1))
    enrollment = {"site_slug": SLUG, "supplier_id": supplier_id,
                  "endpoint": "https://fixture.example.test/procurement", "relationship_type": "authorized",
                  "agreement_reference": "fixture:merchant-agreement-1", "valid_until": expiry,
                  "scopes": ["contact_supplier", "share_buyer_requirements", "request_quote", "follow_up"],
                  "allowed_fields": sorted(mq.SHARE_FIELDS)}
    return client, headers, case_id, supplier_id, enrollment


def provision(setup):
    _, _, case_id, supplier_id, enrollment = setup
    with db.connect() as conn, conn.cursor() as cur:
        manager = admin.create_network(cur, {"site_slug": SLUG, "legal_name": "Fixture operator"}, "fixture:operator")
        merchant = admin.enroll_merchant(cur, enrollment, "fixture:operator")
        contact = admin.verify_buyer_contact(cur, {"case_id": case_id, "name": "Fixture buyer",
                         "email": "buyer@example.test", "verification_reference": "fixture:buyer-verification"}, "fixture:operator")
        authorization = {"case_id": case_id, "buyer_contact_id": contact["buyer_contact_id"],
                         "authorization_reference": "fixture:buyer-mandate", "supplier_ids": [supplier_id],
                         "supplier_limit": 1, "valid_until": enrollment["valid_until"],
                         "scopes": ["search_network", "share_requirements", "send_rfq", "follow_up"],
                         "allowed_fields": sorted(mq.SHARE_FIELDS)}
        mandate = admin.authorize_case(cur, authorization, "fixture:operator")
    return manager, merchant, contact, mandate, authorization


def test_operator_setup_is_idempotent_and_authority_is_operation_bound(setup, monkeypatch):
    _, headers, case_id, supplier_id, enrollment = setup
    manager, merchant, contact, mandate, authorization = provision(setup)
    registry = lambda: {"fixture": {"agent_id": "fixture", "supplier_id": supplier_id,
                                   "endpoint": enrollment["endpoint"], "merchant_name": "Fixture", "token": "x" * 32}}
    monkeypatch.setenv("BUYERMCP_MERCHANT_ENABLED", "1")
    with db.connect() as conn, conn.cursor() as cur:
        assert admin.create_network(cur, {"site_slug": SLUG, "legal_name": "Fixture operator"}) == manager
        assert admin.enroll_merchant(cur, enrollment) == merchant
        assert admin.authorize_case(cur, authorization) == mandate
        session = cur.execute("SELECT * FROM visitor_session WHERE id=%s", (headers["X-Visitor-Session"],)).fetchone()
        qualification, *_ = mq._context(cur, session, case_id, supplier_id, mandate["mandate_id"], registry)
        quote, *_ = mq._context(cur, session, case_id, supplier_id, mandate["mandate_id"], registry, operation="request_quote")
        followup, *_ = mq._context(cur, session, case_id, supplier_id, mandate["mandate_id"], registry, operation="get_quote")
        assert mq.authorization_identity(qualification) == mq.authorization_identity(quote) == mq.authorization_identity(followup)
        assert {qualification["permission_purpose"], quote["permission_purpose"], followup["permission_purpose"]} == {"business_inquiry", "rfq", "follow_up"}
        roles = cur.execute("SELECT role FROM party_role WHERE party_id=%s", (merchant["partner_party_id"],)).fetchall()
        assert [row["role"] for row in roles] == ["supplier"]
    assert count("agent_mandate") == 1 and count("authorization_agreement") == 1


def test_foreign_contact_and_revocation_never_authorize_a_case(setup, harness):
    client, _, case_id, *_ = setup
    _, _, _, mandate, authorization = provision(setup)
    other_headers = new_session(client)
    other_case = confirm(client, other_headers, draft_for(client, other_headers)).json()["case"]["id"]
    with db.connect() as conn, conn.cursor() as cur:
        other_contact = admin.verify_buyer_contact(cur, {"case_id": other_case, "name": "Other buyer",
                   "email": "other@example.test", "verification_reference": "fixture:other"})
        with pytest.raises(AgentError) as exc:
            admin.authorize_case(cur, {**authorization, "buyer_contact_id": other_contact["buyer_contact_id"]})
        assert exc.value.code == "CONTACT_NOT_AUTHORIZED"
        with pytest.raises(AgentError) as exc:
            admin.revoke_case_mandate(cur, {"case_id": other_case, "mandate_id": mandate["mandate_id"], "reason": "fixture"})
        assert exc.value.code == "MANDATE_NOT_FOUND"
        result = admin.revoke_case_mandate(cur, {"case_id": case_id, "mandate_id": mandate["mandate_id"], "reason": "fixture buyer withdrew authority"})
        assert result["status"] == "revoked"
        row = cur.execute("SELECT buyer_org_id FROM project WHERE id=%s", (case_id,)).fetchone()
        with pytest.raises(AgentError):
            network.require_mandate(cur, mandate["mandate_id"], str(row["buyer_org_id"]), "send_rfq")


def test_channel_permission_must_be_explicit_and_reauthorized(setup, monkeypatch):
    _, headers, case_id, supplier_id, enrollment = setup
    setup[-1]["scopes"] = ["contact_supplier", "share_buyer_requirements"]
    _, merchant, _, mandate, _ = provision(setup)
    assert set(merchant["permission_ids"]) == {"business_inquiry"}
    monkeypatch.setenv("BUYERMCP_MERCHANT_ENABLED", "1")
    registry = lambda: {"fixture": {"agent_id": "fixture", "supplier_id": supplier_id,
                                   "endpoint": enrollment["endpoint"], "token": "x" * 32}}
    with db.connect() as conn, conn.cursor() as cur:
        session = cur.execute("SELECT * FROM visitor_session WHERE id=%s", (headers["X-Visitor-Session"],)).fetchone()
        with pytest.raises(AgentError) as exc:
            mq._context(cur, session, case_id, supplier_id, mandate["mandate_id"], registry, operation="request_quote")
        assert exc.value.code == "MERCHANT_NOT_AUTHORIZED"
        revised = {**enrollment, "valid_until": cases.iso(cases.now() + timedelta(hours=2))}
        with pytest.raises(AgentError) as exc:
            admin.enroll_merchant(cur, revised)
        assert exc.value.code == "ENROLLMENT_CHANGED"
        revised["agreement_reference"] = "fixture:merchant-agreement-renewed"
        renewed = admin.enroll_merchant(cur, revised)
        assert renewed["agreement_id"] != merchant["agreement_id"]


@pytest.mark.parametrize("invalid", [
    {"endpoint": "http://merchant.example.test/procurement"},
    {"valid_until": "2000-01-01T00:00:00Z"},
    {"valid_until": "2090-01-01T00:00:00"},
    {"scopes": ["contact_supplier", "pay_invoice"]},
    {"allowed_fields": ["buyer_email", "quantity", "unit", "destination"]},
])
def test_invalid_operator_enrollment_rolls_back_before_any_authorization(setup, invalid):
    with db.connect() as conn, conn.cursor() as cur:
        with pytest.raises(AgentError) as exc:
            admin.enroll_merchant(cur, {**setup[-1], **invalid})
        assert exc.value.code == "INVALID_PROVISIONING"
    assert count("authorization_agreement") == 0


def test_cli_writes_provisioning_and_errors_do_not_echo_input(harness, tmp_path, capsys):
    path = tmp_path / "manager.json"
    path.write_text(json.dumps({"site_slug": SLUG, "legal_name": "CLI fixture"}))
    assert cli.main(["create-network", str(path), "--actor", "fixture:desk"]) == 0
    assert "manager_party_id" in json.loads(capsys.readouterr().out)
    path.write_text(json.dumps({"site_slug": SLUG, "legal_name": "CLI fixture", "unexpected_secret": "never-print-this-value"}))
    assert cli.main(["create-network", str(path), "--actor", "fixture:desk"]) == 1
    output = capsys.readouterr()
    assert "INVALID_PROVISIONING" in output.err and "never-print-this-value" not in output.err
