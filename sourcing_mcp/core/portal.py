"""
Supplier quote portal: a one-time link per dispatch (only its hash is stored). Submitted quotes are
versioned and stay invisible to the buyer until an operator releases them.
"""
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

from . import notify, security
from .events import AgentError, record

CURRENCIES = ("USD", "EUR", "CNY", "GBP", "JPY", "HKD")
INCOTERMS = ("EXW", "FCA", "FAS", "FOB", "CFR", "CIF", "CPT", "CIP", "DAP", "DPU", "DDP")


def load(cur, token: str) -> dict:
    if not token or len(token) > 100:
        raise AgentError(404, "LINK_NOT_FOUND", "This quote link is not valid.")
    cur.execute(
        """SELECT d.id AS dispatch_id, d.status AS dispatch_status, d.link_expires_at, d.supplier_id,
                  d.rfq_version, r.version AS current_rfq_version,
                  r.id AS rfq_id, r.status AS rfq_status, r.title, r.delivery_city, r.notes_original, r.project_id,
                  i.id AS item_id, i.part_name, i.quantity, i.quantity_unit, i.notes_original AS item_notes,
                  coalesce(s.name_en, s.legal_name_zh) AS supplier_name
           FROM rfq_dispatch d JOIN rfq r ON r.id = d.rfq_id JOIN supplier s ON s.id = d.supplier_id
           JOIN rfq_item i ON i.rfq_id = r.id AND i.line_no = 1
           WHERE d.quote_link_hash = %s""", (security.token_hash(token),))
    row = cur.fetchone()
    if row is None:
        raise AgentError(404, "LINK_NOT_FOUND", "This quote link is not valid. It may have been replaced by a newer email.")
    if row["link_expires_at"] < datetime.now(timezone.utc) or row["dispatch_status"] in ("expired", "failed", "declined"):
        raise AgentError(410, "LINK_EXPIRED", "This quote link has expired. Reply to the email to ask for a new one.")
    if row["rfq_status"] in ("cancelled", "closed"):
        raise AgentError(410, "REQUEST_CLOSED", "The buyer has closed this request.")
    if row["rfq_version"] != row["current_rfq_version"]:
        raise AgentError(410, "REQUEST_AMENDED", "The buyer has amended this request.")
    return row


def _decimal(value: str, name: str, positive: bool = True) -> Decimal:
    try:
        number = Decimal((value or "").strip())
    except InvalidOperation:
        raise AgentError(422, "INVALID_FIELD", f"Check the {name}.")
    if not number.is_finite() or (positive and number <= 0) or number >= Decimal("1e12"):
        raise AgentError(422, "INVALID_FIELD", f"Check the {name}.")
    return number


def submit(cur, token: str, form: dict) -> str:
    row = load(cur, token)
    cur.execute("SELECT p.id FROM project p JOIN rfq r ON r.project_id=p.id WHERE r.id=%s FOR UPDATE OF p,r", (row["rfq_id"],))
    row = load(cur, token)
    currency = (form.get("currency") or "").upper()
    incoterm = (form.get("incoterm") or "").upper()
    if currency not in CURRENCIES:
        raise AgentError(422, "INVALID_FIELD", "Choose a currency.")
    if incoterm not in INCOTERMS:
        raise AgentError(422, "INVALID_FIELD", "Choose a trade term.")
    price = _decimal(form.get("unit_price", ""), "unit price")
    moq = _decimal(form.get("moq", ""), "minimum order")
    try:
        lead = int(form.get("lead_time_days", ""))
        valid = date.fromisoformat(form.get("valid_until", ""))
    except ValueError:
        raise AgentError(422, "INVALID_FIELD", "Check the lead time and validity date.")
    if not 0 < lead <= 3650 or valid <= date.today():
        raise AgentError(422, "INVALID_FIELD", "Lead time must be positive and the offer valid beyond today.")
    name = (form.get("quoted_by_name") or "").strip()[:200]
    if not name:
        raise AgentError(422, "INVALID_FIELD", "Enter the name of the person quoting.")
    tax_included = form.get("tax_included") == "yes"
    tax_rate: Optional[Decimal] = _decimal(form.get("tax_rate", ""), "tax rate", positive=False) / 100 if tax_included else None
    note = (form.get("note") or "").strip()[:2000] or None
    payment = (form.get("payment_terms") or "").strip()[:300] or None

    cur.execute("SELECT id, version FROM quote WHERE rfq_id = %s AND supplier_id = %s ORDER BY version DESC LIMIT 1 FOR UPDATE",
                (row["rfq_id"], row["supplier_id"]))
    previous = cur.fetchone()
    if previous:
        cur.execute("UPDATE quote SET status = 'superseded' WHERE id = %s AND status = 'submitted'", (previous["id"],))
    cur.execute(
        """INSERT INTO quote (rfq_id, rfq_version, supplier_id, dispatch_id, version, supersedes_id, currency, tax_included, tax_rate, incoterm,
                              payment_terms, valid_until, quoted_by_name, source_channel, supplier_note_original)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'h5_link', %s) RETURNING id""",
        (row["rfq_id"], row["rfq_version"], row["supplier_id"], row["dispatch_id"], (previous["version"] + 1) if previous else 1,
         previous["id"] if previous else None, currency, tax_included, tax_rate, incoterm, payment,
         datetime.combine(valid, time(23, 59), tzinfo=timezone.utc), name, note))
    quote_id = cur.fetchone()["id"]
    cur.execute(
        """INSERT INTO quote_line (quote_id, rfq_item_id, unit_price, quantity, quantity_unit, moq, lead_time_days)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (quote_id, row["item_id"], price, row["quantity"], row["quantity_unit"], moq, lead))
    cur.execute("UPDATE rfq_dispatch SET status = 'responded', responded_at = coalesce(responded_at, now()) WHERE id = %s", (row["dispatch_id"],))
    cur.execute("SELECT status FROM rfq WHERE id = %s FOR UPDATE", (row["rfq_id"],))
    if cur.fetchone()["status"] == "sent":
        cur.execute("UPDATE rfq SET status = 'quoted' WHERE id = %s", (row["rfq_id"],))
    record(cur, "project", row["project_id"], "quote.submitted", "supplier", str(row["supplier_id"]),
           {"quote_id": str(quote_id), "version": (previous["version"] + 1) if previous else 1}, row["project_id"])
    return str(quote_id)


def release(cur, quote_id: str, operator: str) -> None:
    cur.execute("""SELECT r.project_id,r.id FROM rfq r JOIN project p ON p.id=r.project_id
                   JOIN quote q ON q.rfq_id=r.id WHERE q.id=%s FOR UPDATE OF p,r""", (quote_id,))
    if cur.fetchone() is None:
        raise AgentError(404, "QUOTE_NOT_FOUND", "The quote was not found.")
    cur.execute("""SELECT q.id FROM quote q JOIN rfq r ON r.id=q.rfq_id
                   LEFT JOIN rfq_dispatch d ON d.id=q.dispatch_id
                   WHERE q.id=%s AND q.rfq_version=r.version AND r.status NOT IN ('cancelled','closed')
                     AND q.status='submitted' AND q.valid_until>clock_timestamp()
                     AND (d.merchant_state IS NULL OR (d.merchant_state='quoted'
                          AND q.merchant_revision=d.merchant_revision))""", (quote_id,))
    if cur.fetchone() is None:
        raise AgentError(409, "NOT_RELEASABLE", "Only a current, valid and unconflicted quote can be released.")
    cur.execute("""UPDATE quote SET released_at = now(), released_by = %s WHERE id = %s AND released_at IS NULL
                   RETURNING rfq_id""", (operator, quote_id))
    row = cur.fetchone()
    if row is None:
        raise AgentError(409, "NOT_RELEASABLE", "This quote is already released or does not exist.")
    cur.execute("SELECT project_id FROM rfq WHERE id = %s", (row["rfq_id"],))
    project_id = cur.fetchone()["project_id"]
    record(cur, "project", project_id, "quote.released", "operator", operator, {"quote_id": quote_id}, project_id)
    notify.enqueue_for_project(cur, project_id, "quote_released")
