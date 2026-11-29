"""
Agent API tests. Run this file on its own so it owns the temporary database:

    DATABASE_PATH is set below before any sourcing_mvp module is imported.
    python -m pytest sourcing_mvp/test_agent_api.py -q
"""
import os
import tempfile
import uuid

os.environ["DATABASE_PATH"] = os.path.join(tempfile.mkdtemp(), "agent-test.db")
os.environ["BUYERSITE_SOURCING_TOKEN"] = "service-token-for-tests-only"
os.environ["BUYERMCP_ADMIN_TOKEN"] = "a" * 40
os.environ["ALLOW_SYNTHETIC_SUPPLIERS"] = "1"
for key in ("BUYERMCP_MODEL_BASE_URL", "BUYERMCP_MODEL_API_KEY", "BUYERMCP_MODEL_NAME"):
    os.environ.pop(key, None)

import pytest
from fastapi.testclient import TestClient

from sourcing_mvp import agent_store
from sourcing_mvp.agent_api import app
from sourcing_mvp.database import db
from sourcing_mvp.quote_api import app as quote_app

SLUG = "material-notes"
BASE = f"/v1/public-sites/{SLUG}"
SERVICE = {"Authorization": "Bearer " + os.environ["BUYERSITE_SOURCING_TOKEN"], "X-Buyersite-Site": SLUG}
WOOL = {
    "page_path": "/materials/silver-wool-fabric", "title": "Silver wool fabric", "product_name": "Silver wool fabric",
    "unconfirmed": [{"id": "samples", "label": "Sample and quality approval"}, {"id": "minimum-price", "label": "Minimum order and price"}],
    "evidence": [{"id": "e1", "claim": "Composition", "value": "100% wool", "status": "published"}],
}
TEAK = {"page_path": "/materials/teak-boards", "title": "Teak boards", "product_name": "Teak boards", "unconfirmed": [], "evidence": []}
client = TestClient(app)
quote_client = TestClient(quote_app)


def _supplier(supplier_id, name):
    db.create_supplier({
        "id": supplier_id, "name": name, "contact": {"email": f"{supplier_id}@synthetic.test"},
        "categories": ["textiles", "fabrics"], "capabilities": {"moq_range": "100-1000 m"},
        "verification": {"email_verified": True, "past_orders": 2}, "response_rate": 0.8, "active": True, "is_test_data": True,
    })


@pytest.fixture(scope="module", autouse=True)
def suppliers():
    _supplier("syn_wool_a", "Synthetic Mill A")
    _supplier("syn_wool_b", "Synthetic Mill B")


def new_session():
    response = client.post(BASE + "/sessions", json={"page_url": "https://example.test/materials/silver-wool-fabric"}, headers=SERVICE)
    assert response.status_code == 201
    return {**SERVICE, "X-Visitor-Session": response.json()["session_id"]}


def say(headers, message, context=WOOL):
    response = client.post(BASE + "/chat", headers=headers, json={"message": message, "page_url": "https://example.test" + context["page_path"], "product_context": context})
    assert response.status_code == 200, response.text
    return response.json()


def draft_for(headers, context=WOOL):
    reply = say(headers, "200 m for a hotel in Shanghai, can we get a sample first?", context)
    return reply["draft"]


def confirm(headers, draft, key=None):
    return client.post(f"{BASE}/drafts/{draft['id']}/confirm", headers={**headers, "Idempotency-Key": key or str(uuid.uuid4())}, json={"revision": draft["revision"]})


def case_count():
    with db.get_connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM sourcing_case").fetchone()[0]


def test_requires_service_token_and_matching_site():
    assert client.post(BASE + "/sessions", json={"page_url": "https://x.test/"}).status_code == 401
    assert client.post(BASE + "/sessions", json={"page_url": "https://x.test/"}, headers={**SERVICE, "X-Buyersite-Site": "other"}).status_code == 403


def test_draft_extracts_fields_and_creates_no_case():
    before = case_count()
    draft = draft_for(new_session())
    assert draft["fields"] == {"quantity": 200, "unit": "m", "application": "hotel", "destination": "Shanghai", "sample_request": True}
    assert draft["status"] == "open" and draft["revision"] == 1
    assert any(q["id"] == "samples" for q in draft["open_questions"])
    assert case_count() == before


def test_missing_quantity_asks_one_blocking_question():
    headers = new_session()
    reply = say(headers, "I want this for a hotel in Shanghai")
    assert "draft" not in reply and reply["clarify"] == {"field": "quantity"}
    follow_up = say(headers, "About 150 metres")
    assert follow_up["draft"]["fields"]["quantity"] == 150 and follow_up["draft"]["fields"]["destination"] == "Shanghai"


def test_chinese_request_is_understood():
    reply = say(new_session(), "要 200 米做酒店软装，送上海，先确认能不能寄样")
    assert reply["draft"]["fields"] == {"quantity": 200, "unit": "m", "application": "酒店软装", "destination": "上海", "sample_request": True}


def test_fact_question_does_not_start_a_draft():
    reply = say(new_session(), "What is the composition?")
    assert "draft" not in reply and "100% wool" in reply["answer"]


def test_confirm_twice_creates_one_case():
    headers = new_session()
    draft = draft_for(headers)
    before = case_count()
    first = confirm(headers, draft)
    assert first.status_code == 201, first.text
    again = confirm(headers, draft, key=str(uuid.uuid4()))
    assert again.status_code == 200 and again.json()["replay"] is True
    assert again.json()["case"]["id"] == first.json()["case"]["id"]
    assert case_count() == before + 1
    case = first.json()["case"]
    assert case["status"] == "quote_requested" and len(case["requests"]) == 2 and case["quotes"] == []
    assert "link" not in str(case) and "token" not in str(case)


def test_confirm_requires_idempotency_key():
    headers = new_session()
    draft = draft_for(headers)
    response = client.post(f"{BASE}/drafts/{draft['id']}/confirm", headers=headers, json={"revision": draft["revision"]})
    assert response.status_code == 400


def test_edit_bumps_revision_and_stale_confirm_is_refused():
    headers = new_session()
    draft = draft_for(headers)
    edited = client.patch(f"{BASE}/drafts/{draft['id']}", headers=headers, json={"revision": 1, "fields": {"quantity": 250, "destination": "Hangzhou"}})
    assert edited.status_code == 200 and edited.json()["draft"]["revision"] == 2
    assert edited.json()["draft"]["fields"]["quantity"] == 250 and edited.json()["draft"]["fields"]["unit"] == "m"
    assert confirm(headers, draft).status_code == 409
    assert client.patch(f"{BASE}/drafts/{draft['id']}", headers=headers, json={"revision": 2, "fields": {"destination": ""}}).status_code == 422
    assert confirm(headers, edited.json()["draft"]).status_code == 201


def test_replaced_and_expired_drafts_are_refused():
    headers = new_session()
    old = draft_for(headers)
    newer = say(headers, "Actually 300 m to Beijing")["draft"]
    assert newer["id"] != old["id"]
    refused = confirm(headers, old)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "DRAFT_SUPERSEDED"
    with db.get_connection() as conn:
        conn.execute("UPDATE case_draft SET expires_at = ? WHERE id = ?", ("2000-01-01T00:00:00Z", newer["id"]))
        conn.commit()
    expired = confirm(headers, newer)
    assert expired.status_code == 410 and expired.json()["error"]["code"] == "DRAFT_EXPIRED"


def test_another_session_cannot_read_or_confirm():
    owner, stranger = new_session(), new_session()
    draft = draft_for(owner)
    case = confirm(owner, draft).json()["case"]
    assert client.get(f"{BASE}/cases/{case['id']}", headers=stranger).status_code == 404
    assert confirm(stranger, draft).status_code == 404
    assert client.get(f"{BASE}/cases/{case['id']}", headers=owner).status_code == 200
    assert client.get(BASE + "/state", headers=stranger).json()["cases"] == {}


def test_unknown_supplier_category_creates_case_with_no_match():
    headers = new_session()
    draft = say(headers, "200 m for a lodge in Chengdu", TEAK)["draft"]
    case = confirm(headers, draft).json()["case"]
    assert case["status"] == "no_match" and case["requests"] == []


def test_quote_submitted_through_existing_api_appears_in_original_case():
    headers = new_session()
    draft = draft_for(headers)
    case = confirm(headers, draft).json()["case"]
    links = client.get(f"{BASE}/admin/cases/{case['id']}/quote-links", headers={"Authorization": "Bearer " + "a" * 40}).json()["links"]
    assert len(links) == 2
    token = links[0]["link"].rsplit("/q/", 1)[1]
    submitted = quote_client.post("/api/quote/submit", json={
        "token": token, "unit_price": "18.50", "currency": "USD", "moq": 100, "lead_time_days": 25,
        "trade_term": "FOB", "quote_valid_until": "2099-01-01T00:00:00Z"})
    assert submitted.status_code == 201, submitted.text
    refreshed = client.get(f"{BASE}/cases/{case['id']}", headers=headers).json()["case"]
    assert refreshed["status"] == "quote_received" and len(refreshed["quotes"]) == 1
    quote = refreshed["quotes"][0]
    assert (quote["currency"], quote["unit_price"], quote["moq"], quote["lead_time_days"], quote["trade_term"]) == ("USD", "18.50", 100, 25, "FOB")
    assert quote["is_expired"] is False and quote["valid_until"].startswith("2099")
    assert client.get(f"{BASE}/admin/cases/{case['id']}/quote-links", headers=headers).status_code == 401


def test_state_restores_transcript_drafts_and_cases():
    headers = new_session()
    draft = draft_for(headers)
    confirm(headers, draft)
    state = client.get(BASE + "/state", headers=headers).json()
    assert [m["kind"] for m in state["messages"]] == ["text", "draft", "case"]
    assert state["drafts"][draft["id"]]["status"] == "confirmed"
    assert state["cases"][state["drafts"][draft["id"]]["case_id"]]["status"] == "quote_requested"


def test_expired_session_is_refused():
    headers = new_session()
    with db.get_connection() as conn:
        conn.execute("UPDATE visitor_session SET expires_at = ? WHERE id = ?", ("2000-01-01T00:00:00Z", headers["X-Visitor-Session"]))
        conn.commit()
    assert client.get(BASE + "/state", headers=headers).status_code == 401
