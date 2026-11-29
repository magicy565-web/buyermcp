"""Approval, email, quote portal, release, replies, reminders and site pushes end to end."""
import base64
import hashlib
import hmac
import json
import re
import time

from sourcing_mcp.core import db

from .conftest import BASE, WEBHOOK_SECRET, add_supplier, confirm, count, draft_for, new_session, ops_login

CRON = {"Authorization": "Bearer cron-secret-for-tests-0123"}


def _confirmed_case(client):
    add_supplier("burel-factory", "Burel Factory")
    add_supplier("mill-b", "Mill B")
    headers = new_session(client)
    case = confirm(client, headers, draft_for(client, headers)).json()["case"]
    return headers, case


def _approve(client, case, csrf, **overrides):
    page = client.get(f"/ops/cases/{case['id']}")
    assert page.status_code == 200 and "Approve and send" in page.text
    subject = re.search(r'name="subject" type="text" value="([^"]*)"', page.text).group(1)
    body = re.search(r'<textarea id="body" name="body"[^>]*>(.*?)</textarea>', page.text, re.S).group(1)
    ids = re.findall(r'name="supplier_ids" value="([^"]+)" checked', page.text)
    form = {"csrf": csrf, "subject": subject, "body": body.replace("&#39;", "'").replace("&amp;", "&"), "supplier_ids": ids}
    form.update(overrides)
    return client.post(f"/ops/cases/{case['id']}/approve", data=form, follow_redirects=False)


def test_nothing_is_sent_before_approval_and_console_needs_login(harness):
    client, transport, _ = harness
    _, case = _confirmed_case(client)
    assert transport.sent == [] and count("rfq_dispatch") == 0
    assert client.get(f"/ops/cases/{case['id']}", follow_redirects=False).status_code == 303
    assert client.post("/ops/login", data={"email": "desk@example.test", "password": "wrong"}).status_code == 401


def test_csrf_is_required_for_console_writes(harness):
    client, transport, _ = harness
    _, case = _confirmed_case(client)
    ops_login(client)
    response = _approve(client, case, "not-the-token")
    assert response.status_code == 403 and transport.sent == []


def test_full_flow_approve_send_quote_release(harness):
    client, transport, pushes = harness
    headers, case = _confirmed_case(client)
    csrf = ops_login(client)
    assert _approve(client, case, csrf).status_code == 303
    assert len(transport.sent) == 2
    mail = transport.sent[0]
    assert mail["subject"].startswith("Quotation request: Silver wool fabric, 200 m to Shanghai")
    assert re.match(r"rfq\+[A-Za-z0-9_-]+@replies\.example\.test", mail["reply_to"])
    link = re.search(r"https://core\.example\.test/q/([A-Za-z0-9_-]+)", mail["text"])
    assert link, mail["text"]
    with db.connect() as conn:
        stored = conn.execute("SELECT body_text FROM outbox_email LIMIT 1").fetchone()["body_text"]
    assert "[one-time link]" in stored and link.group(1) not in stored

    view = client.get(f"{BASE}/cases/{case['id']}", headers=headers).json()["case"]
    assert view["status"] == "sent" and {r["status"] for r in view["requests"]} == {"sent"}
    assert "supplier.example.test" not in json.dumps(view)

    form = client.get(f"/q/{link.group(1)}")
    assert form.status_code == 200 and "Silver wool fabric" in form.text
    bad = client.post(f"/q/{link.group(1)}", data={"unit_price": "-1", "currency": "USD", "moq": "100", "lead_time_days": "25",
                                                  "incoterm": "FOB", "valid_until": "2099-01-01", "quoted_by_name": "Li"})
    assert bad.status_code == 422
    good = client.post(f"/q/{link.group(1)}", data={"unit_price": "18.50", "currency": "USD", "moq": "100", "lead_time_days": "25",
                                                   "incoterm": "FOB", "valid_until": "2099-01-01", "quoted_by_name": "Li Wei",
                                                   "payment_terms": "30% deposit", "note": "Sample 2 m, USD 40"})
    assert good.status_code == 200 and "received" in good.text
    assert client.get(f"{BASE}/cases/{case['id']}", headers=headers).json()["case"]["quotes"] == []

    with db.connect() as conn:
        quote_id = conn.execute("SELECT id FROM quote").fetchone()["id"]
    assert client.post(f"/ops/quotes/{quote_id}/release", data={"csrf": csrf}, follow_redirects=False).status_code == 303
    view = client.get(f"{BASE}/cases/{case['id']}", headers=headers).json()["case"]
    assert view["status"] == "quote_received"
    quote = view["quotes"][0]
    assert (quote["currency"], quote["unit_price"], quote["moq"], quote["lead_time_days"], quote["trade_term"]) == ("USD", "18.50", 100, 25, "FOB")
    assert quote["payment_terms"] == "30% deposit" and quote["is_expired"] is False

    result = client.get("/cron/tick", headers=CRON).json()
    assert result["notifications"]["delivered"] >= 2
    url, body, signature = pushes.calls[-1]
    stamp, mac = re.match(r"t=(\d+),v1=([0-9a-f]+)", signature).groups()
    assert hmac.compare_digest(mac, hmac.new(WEBHOOK_SECRET.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest())
    payload = json.loads(body)
    assert payload["case_id"] == case["id"] and payload["session_id"] == headers["X-Visitor-Session"] and payload["status"] == "quote_received"


def test_reject_shows_reason_to_buyer(harness):
    client, transport, _ = harness
    headers, case = _confirmed_case(client)
    csrf = ops_login(client)
    assert client.post(f"/ops/cases/{case['id']}/reject", data={"csrf": csrf, "reason": "We cannot ship to this city yet."}, follow_redirects=False).status_code == 303
    view = client.get(f"{BASE}/cases/{case['id']}", headers=headers).json()["case"]
    assert view["status"] == "declined" and view["reason"] == "We cannot ship to this city yet." and transport.sent == []


def test_without_email_provider_approved_mail_waits_in_outbox(harness):
    client, _, _ = harness
    client.app.state.transport = None
    headers, case = _confirmed_case(client)
    assert _approve(client, case, ops_login(client)).status_code == 303
    assert count("outbox_email") == 2
    view = client.get(f"{BASE}/cases/{case['id']}", headers=headers).json()["case"]
    assert view["status"] == "under_review" and {r["status"] for r in view["requests"]} == {"queued"}
    assert client.get("/cron/tick", headers=CRON).json()["outbox"]["needs_connection"] is True


def _svix(body: bytes, secret_bytes=b"inbound-secret-0123456789abcdef"):
    msg_id, stamp = "msg_1", str(int(time.time()))
    signature = base64.b64encode(hmac.new(secret_bytes, f"{msg_id}.{stamp}.".encode() + body, hashlib.sha256).digest()).decode()
    return {"svix-id": msg_id, "svix-timestamp": stamp, "svix-signature": "v1," + signature, "Content-Type": "application/json"}


def test_signed_reply_is_attached_and_unsigned_is_refused(harness, monkeypatch):
    client, transport, _ = harness
    monkeypatch.setenv("RESEND_WEBHOOK_SECRET", "whsec_" + base64.b64encode(b"inbound-secret-0123456789abcdef").decode())
    _, case = _confirmed_case(client)
    _approve(client, case, ops_login(client))
    reply_to = transport.sent[0]["reply_to"]
    body = json.dumps({"type": "email.received", "data": {"email_id": "in_1", "from": "sales@supplier.example.test", "to": [reply_to],
                                                          "subject": "Re: quotation", "text": "We can offer USD 19/m, sample free."}}).encode()
    assert client.post("/webhooks/email", content=body, headers={"Content-Type": "application/json"}).status_code == 401
    assert client.post("/webhooks/email", content=body, headers=_svix(body)).json() == {"result": "attached"}
    assert client.post("/webhooks/email", content=body, headers=_svix(body)).json() == {"result": "duplicate"}
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM rfq_dispatch WHERE status = 'responded'").fetchone()["n"] == 1
        assert conn.execute("SELECT review_status FROM message").fetchone()["review_status"] == "pending_review"
    page = client.get(f"/ops/cases/{case['id']}")
    assert "USD 19/m" in page.text


def test_reminder_after_two_business_days_rotates_the_link(harness):
    client, transport, _ = harness
    _, case = _confirmed_case(client)
    _approve(client, case, ops_login(client))
    first_link = re.search(r"/q/([A-Za-z0-9_-]+)", transport.sent[0]["text"]).group(1)
    assert client.get("/cron/tick", headers=CRON).json()["reminders"] == 0
    with db.connect() as conn:
        conn.execute("UPDATE rfq_dispatch SET sent_at = now() - interval '6 days'")
    assert client.get("/cron/tick", headers=CRON).json()["reminders"] == 2
    reminder = transport.sent[-1]
    assert reminder["subject"].startswith("Reminder: ")
    assert client.get(f"/q/{first_link}").status_code == 404
    assert client.get("/cron/tick", headers=CRON).json()["reminders"] == 0
    assert client.get("/cron/tick").status_code == 401


def test_expired_links_close_the_portal(harness):
    client, transport, _ = harness
    _, case = _confirmed_case(client)
    _approve(client, case, ops_login(client))
    link = re.search(r"/q/([A-Za-z0-9_-]+)", transport.sent[0]["text"]).group(1)
    with db.connect() as conn:
        conn.execute("UPDATE rfq_dispatch SET link_expires_at = now() - interval '1 minute'")
    assert client.get(f"/q/{link}").status_code == 410
    assert client.get("/q/not-a-real-token").status_code == 404


def test_supplier_import_and_verification_feed_matching(harness):
    client, _, _ = harness
    csrf = ops_login(client)
    csv = ("public_id,legal_name_zh,name_en,categories,moq_min,moq_unit,province,city,export_regions,business_scope,contact_name,contact_email,contact_phone,is_fixture\n"
           "wool-mill-1,某羊毛纺织厂,Wool Mill One,textiles;upholstery,150,m,Zhejiang,Shaoxing,eu;us,wool fabrics,Ms Wang,sales@woolmill.example.test,,1\n")
    page = client.post("/ops/suppliers/import", data={"csrf": csrf, "csv": csv})
    assert "Imported: 1 new" in page.text
    with db.connect() as conn:
        supplier_id = conn.execute("SELECT id FROM supplier WHERE public_id = 'wool-mill-1'").fetchone()["id"]
    assert "Check recorded" in client.post(f"/ops/suppliers/{supplier_id}/checks", data={"csrf": csrf, "check_type": "business_registry", "result": "pass", "note": "USCC checked"}).text
    headers = new_session(client)
    confirm(client, headers, draft_for(client, headers))
    with db.connect() as conn:
        details = conn.execute("SELECT match_details FROM rfq_approval").fetchone()["match_details"]
    assert details[0]["name"] == "Wool Mill One"
    assert "Business registration checked" in details[0]["reasons"] and "Minimum order from 150 m" in details[0]["reasons"]
