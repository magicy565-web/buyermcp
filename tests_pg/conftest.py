"""
Real PostgreSQL for every test: an embedded server (pgserver) unless TEST_DATABASE_URL points
at one (for example a Neon branch in CI). Tables are truncated between tests.
"""
import os
import tempfile
import uuid
from contextlib import nullcontext

import pytest
from fastapi.testclient import TestClient

from sourcing_mcp.core import db, security
from sourcing_mcp.core.outreach import MemoryTransport
from sourcing_mcp.web.app import create_app

SLUG = "material-notes"
TOKEN = "service-token-for-tests-only-0123"
WEBHOOK_SECRET = "webhook-secret-for-tests-0123456789"
OPS_EMAIL, OPS_PASSWORD = "desk@example.test", "correct horse battery staple"
TABLES = ("merchant_qualification, agent_mandate_event, agent_mandate, party_contact_permission, authorization_agreement, network_relationship, party_role, party, "
          "site_notification, inbound_email, outbox_email, ops_session, ops_user, agent_message, quote_line, quote, message, rfq_dispatch, "
          "rfq_approval, rfq_item, case_draft, rfq, project, visitor_session, idempotency_key, agent, buyer_contact, buyer_org, "
          "supplier_verification, evidence, supplier_contact, supplier, site, event, fx_snapshot")


@pytest.fixture(scope="session", autouse=True)
def database():
    url = os.environ.get("TEST_DATABASE_URL")
    from .pg_runtime import temporary_postgres
    with nullcontext(url) if url else temporary_postgres() as test_url:
        os.environ["DATABASE_URL"] = test_url
        db.migrate(test_url)
        yield test_url


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setenv("ALLOW_FIXTURE_SUPPLIERS", "1")
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://core.example.test")
    monkeypatch.setenv("INBOUND_EMAIL_DOMAIN", "replies.example.test")
    monkeypatch.setenv("CRON_SECRET", "cron-secret-for-tests-0123")
    for key in ("BUYERMCP_MODEL_BASE_URL", "BUYERMCP_MODEL_API_KEY", "BUYERMCP_MODEL_NAME", "BUYERMCP_MODEL_PROXY",
                "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL",
                "AI_GATEWAY_API_KEY", "VERCEL_OIDC_TOKEN", "RESEND_API_KEY",
                "BUYERMCP_MERCHANT_QUALIFICATION_ENABLED", "BUYERMCP_MERCHANT_ENABLED", "BUYER_MERCHANT_AGENTS_JSON"):
        monkeypatch.delenv(key, raising=False)
    with db.connect() as conn:
        conn.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
        conn.execute("INSERT INTO site (slug, name, service_token_hash, webhook_url, webhook_secret) VALUES (%s, %s, %s, %s, %s)",
                     (SLUG, "Material Notes", security.token_hash(TOKEN), "https://site.example.test/api/buyer/agent/webhook", WEBHOOK_SECRET))
        conn.execute("INSERT INTO ops_user (email, name, password_hash) VALUES (%s, 'Desk', %s)", (OPS_EMAIL, security.hash_password(OPS_PASSWORD)))
    yield


class Pushes:
    def __init__(self):
        self.calls = []

    def __call__(self, url, body, signature):
        self.calls.append((url, body, signature))
        return 204


@pytest.fixture
def harness():
    transport, pushes = MemoryTransport(), Pushes()
    client = TestClient(create_app(transport=transport, post=pushes))
    return client, transport, pushes


SERVICE = {"Authorization": "Bearer " + TOKEN, "X-Buyersite-Site": SLUG}
BASE = f"/v1/public-sites/{SLUG}"
WOOL = {
    "page_path": "/materials/silver-wool-fabric", "title": "Silver wool fabric", "product_name": "Silver wool fabric",
    "supplier_id": "burel-factory",
    "unconfirmed": [{"id": "samples", "label": "Sample and quality approval"}, {"id": "minimum-price", "label": "Minimum order and price"}],
    "evidence": [{"id": "e1", "claim": "Composition", "value": "100% wool", "status": "published"}],
}
TEAK = {"page_path": "/materials/teak-boards", "title": "Reclaimed teak boards", "product_name": "Reclaimed teak boards", "unconfirmed": [], "evidence": []}


def add_supplier(public_id, name, categories=("textiles",), email=True, fixture=True, moq="100", unit="m"):
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO supplier (public_id, legal_name_zh, name_en, categories, moq_min, moq_unit, is_fixture)
                       VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""", (public_id, name, name, list(categories), moq, unit, fixture))
        supplier_id = cur.fetchone()["id"]
        if email:
            cur.execute("INSERT INTO supplier_contact (supplier_id, name, email) VALUES (%s, %s, %s)", (supplier_id, "Sales", f"{public_id}@supplier.example.test"))
    return str(supplier_id)


def new_session(client):
    response = client.post(BASE + "/sessions", json={"page_url": "https://site.example.test/materials/silver-wool-fabric"}, headers=SERVICE)
    assert response.status_code == 201, response.text
    return {**SERVICE, "X-Visitor-Session": response.json()["session_id"]}


def say(client, headers, message, context=WOOL):
    response = client.post(BASE + "/chat", headers=headers, json={"message": message, "page_url": "https://site.example.test" + context["page_path"], "product_context": context})
    assert response.status_code == 200, response.text
    return response.json()


def draft_for(client, headers, context=WOOL):
    return say(client, headers, "200 m for a hotel in Shanghai, can we get a sample first?", context)["draft"]


def confirm(client, headers, draft, key=None):
    return client.post(f"{BASE}/drafts/{draft['id']}/confirm", headers={**headers, "Idempotency-Key": key or str(uuid.uuid4())}, json={"revision": draft["revision"]})


def count(table):
    with db.connect() as conn:
        return conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


def ops_login(client):
    response = client.post("/ops/login", data={"email": OPS_EMAIL, "password": OPS_PASSWORD}, follow_redirects=False)
    assert response.status_code == 303
    with db.connect() as conn:
        return conn.execute("SELECT csrf FROM ops_session ORDER BY created_at DESC LIMIT 1").fetchone()["csrf"]
