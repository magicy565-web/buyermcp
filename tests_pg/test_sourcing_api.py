"""Authenticated Site extensions reuse the same core and strict tool inputs."""
from sourcing_mcp.buyer_agent import BuyerAgent, Caller
from sourcing_mcp.buyer_agent.tools import invoke_tool
from sourcing_mcp.core import db

from .conftest import BASE, SLUG, TOKEN, confirm, draft_for, new_session, ops_login
from .test_merchant_qualification import enrolled, preview, send


def test_site_and_mcp_facade_read_same_qualification(enrolled):
    client, headers, case_id, *_rest, calls = enrolled
    prepared = preview(enrolled).json()
    service = BuyerAgent(Caller(SLUG, TOKEN, headers["X-Visitor-Session"], SLUG))
    replay = invoke_tool(service, "preview_merchant_qualification", {
        "case_id": case_id, "supplier_id": enrolled[3], "mandate_id": enrolled[4]})
    assert replay["qualification_id"] == prepared["qualification_id"]
    result = invoke_tool(service, "confirm_merchant_qualification", {
        "case_id": case_id, "qualification_id": prepared["qualification_id"],
        "confirmation_hash": prepared["confirmation_hash"]})
    assert result["status"] == "match" and len(calls) == 1
    response = client.get(f"{BASE}/cases/{case_id}/merchant-qualifications/{prepared['qualification_id']}", headers=headers)
    assert response.status_code == 200 and response.json() == result
    assert send(enrolled, prepared).json() == result and len(calls) == 1


def test_strict_site_arguments_and_agent_revocation(enrolled):
    client, headers, case_id, supplier, mandate, *_rest, calls = enrolled
    path = f"{BASE}/cases/{case_id}/merchant-qualifications/preview"
    supplied = {"supplier_id": supplier, "mandate_id": mandate}
    assert client.post(path, headers=headers, json={**supplied, "endpoint": "https://injected.test/"}).status_code == 422
    assert client.post(path, headers=headers, json={**supplied, "mandate_id": True}).status_code == 422
    assert client.post(path, headers={**headers, "X-Buyersite-Site": "wrong"}, json=supplied).status_code == 403
    with db.connect() as conn:
        conn.execute("UPDATE agent SET status='revoked' WHERE id=(SELECT agent_id FROM visitor_session WHERE id=%s)",
                     (headers["X-Visitor-Session"],))
    response = client.post(path, headers=headers, json=supplied)
    assert response.status_code == 403 and response.json()["error"]["code"] == "AGENT_INACTIVE"
    assert client.get(BASE + "/state", headers=headers).status_code == 403
    assert client.get(f"{BASE}/cases/{case_id}", headers=headers).status_code == 403
    assert not calls


def test_case_update_is_owned_and_version_checked(harness):
    client, _, _ = harness
    headers = new_session(client)
    draft = draft_for(client, headers)
    assert client.patch(f"{BASE}/drafts/{draft['id']}", headers=headers,
                        json={"revision": 1, "fields": {"quantity": True}}).status_code == 422
    assert confirm(client, headers, {**draft, "revision": True}).status_code == 422
    case = confirm(client, headers, draft).json()["case"]
    path = f"{BASE}/cases/{case['id']}"
    change = {"expected_version": 1, "fields": {"quantity": 350, "destination": "Beijing"}}
    assert client.patch(path, headers=new_session(client), json=change).status_code == 404
    assert client.patch(path, headers=headers, json={**change, "expected_version": True}).status_code == 422
    response = client.patch(path, headers=headers, json=change)
    assert response.status_code == 200, response.text
    updated = response.json()["case"]
    assert updated["version"] == 2 and updated["fields"]["quantity"] == 350
    assert client.get(path, headers=headers).json()["case"] == updated
    assert client.patch(path, headers=headers, json=change).status_code == 409
    cleared = client.patch(path, headers=headers, json={"expected_version": 2, "fields": {"application": ""}})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["case"]["version"] == 3 and "application" not in cleared.json()["case"]["fields"]


def test_full_site_merchant_quote_flow(enrolled, monkeypatch, tmp_path):
    from sourcing_mcp.core import merchant_sourcing
    from .merchant_fixture import authorize_quote_fixture, create_fixture_rpc

    client, headers, case_id, supplier, mandate, *_rest = enrolled
    authorize_quote_fixture(enrolled)
    rpc, calls = create_fixture_rpc(tmp_path / "merchant.sqlite")
    monkeypatch.setattr(merchant_sourcing, "load_agents", lambda: enrolled[-2])
    monkeypatch.setattr(merchant_sourcing, "https_rpc", rpc)
    base = f"{BASE}/cases/{case_id}"
    discovered = client.get(base + "/merchant-agents", params={"mandate_id": mandate}, headers=headers)
    assert discovered.status_code == 200, discovered.text
    assert not calls
    prepared = preview(enrolled).json()
    assert send(enrolled, prepared).json()["status"] == "match"
    assert client.post(base + "/merchant-quotes/preview", headers=headers,
                       json={"qualification_id": prepared["qualification_id"]}).status_code in (403, 409)
    csrf = ops_login(client)
    approved = client.post(f"/ops/cases/{case_id}/approve", data={"csrf": csrf, "supplier_ids": [supplier]}, follow_redirects=False)
    assert approved.status_code == 303, approved.text
    assert calls == []
    response = client.post(base + "/merchant-quotes/preview", headers=headers,
                           json={"qualification_id": prepared["qualification_id"]})
    assert response.status_code == 200, response.text
    quote_preview = response.json()
    dispatch = quote_preview["dispatch_id"]
    dispatch_path = base + "/merchant-quotes/" + dispatch
    assert client.post(dispatch_path + "/confirm", headers=headers, json={"confirmation_hash": "0" * 64}).status_code == 409
    result = client.post(dispatch_path + "/confirm", headers=headers,
                         json={"confirmation_hash": quote_preview["confirmation_hash"]})
    assert result.status_code == 200 and result.json()["status"] == "pending", result.text
    assert client.post(dispatch_path + "/confirm", headers=headers,
                       json={"confirmation_hash": quote_preview["confirmation_hash"]}).json() == result.json()
    assert [call[0] for call in calls] == ["request_quote"]
    tracked = client.post(dispatch_path + "/track", headers=headers)
    assert tracked.status_code == 200 and tracked.json()["status"] == "quoted", tracked.text
    assert [call[0] for call in calls] == ["request_quote", "get_quote"]
    assert calls[-1][2] == {} and calls[0][1] == calls[1][1] == dispatch
    assert "34.25" not in tracked.text
    assert client.get(base, headers=headers).json()["case"]["quotes"] == []
    assert client.get(dispatch_path, headers=new_session(client)).status_code == 404
    with db.connect() as conn:
        row = conn.execute("SELECT id,tax_included,quoted_by_name FROM quote WHERE dispatch_id=%s", (dispatch,)).fetchone()
        assert row["tax_included"] is None and row["quoted_by_name"] is None
        assert conn.execute("SELECT merchant_attempts FROM rfq_dispatch WHERE id=%s", (dispatch,)).fetchone()["merchant_attempts"] == 1
    released = client.post(f"/ops/quotes/{row['id']}/release", data={"csrf": csrf}, follow_redirects=False)
    assert released.status_code == 303, released.text
    final = client.get(base, headers=headers).json()["case"]
    assert final["status"] == "quote_received" and final["quotes"][0]["unit_price"] == "34.25"
    assert client.get(dispatch_path, headers=headers).json()["quote_review"] == "released"
    assert client.get(BASE + "/state", headers=headers).json()["cases"][case_id] == final


def test_case_amendment_waits_for_reconciliation_and_freezes_prior_rfq(enrolled, monkeypatch, tmp_path):
    from sourcing_mcp.core import merchant_sourcing
    from .merchant_fixture import authorize_quote_fixture, create_fixture_rpc

    client, headers, case_id, supplier, *_ = enrolled
    authorize_quote_fixture(enrolled)
    rpc, calls = create_fixture_rpc(tmp_path / "pending-merchant.sqlite", publish_quote=False)
    monkeypatch.setattr(merchant_sourcing, "load_agents", lambda: enrolled[-2])
    def uncertain(agent, operation, request_id, payload):
        result = rpc(agent, operation, request_id, payload)
        if operation == "request_quote":
            raise TimeoutError("Fixture response lost after durable merchant acceptance")
        return result
    monkeypatch.setattr(merchant_sourcing, "https_rpc", uncertain)
    qualification = preview(enrolled).json()
    assert send(enrolled, qualification).json()["status"] == "match"
    csrf = ops_login(client)
    assert client.post(f"/ops/cases/{case_id}/approve", data={"csrf": csrf, "supplier_ids": [supplier]},
                       follow_redirects=False).status_code == 303
    base = f"{BASE}/cases/{case_id}"
    frozen = client.post(base + "/merchant-quotes/preview", headers=headers,
                         json={"qualification_id": qualification["qualification_id"]}).json()
    dispatch_path = base + "/merchant-quotes/" + frozen["dispatch_id"]
    sent = client.post(dispatch_path + "/confirm", headers=headers,
                       json={"confirmation_hash": frozen["confirmation_hash"]})
    assert sent.status_code == 200 and sent.json()["status"] == "delivery_unknown", sent.text
    change = {"expected_version": 1, "fields": {"quantity": 350, "product_description": "Blue wool fabric with clarified specification"}}
    blocked = client.patch(base, headers=headers, json=change)
    assert blocked.status_code == 409, blocked.text
    reconciled = client.post(dispatch_path + "/track", headers=headers)
    assert reconciled.status_code == 200 and reconciled.json()["status"] == "pending", reconciled.text
    amended = client.patch(base, headers=headers, json=change)
    assert amended.status_code == 200, amended.text
    assert amended.json()["case"]["version"] == 2
    assert amended.json()["case"]["fields"]["quantity"] == 350
    assert amended.json()["case"]["quotes"] == []
    assert [call[0] for call in calls] == ["request_quote", "get_quote"]
    with db.connect() as conn:
        original = conn.execute("SELECT merchant_payload,rfq_version,merchant_state FROM rfq_dispatch WHERE id=%s",
                                (frozen["dispatch_id"],)).fetchone()
        assert original["merchant_payload"] == frozen["payload"] and original["rfq_version"] == 1
        assert original["merchant_state"] == "stale"
        assert conn.execute("SELECT count(*) AS n FROM rfq_revision WHERE rfq_id=(SELECT id FROM rfq WHERE project_id=%s)",
                            (case_id,)).fetchone()["n"] == 2
    assert client.post(dispatch_path + "/confirm", headers=headers,
                       json={"confirmation_hash": frozen["confirmation_hash"]}).json()["status"] == "stale"
    assert len(calls) == 2
