"""The browser adapter uses the canonical PostgreSQL Case and a private cookie.

Every request in this module uses a disposable database; model and merchant
network calls are disabled or replaced with explicit fixtures.
"""
import hashlib
import hmac
import uuid

import pytest
from fastapi.testclient import TestClient

from sourcing_mcp.core import db
from sourcing_mcp.web.app import create_app

from .conftest import BASE, SERVICE, SLUG, TEAK, TOKEN, WOOL, count, ops_login
from .test_merchant_qualification import enrolled

ORIGIN = "https://core.example.test"
PAGE = f"/buyer/{SLUG}"
API = PAGE + "/api"
COOKIE = "buyermcp_buyer_" + hashlib.sha256(SLUG.encode()).hexdigest()[:12]
SECRET = "browser-signing-secret-for-tests-only-0123456789"


@pytest.fixture
def workspace(monkeypatch):
    monkeypatch.setenv("BUYERMCP_SITE_SLUG", SLUG)
    monkeypatch.setenv("BUYERMCP_SITE_TOKEN", TOKEN)
    monkeypatch.setenv("BUYERMCP_BROWSER_SECRET", SECRET)
    with TestClient(create_app(), base_url=ORIGIN) as client:
        yield client


def bootstrap(client):
    response = client.get(API + "/bootstrap")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["site"]["slug"] == SLUG
    assert body["csrf_token"]
    return body, {"Origin": ORIGIN, "X-CSRF-Token": body["csrf_token"]}


def draft(client, headers):
    response = client.post(API + "/chat", headers=headers, json={
        "message": "要 200 米做酒店软装，送上海，先确认能不能寄样",
        "page_url": ORIGIN + PAGE,
        "product_context": WOOL,
    })
    assert response.status_code == 200, response.text
    return response.json()["draft"]


def confirm(client, headers, prepared, key=None):
    return client.post(API + f"/drafts/{prepared['id']}/confirm",
                       headers={**headers, "Idempotency-Key": key or str(uuid.uuid4())},
                       json={"revision": prepared["revision"]})


def test_workspace_shell_and_bootstrap_do_not_expose_service_credentials(workspace, monkeypatch):
    # Configuration is visible, but keys and provider endpoints never enter HTML/JSON.
    secret_marker = "not-a-real-deepseek-secret-workspace-regression"
    monkeypatch.setenv("DEEPSEEK_API_KEY", secret_marker)
    with db.connect() as conn:
        conn.execute("UPDATE site SET name=%s WHERE slug=%s", ('采购 <script>alert("x")</script>', SLUG))
    shell = workspace.get(PAGE)
    assert shell.status_code == 200, shell.text
    assert "<script>alert" not in shell.text
    assert "&lt;script&gt;" in shell.text
    assert "buyer-assets/buyer.js" in shell.text and "buyer-assets/buyer.css" in shell.text
    body, _ = bootstrap(workspace)
    assert body["state"]["cases"] == {} and body["state"]["drafts"] == {}
    assert body["model"]["configured"] is True and body["model"]["provider"] == "deepseek"
    for response in (shell, workspace.get(API + "/bootstrap")):
        assert TOKEN not in response.text and SECRET not in response.text and secret_marker not in response.text
        assert response.headers["cache-control"] == "no-store"
    assert count("visitor_session") == 1


def test_browser_draft_case_edit_idempotency_and_reload_share_core(workspace):
    state, headers = bootstrap(workspace)
    prepared = draft(workspace, headers)
    assert prepared["fields"]["quantity"] == 200 and count("project") == 0
    edited = workspace.patch(API + f"/drafts/{prepared['id']}", headers=headers,
                             json={"revision": prepared["revision"], "fields": {"quantity": 250}})
    assert edited.status_code == 200, edited.text
    latest = edited.json()["draft"]
    assert latest["revision"] == 2 and latest["fields"]["quantity"] == 250
    assert confirm(workspace, headers, prepared).status_code == 409
    key = str(uuid.uuid4())
    created = confirm(workspace, headers, latest, key)
    assert created.status_code == 201, created.text
    case = created.json()["case"]
    replay = confirm(workspace, headers, latest, key)
    assert replay.status_code == 200 and replay.json()["replay"] is True
    assert replay.json()["case"]["id"] == case["id"]
    assert count("project") == count("rfq") == 1
    resumed, resumed_headers = bootstrap(workspace)
    assert resumed["csrf_token"] == state["csrf_token"]
    assert resumed["state"]["cases"][case["id"]]["fields"]["quantity"] == 250
    assert count("visitor_session") == 1
    changed = workspace.patch(API + f"/cases/{case['id']}", headers=resumed_headers,
                              json={"expected_version": 1, "fields": {"quantity": 300, "destination": "杭州"}})
    assert changed.status_code == 200, changed.text
    assert changed.json()["case"]["version"] == 2
    assert changed.json()["case"]["fields"]["destination"] == "杭州"
    assert workspace.patch(API + f"/cases/{case['id']}", headers=resumed_headers,
                           json={"expected_version": 1, "fields": {"quantity": 400}}).status_code == 409
    # The original Site API and browser adapter read exactly the same Case.
    with db.connect() as conn:
        session_id = str(conn.execute("SELECT session_id FROM project WHERE id=%s", (case["id"],)).fetchone()["session_id"])
    site = workspace.get(BASE + f"/cases/{case['id']}", headers={**SERVICE, "X-Visitor-Session": session_id})
    browser = workspace.get(API + f"/cases/{case['id']}")
    assert site.status_code == browser.status_code == 200 and site.json() == browser.json()


def test_browser_cannot_adopt_another_session_from_headers(workspace):
    _, headers = bootstrap(workspace)
    prepared = draft(workspace, headers)
    case = confirm(workspace, headers, prepared).json()["case"]
    with db.connect() as conn:
        victim_session = str(conn.execute("SELECT session_id FROM project WHERE id=%s", (case["id"],)).fetchone()["session_id"])
    with TestClient(create_app(), base_url=ORIGIN) as stranger:
        _, stranger_headers = bootstrap(stranger)
        spoofed = {**stranger_headers, **SERVICE, "X-Visitor-Session": victim_session}
        assert stranger.get(API + f"/cases/{case['id']}", headers=spoofed).status_code == 404
        assert confirm(stranger, spoofed, prepared).status_code == 404
        assert stranger.get(API + "/state", headers=spoofed).json()["cases"] == {}
        assert stranger.post(API + "/chat", headers=headers,
                             json={"message": "200 m deliver to Shanghai", "page_url": ORIGIN + PAGE,
                                   "product_context": WOOL}).status_code == 403


@pytest.mark.parametrize("headers", [
    {},
    {"X-CSRF-Token": "forged"},
    {"Origin": "null"},
    {"Origin": "https://core.example.test.evil.invalid"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
])
def test_cross_origin_or_missing_csrf_cannot_mutate(workspace, headers):
    _, valid = bootstrap(workspace)
    supplied = dict(valid)
    if not headers:
        supplied.pop("X-CSRF-Token")
    supplied.update(headers)
    response = workspace.post(API + "/chat", headers=supplied,
                               json={"message": "200 m deliver to Shanghai", "page_url": ORIGIN + PAGE,
                                     "product_context": WOOL})
    assert response.status_code == 403, response.text
    assert count("agent_message") == 0 and count("case_draft") == 0


def test_mutations_require_json_and_valid_idempotency(workspace):
    _, headers = bootstrap(workspace)
    response = workspace.post(API + "/chat", headers=headers, data={"message": "200 m deliver to Shanghai"})
    assert response.status_code == 415, response.text
    prepared = draft(workspace, headers)
    assert workspace.post(API + f"/drafts/{prepared['id']}/confirm", headers=headers,
                           json={"revision": prepared["revision"]}).status_code in (400, 422)
    assert confirm(workspace, headers, prepared, "not-a-uuid").status_code in (400, 422)
    assert count("project") == 0


def test_oversize_json_is_rejected_before_session_work(workspace):
    _, headers = bootstrap(workspace)
    response = workspace.post(API + "/chat", headers=headers,
                               json={"message": "x" * 33_000, "product_context": WOOL})
    assert response.status_code == 413, response.text
    assert response.json()["error"]["code"] == "REQUEST_TOO_LARGE"
    assert count("agent_message") == 0


def test_browser_context_cannot_claim_published_supplier_evidence(workspace):
    _, headers = bootstrap(workspace)
    supplied_context = {**WOOL, "page_path": "/forged-published-page", "knowledge_revision": "forged",
                        "evidence": [{"id": "invented", "claim": "Composition", "value": "certified-claim-forged-by-browser"}]}
    reply = workspace.post(API + "/chat", headers=headers,
                            json={"message": "What is the composition?", "product_context": supplied_context})
    assert reply.status_code == 200, reply.text
    assert "certified-claim-forged-by-browser" not in reply.json()["answer"]
    prepared = workspace.post(API + "/chat", headers=headers,
                               json={"message": "200 m deliver to Shanghai", "product_context": supplied_context}).json()["draft"]
    assert prepared["page_path"] == PAGE
    created = confirm(workspace, headers, prepared)
    assert created.status_code == 201, created.text
    with db.connect() as conn:
        product = conn.execute("SELECT product_snapshot FROM project WHERE id=%s", (created.json()["case"]["id"],)).fetchone()["product_snapshot"]
    assert not product.get("supplier_id") and not product.get("knowledge_revision")


def test_explicit_new_request_clears_old_requirements_and_preserves_cases(workspace):
    _, headers = bootstrap(workspace)
    saved = confirm(workspace, headers, draft(workspace, headers)).json()["case"]
    old = draft(workspace, headers)
    started = workspace.post(API + "/chat", headers=headers,
                              json={"message": "30 m", "start_new": True, "product_context": WOOL})
    assert started.status_code == 200, started.text
    assert started.json()["clarify"]["field"] == "destination"
    assert "draft" not in started.json()
    state = workspace.get(API + "/state").json()
    assert state["drafts"][old["id"]]["status"] == "superseded"
    assert saved["id"] in state["cases"]
    finished = workspace.post(API + "/chat", headers=headers,
                               json={"message": "deliver to Hangzhou", "product_context": WOOL})
    assert finished.status_code == 200, finished.text
    fields = finished.json()["draft"]["fields"]
    assert fields["quantity"] == 30 and fields["destination"] == "Hangzhou"
    assert "application" not in fields and "sample_request" not in fields
    assert count("project") == 1


def test_changing_product_never_reuses_the_old_draft(workspace):
    _, headers = bootstrap(workspace)
    original = draft(workspace, headers)
    changed = workspace.post(API + "/chat", headers=headers,
                              json={"message": "200 m deliver to Shanghai", "product_context": TEAK})
    assert changed.status_code == 200, changed.text
    replacement = changed.json()["draft"]
    assert replacement["id"] != original["id"]
    assert replacement["product"]["name"] == TEAK["product_name"]
    assert "application" not in replacement["fields"] and "sample_request" not in replacement["fields"]
    assert confirm(workspace, headers, original).status_code == 409


def test_reload_preserves_partial_requirements_and_product(workspace):
    _, headers = bootstrap(workspace)
    partial = workspace.post(API + "/chat", headers=headers,
                              json={"message": "200 m", "start_new": True, "product_context": WOOL})
    assert partial.status_code == 200 and partial.json()["clarify"]["field"] == "destination"
    restored, headers = bootstrap(workspace)
    assert restored["state"]["pending"]["fields"]["quantity"] == 200
    assert restored["state"]["pending"]["product"]["name"] == WOOL["product_name"]
    completed = workspace.post(API + "/chat", headers=headers,
                                json={"message": "deliver to Shanghai", "start_new": False, "product_context": WOOL})
    assert completed.status_code == 200, completed.text
    assert completed.json()["draft"]["fields"]["quantity"] == 200
    assert completed.json()["draft"]["fields"]["destination"] == "Shanghai"
    assert workspace.get(API + "/state").json()["pending"]["fields"] == {}


def test_changing_product_during_clarification_drops_old_quantity(workspace):
    _, headers = bootstrap(workspace)
    assert workspace.post(API + "/chat", headers=headers,
                           json={"message": "200 m", "start_new": True, "product_context": WOOL}).status_code == 200
    changed = workspace.post(API + "/chat", headers=headers,
                              json={"message": "deliver to Shanghai", "product_context": TEAK})
    assert changed.status_code == 200, changed.text
    assert changed.json()["clarify"]["field"] == "quantity"
    pending = workspace.get(API + "/state").json()["pending"]
    assert "quantity" not in pending["fields"] and pending["product"]["name"] == TEAK["product_name"]


def test_browser_merchant_flow_requires_confirmation_and_quote_release(workspace, enrolled, monkeypatch, tmp_path):
    from sourcing_mcp.core import merchant_qualification, merchant_sourcing
    from .merchant_fixture import authorize_quote_fixture, create_fixture_rpc

    operator_client, service_headers, case_id, supplier, mandate, *_ = enrolled
    authorize_quote_fixture(enrolled)
    rpc, calls = create_fixture_rpc(tmp_path / "browser-merchant.sqlite")
    monkeypatch.setattr(merchant_qualification, "https_rpc", rpc)
    monkeypatch.setattr(merchant_sourcing, "load_agents", lambda: enrolled[-2])
    monkeypatch.setattr(merchant_sourcing, "https_rpc", rpc)
    # Adopt only this test-created session using the fixture's private signing key.
    # Cookie authentication/isolation are tested independently above.
    session_id = service_headers["X-Visitor-Session"]
    with db.connect() as conn:
        expiry = conn.execute("SELECT expires_at FROM visitor_session WHERE id=%s", (session_id,)).fetchone()["expires_at"]
    value = f"v1.{session_id}.{int(expiry.timestamp())}"
    signature = hmac.new(SECRET.encode(), f"session\n{SLUG}\n{value}".encode(), hashlib.sha256).hexdigest()
    workspace.cookies.set(COOKIE, value + "." + signature, path=PAGE)
    restored, headers = bootstrap(workspace)
    assert case_id in restored["state"]["cases"]
    path = API + f"/cases/{case_id}"
    discovered = workspace.get(path + "/merchant-agents", params={"mandate_id": mandate})
    assert discovered.status_code == 200, discovered.text
    assert discovered.json()["agents"][0]["supplier_id"] == supplier and not calls
    prepared = workspace.post(path + "/merchant-qualifications/preview", headers=headers,
                               json={"supplier_id": supplier, "mandate_id": mandate})
    assert prepared.status_code == 200 and not calls, prepared.text
    qualification = prepared.json()
    qualification_path = path + "/merchant-qualifications/" + qualification["qualification_id"]
    assert workspace.get(qualification_path).json() == {key: value for key, value in qualification.items() if key != "merchant_name"}
    wrong = workspace.post(qualification_path + "/confirm", headers=headers,
                            json={"confirmation_hash": "0" * 64})
    assert wrong.status_code == 409 and not calls
    qualified = workspace.post(qualification_path + "/confirm", headers=headers,
                                json={"confirmation_hash": qualification["confirmation_hash"]})
    assert qualified.status_code == 200 and qualified.json()["status"] == "match", qualified.text
    assert workspace.post(path + "/merchant-quotes/preview", headers=headers,
                           json={"qualification_id": qualification["qualification_id"]}).status_code in (403, 409)
    csrf = ops_login(operator_client)
    approved = operator_client.post(f"/ops/cases/{case_id}/approve",
                                    data={"csrf": csrf, "supplier_ids": [supplier]}, follow_redirects=False)
    assert approved.status_code == 303 and [call[0] for call in calls] == ["qualify"]
    preview = workspace.post(path + "/merchant-quotes/preview", headers=headers,
                              json={"qualification_id": qualification["qualification_id"]})
    assert preview.status_code == 200, preview.text
    frozen = preview.json()
    dispatch_path = path + "/merchant-quotes/" + frozen["dispatch_id"]
    assert workspace.get(dispatch_path).json() == frozen
    assert [call[0] for call in calls] == ["qualify"]
    sent = workspace.post(dispatch_path + "/confirm", headers=headers,
                           json={"confirmation_hash": frozen["confirmation_hash"]})
    assert sent.status_code == 200 and sent.json()["status"] == "pending", sent.text
    replay = workspace.post(dispatch_path + "/confirm", headers=headers,
                             json={"confirmation_hash": frozen["confirmation_hash"]})
    assert replay.json() == sent.json() and [call[0] for call in calls] == ["qualify", "request_quote"]
    tracked = workspace.post(dispatch_path + "/track", headers=headers, json={})
    assert tracked.status_code == 200 and tracked.json()["status"] == "quoted", tracked.text
    assert "34.25" not in tracked.text
    assert workspace.get(path).json()["case"]["quotes"] == []
    with db.connect() as conn:
        quote_id = str(conn.execute("SELECT id FROM quote WHERE dispatch_id=%s", (frozen["dispatch_id"],)).fetchone()["id"])
    released = operator_client.post(f"/ops/quotes/{quote_id}/release", data={"csrf": csrf}, follow_redirects=False)
    assert released.status_code == 303, released.text
    final = workspace.get(path).json()["case"]
    assert final["quotes"][0]["unit_price"] == "34.25"
    assert workspace.get(dispatch_path).json()["quote_review"] == "released"
    assert workspace.get(API + "/state").json()["cases"][case_id] == final
    assert [call[0] for call in calls] == ["qualify", "request_quote", "get_quote"]


def test_tampered_cookie_does_not_silently_create_or_accept_session(workspace):
    bootstrap(workspace)
    stored = workspace.cookies.get(COOKIE)
    assert stored
    workspace.cookies.clear()
    workspace.cookies.set(COOKIE, stored[:-1] + ("a" if stored[-1] != "a" else "b"), path=PAGE)
    denied = workspace.get(API + "/bootstrap")
    assert denied.status_code == 401 and denied.json()["error"]["code"] == "SESSION_EXPIRED"
    assert workspace.get(API + "/state").status_code == 401
    assert count("visitor_session") == 1


def test_expired_session_requires_explicit_restart(workspace):
    _, headers = bootstrap(workspace)
    case = confirm(workspace, headers, draft(workspace, headers)).json()["case"]
    with db.connect() as conn:
        conn.execute("UPDATE visitor_session SET expires_at=now()-interval '1 minute'")
    expired = workspace.get(API + "/bootstrap")
    assert expired.status_code == 401 and expired.json()["error"]["code"] == "SESSION_EXPIRED"
    assert count("visitor_session") == 1
    assert workspace.post(API + "/session/new", json={}, headers={"Origin": ORIGIN}).status_code == 403
    restarted = workspace.post(API + "/session/new", json={},
                               headers={"Origin": ORIGIN, "X-Buyer-Workspace": "1"})
    assert restarted.status_code == 200, restarted.text
    assert count("visitor_session") == 2
    assert workspace.get(API + f"/cases/{case['id']}").status_code == 404
    assert workspace.get(API + "/state").json()["cases"] == {}


def test_cross_origin_bootstrap_cannot_allocate_sessions(workspace):
    for headers in ({"Origin": "https://unrelated.example.test"}, {"Sec-Fetch-Site": "cross-site"}):
        response = workspace.get(API + "/bootstrap", headers=headers)
        assert response.status_code == 403, response.text
    assert count("visitor_session") == 0


def test_forged_host_matching_origin_is_still_rejected(workspace):
    response = workspace.get(API + "/bootstrap", headers={
        "Host": "attacker.example.test", "Origin": "https://attacker.example.test",
    })
    assert response.status_code == 403, response.text
    assert count("visitor_session") == 0


def test_missing_config_and_wrong_site_fail_closed(workspace, monkeypatch):
    other = workspace.get("/buyer/another-site/api/bootstrap")
    assert other.status_code == 404 and other.json()["error"]["code"] == "SITE_NOT_FOUND"
    monkeypatch.delenv("BUYERMCP_SITE_TOKEN")
    unavailable = workspace.get(API + "/bootstrap")
    assert unavailable.status_code == 503 and unavailable.json()["error"]["code"] == "BUYER_WORKSPACE_UNAVAILABLE"
    monkeypatch.setenv("BUYERMCP_SITE_TOKEN", "wrong-server-credential")
    assert workspace.get(API + "/bootstrap").status_code in (401, 503)
    assert count("visitor_session") == 0


def test_production_requires_signing_secret_and_secure_cookie(workspace, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("BUYERMCP_BROWSER_SECRET")
    denied = workspace.get(API + "/bootstrap")
    assert denied.status_code == 503 and denied.json()["error"]["code"] == "BUYER_WORKSPACE_UNAVAILABLE"
    monkeypatch.setenv("BUYERMCP_BROWSER_SECRET", SECRET)
    accepted = workspace.get(API + "/bootstrap")
    assert accepted.status_code == 200, accepted.text
    cookie = accepted.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=strict" in cookie
    assert cookie.startswith("__host-" + COOKIE + "=") and "path=/;" in cookie and "domain=" not in cookie


def test_production_rejects_insecure_public_origin(workspace, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://core.example.test")
    response = workspace.get(API + "/bootstrap")
    assert response.status_code == 503, response.text
    assert count("visitor_session") == 0
