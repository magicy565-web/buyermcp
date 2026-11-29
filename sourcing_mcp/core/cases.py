"""
Buyer-facing case facade over the core domain: anonymous visitor sessions, chat, case drafts,
confirmation into project + RFQ + approval request, and the case view the site plugin renders.
A draft costs nothing; a project/RFQ exists only after the buyer confirms.
"""
import hashlib
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from psycopg.types.json import Jsonb

from . import extract, matching, security
from .events import AgentError, record

SESSION_TTL = timedelta(days=30)
DRAFT_TTL = timedelta(hours=1)
QUOTE_WINDOW = timedelta(days=7)
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
BUYER_STATUSES = ("created", "under_review", "sent", "quote_received", "no_match", "declined", "closed")


def now() -> datetime:
    return datetime.now(timezone.utc)


def _money(value: Optional[Decimal]) -> Optional[str]:
    """At least two decimals, never scientific notation: 18.5 -> "18.50", 0.125 -> "0.125"."""
    if value is None:
        return None
    normalized = value.normalize()
    return format(normalized.quantize(Decimal("0.01")) if normalized.as_tuple().exponent > -2 else normalized, "f")


def iso(value: Optional[datetime]) -> Optional[str]:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if value else None


# ---------------------------------------------------------------- sites and sessions

def authenticate_site(cur, slug: str, token: str) -> dict:
    cur.execute("SELECT id, slug, name, status, service_token_hash, webhook_url FROM site WHERE slug = %s", (slug,))
    site = cur.fetchone()
    if site is None or not token or not security.same(bytes(site["service_token_hash"]), security.token_hash(token)):
        raise AgentError(401, "UNAUTHORIZED", "Service authentication is required.")
    if site["status"] != "active":
        raise AgentError(403, "SITE_PAUSED", "This site is not accepting requests.")
    return site


def create_session(cur, site: dict, page_url: str, locale: str) -> str:
    cur.execute("INSERT INTO buyer_org (legal_name, country) VALUES (%s, 'ZZ') RETURNING id", ("Anonymous buyer via " + site["slug"],))
    org = cur.fetchone()["id"]
    cur.execute(
        """INSERT INTO agent (buyer_org_id, oauth_client_id, display_name, scopes)
           VALUES (%s, 'site:' || %s || ':' || gen_random_uuid(), %s, '{read,draft,submit_rfq}') RETURNING id""",
        (org, site["slug"], "Buyer agent on " + site["name"]))
    agent = cur.fetchone()["id"]
    cur.execute(
        """INSERT INTO visitor_session (site_id, buyer_org_id, agent_id, page_url, locale, expires_at)
           VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
        (site["id"], org, agent, page_url, locale, now() + SESSION_TTL))
    session_id = cur.fetchone()["id"]
    record(cur, "buyer_org", org, "buyer_org.registered", "system", "site:" + site["slug"], {"anonymous": True})
    return str(session_id)


def get_session(cur, site: dict, session_id: Optional[str]) -> dict:
    if not session_id or not UUID.match(session_id):
        raise AgentError(401, "SESSION_EXPIRED", "This conversation expired. Start a new one.")
    cur.execute("SELECT * FROM visitor_session WHERE id = %s AND site_id = %s AND expires_at > clock_timestamp()", (session_id, site["id"]))
    session = cur.fetchone()
    if session is None:
        raise AgentError(401, "SESSION_EXPIRED", "This conversation expired. Start a new one.")
    cur.execute("SELECT 1 FROM agent WHERE id=%s AND buyer_org_id=%s AND status='active'", (session["agent_id"], session["buyer_org_id"]))
    if cur.fetchone() is None:
        raise AgentError(403, "AGENT_INACTIVE", "This buyer agent is not active.")
    return session


def add_message(cur, session_id, role: str, kind: str, text: str, draft_id=None, project_id=None) -> None:
    cur.execute("INSERT INTO agent_message (session_id, role, kind, text, draft_id, project_id) VALUES (%s,%s,%s,%s,%s,%s)",
                (session_id, role, kind, text, draft_id, project_id))


# ---------------------------------------------------------------- drafts

def _draft_status(draft: dict) -> str:
    if draft["status"] == "open" and draft["expires_at"] <= now():
        return "expired"
    return draft["status"]


def draft_view(draft: dict) -> dict:
    return {
        "id": str(draft["id"]), "revision": draft["revision"], "status": _draft_status(draft),
        "expires_at": iso(draft["expires_at"]), "case_id": str(draft["project_id"]) if draft["project_id"] else None,
        "page_path": draft["page_path"],
        "product": {"name": draft["product"].get("name", ""), "title": draft["product"].get("title", "")},
        "fields": draft["fields"], "open_questions": draft["open_questions"],
    }


def get_draft(cur, session_id, draft_id: str, lock: bool = False) -> Optional[dict]:
    if not UUID.match(draft_id or ""):
        return None
    cur.execute("SELECT * FROM case_draft WHERE id = %s AND session_id = %s" + (" FOR UPDATE" if lock else ""), (draft_id, session_id))
    return cur.fetchone()


def _open_draft(cur, session_id) -> Optional[dict]:
    cur.execute("SELECT * FROM case_draft WHERE session_id = %s AND status = 'open' AND expires_at > now()", (session_id,))
    return cur.fetchone()


def _create_draft(cur, session_id, page_path: str, product: dict, fields: dict, open_questions: list) -> dict:
    cur.execute("UPDATE case_draft SET status = 'superseded', updated_at = now() WHERE session_id = %s AND status = 'open'", (session_id,))
    cur.execute(
        """INSERT INTO case_draft (session_id, page_path, product, fields, open_questions, expires_at)
           VALUES (%s, %s, %s, %s, %s, %s) RETURNING *""",
        (session_id, page_path, Jsonb(product), Jsonb(fields), Jsonb(open_questions), now() + DRAFT_TTL))
    return cur.fetchone()


def _answer_from_evidence(text: str, context: Optional[dict]) -> str:
    words = set(re.findall(r"[a-z0-9\u4e00-\u9fff]{3,}", text.lower()))
    scored = []
    for item in (context or {}).get("evidence", []):
        haystack = (item.get("claim", "") + " " + item.get("value", "")).lower()
        score = sum(1 for word in words if word in haystack)
        if score:
            scored.append((score, item))
    scored.sort(key=lambda pair: -pair[0])
    if not scored:
        return ("I can answer from the facts published on this page, and I can draft a sourcing request for you. "
                "Tell me the quantity, what it is for and where it should go.")
    lines = [f"{item['claim']}: {item['value']}" + (f" ({item['status'].replace('-', ' ')})" if item.get("status") else "") for _, item in scored[:2]]
    return "From the published record: " + " ".join(lines) + " Price, minimum order and lead time are not confirmed until a supplier quotes."


def handle_chat(cur, session: dict, message: str, context: Optional[dict], *, start_new: bool = False) -> dict:
    session_id = session["id"]
    add_message(cur, session_id, "user", "text", message)
    current = _open_draft(cur, session_id)
    product_name = (context.get("product_name") or context.get("title", "")) if context else ""
    pending_context = session["pending"].get("_context", {})
    prior_name = current["product"].get("name") if current else pending_context.get("name")
    prior_path = current["page_path"] if current else pending_context.get("page_path")
    product_changed = bool(context and prior_name and (
        prior_path != context.get("page_path") or prior_name != product_name))
    if start_new or product_changed:
        # A new procurement intent must not inherit an unrelated draft's quantity
        # or destination. Confirmed Cases stay in the same visitor history.
        cur.execute("UPDATE case_draft SET status='superseded', updated_at=now() WHERE session_id=%s AND status='open'", (session_id,))
        cur.execute("UPDATE visitor_session SET pending='{}' WHERE id=%s", (session_id,))
        current, pending = None, {}
    else:
        pending = extract.sanitize(session["pending"])
    known = {**pending, **(current["fields"] if current else {})}
    extracted, model_status = extract.extract_with_status(message, product_name, known)
    intends = bool(extracted) or bool(extract.BUY_INTENT.search(message)) or current is not None or bool(pending)
    capabilities = {"model": model_status["configured"], "model_status": model_status, "drafts": True, "cases": True}
    chinese = session.get("locale", "").lower().startswith("zh")

    if not intends or context is None:
        answer = _answer_from_evidence(message, context) if context else (
            "Open a product article first so I can attach its specification, then tell me what you need.")
        if chinese and not context:
            answer = "请先填写产品名称或规格，再告诉我采购数量、单位和收货地。"
        elif chinese and context and not context.get("evidence"):
            answer = "请告诉我采购数量、单位和收货地，我会整理成可编辑的需求草稿。价格和交期需要商家报价确认。"
        add_message(cur, session_id, "assistant", "text", answer)
        return {"answer": answer, "capabilities": capabilities}

    merged = {**known, **extracted}
    missing = [key for key in ("quantity", "destination") if not merged.get(key)]
    if missing:
        pending = {**merged, "_context": {"name": product_name, "title": context.get("title", ""),
                                          "page_path": context["page_path"]}}
        cur.execute("UPDATE visitor_session SET pending = %s WHERE id = %s", (Jsonb(pending), session_id))
        question = ("How much do you need, and in what unit? For example, 200 m." if missing[0] == "quantity"
                    else "Where should it be delivered? A city or country is enough.")
        if chinese:
            question = "需要多少数量、什么单位？例如：200 米。" if missing[0] == "quantity" else "希望送到哪里？填写城市或国家即可。"
        add_message(cur, session_id, "assistant", "clarify", question)
        return {"answer": question, "clarify": {"field": missing[0]}, "capabilities": capabilities}

    open_questions = [{"id": item["id"], "label": item["label"]} for item in context.get("unconfirmed", [])[:3]]
    if merged.get("sample_request") and not any(q["id"] == "samples" for q in open_questions):
        open_questions.insert(0, {"id": "samples", "label": "Sample availability and charges"})
    product = {key: context.get(key) for key in ("product_id", "supplier_id", "knowledge_revision")}
    product.update({"name": product_name, "title": context.get("title", "")})
    if current and current["fields"] == merged and current["page_path"] == context["page_path"] and current["product"] == product:
        draft = current
    else:
        draft = _create_draft(cur, session_id, context["page_path"], product, merged, open_questions)
    cur.execute("UPDATE visitor_session SET pending = '{}' WHERE id = %s", (session_id,))
    note = " Sample availability still needs confirmation." if merged.get("sample_request") else " Price and lead time stay unconfirmed until a supplier quotes."
    answer = "I've drafted the request." + note + " Review it, then create the case or edit the details."
    if chinese:
        note = "样品是否可提供及费用仍待商家确认。" if merged.get("sample_request") else "价格和交期仍待商家报价确认。"
        answer = "需求草稿已整理好。" + note + "请核对或修改内容，再确认创建采购项目。"
    add_message(cur, session_id, "assistant", "draft", answer, draft_id=draft["id"])
    return {"answer": answer, "draft": draft_view(draft), "capabilities": capabilities}


def edit_draft(cur, session: dict, draft_id: str, revision: int, supplied: dict) -> dict:
    draft = get_draft(cur, session["id"], draft_id, lock=True)
    if draft is None:
        raise AgentError(404, "DRAFT_NOT_FOUND", "The draft was not found.")
    clear_application = supplied.get("application") == ""
    if clear_application:
        supplied = {key: value for key, value in supplied.items() if key != "application"}
    changes = extract.sanitize(supplied)
    if any(key not in changes for key in supplied):
        raise AgentError(422, "INVALID_FIELD", "Check the quantity, unit and destination.")
    if "quantity" in supplied and "unit" not in supplied:
        changes["unit"] = draft["fields"]["unit"]
    merged = {**draft["fields"], **changes}
    if clear_application:
        merged.pop("application", None)
    if _draft_status(draft) != "open":
        raise AgentError(409, "DRAFT_NOT_EDITABLE", "This draft can no longer be edited.")
    if draft["revision"] != revision:
        raise AgentError(409, "DRAFT_CHANGED", "The draft changed. Review it before editing.")
    cur.execute("""UPDATE case_draft SET fields = %s, revision = revision + 1, updated_at = now(), expires_at = %s
                   WHERE id = %s RETURNING *""", (Jsonb(merged), now() + DRAFT_TTL, draft["id"]))
    return draft_view(cur.fetchone())


def confirm_draft(cur, session: dict, draft_id: str, revision: int, key: str) -> tuple[dict, dict, bool]:
    """Row lock serializes concurrent confirmations; the loser sees 'confirmed' and replays."""
    draft = get_draft(cur, session["id"], draft_id, lock=True)
    if draft is None:
        raise AgentError(404, "DRAFT_NOT_FOUND", "The draft was not found.")
    status = _draft_status(draft)
    if status == "confirmed":
        if draft["revision"] != revision:
            raise AgentError(409, "DRAFT_CHANGED", "The draft changed. Review it before confirming.")
        return case_view(cur, draft["project_id"]), draft_view(draft), False
    if status == "superseded":
        raise AgentError(409, "DRAFT_SUPERSEDED", "A newer draft replaced this one. Review the latest draft.")
    if status == "expired":
        raise AgentError(410, "DRAFT_EXPIRED", "This draft expired. Describe the request again.")
    if draft["revision"] != revision:
        raise AgentError(409, "DRAFT_CHANGED", "The draft changed. Review it before confirming.")

    fields, product = draft["fields"], draft["product"]
    title = product.get("name") or product.get("title") or "Sourcing request"
    cur.execute(
        """INSERT INTO project (buyer_org_id, title, created_by_agent_id, site_id, session_id, source_page_path, product_snapshot, requirements)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, created_at""",
        (session["buyer_org_id"], title, session["agent_id"], session["site_id"], session["id"], draft["page_path"], Jsonb(product), Jsonb(fields)))
    project = cur.fetchone()
    from .merchant_qualification import enabled as merchant_enabled
    if merchant_enabled():
        categories, matches = [], []
        cur.execute("UPDATE project SET sourcing_mode='merchant_agent' WHERE id=%s", (project["id"],))
    else:
        categories, matches = matching.find(cur, product, fields)
    cur.execute(
        """INSERT INTO rfq (project_id, buyer_org_id, created_by_agent_id, title, category, delivery_city, quote_deadline, notes_original)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
        (project["id"], session["buyer_org_id"], session["agent_id"], f"{title}: {fields['quantity']:g} {fields['unit']}",
         categories[0] if categories else "general", fields["destination"], now() + QUOTE_WINDOW, fields.get("application")))
    rfq_id = cur.fetchone()["id"]
    notes = "; ".join(filter(None, ["Buyer asks about samples" if fields.get("sample_request") else None,
                                    *[q["label"] for q in draft["open_questions"]]]))
    cur.execute(
        """INSERT INTO rfq_item (rfq_id, line_no, part_name, material, quantity, quantity_unit, notes_original)
           VALUES (%s, 1, %s, %s, %s, %s, %s)""",
        (rfq_id, title, title, fields["quantity"], fields["unit"], notes or None))
    cur.execute("UPDATE rfq SET status = 'pending_approval' WHERE id = %s", (rfq_id,))
    _save_revision(cur, rfq_id, 1, title, product, fields)
    cur.execute(
        """INSERT INTO rfq_approval (rfq_id, rfq_version, requested_by_agent_id, supplier_ids, buyer_note, match_details)
           VALUES (%s, 1, %s, %s::uuid[], %s, %s)""",
        (rfq_id, session["agent_id"], [m["supplier_id"] for m in matches], fields.get("application"), Jsonb(matches)))
    key_hash = hashlib.sha256(key.encode()).digest()
    cur.execute("""UPDATE case_draft SET status = 'confirmed', project_id = %s, idempotency_key_hash = %s, updated_at = now()
                   WHERE id = %s RETURNING *""", (project["id"], key_hash, draft["id"]))
    confirmed = cur.fetchone()
    actor = str(session["agent_id"])
    record(cur, "project", project["id"], "project.created", "agent", actor, {"source_page": draft["page_path"]}, project["id"])
    record(cur, "project", project["id"], "rfq.submitted_for_approval", "agent", actor,
           {"rfq_id": str(rfq_id), "matched": len(matches)}, project["id"])
    created_text = "采购项目已创建。" if session.get("locale", "").lower().startswith("zh") else "Case created."
    add_message(cur, session["id"], "assistant", "case", created_text, draft_id=draft["id"], project_id=project["id"])
    return case_view(cur, project["id"]), draft_view(confirmed), True


# ---------------------------------------------------------------- the buyer's case view

def _save_revision(cur, rfq_id, version, title, product, requirements):
    cur.execute("""INSERT INTO rfq_revision(rfq_id,version,snapshot)
                   VALUES (%s,%s,%s)""",
                (rfq_id, version, Jsonb({"title": title, "product": product, "requirements": requirements})))


def update_case(cur, session, case_id, expected_version, fields):
    """Amend intent explicitly; all earlier disclosures/quotes remain historical."""
    from .merchant_protocol import text_field
    allowed = {"product_description", "quantity", "unit", "destination", "application", "sample_request"}
    if type(expected_version) is not int or expected_version < 1 or not isinstance(fields, dict) or not fields or set(fields) - allowed:
        raise AgentError(422, "INVALID_CASE_UPDATE", "Supply a current version and supported requirement fields.")
    if not UUID.match(str(case_id)):
        raise AgentError(404, "CASE_NOT_FOUND", "The case was not found.")
    cur.execute("""SELECT p.*,r.id AS rfq_id,r.version,r.status AS rfq_status
                   FROM project p JOIN rfq r ON r.project_id=p.id
                   WHERE p.id=%s AND p.session_id=%s AND p.site_id=%s AND p.buyer_org_id=%s
                   FOR UPDATE OF p,r""", (case_id, session["id"], session["site_id"], session["buyer_org_id"]))
    row = cur.fetchone()
    if not row:
        raise AgentError(404, "CASE_NOT_FOUND", "The case was not found.")
    if row["version"] != expected_version:
        raise AgentError(409, "CASE_CHANGED", "Read the current case version before editing it.")
    if row["status"] != "active" or row["rfq_status"] not in {"pending_approval", "approved", "sent", "quoted"}:
        raise AgentError(409, "CASE_NOT_EDITABLE", "This case cannot be amended in its current state.")
    cur.execute("""SELECT 1 FROM rfq_dispatch WHERE rfq_id=%s AND
                   (merchant_state IN ('sending','delivery_unknown') OR
                    (qualification_id IS NULL AND status IN ('queued','sent','opened')))
                   LIMIT 1""", (row["rfq_id"],))
    if cur.fetchone():
        raise AgentError(409, "DELIVERY_UNRESOLVED", "Reconcile the outstanding delivery before changing requirements.")
    current = row["requirements"] or {}
    changes = {key: value for key, value in fields.items() if key != "product_description"}
    cleaned = extract.sanitize({**current, **changes})
    clear_application = "application" in changes and changes["application"] == ""
    required_changes = set(changes) - ({"application"} if clear_application else set())
    if "unit" in changes and (not isinstance(changes["unit"], str) or changes["unit"].lower() not in extract.UNITS):
        raise AgentError(422, "INVALID_REQUIREMENTS", "Choose a supported quantity unit.")
    if not {"quantity", "unit", "destination"} <= set(cleaned) or any(key not in cleaned for key in required_changes):
        raise AgentError(422, "INVALID_REQUIREMENTS", "Review the quantity, unit, destination and optional fields.")
    quantity = Decimal(str(cleaned["quantity"]))
    if quantity.as_tuple().exponent < -6:
        raise AgentError(422, "INVALID_REQUIREMENTS", "Quantity supports at most six decimal places.")
    product = dict(row["product_snapshot"] or {})
    title = product.get("name") or product.get("title") or row["title"]
    if "product_description" in fields:
        try:
            title = text_field(fields["product_description"], "product description", 4000).strip()
        except ValueError:
            raise AgentError(422, "INVALID_REQUIREMENTS", "Enter a valid product description.") from None
        product["name"] = title
    if cleaned == current and product == row["product_snapshot"]:
        return case_view(cur, case_id)
    version = row["version"] + 1
    cur.execute("""UPDATE project SET title=%s,product_snapshot=%s,requirements=%s,buyer_reason=NULL WHERE id=%s""",
                (title, Jsonb(product), Jsonb(cleaned), case_id))
    cur.execute("""UPDATE rfq SET version=%s,status='pending_approval',title=%s,delivery_city=%s,
                   notes_original=%s,quote_deadline=%s,updated_at=clock_timestamp() WHERE id=%s""",
                (version, f"{title}: {cleaned['quantity']:g} {cleaned['unit']}", cleaned["destination"],
                 cleaned.get("application"), now() + QUOTE_WINDOW, row["rfq_id"]))
    cur.execute("""UPDATE rfq_item SET part_name=%s,material=%s,quantity=%s,quantity_unit=%s
                   WHERE rfq_id=%s AND line_no=1""", (title, title, quantity, cleaned["unit"], row["rfq_id"]))
    _save_revision(cur, row["rfq_id"], version, title, product, cleaned)
    cur.execute("UPDATE merchant_qualification SET state='stale' WHERE rfq_id=%s AND rfq_version<%s", (row["rfq_id"], version))
    cur.execute("""UPDATE rfq_dispatch SET merchant_state='stale',failure_reason='rfq_amended'
                   WHERE rfq_id=%s AND qualification_id IS NOT NULL AND rfq_version<%s""", (row["rfq_id"], version))
    cur.execute("UPDATE quote SET status='superseded' WHERE rfq_id=%s AND status IN ('submitted','expired')", (row["rfq_id"],))
    cur.execute("""INSERT INTO rfq_approval(rfq_id,rfq_version,requested_by_agent_id,supplier_ids,buyer_note,match_details)
                   VALUES (%s,%s,%s,'{}',%s,'[]')""", (row["rfq_id"], version, session["agent_id"], cleaned.get("application")))
    record(cur, "project", case_id, "rfq.amended", "agent", str(session["agent_id"]),
           {"rfq_id": str(row["rfq_id"]), "previous_version": row["version"], "version": version,
            "snapshot": {"product": product, "requirements": cleaned}}, case_id)
    return case_view(cur, case_id)

def case_view(cur, project_id) -> dict:
    cur.execute(
        """SELECT p.id, p.created_at, p.product_snapshot, p.requirements, p.buyer_reason, p.status AS project_status,
                  p.sourcing_mode, r.id AS rfq_id, r.status AS rfq_status, r.version
           FROM project p JOIN rfq r ON r.project_id = p.id WHERE p.id = %s ORDER BY r.created_at LIMIT 1""", (project_id,))
    row = cur.fetchone()
    cur.execute("SELECT decision, supplier_ids FROM rfq_approval WHERE rfq_id = %s ORDER BY created_at DESC LIMIT 1", (row["rfq_id"],))
    approval = cur.fetchone()
    cur.execute(
        """SELECT d.id, d.status, d.merchant_state, d.rfq_version, d.link_expires_at, coalesce(s.name_en, s.legal_name_zh) AS supplier_name
           FROM rfq_dispatch d JOIN supplier s ON s.id = d.supplier_id WHERE d.rfq_id = %s ORDER BY d.created_at""", (row["rfq_id"],))
    dispatches = cur.fetchall()
    cur.execute(
        """SELECT q.id, q.currency, q.incoterm, q.valid_until, q.payment_terms, q.supplier_note_original,
                  q.submitted_at, q.status, q.version, q.rfq_version, q.merchant_quote_id, q.merchant_revision,
                  q.tax_included, q.tax_rate, q.quoted_by_name, coalesce(s.name_en, s.legal_name_zh) AS supplier_name,
                  l.unit_price, l.moq, l.lead_time_days
           FROM quote q JOIN supplier s ON s.id = q.supplier_id
           LEFT JOIN rfq_dispatch d ON d.id=q.dispatch_id
           JOIN LATERAL (SELECT * FROM quote_line WHERE quote_id = q.id ORDER BY id LIMIT 1) l ON true
           WHERE q.rfq_id = %s AND q.rfq_version=%s AND q.released_at IS NOT NULL AND q.status IN ('submitted','expired')
             AND (d.merchant_state IS NULL OR d.merchant_state NOT IN ('conflict','stale'))
           ORDER BY q.supplier_id, q.version DESC""", (row["rfq_id"], row["version"]))
    quotes = cur.fetchall()
    if row["rfq_status"] == "cancelled":
        status = "declined"
    elif row["rfq_status"] == "closed" or row["project_status"] == "closed":
        status = "closed"
    elif quotes:
        status = "quote_received"
    elif any(d["status"] in ("sent", "opened", "responded") and d["rfq_version"] == row["version"] for d in dispatches):
        status = "sent"
    elif row["rfq_status"] == "pending_approval" and approval and approval["decision"] == "pending" and not approval["supplier_ids"]:
        status = "under_review" if row["sourcing_mode"] == "merchant_agent" else "no_match"
    elif row["rfq_status"] == "draft":
        status = "created"
    else:
        status = "under_review"
    cur.execute("""SELECT id,status,scopes,supplier_limit,valid_from,valid_until,
                          (status='active' AND revoked_at IS NULL AND valid_from<=clock_timestamp()
                           AND valid_until>clock_timestamp()) AS active_now
                   FROM agent_mandate WHERE project_id=%s ORDER BY created_at DESC LIMIT 50""", (project_id,))
    mandates = cur.fetchall()
    cur.execute("""SELECT id,rfq_version,supplier_id,agent_id,state,result,finished_at
                   FROM merchant_qualification WHERE project_id=%s ORDER BY created_at DESC LIMIT 50""", (project_id,))
    qualifications = cur.fetchall()
    product = row["product_snapshot"] or {}
    return {
        "id": str(row["id"]), "status": status, "created_at": iso(row["created_at"]),
        "version": row["version"], "rfq_id": str(row["rfq_id"]),
        "mandates": [{"mandate_id": str(m["id"]), "status": m["status"], "active": m["active_now"],
                      "scopes": m["scopes"], "supplier_limit": m["supplier_limit"],
                      "valid_until": iso(m["valid_until"])} for m in mandates],
        "qualification_results": [{"qualification_id": str(q["id"]), "rfq_version": q["rfq_version"],
                                   "supplier_id": str(q["supplier_id"]), "agent_id": q["agent_id"],
                                   "recorded_status": q["state"], "result": q["result"],
                                   "received_at": iso(q["finished_at"])} for q in qualifications],
        "product": {"name": product.get("name", ""), "title": product.get("title", "")},
        "fields": row["requirements"], "outreach": "merchant_agent" if row["sourcing_mode"] == "merchant_agent" else "email",
        "matched_count": len(approval["supplier_ids"]) if approval else 0,
        "reason": row["buyer_reason"],
        "requests": [{"id": str(d["id"]), "supplier_name": d["supplier_name"], "status": d["status"],
                      "merchant_status": d["merchant_state"], "rfq_version": d["rfq_version"],
                      "deadline": iso(d["link_expires_at"]) or ""} for d in dispatches],
        "quotes": sorted([{
            "id": str(q["id"]), "supplier_name": q["supplier_name"], "currency": q["currency"],
            "version": q["version"], "rfq_version": q["rfq_version"], "merchant_quote_id": q["merchant_quote_id"],
            "merchant_revision": q["merchant_revision"], "tax_included": q["tax_included"],
            "tax_rate": str(q["tax_rate"]) if q["tax_rate"] is not None else None, "quoted_by_name": q["quoted_by_name"],
            "unit_price": _money(q["unit_price"]),
            "moq": float(q["moq"]) if q["moq"] is not None else None, "lead_time_days": q["lead_time_days"],
            "trade_term": q["incoterm"] or "OTHER", "valid_until": iso(q["valid_until"]),
            "is_expired": q["status"] == "expired" or q["valid_until"] < now(),
            "payment_terms": q["payment_terms"], "notes": q["supplier_note_original"], "submitted_at": iso(q["submitted_at"]),
        } for q in quotes], key=lambda item: item["submitted_at"], reverse=True),
    }


def session_case(cur, session: dict, case_id: str) -> dict:
    if not UUID.match(case_id or ""):
        raise AgentError(404, "CASE_NOT_FOUND", "The case was not found.")
    cur.execute("SELECT id FROM project WHERE id = %s AND session_id = %s", (case_id, session["id"]))
    if cur.fetchone() is None:
        raise AgentError(404, "CASE_NOT_FOUND", "The case was not found.")
    return case_view(cur, case_id)


def session_state(cur, session: dict) -> dict:
    cur.execute("SELECT * FROM agent_message WHERE session_id = %s ORDER BY seq LIMIT 200", (session["id"],))
    messages = cur.fetchall()
    cur.execute("SELECT * FROM case_draft WHERE session_id = %s ORDER BY created_at", (session["id"],))
    drafts = cur.fetchall()
    return {
        "session_expires_at": iso(session["expires_at"]),
        "pending": {"fields": extract.sanitize(session["pending"]),
                    "product": {key: session["pending"].get("_context", {}).get(key, "") for key in ("name", "title")},
                    "page_path": session["pending"].get("_context", {}).get("page_path", "")},
        "messages": [{"id": m["seq"], "role": m["role"], "kind": m["kind"], "text": m["text"],
                      "draft_id": str(m["draft_id"]) if m["draft_id"] else None,
                      "case_id": str(m["project_id"]) if m["project_id"] else None} for m in messages],
        "drafts": {str(d["id"]): draft_view(d) for d in drafts},
        "cases": {str(d["project_id"]): case_view(cur, d["project_id"]) for d in drafts if d["project_id"]},
    }
