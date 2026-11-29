"""Agent API parity with the contract the Buyersite plugin already speaks, now on Postgres."""
import threading
import uuid

from sourcing_mcp.core import db

from .conftest import BASE, SERVICE, TEAK, add_supplier, confirm, count, draft_for, new_session, say


def test_service_token_and_site_header_are_required(harness):
    client, _, _ = harness
    assert client.post(BASE + "/sessions", json={"page_url": "https://x.test/"}).status_code == 401
    assert client.post(BASE + "/sessions", json={"page_url": "https://x.test/"}, headers={**SERVICE, "Authorization": "Bearer wrong-token-0000000"}).status_code == 401
    assert client.post(BASE + "/sessions", json={"page_url": "https://x.test/"}, headers={**SERVICE, "X-Buyersite-Site": "other"}).status_code == 403


def test_draft_extracts_fields_and_creates_nothing_durable(harness):
    client, _, _ = harness
    draft = draft_for(client, new_session(client))
    assert draft["fields"] == {"quantity": 200, "unit": "m", "application": "hotel", "destination": "Shanghai", "sample_request": True}
    assert draft["status"] == "open" and draft["revision"] == 1
    assert count("project") == 0 and count("rfq") == 0


def test_one_blocking_question_then_draft(harness):
    client, _, _ = harness
    headers = new_session(client)
    reply = say(client, headers, "I want this for a hotel in Shanghai")
    assert reply["clarify"] == {"field": "quantity"} and "draft" not in reply
    assert say(client, headers, "About 150 metres")["draft"]["fields"]["quantity"] == 150


def test_chinese_request(harness):
    client, _, _ = harness
    fields = say(client, new_session(client), "要 200 米做酒店软装，送上海，先确认能不能寄样")["draft"]["fields"]
    assert fields == {"quantity": 200, "unit": "m", "application": "酒店软装", "destination": "上海", "sample_request": True}


def test_fact_question_answers_from_evidence(harness):
    client, _, _ = harness
    reply = say(client, new_session(client), "What is the composition?")
    assert "100% wool" in reply["answer"] and "draft" not in reply


def test_confirm_creates_project_rfq_and_pending_approval_once(harness):
    client, _, _ = harness
    article_supplier = add_supplier("burel-factory", "Burel Factory")
    add_supplier("mill-b", "Mill B")
    headers = new_session(client)
    draft = draft_for(client, headers)
    first = confirm(client, headers, draft)
    assert first.status_code == 201, first.text
    case = first.json()["case"]
    assert case["status"] == "under_review" and case["matched_count"] == 2 and case["requests"] == []
    again = confirm(client, headers, draft)
    assert again.status_code == 200 and again.json()["replay"] is True and again.json()["case"]["id"] == case["id"]
    assert count("project") == 1 and count("rfq") == 1 and count("rfq_approval") == 1
    with db.connect() as conn:
        approval = conn.execute("SELECT supplier_ids, match_details FROM rfq_approval").fetchone()
        rfq = conn.execute("SELECT status, category FROM rfq").fetchone()
    assert str(approval["supplier_ids"][0]) == article_supplier
    assert approval["match_details"][0]["reasons"][0] == "The supplier named in the article you read"
    assert rfq == {"status": "pending_approval", "category": "textiles"}


def test_concurrent_confirms_create_one_project(harness):
    client, _, _ = harness
    add_supplier("burel-factory", "Burel Factory")
    headers = new_session(client)
    draft = draft_for(client, headers)
    key = str(uuid.uuid4())
    results = []
    threads = [threading.Thread(target=lambda: results.append(confirm(client, headers, draft, key).status_code)) for _ in range(4)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert sorted(results) == [200, 200, 200, 201]
    assert count("project") == 1


def test_stale_superseded_and_expired_drafts_are_refused(harness):
    client, _, _ = harness
    headers = new_session(client)
    draft = draft_for(client, headers)
    edited = client.patch(f"{BASE}/drafts/{draft['id']}", headers=headers, json={"revision": 1, "fields": {"quantity": 250, "destination": "Hangzhou", "application": ""}})
    assert edited.status_code == 200 and edited.json()["draft"]["revision"] == 2
    assert "application" not in edited.json()["draft"]["fields"]
    assert confirm(client, headers, draft).json()["error"]["code"] == "DRAFT_CHANGED"
    newer = say(client, headers, "Actually 300 m, deliver to Beijing")["draft"]
    assert newer["id"] != draft["id"]
    assert confirm(client, headers, edited.json()["draft"]).json()["error"]["code"] == "DRAFT_SUPERSEDED"
    with db.connect() as conn:
        conn.execute("UPDATE case_draft SET expires_at = now() - interval '1 minute' WHERE id = %s", (newer["id"],))
    response = confirm(client, headers, newer)
    assert response.status_code == 410 and response.json()["error"]["code"] == "DRAFT_EXPIRED"
    assert count("project") == 0


def test_sessions_are_isolated(harness):
    client, _, _ = harness
    owner, stranger = new_session(client), new_session(client)
    draft = draft_for(client, owner)
    case = confirm(client, owner, draft).json()["case"]
    assert client.get(f"{BASE}/cases/{case['id']}", headers=stranger).status_code == 404
    assert confirm(client, stranger, draft).status_code == 404
    assert client.get(BASE + "/state", headers=stranger).json()["cases"] == {}
    state = client.get(BASE + "/state", headers=owner).json()
    assert [m["kind"] for m in state["messages"]] == ["text", "draft", "case"]
    assert state["cases"][case["id"]]["status"] == "no_match"


def test_unknown_category_is_an_honest_no_match(harness):
    client, _, _ = harness
    add_supplier("mill-b", "Mill B")
    headers = new_session(client)
    case = confirm(client, headers, say(client, headers, "200 m for a lodge, deliver to Chengdu", TEAK)["draft"]).json()["case"]
    assert case["status"] == "no_match" and case["matched_count"] == 0


def test_fixture_suppliers_never_match_in_production(harness, monkeypatch):
    client, _, _ = harness
    add_supplier("burel-factory", "Burel Factory", fixture=True)
    monkeypatch.setenv("APP_ENV", "production")
    headers = new_session(client)
    assert confirm(client, headers, draft_for(client, headers)).json()["case"]["matched_count"] == 0


def test_expired_session(harness):
    client, _, _ = harness
    headers = new_session(client)
    with db.connect() as conn:
        conn.execute("UPDATE visitor_session SET expires_at = now() - interval '1 minute'")
    assert client.get(BASE + "/state", headers=headers).json()["error"]["code"] == "SESSION_EXPIRED"
