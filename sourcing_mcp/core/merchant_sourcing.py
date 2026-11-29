"""Authorized merchant RPC on the canonical PostgreSQL RFQ/dispatch/quote path.

Public operations are deliberately split into claim, network, and finish.
The caller commits each short transaction; no database lock spans a merchant
call. An uncertain send can only be reconciled at its original endpoint and ID.
"""
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from psycopg.types.json import Jsonb

from . import cases, merchant_qualification as qualification, notify
from .events import AgentError, record
from .merchant_protocol import validate_snapshot
from .merchant_transport import https_rpc, load_agents

TRACK_LEASE = timedelta(seconds=30)
PREVIEW_TTL = timedelta(minutes=10)


def _owned(cur, session, project_id, dispatch_id, *, lock=False):
    cur.execute("""SELECT d.*, r.project_id, r.status AS rfq_status,
                          r.version AS current_rfq_version,
                          (SELECT count(*) FROM quote q WHERE q.dispatch_id=d.id
                           AND q.merchant_revision=d.merchant_revision AND q.status='submitted'
                           AND q.valid_until>clock_timestamp()) AS reviewable_quotes,
                          (SELECT count(*) FROM quote q WHERE q.dispatch_id=d.id
                           AND q.merchant_revision=d.merchant_revision AND q.status='submitted'
                           AND q.valid_until>clock_timestamp() AND q.released_at IS NOT NULL) AS released_quotes,
                          coalesce(s.name_en,s.legal_name_zh) AS merchant_name
                   FROM rfq_dispatch d JOIN rfq r ON r.id=d.rfq_id
                   JOIN project p ON p.id=r.project_id JOIN supplier s ON s.id=d.supplier_id
                   WHERE d.id=%s AND p.id=%s AND p.session_id=%s AND p.site_id=%s
                     AND p.buyer_org_id=%s AND d.qualification_id IS NOT NULL"""
                + (" FOR UPDATE OF d" if lock else ""),
                (qualification._uuid(dispatch_id), qualification._uuid(project_id), session["id"],
                 session["site_id"], session["buyer_org_id"]))
    row = cur.fetchone()
    if not row:
        raise AgentError(404, "MERCHANT_REQUEST_NOT_FOUND", "The merchant request was not found.")
    return row


def _view(row):
    snapshot = row["merchant_snapshot"] or {}
    review = None
    if snapshot.get("quotes"):
        if row["merchant_state"] in {"conflict", "stale"} or not row["reviewable_quotes"]:
            review = "unavailable"
        elif row["released_quotes"] == row["reviewable_quotes"]:
            review = "released"
        else:
            review = "partially_released" if row["released_quotes"] else "required"
    # Raw commercial offers are reviewed through the existing operator console.
    # Buyer tools may read clarification questions, never unreleased prices.
    return {
        "dispatch_id": str(row["id"]), "request_id": str(row["id"]),
        "case_id": str(row["project_id"]), "rfq_version": row["rfq_version"],
        "qualification_id": str(row["qualification_id"]),
        "supplier_id": str(row["supplier_id"]), "agent_id": row["merchant_agent_id"],
        "merchant_name": row["merchant_name"], "status": row["merchant_state"],
        "confirmation_hash": row["confirmation_hash"],
        "expires_at": cases.iso(row["preview_expires_at"]), "payload": row["merchant_payload"],
        "revision": row["merchant_revision"], "questions": snapshot.get("questions", []),
        "quote_count": len(snapshot.get("quotes", [])),
        "quote_review": review,
        "attempts": row["merchant_attempts"], "last_error": row["failure_reason"],
    }


def get(cur, session, project_id, dispatch_id):
    return _view(_owned(cur, session, project_id, dispatch_id))


def list_agents(cur, session, project_id, mandate_id, registry=None):
    """Return authorized enrolled agents. Discovery makes no merchant request."""
    qualification._enabled()
    cases.session_case(cur, session, project_id)
    registry = registry or load_agents
    try:
        agents = registry()
    except (ValueError, TypeError):
        raise AgentError(503, "MERCHANT_REGISTRY_INVALID", "Merchant enrollment is unavailable.") from None
    found = []
    for agent in agents.values():
        try:
            binding, _, _, name = qualification._context(
                cur, session, project_id, agent["supplier_id"], mandate_id, lambda: agents)
        except AgentError as error:
            if error.status == 403:
                continue
            raise
        cur.execute("""SELECT id,state,result,binding_hash FROM merchant_qualification
                       WHERE project_id=%s AND supplier_id=%s AND mandate_id=%s AND rfq_version=%s
                       ORDER BY created_at DESC LIMIT 1""",
                    (project_id, binding["supplier_id"], mandate_id, binding["rfq_version"]))
        existing = cur.fetchone()
        current = existing and existing["binding_hash"] == qualification._digest(binding)
        found.append({"supplier_id": binding["supplier_id"], "agent_id": agent["agent_id"],
                      "merchant_name": name, "qualification_id": str(existing["id"]) if existing else None,
                      "status": existing["state"] if current else ("stale" if existing else "unqualified"),
                      "evidence": (existing["result"] or {}).get("evidence", []) if current else []})
    return {"case_id": str(project_id), "agents": found, "discovery": "authorized_private_network"}


def _qualified(cur, session, project_id, qualification_id, registry):
    row = qualification._owned(cur, session, project_id, qualification_id)
    binding, _, _, _ = qualification._context(cur, session, project_id, row["supplier_id"],
                                              row["mandate_id"], registry)
    if row["state"] != "match" or qualification._digest(binding) != row["binding_hash"]:
        raise AgentError(409, "QUALIFICATION_REQUIRED", "A current merchant capability confirmation is required.")
    return row


def approve(cur, project_id, operator, supplier_ids, registry=None):
    """Operator approves only current, evidence-backed candidates; no egress."""
    qualification._enabled()
    if not supplier_ids or len(supplier_ids) > 50 or len(set(supplier_ids)) != len(supplier_ids):
        raise AgentError(422, "NO_SUPPLIERS", "Select distinct qualified merchants.")
    supplier_ids = [qualification._uuid(value) for value in supplier_ids]
    cur.execute("""SELECT v.*,r.id AS rfq_id,r.version AS rfq_version,r.status AS rfq_status
                   FROM project p JOIN visitor_session v ON v.id=p.session_id
                   JOIN rfq r ON r.project_id=p.id WHERE p.id=%s FOR UPDATE OF p,r""", (project_id,))
    session = cur.fetchone()
    if not session:
        raise AgentError(404, "CASE_NOT_FOUND", "The case was not found.")
    if session["rfq_status"] != "pending_approval":
        raise AgentError(409, "NOT_PENDING", "This request is not waiting for approval.")
    for supplier_id in supplier_ids:
        cur.execute("""SELECT id FROM merchant_qualification WHERE project_id=%s AND supplier_id=%s
                       AND rfq_version=%s AND state='match' ORDER BY created_at DESC LIMIT 1""",
                    (project_id, supplier_id, session["rfq_version"]))
        candidate = cur.fetchone()
        if not candidate:
            raise AgentError(422, "QUALIFICATION_REQUIRED", "Every selected merchant needs capability evidence.")
        _qualified(cur, session, project_id, candidate["id"], registry or load_agents)
    cur.execute("""SELECT * FROM rfq_approval WHERE rfq_id=%s AND rfq_version=%s
                   ORDER BY created_at DESC LIMIT 1 FOR UPDATE""", (session["rfq_id"], session["rfq_version"]))
    approval = cur.fetchone()
    if not approval or approval["decision"] != "pending":
        raise AgentError(409, "NOT_PENDING", "This request is not waiting for approval.")
    cur.execute("""UPDATE rfq_approval SET decision='approved',reviewer=%s,decided_at=now(),supplier_ids=%s::uuid[]
                   WHERE id=%s""", (operator, supplier_ids, approval["id"]))
    cur.execute("UPDATE rfq SET status='approved' WHERE id=%s", (session["rfq_id"],))
    cur.execute("UPDATE project SET sourcing_mode='merchant_agent' WHERE id=%s", (project_id,))
    record(cur, "project", project_id, "rfq.merchant_approved", "operator", operator,
           {"approval_id": str(approval["id"]), "rfq_version": session["rfq_version"],
            "supplier_ids": supplier_ids}, project_id)
    notify.enqueue_for_project(cur, project_id, "case_updated")
    return len(supplier_ids)


def _approval(cur, rfq_id, rfq_version, supplier_id):
    cur.execute("""SELECT * FROM rfq_approval WHERE rfq_id=%s AND rfq_version=%s
                   ORDER BY created_at DESC LIMIT 1 FOR SHARE""", (rfq_id, rfq_version))
    approval = cur.fetchone()
    if not approval or approval["decision"] != "approved" or str(supplier_id) not in {
        str(value) for value in approval["supplier_ids"]
    }:
        raise AgentError(409, "APPROVAL_REQUIRED", "An operator must approve this merchant for the current RFQ.")
    return approval


def _binding(context, qualification_id, approval_id):
    payload = {**context["payload"], "case_id": context["project_id"],
               "quantity": context["payload"]["requirements"]["quantity"]}
    return {"authorization": context, "qualification_id": str(qualification_id),
            "approval_id": str(approval_id), "payload": payload}


def _confirmation(binding, nonce):
    return qualification._digest({"binding": binding, "confirmation_nonce": str(nonce)})


def preview(cur, session, project_id, qualification_id, registry=None):
    registry = registry or load_agents
    qualified = _qualified(cur, session, project_id, qualification_id, registry)
    context, _, _, _ = qualification._context(cur, session, project_id, qualified["supplier_id"],
                                              qualified["mandate_id"], registry, operation="request_quote")
    approval = _approval(cur, context["rfq_id"], context["rfq_version"], qualified["supplier_id"])
    binding = _binding(context, qualification_id, approval["id"])
    cur.execute("""SELECT id FROM rfq_dispatch WHERE rfq_id=%s AND rfq_version=%s AND supplier_id=%s
                   AND qualification_id IS NOT NULL""",
                (context["rfq_id"], context["rfq_version"], qualified["supplier_id"]))
    existing = cur.fetchone()
    if existing:
        row = _owned(cur, session, project_id, existing["id"], lock=True)
        if row["merchant_binding"] != binding:
            raise AgentError(409, "REQUEST_ALREADY_BOUND", "This RFQ already has a request bound to this merchant.")
        if row["merchant_state"] in {"prepared", "not_found"} and row["preview_expires_at"] <= cases.now():
            if row["link_expires_at"] and row["link_expires_at"] <= cases.now():
                raise AgentError(409, "RFQ_EXPIRED", "Amend the expired RFQ before requesting a new quotation.")
            expires = min(cases.now() + PREVIEW_TTL, row["link_expires_at"]) if row["link_expires_at"] else cases.now() + PREVIEW_TTL
            nonce = str(uuid4())
            cur.execute("""UPDATE rfq_dispatch SET preview_expires_at=%s,confirmation_nonce=%s,confirmation_hash=%s
                           WHERE id=%s""", (expires, nonce, _confirmation(binding, nonce), row["id"]))
            record(cur, "project", project_id, "merchant.quote_preview_renewed", "agent", str(session["agent_id"]),
                   {"dispatch_id": str(row["id"]), "confirmation_hash": _confirmation(binding, nonce)}, project_id)
            return get(cur, session, project_id, row["id"])
        return _view(row)
    cur.execute("""SELECT quote_deadline FROM rfq WHERE id=%s""", (context["rfq_id"],))
    deadline = cur.fetchone()["quote_deadline"]
    if deadline is not None and deadline <= cases.now():
        raise AgentError(409, "RFQ_EXPIRED", "The RFQ deadline has expired.")
    expires = cases.now() + PREVIEW_TTL
    if deadline is not None:
        expires = min(expires, deadline)
    nonce = str(uuid4())
    cur.execute("""INSERT INTO rfq_dispatch
                   (rfq_id,rfq_version,supplier_id,approval_id,channel,qualification_id,mandate_id,
                    merchant_agent_id,merchant_endpoint_hash,merchant_payload,merchant_binding,
                    confirmation_nonce,confirmation_hash,preview_expires_at,link_expires_at,merchant_state)
                   VALUES (%s,%s,%s,%s,'api',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'prepared') RETURNING id""",
                (context["rfq_id"], context["rfq_version"], qualified["supplier_id"], approval["id"],
                 qualification_id, qualified["mandate_id"], context["agent_id"], context["endpoint_hash"],
                 Jsonb(binding["payload"]), Jsonb(binding), nonce, _confirmation(binding, nonce), expires, deadline))
    dispatch_id = cur.fetchone()["id"]
    record(cur, "project", project_id, "merchant.quote_prepared", "agent", str(session["agent_id"]),
           {"dispatch_id": str(dispatch_id), "rfq_version": context["rfq_version"],
            "binding_hash": qualification._digest(binding)}, project_id)
    return get(cur, session, project_id, dispatch_id)


def _recheck(cur, session, project_id, row, registry, operation):
    context, _, agent, _ = qualification._context(
        cur, session, project_id, row["supplier_id"], row["mandate_id"], registry, operation=operation)
    approval = _approval(cur, context["rfq_id"], context["rfq_version"], row["supplier_id"])
    frozen = row["merchant_binding"]
    if str(approval["id"]) != frozen["approval_id"]:
        raise AgentError(409, "CONFIRMATION_CHANGED", "The RFQ approval changed.")
    if operation == "request_quote":
        same = _confirmation(_binding(context, row["qualification_id"], approval["id"]), row["confirmation_nonce"]) == row["confirmation_hash"]
    else:
        same = qualification.authorization_identity(context) == qualification.authorization_identity(frozen["authorization"])
    if not same:
        raise AgentError(409, "CONFIRMATION_CHANGED", "Case, merchant endpoint or authority changed; review again.")
    return agent


def claim(cur, session, project_id, dispatch_id, confirmation_hash, registry=None):
    qualification._enabled()
    row = _owned(cur, session, project_id, dispatch_id)
    if not isinstance(confirmation_hash, str) or confirmation_hash != row["confirmation_hash"]:
        raise AgentError(409, "CONFIRMATION_CHANGED", "Confirm the exact reviewed RFQ disclosure.")
    if row["merchant_state"] not in {"prepared", "not_found"}:
        return _view(row), None
    agent = _recheck(cur, session, project_id, row, registry or load_agents, "request_quote")
    row = _owned(cur, session, project_id, dispatch_id, lock=True)
    if row["merchant_state"] not in {"prepared", "not_found"}:
        return _view(row), None
    if confirmation_hash != row["confirmation_hash"]:
        raise AgentError(409, "CONFIRMATION_CHANGED", "The preview was renewed; confirm its current hash.")
    if row["preview_expires_at"] <= cases.now():
        raise AgentError(409, "PREVIEW_EXPIRED", "The reviewed RFQ preview has expired.")
    cur.execute("""UPDATE rfq_dispatch SET merchant_state='sending',merchant_attempts=merchant_attempts+1,
                   merchant_updated_at=clock_timestamp(),failure_reason=NULL,
                   merchant_track_token=NULL,merchant_track_started_at=NULL WHERE id=%s""", (dispatch_id,))
    record(cur, "project", project_id, "merchant.quote_confirmed", "agent", str(session["agent_id"]),
           {"dispatch_id": str(dispatch_id), "binding_hash": row["confirmation_hash"],
            "attempt": row["merchant_attempts"] + 1}, project_id)
    cur.execute("""INSERT INTO agent_mandate_event(mandate_id,event_type,actor_type,actor_id,details)
                   VALUES (%s,'used','agent',%s,%s)""",
                (row["mandate_id"], str(session["agent_id"]),
                 Jsonb({"operation": "request_quote", "dispatch_id": str(dispatch_id)})))
    return get(cur, session, project_id, dispatch_id), agent


def claim_track(cur, session, project_id, dispatch_id, registry=None):
    qualification._enabled()
    row = _owned(cur, session, project_id, dispatch_id)
    if row["merchant_state"] == "prepared":
        return _view(row), None
    agent = _recheck(cur, session, project_id, row, registry or load_agents, "get_quote")
    row = _owned(cur, session, project_id, dispatch_id, lock=True)
    recent = cases.now() - TRACK_LEASE
    if (row["merchant_track_token"] and row["merchant_track_started_at"] > recent) or (
        row["merchant_state"] == "sending" and row["merchant_updated_at"] > recent
    ):
        return _view(row), None
    token = str(uuid4())
    cur.execute("""UPDATE rfq_dispatch SET merchant_track_token=%s,
                   merchant_track_started_at=clock_timestamp() WHERE id=%s""", (token, dispatch_id))
    record(cur, "project", project_id, "merchant.quote_tracking", "agent", str(session["agent_id"]),
           {"dispatch_id": str(dispatch_id), "operation": "get_quote"}, project_id)
    # This internal lease is only passed to execute(), never returned by get().
    return {**_view(row), "_track_token": token}, agent


def execute(agent, dispatch, operation="request_quote", rpc=None):
    transport = rpc or https_rpc
    internal = {"_track_token": dispatch.get("_track_token"), "_attempt": dispatch["attempts"]}
    try:
        if operation not in {"request_quote", "get_quote"}:
            raise ValueError("Unsupported merchant operation")
        payload = dispatch["payload"] if operation == "request_quote" else {}
        response = transport(agent, operation, dispatch["dispatch_id"], payload)
        result = validate_snapshot(response, request_id=dispatch["dispatch_id"], agent_id=agent["agent_id"])
        if operation == "request_quote" and result["status"] == "not_found":
            raise ValueError("An intake response cannot be not_found")
        return {**result, **internal}
    except Exception:
        return {"status": "delivery_unknown", **internal}


def _store_quotes(cur, row, snapshot):
    # The project/RFQ lock serializes version allocation, including separate
    # dispatches for this RFQ. Database guards keep all commercial terms immutable.
    cur.execute("""SELECT id,merchant_quote_id,version FROM quote
                   WHERE rfq_id=%s AND supplier_id=%s ORDER BY version DESC""",
                (row["rfq_id"], row["supplier_id"]))
    previous = cur.fetchall()
    version = max((item["version"] for item in previous), default=0)
    prior = {}
    for item in previous:
        prior.setdefault(item["merchant_quote_id"], item["id"])
    cur.execute("""UPDATE quote SET status=%s WHERE dispatch_id=%s AND status IN ('submitted','expired')""",
                ("superseded" if snapshot["status"] == "quoted" else "withdrawn", row["id"]))
    cur.execute("SELECT id,quantity,quantity_unit FROM rfq_item WHERE rfq_id=%s AND line_no=1", (row["rfq_id"],))
    item = cur.fetchone()
    for offer in snapshot["quotes"]:
        version += 1
        valid_until = datetime.fromisoformat(offer["valid_until"])
        status = "expired" if valid_until <= cases.now() else "submitted"
        cur.execute("""INSERT INTO quote
                       (rfq_id,rfq_version,supplier_id,dispatch_id,version,supersedes_id,status,currency,
                        tax_included,tax_rate,incoterm,incoterm_place,payment_terms,valid_until,
                        quoted_by_name,source_channel,supplier_note_original,merchant_quote_id,
                        merchant_revision,merchant_payload)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'api',%s,%s,%s,%s) RETURNING id""",
                    (row["rfq_id"], row["rfq_version"], row["supplier_id"], row["id"], version,
                     prior.get(offer["quote_id"]), status, offer["currency"], offer["tax_included"],
                     Decimal(offer["tax_rate"]) if offer["tax_rate"] is not None else None,
                     offer["trade_term"], offer["incoterm_place"], offer["payment_terms"], valid_until,
                     offer["quoted_by_name"], offer["specification_notes"], offer["quote_id"],
                     snapshot["revision"], Jsonb(offer)))
        quote_id = cur.fetchone()["id"]
        cur.execute("""INSERT INTO quote_line
                       (quote_id,rfq_item_id,unit_price,quantity,quantity_unit,moq,lead_time_days)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (quote_id, item["id"], Decimal(offer["unit_price"]), item["quantity"],
                     item["quantity_unit"], offer["moq"], offer["lead_time_days"]))


def _finish(cur, session, project_id, dispatch_id, result, *, track, registry):
    row = _owned(cur, session, project_id, dispatch_id)
    # Take the same parent locks before the dispatch lock on every completion.
    cur.execute("""SELECT p.id FROM project p JOIN rfq r ON r.project_id=p.id
                   WHERE p.id=%s FOR UPDATE OF p,r""", (project_id,))
    authorized = True
    try:
        _recheck(cur, session, project_id, row, registry, "get_quote" if track else "request_quote")
    except AgentError:
        authorized = False
    row = _owned(cur, session, project_id, dispatch_id, lock=True)
    if track:
        if not result.get("_track_token") or str(row["merchant_track_token"]) != result["_track_token"]:
            return _view(row)
        cur.execute("UPDATE rfq_dispatch SET merchant_track_token=NULL,merchant_track_started_at=NULL WHERE id=%s", (dispatch_id,))
    elif row["merchant_state"] != "sending" or result.get("_attempt") != row["merchant_attempts"]:
        return _view(row)
    if not authorized:
        cur.execute("""UPDATE rfq_dispatch SET merchant_state='stale',failure_reason='authority_changed',
                       merchant_updated_at=clock_timestamp() WHERE id=%s""", (dispatch_id,))
        record(cur, "project", project_id, "merchant.quote_result_quarantined", "system", "merchant-rpc",
               {"dispatch_id": str(dispatch_id), "reason": "authority_changed"}, project_id)
        return get(cur, session, project_id, dispatch_id)
    if result.get("status") == "delivery_unknown":
        # A failed poll cannot erase an already accepted snapshot.
        state = row["merchant_state"] if track and row["merchant_revision"] is not None else "delivery_unknown"
        cur.execute("""UPDATE rfq_dispatch SET merchant_state=%s,failure_reason='delivery_unknown',
                       merchant_updated_at=clock_timestamp() WHERE id=%s""", (state, dispatch_id))
        record(cur, "project", project_id, "merchant.quote_delivery_unknown", "system", "merchant-rpc",
               {"dispatch_id": str(dispatch_id), "operation": "get_quote" if track else "request_quote"}, project_id)
        return get(cur, session, project_id, dispatch_id)
    # Validate at the persistence boundary too, even when a worker invokes it.
    snapshot = validate_snapshot({k: v for k, v in result.items() if not k.startswith("_")},
                                 request_id=str(dispatch_id), agent_id=row["merchant_agent_id"])
    digest = qualification._digest(snapshot)
    if snapshot["status"] == "not_found":
        state = "conflict" if row["merchant_revision"] is not None else "not_found"
        cur.execute("""UPDATE rfq_dispatch SET merchant_state=%s,failure_reason=%s,
                       merchant_updated_at=clock_timestamp() WHERE id=%s""",
                    (state, "remote_record_missing" if state == "conflict" else None, dispatch_id))
        record(cur, "project", project_id, "merchant.quote_not_found", "system", "merchant-rpc",
               {"dispatch_id": str(dispatch_id), "previous_revision": row["merchant_revision"]}, project_id)
        return get(cur, session, project_id, dispatch_id)
    revision = snapshot["revision"]
    if row["merchant_revision"] is not None:
        if revision < row["merchant_revision"]:
            record(cur, "project", project_id, "merchant.quote_old_revision_ignored", "system", "merchant-rpc",
                   {"dispatch_id": str(dispatch_id), "revision": revision}, project_id)
            return get(cur, session, project_id, dispatch_id)
        if revision == row["merchant_revision"]:
            if digest != row["merchant_snapshot_hash"]:
                cur.execute("UPDATE rfq_dispatch SET merchant_state='conflict',failure_reason='revision_conflict' WHERE id=%s", (dispatch_id,))
                record(cur, "project", project_id, "merchant.quote_revision_conflict", "system", "merchant-rpc",
                       {"dispatch_id": str(dispatch_id), "revision": revision, "response_hash": digest}, project_id)
            elif row["merchant_state"] != "conflict":
                cur.execute("UPDATE rfq_dispatch SET failure_reason=NULL WHERE id=%s", (dispatch_id,))
            return get(cur, session, project_id, dispatch_id)
    _store_quotes(cur, row, snapshot)
    state = snapshot["status"]
    dispatch_status = "responded" if state in {"quoted", "needs_details"} else ("declined" if state == "declined" else "sent")
    cur.execute("""UPDATE rfq_dispatch SET merchant_state=%s,status=%s,merchant_revision=%s,
                   merchant_snapshot=%s,merchant_snapshot_hash=%s,merchant_updated_at=clock_timestamp(),
                   sent_at=coalesce(sent_at,clock_timestamp()),
                   responded_at=CASE WHEN %s IN ('quoted','needs_details','declined') THEN clock_timestamp() ELSE responded_at END,
                   failure_reason=NULL WHERE id=%s""",
                (state, dispatch_status, revision, Jsonb(snapshot), digest, state, dispatch_id))
    cur.execute("SELECT status FROM rfq WHERE id=%s", (row["rfq_id"],))
    rfq_status = cur.fetchone()["status"]
    if rfq_status == "approved":
        cur.execute("UPDATE rfq SET status='sent' WHERE id=%s", (row["rfq_id"],))
        rfq_status = "sent"
    if state == "quoted" and rfq_status == "sent":
        cur.execute("UPDATE rfq SET status='quoted' WHERE id=%s", (row["rfq_id"],))
    record(cur, "project", project_id, "merchant.quote_observed", "system", "merchant-rpc",
           {"dispatch_id": str(dispatch_id), "revision": revision, "response_hash": digest,
            "snapshot": snapshot}, project_id)
    notify.enqueue_for_project(cur, project_id, "case_updated")
    return get(cur, session, project_id, dispatch_id)


def finish(cur, session, project_id, dispatch_id, result, registry=None):
    return _finish(cur, session, project_id, dispatch_id, result, track=False, registry=registry or load_agents)


def finish_track(cur, session, project_id, dispatch_id, result, registry=None):
    return _finish(cur, session, project_id, dispatch_id, result, track=True, registry=registry or load_agents)
