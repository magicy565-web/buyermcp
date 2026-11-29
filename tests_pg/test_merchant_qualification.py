"""PostgreSQL/API regression cases. Use only a disposable database and fake RPC."""
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import uuid

import pytest

from sourcing_mcp.core import cases, db, merchant_qualification as mq, network, outreach, security
from tests_pg.conftest import BASE, add_supplier, new_session, draft_for, confirm, count

FIELDS = ["product_description", "quantity", "unit", "destination"]
ENDPOINT = "https://merchant.example.test/procurement"


@pytest.fixture
def enrolled(harness, monkeypatch):
    client, _, _ = harness
    headers = new_session(client)
    supplier = add_supplier("burel-factory", "Fixture Merchant")
    draft = draft_for(client, headers)
    response = confirm(client, headers, draft)
    assert response.status_code == 201
    case_id = response.json()["case"]["id"]
    with db.connect() as conn, conn.cursor() as cur:
        project = cur.execute("SELECT * FROM project WHERE id=%s", (case_id,)).fetchone()
        buyer = project["buyer_org_id"]
        contact = cur.execute("""INSERT INTO buyer_contact(buyer_org_id,name,email,verified_at)
                                  VALUES (%s,'Fixture buyer','buyer@example.test',now()) RETURNING id""",
                              (buyer,)).fetchone()["id"]
        manager = cur.execute("""INSERT INTO party(party_type,legal_name) VALUES ('company','Fixture manager')
                                  RETURNING id""").fetchone()["id"]
        cur.execute("INSERT INTO party_role(party_id,role) VALUES (%s,'platform_operator')", (manager,))
        cur.execute("UPDATE site SET network_manager_party_id=%s WHERE id=%s", (manager,project["site_id"]))
        partner = network.link_supplier_party(cur, supplier)
        relationship = network.add_network_relationship(cur, str(manager), partner, "authorized",
                                                        agreement_reference="fixture-agreement")
        expiry = cases.now() + timedelta(hours=1)
        grant = network.create_authorization(cur, relationship, partner, str(manager),
                    ["contact_supplier", "share_buyer_requirements"],
                    data_sharing={"buyer_identity":"masked","allowed_fields":FIELDS},
                    valid_until=expiry, activate=True)
        permission = cur.execute("""INSERT INTO party_contact_permission
                      (party_id,channel,destination_hash,purpose,verified_at,valid_until)
                      VALUES (%s,'api',%s,'business_inquiry',now(),%s) RETURNING id""",
                      (partner,security.token_hash(ENDPOINT),expiry)).fetchone()["id"]
        mandate = network.activate_mandate(cur, str(buyer), ["search_network","share_requirements"],
                    authorized_by=str(contact), project_id=case_id, supplier_limit=1,
                    policy={"allowed_supplier_ids":[supplier],"allowed_fields":FIELDS}, valid_until=expiry)
    registry = {"agent-fixture":{"agent_id":"agent-fixture","merchant_name":"Fixture Merchant",
                "supplier_id":supplier,"endpoint":ENDPOINT,"token":"x"*32}}
    monkeypatch.setenv("BUYERMCP_MERCHANT_QUALIFICATION_ENABLED","1")
    monkeypatch.setattr(mq,"load_agents",lambda: registry)
    calls = []
    def rpc(agent, operation, request_id, payload):
        calls.append((operation,request_id,payload))
        # The claim is committed before transport; observe it from another connection.
        with db.connect() as conn:
            row = conn.execute("SELECT state FROM merchant_qualification WHERE id=%s",
                               (request_id,)).fetchone()
            assert row["state"] == "sending"
        return {"protocol":mq.PROTOCOL,"agent_id":agent["agent_id"],"request_id":request_id,
                "status":"match","evidence":["Fixture capability evidence"],"questions":[]}
    monkeypatch.setattr(mq,"https_rpc",rpc)
    return client,headers,case_id,supplier,mandate,grant,permission,registry,calls


def preview(enrolled):
    client, headers, case_id, supplier, mandate, *_ = enrolled
    return client.post(f"{BASE}/cases/{case_id}/merchant-qualifications/preview", headers=headers,
                       json={"supplier_id":supplier,"mandate_id":mandate})


def send(enrolled, prepared, headers=None, digest=None):
    client, original, case_id, *_ = enrolled
    return client.post(f"{BASE}/cases/{case_id}/merchant-qualifications/{prepared['qualification_id']}/confirm",
                       headers=headers or original,
                       json={"confirmation_hash":digest or prepared["confirmation_hash"]})


def test_preview_and_exact_confirmation_replay(enrolled):
    client, headers, case_id, *_rest, calls = enrolled
    response = preview(enrolled)
    assert response.status_code == 200, response.text
    prepared = response.json()
    assert calls == [] and prepared["status"] == "prepared"
    assert set(prepared["payload"]) == {"product_description","requirements"}
    assert set(prepared["payload"]["requirements"]) == {"quantity","unit","destination"}
    assert preview(enrolled).json()["qualification_id"] == prepared["qualification_id"]
    assert send(enrolled,prepared,digest="0"*64).status_code == 409
    assert send(enrolled,prepared,headers=new_session(client)).status_code == 404
    first = send(enrolled,prepared)
    assert first.status_code == 200 and first.json()["status"] == "match", first.text
    assert send(enrolled,prepared).json() == first.json()
    assert len(calls) == 1 and calls[0][0] == "qualify"
    assert count("project") == 1 and count("rfq") == 1
    assert count("rfq_dispatch") == 0 and count("quote") == 0


@pytest.mark.parametrize("change", ["mandate","permission","agreement","rfq","endpoint"])
def test_changed_authority_or_version_is_never_sent(enrolled, change):
    client, headers, case_id, supplier, mandate, grant, permission, registry, calls = enrolled
    prepared = preview(enrolled).json()
    with db.connect() as conn:
        if change == "mandate":
            conn.execute("UPDATE agent_mandate SET status='revoked',revoked_at=now() WHERE id=%s",(mandate,))
        elif change == "permission":
            conn.execute("UPDATE party_contact_permission SET status='revoked' WHERE id=%s",(permission,))
        elif change == "agreement":
            conn.execute("UPDATE authorization_agreement SET status='revoked',revoked_at=now() WHERE id=%s",(grant,))
        elif change == "rfq":
            conn.execute("UPDATE rfq SET version=version+1 WHERE project_id=%s",(case_id,))
        else:
            registry["agent-fixture"]["endpoint"]="https://other.example.test/procurement"
    assert send(enrolled,prepared).status_code in (403,409)
    assert calls == []


def test_timeout_not_replayed(enrolled,monkeypatch):
    prepared = preview(enrolled).json()
    calls = []
    def timeout(*args):
        calls.append(args[2])
        raise TimeoutError()
    monkeypatch.setattr(mq,"https_rpc",timeout)
    assert send(enrolled,prepared).json()["status"] == "delivery_unknown"
    assert send(enrolled,prepared).json()["status"] == "delivery_unknown"
    assert calls == [prepared["qualification_id"]]


def test_disabled_and_production_fail_closed(enrolled,monkeypatch):
    monkeypatch.delenv("BUYERMCP_MERCHANT_QUALIFICATION_ENABLED")
    assert preview(enrolled).status_code == 503
    monkeypatch.setenv("BUYERMCP_MERCHANT_QUALIFICATION_ENABLED","1")
    monkeypatch.setenv("APP_ENV","production")
    assert preview(enrolled).status_code == 503
    assert enrolled[-1] == []
    monkeypatch.setenv("RESEND_API_KEY","not-a-real-key")
    assert outreach.default_transport() is None


def test_missing_grant_and_policy_refused(enrolled):
    *_, mandate, grant, permission, registry, calls = enrolled
    with db.connect() as conn:
        conn.execute("UPDATE authorization_agreement SET constraints_json='{\"unsupported\":true}'::jsonb WHERE id=%s",(grant,))
    assert preview(enrolled).status_code == 403
    assert calls == []


def test_protocol_response_requires_identity_and_evidence():
    request_id = str(uuid.uuid4())
    agent = {"agent_id":"fixture"}
    response = {"protocol":mq.PROTOCOL,"agent_id":"fixture","request_id":request_id,
                "status":"match","evidence":[],"questions":[]}
    with pytest.raises(ValueError):
        mq.validate_result(agent,request_id,response)
    response["evidence"] = ["Fixture evidence"]
    assert mq.validate_result(agent,request_id,response)["status"] == "match"
    response["agent_id"] = "other"
    with pytest.raises(ValueError):
        mq.validate_result(agent,request_id,response)


def test_concurrent_confirmation_claims_exactly_once(enrolled):
    _, headers, case_id, *_ = enrolled
    prepared = preview(enrolled).json()
    with db.connect() as conn, conn.cursor() as cur:
        session = cur.execute("SELECT * FROM visitor_session WHERE id=%s",
                              (headers["X-Visitor-Session"],)).fetchone()
    barrier = Barrier(2)

    def claim_once():
        barrier.wait(timeout=5)
        with db.connect() as conn, conn.cursor() as cur:
            return mq.claim(cur, session, case_id, prepared["qualification_id"],
                            prepared["confirmation_hash"])

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: claim_once(), range(2)))
    assert sum(agent is not None for _, agent in results) == 1
    assert {row["status"] for row, _ in results} == {"sending"}
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM event WHERE type='merchant.qualification_confirmed'").fetchone()["n"] == 1


def test_authority_revoked_during_rpc_cannot_qualify(enrolled, monkeypatch):
    prepared = preview(enrolled).json()
    grant = enrolled[5]

    def revoke_before_response(agent, operation, request_id, payload):
        with db.connect() as conn:
            conn.execute("UPDATE authorization_agreement SET status='revoked',revoked_at=clock_timestamp() WHERE id=%s", (grant,))
        return {"protocol": mq.PROTOCOL, "request_id": request_id, "agent_id": agent["agent_id"],
                "status": "match", "evidence": ["Fixture evidence"], "questions": []}

    monkeypatch.setattr(mq, "https_rpc", revoke_before_response)
    response = send(enrolled, prepared)
    assert response.status_code == 200 and response.json()["status"] == "stale", response.text
    assert response.json()["result"] == {"status": "stale"}


@pytest.mark.parametrize("change", ["mandate_expiry", "grant_scope", "permission_expiry", "contact", "relationship"])
def test_changed_authority_metadata_invalidates_confirmation(enrolled, change):
    prepared = preview(enrolled).json()
    _, _, _, _, mandate, grant, permission, _, calls = enrolled
    with db.connect() as conn:
        if change == "mandate_expiry":
            conn.execute("UPDATE agent_mandate SET valid_until=valid_until+interval '1 hour' WHERE id=%s", (mandate,))
        elif change == "grant_scope":
            conn.execute("UPDATE authorization_agreement SET scopes=array_append(scopes,'request_quote') WHERE id=%s", (grant,))
        elif change == "permission_expiry":
            conn.execute("UPDATE party_contact_permission SET valid_until=valid_until+interval '1 hour' WHERE id=%s", (permission,))
        elif change == "contact":
            conn.execute("UPDATE buyer_contact SET verified_at=NULL WHERE id=(SELECT authorized_by FROM agent_mandate WHERE id=%s)", (mandate,))
        else:
            conn.execute("UPDATE network_relationship SET status='paused' WHERE id=(SELECT relationship_id FROM authorization_agreement WHERE id=%s)", (grant,))
    assert send(enrolled, prepared).status_code in (403, 409)
    assert not calls


def test_explicit_production_connector_still_requires_real_supplier(enrolled, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("BUYERMCP_MERCHANT_ENABLED", "1")
    assert preview(enrolled).status_code == 403  # fixture suppliers never production candidates
    with db.connect() as conn:
        conn.execute("UPDATE supplier SET is_fixture=false WHERE id=%s", (enrolled[3],))
    assert preview(enrolled).status_code == 200
    assert enrolled[-1] == []  # even a production preview has no egress


@pytest.mark.parametrize("evidence", ["bad\0text", "bad\ud800text"])
def test_unstorable_merchant_text_is_unknown_delivery(enrolled, monkeypatch, evidence):
    prepared = preview(enrolled).json()

    def invalid_result(agent, operation, request_id, payload):
        return {"protocol": mq.PROTOCOL, "request_id": request_id, "agent_id": agent["agent_id"],
                "status": "match", "evidence": [evidence]}

    monkeypatch.setattr(mq, "https_rpc", invalid_result)
    result = send(enrolled, prepared)
    assert result.status_code == 200 and result.json()["status"] == "delivery_unknown"


@pytest.mark.parametrize("change", ["manager_role", "other_network", "supplier", "grant_direction", "agent", "session", "site"])
def test_exact_actor_network_and_partner_affinity_is_required(enrolled, change):
    _, headers, case_id, supplier, _, grant, _, _, calls = enrolled
    prepared = preview(enrolled).json()
    with db.connect() as conn:
        if change == "manager_role":
            conn.execute("""UPDATE party_role SET status='revoked' WHERE role='platform_operator'
                            AND party_id=(SELECT s.network_manager_party_id FROM site s JOIN project p ON p.site_id=s.id WHERE p.id=%s)""", (case_id,))
        elif change == "other_network":
            manager = conn.execute("INSERT INTO party(party_type,legal_name) VALUES ('company','Different fixture network') RETURNING id").fetchone()["id"]
            conn.execute("INSERT INTO party_role(party_id,role) VALUES (%s,'platform_operator')", (manager,))
            conn.execute("UPDATE site SET network_manager_party_id=%s WHERE id=(SELECT site_id FROM project WHERE id=%s)", (manager, case_id))
        elif change == "supplier":
            conn.execute("UPDATE supplier SET status='paused' WHERE id=%s", (supplier,))
        elif change == "grant_direction":
            conn.execute("""UPDATE authorization_agreement SET granted_by_party_id=grantee_party_id,
                            grantee_party_id=granted_by_party_id WHERE id=%s""", (grant,))
        elif change == "agent":
            conn.execute("UPDATE agent SET status='suspended' WHERE id=(SELECT agent_id FROM visitor_session WHERE id=%s)",
                         (headers["X-Visitor-Session"],))
        elif change == "session":
            conn.execute("UPDATE visitor_session SET expires_at=clock_timestamp()-interval '1 second' WHERE id=%s", (headers["X-Visitor-Session"],))
        else:
            conn.execute("UPDATE site SET status='paused' WHERE id=(SELECT site_id FROM project WHERE id=%s)", (case_id,))
    assert send(enrolled, prepared).status_code in (401, 403, 404)
    assert not calls


def test_expired_unattempted_preview_renews_nonce_and_rejects_old_confirmation(enrolled, monkeypatch):
    prepared = preview(enrolled).json()
    with db.connect() as conn:
        original = conn.execute("SELECT binding_hash,confirmation_nonce FROM merchant_qualification WHERE id=%s",
                                (prepared["qualification_id"],)).fetchone()
    later = cases.now() + mq.PREVIEW_TTL + timedelta(seconds=1)
    monkeypatch.setattr(cases, "now", lambda: later)
    assert send(enrolled, prepared).status_code == 409
    renewed_response = preview(enrolled)
    assert renewed_response.status_code == 200, renewed_response.text
    renewed = renewed_response.json()
    assert renewed["qualification_id"] == prepared["qualification_id"]
    assert renewed["payload"] == prepared["payload"]
    assert renewed["confirmation_hash"] != prepared["confirmation_hash"]
    assert enrolled[-1] == []
    assert send(enrolled, prepared).json()["error"]["code"] == "CONFIRMATION_CHANGED"
    with db.connect() as conn:
        current = conn.execute("SELECT binding_hash,confirmation_nonce FROM merchant_qualification WHERE id=%s",
                               (prepared["qualification_id"],)).fetchone()
        assert current["binding_hash"] == original["binding_hash"]
        assert current["confirmation_nonce"] != original["confirmation_nonce"]
    result = send(enrolled, renewed)
    assert result.status_code == 200 and result.json()["status"] == "match", result.text
    assert send(enrolled, renewed).json() == result.json()
    assert len(enrolled[-1]) == 1 and count("merchant_qualification") == 1 and count("agent_mandate") == 1


def test_attempted_unknown_qualification_cannot_renew_or_resend(enrolled, monkeypatch):
    prepared = preview(enrolled).json()
    calls = []

    def timeout(*args):
        calls.append(args[2])
        raise TimeoutError()

    monkeypatch.setattr(mq, "https_rpc", timeout)
    assert send(enrolled, prepared).json()["status"] == "delivery_unknown"
    later = cases.now() + mq.PREVIEW_TTL + timedelta(seconds=1)
    monkeypatch.setattr(cases, "now", lambda: later)
    inspected = preview(enrolled).json()
    assert inspected["status"] == "delivery_unknown"
    assert inspected["confirmation_hash"] == prepared["confirmation_hash"]
    assert inspected["expires_at"] == prepared["expires_at"]
    assert send(enrolled, prepared).json()["status"] == "delivery_unknown"
    assert calls == [prepared["qualification_id"]]
