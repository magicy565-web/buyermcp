"""
Operator approval, outbound email through an outbox, inbound replies, reminders and expiry.
Nothing reaches a supplier until an operator approves the request.
"""
import re
from datetime import datetime, timedelta
from typing import Optional, Protocol

from . import notify, security, settings
from .cases import case_view, now
from .events import AgentError, record

LINK_TTL = timedelta(days=7)
REPLY_TOKEN = re.compile(r"rfq\+([A-Za-z0-9_-]{8,64})@", re.I)
MAX_ATTEMPTS = 5


class Transport(Protocol):
    def send(self, *, message_id: str, to: str, reply_to: str, subject: str, text: str) -> str: ...


class ResendTransport:
    def __init__(self, api_key: str):
        self.api_key = api_key

    def send(self, *, message_id: str, to: str, reply_to: str, subject: str, text: str) -> str:
        # The legacy email route does not enforce V2 mandates/partner grants yet.
        # It must not become an automatic fallback from merchant qualification.
        raise AgentError(503, "LEGACY_EMAIL_DISABLED", "Live email is disabled until V2 authorization is integrated.")



class MemoryTransport:
    """Test and local transport: keeps messages in memory instead of sending them."""
    def __init__(self):
        self.sent: list[dict] = []

    def send(self, *, message_id: str, to: str, reply_to: str, subject: str, text: str) -> str:
        self.sent.append({"id": message_id, "to": to, "reply_to": reply_to, "subject": subject, "text": text})
        return "memory-" + message_id


class FileTransport:
    """Local acceptance only: appends each message as a JSON line instead of sending it."""
    def __init__(self, path: str):
        self.path = path

    def send(self, *, message_id: str, to: str, reply_to: str, subject: str, text: str) -> str:
        import json
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"id": message_id, "to": to, "reply_to": reply_to, "subject": subject, "text": text}) + "\n")
        return "file-" + message_id


def default_transport() -> Optional[Transport]:
    # Preserve local capture only. Credentials alone cannot enable real egress.
    capture = settings.env("EMAIL_CAPTURE_FILE")
    return FileTransport(capture) if capture and not settings.production() else None


# ---------------------------------------------------------------- email content

def compose(rfq: dict, item: dict, requirements: dict, deadline: datetime) -> tuple[str, str]:
    quantity = f"{float(item['quantity']):g} {item['quantity_unit']}"
    subject = f"Quotation request: {item['part_name']}, {quantity} to {requirements['destination']}"
    lines = [
        "Hello,",
        "",
        f"A buyer would like a quotation for {item['part_name']}.",
        "",
        f"Quantity: {quantity}",
        f"Delivery: {requirements['destination']}",
    ]
    if requirements.get("application"):
        lines.append(f"Intended use: {requirements['application']}")
    if requirements.get("sample_request"):
        lines.append("The buyer would like a sample before ordering. Please state availability and any charge.")
    if item.get("notes_original"):
        lines.append(f"Please also confirm: {item['notes_original']}")
    lines += [
        "",
        "Please send your unit price and currency, minimum order, lead time, trade term and how long the offer is valid,",
        f"using this private link before {deadline:%Y-%m-%d}:",
        "{QUOTE_LINK}",
        "",
        "You can also reply to this email with questions. The buyer's identity is shared once terms are agreed.",
        "",
        "您好，有买家希望就上述产品获取报价。请通过上方专属链接填写单价、币种、起订量、交期、贸易条款与报价有效期，或直接回复本邮件。",
    ]
    return subject, "\n".join(lines)


def approval_preview(cur, project_id) -> dict:
    """What the operator reviews: the RFQ, proposed suppliers with reasons, and the draft email."""
    cur.execute(
        """SELECT p.id AS project_id, p.requirements, p.product_snapshot, p.source_page_path, p.buyer_reason, p.created_at,
                  r.id AS rfq_id, r.status, r.quote_deadline, r.category, r.title
           FROM project p JOIN rfq r ON r.project_id = p.id WHERE p.id = %s""", (project_id,))
    rfq = cur.fetchone()
    if rfq is None:
        raise AgentError(404, "CASE_NOT_FOUND", "The case was not found.")
    cur.execute("SELECT * FROM rfq_item WHERE rfq_id = %s ORDER BY line_no LIMIT 1", (rfq["rfq_id"],))
    item = cur.fetchone()
    cur.execute("SELECT * FROM rfq_approval WHERE rfq_id = %s ORDER BY created_at DESC LIMIT 1", (rfq["rfq_id"],))
    approval = cur.fetchone()
    subject, body = compose(rfq, item, rfq["requirements"], rfq["quote_deadline"])
    return {"rfq": rfq, "item": item, "approval": approval, "subject": subject, "body": body,
            "buyer_view": case_view(cur, project_id)}


def _contact_email(cur, supplier_id) -> Optional[str]:
    cur.execute("""SELECT email FROM supplier_contact WHERE supplier_id = %s AND email IS NOT NULL
                   ORDER BY verified_at DESC NULLS LAST LIMIT 1""", (supplier_id,))
    row = cur.fetchone()
    return row["email"] if row else None


def approve(cur, project_id, operator: str, supplier_ids: list[str], subject: str, body: str) -> int:
    cur.execute("""SELECT 1 FROM project p WHERE p.id=%s AND (p.sourcing_mode='merchant_agent'
                   OR EXISTS(SELECT 1 FROM merchant_qualification q WHERE q.project_id=p.id))""", (project_id,))
    if cur.fetchone():
        raise AgentError(409, "MERCHANT_CHANNEL_REQUIRED", "Use the reviewed merchant Agent workflow for this case.")
    if settings.production():
        raise AgentError(503, "LEGACY_EMAIL_DISABLED", "Live email is disabled until V2 authorization is integrated.")
    preview = approval_preview(cur, project_id)
    rfq, approval = preview["rfq"], preview["approval"]
    if rfq["status"] != "pending_approval" or approval["decision"] != "pending":
        raise AgentError(409, "NOT_PENDING", "This request is not waiting for approval.")
    if not supplier_ids:
        raise AgentError(422, "NO_SUPPLIERS", "Choose at least one supplier.")
    if "{QUOTE_LINK}" not in body:
        raise AgentError(422, "LINK_MISSING", "Keep the {QUOTE_LINK} placeholder in the email so the supplier can quote.")
    cur.execute("SELECT id, is_fixture FROM supplier WHERE id = ANY(%s::uuid[]) AND status = 'active'", (supplier_ids,))
    found = {str(row["id"]): row for row in cur.fetchall()}
    if set(found) != set(supplier_ids):
        raise AgentError(422, "UNKNOWN_SUPPLIER", "A chosen supplier is not active.")
    if any(row["is_fixture"] for row in found.values()) and not settings.fixtures_allowed():
        raise AgentError(422, "FIXTURE_SUPPLIER", "Fixture suppliers cannot receive real requests.")
    emails = {sid: _contact_email(cur, sid) for sid in supplier_ids}
    if not all(emails.values()):
        raise AgentError(422, "NO_CONTACT", "Add an email contact for every chosen supplier first.")
    cur.execute("""UPDATE rfq_approval SET decision = 'approved', reviewer = %s, decided_at = now(), supplier_ids = %s::uuid[]
                   WHERE id = %s""", (operator, supplier_ids, approval["id"]))
    cur.execute("UPDATE rfq SET status = 'approved' WHERE id = %s", (rfq["rfq_id"],))
    deadline = now() + LINK_TTL
    for supplier_id in supplier_ids:
        token, reply_token = security.new_token(), security.new_token(12)
        cur.execute(
            """INSERT INTO rfq_dispatch (rfq_id, rfq_version, supplier_id, approval_id, channel, quote_link_hash, link_expires_at,
                                         reply_token, email_subject, email_body)
               VALUES (%s, 1, %s, %s, 'email', %s, %s, %s, %s, %s) RETURNING id""",
            (rfq["rfq_id"], supplier_id, approval["id"], security.token_hash(token), deadline, reply_token, subject, body))
        dispatch_id = cur.fetchone()["id"]
        cur.execute(
            """INSERT INTO outbox_email (dispatch_id, kind, to_address, reply_to, subject, body_text)
               VALUES (%s, 'rfq', %s, %s, %s, %s)""",
            (dispatch_id, emails[supplier_id], f"rfq+{reply_token}@{settings.inbound_domain()}", subject,
             body.replace("{QUOTE_LINK}", f"{settings.public_base_url()}/q/{token}")))
        record(cur, "project", project_id, "dispatch.queued", "operator", operator, {"dispatch_id": str(dispatch_id), "supplier_id": supplier_id}, project_id)
    record(cur, "project", project_id, "rfq.approved", "operator", operator, {"suppliers": len(supplier_ids)}, project_id)
    notify.enqueue_for_project(cur, project_id, "case_updated")
    return len(supplier_ids)


def reject(cur, project_id, operator: str, reason_for_buyer: str) -> None:
    preview = approval_preview(cur, project_id)
    rfq, approval = preview["rfq"], preview["approval"]
    if rfq["status"] != "pending_approval" or approval["decision"] != "pending":
        raise AgentError(409, "NOT_PENDING", "This request is not waiting for approval.")
    reason = (reason_for_buyer or "").strip()[:500]
    if not reason:
        raise AgentError(422, "REASON_REQUIRED", "Tell the buyer why the request cannot go ahead.")
    cur.execute("UPDATE rfq_approval SET decision = 'rejected', reviewer = %s, reason = %s, decided_at = now() WHERE id = %s",
                (operator, reason, approval["id"]))
    cur.execute("UPDATE rfq SET status = 'cancelled' WHERE id = %s", (rfq["rfq_id"],))
    cur.execute("UPDATE project SET buyer_reason = %s WHERE id = %s", (reason, project_id))
    record(cur, "project", project_id, "rfq.rejected", "operator", operator, {"reason": reason}, project_id)
    notify.enqueue_for_project(cur, project_id, "case_updated")


# ---------------------------------------------------------------- outbox

def _redact(text: str) -> str:
    return re.sub(r"/q/[A-Za-z0-9_-]+", "/q/[one-time link]", text)


def process_outbox(conn, transport: Optional[Transport], limit: int = 20) -> dict:
    if settings.production() or (transport is not None and not isinstance(transport, (MemoryTransport, FileTransport))):
        transport = None
    if transport is None:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM outbox_email WHERE status = 'pending'")
            return {"sent": 0, "failed": 0, "waiting": cur.fetchone()["n"], "needs_connection": True}
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE outbox_email SET status = 'sending', locked_until = now() + interval '5 minutes'
               WHERE id IN (SELECT id FROM outbox_email
                            WHERE (status = 'pending' AND next_attempt_at <= now()) OR (status = 'sending' AND locked_until < now())
                            ORDER BY next_attempt_at LIMIT %s FOR UPDATE SKIP LOCKED)
               RETURNING *""", (limit,))
        batch = cur.fetchall()
    conn.commit()
    sent = failed = 0
    for mail in batch:
        try:
            provider_id = transport.send(message_id=str(mail["id"]), to=mail["to_address"], reply_to=mail["reply_to"],
                                         subject=mail["subject"], text=mail["body_text"])
        except Exception as error:  # Provider errors are retried with backoff; the message is kept.
            attempts = mail["attempts"] + 1
            with conn.cursor() as cur:
                final = attempts >= MAX_ATTEMPTS
                cur.execute("""UPDATE outbox_email SET status = %s, attempts = %s, last_error = %s, locked_until = NULL,
                               next_attempt_at = now() + make_interval(mins => %s) WHERE id = %s""",
                            ("failed" if final else "pending", attempts, type(error).__name__, min(2 ** attempts, 360), mail["id"]))
                if final and mail["dispatch_id"]:
                    cur.execute("UPDATE rfq_dispatch SET status = 'failed', failure_reason = 'send_failed' WHERE id = %s", (mail["dispatch_id"],))
            conn.commit()
            failed += 1
            continue
        with conn.cursor() as cur:
            cur.execute("""UPDATE outbox_email SET status = 'sent', provider_id = %s, sent_at = now(), body_text = %s,
                           attempts = attempts + 1, locked_until = NULL WHERE id = %s""",
                        (provider_id, _redact(mail["body_text"]), mail["id"]))
            if mail["dispatch_id"] and mail["kind"] == "rfq":
                cur.execute("""UPDATE rfq_dispatch SET status = 'sent', sent_at = now() WHERE id = %s AND status = 'queued'
                               RETURNING rfq_id""", (mail["dispatch_id"],))
                row = cur.fetchone()
                if row:
                    cur.execute("SELECT project_id, status FROM rfq WHERE id = %s FOR UPDATE", (row["rfq_id"],))
                    rfq = cur.fetchone()
                    if rfq["status"] == "approved":
                        cur.execute("UPDATE rfq SET status = 'sent' WHERE id = %s", (row["rfq_id"],))
                        notify.enqueue_for_project(cur, rfq["project_id"], "case_updated")
                    record(cur, "project", rfq["project_id"], "dispatch.sent", "system", "outbox",
                           {"dispatch_id": str(mail["dispatch_id"])}, rfq["project_id"])
            elif mail["dispatch_id"]:
                cur.execute("UPDATE rfq_dispatch SET reminder_sent_at = now() WHERE id = %s", (mail["dispatch_id"],))
        conn.commit()
        sent += 1
    return {"sent": sent, "failed": failed, "waiting": 0, "needs_connection": False}


# ---------------------------------------------------------------- inbound and provider events

def handle_provider_event(cur, payload: dict) -> str:
    kind = payload.get("type", "")
    data = payload.get("data") or {}
    if kind == "email.received":
        recipients = data.get("to") or []
        recipients = recipients if isinstance(recipients, list) else [recipients]
        match = next((REPLY_TOKEN.search(str(address)) for address in recipients if REPLY_TOKEN.search(str(address))), None)
        dispatch = None
        if match:
            cur.execute("""SELECT d.id, d.status, d.supplier_id, r.id AS rfq_id, r.project_id FROM rfq_dispatch d
                           JOIN rfq r ON r.id = d.rfq_id WHERE d.reply_token = %s""", (match.group(1),))
            dispatch = cur.fetchone()
        body = str(data.get("text") or "")[:20_000]
        cur.execute(
            """INSERT INTO inbound_email (provider_id, dispatch_id, from_address, to_address, subject, body_text, triage_status)
               VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (provider_id) DO NOTHING RETURNING id""",
            (data.get("email_id") or data.get("id"), dispatch["id"] if dispatch else None, str(data.get("from", ""))[:320],
             ", ".join(map(str, recipients))[:1000], str(data.get("subject", ""))[:500], body, "attached" if dispatch else "new"))
        if cur.fetchone() is None:
            return "duplicate"
        if dispatch:
            cur.execute("""INSERT INTO message (rfq_id, supplier_id, direction, body_original) VALUES (%s, %s, 'supplier_to_buyer', %s)""",
                        (dispatch["rfq_id"], dispatch["supplier_id"], body or "(empty reply)"))
            cur.execute("""UPDATE rfq_dispatch SET status = 'responded', responded_at = coalesce(responded_at, now())
                           WHERE id = %s AND status IN ('sent','opened')""", (dispatch["id"],))
            record(cur, "project", dispatch["project_id"], "message.received", "supplier", str(dispatch["supplier_id"]),
                   {"dispatch_id": str(dispatch["id"])}, dispatch["project_id"])
            return "attached"
        return "unmatched"
    if kind in ("email.bounced", "email.complained", "email.delivered", "email.opened"):
        cur.execute("SELECT dispatch_id FROM outbox_email WHERE provider_id = %s", (data.get("email_id"),))
        row = cur.fetchone()
        if not row or not row["dispatch_id"]:
            return "ignored"
        if kind in ("email.bounced", "email.complained"):
            cur.execute("UPDATE rfq_dispatch SET status = 'failed', failure_reason = %s WHERE id = %s AND status IN ('queued','sent','opened')",
                        (kind.split(".")[1], row["dispatch_id"]))
        elif kind == "email.opened":
            cur.execute("UPDATE rfq_dispatch SET status = 'opened' WHERE id = %s AND status = 'sent'", (row["dispatch_id"],))
        return "updated"
    return "ignored"


# ---------------------------------------------------------------- scheduled work

def _business_days_since(start: datetime, end: datetime) -> int:
    days, cursor = 0, start
    while cursor.date() < end.date():
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            days += 1
    return days


def queue_reminders(cur) -> int:
    cur.execute(
        """SELECT d.id, d.email_subject, d.email_body, d.link_expires_at, d.sent_at, d.reply_token, o.to_address
           FROM rfq_dispatch d JOIN outbox_email o ON o.dispatch_id = d.id AND o.kind = 'rfq'
           WHERE d.status IN ('sent','opened') AND d.reminder_sent_at IS NULL AND d.link_expires_at > now()
             AND NOT EXISTS (SELECT 1 FROM outbox_email r WHERE r.dispatch_id = d.id AND r.kind = 'reminder')""")
    queued = 0
    for row in cur.fetchall():
        if _business_days_since(row["sent_at"], now()) < 2:
            continue
        token = security.new_token()
        cur.execute("UPDATE rfq_dispatch SET quote_link_hash = %s WHERE id = %s", (security.token_hash(token), row["id"]))
        cur.execute(
            """INSERT INTO outbox_email (dispatch_id, kind, to_address, reply_to, subject, body_text) VALUES (%s, 'reminder', %s, %s, %s, %s)
               ON CONFLICT (dispatch_id, kind) DO NOTHING""",
            (row["id"], row["to_address"], f"rfq+{row['reply_token']}@{settings.inbound_domain()}", "Reminder: " + row["email_subject"],
             "A reminder about the request below. The earlier link has been replaced by this one.\n\n" +
             row["email_body"].replace("{QUOTE_LINK}", f"{settings.public_base_url()}/q/{token}")))
        queued += 1
    return queued


def expire(cur) -> dict:
    cur.execute("UPDATE rfq_dispatch SET status = 'expired' WHERE status IN ('sent','opened') AND link_expires_at < now()")
    links = cur.rowcount
    cur.execute("UPDATE quote SET status = 'expired' WHERE status = 'submitted' AND valid_until < now()")
    quotes = cur.rowcount
    cur.execute("DELETE FROM agent_message WHERE created_at < now() - interval '30 days'")
    cur.execute("""DELETE FROM visitor_session s WHERE s.expires_at < now() - interval '30 days'
                   AND NOT EXISTS (SELECT 1 FROM project p WHERE p.session_id = s.id)""")
    return {"links": links, "quotes": quotes}
