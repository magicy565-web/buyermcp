"""Explicitly confirmed merchant capability qualification and shared authority.

The existing Site session owns the PostgreSQL project and RFQ. Only a trusted
operator-enrolled endpoint and an exact, active two-sided grant can receive
the frozen disclosure. Qualification never creates a quote or sends an RFQ.
"""
import hashlib
import json
from decimal import Decimal
from datetime import timedelta
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from . import cases, settings, security
from .events import AgentError, record
from .merchant_transport import PROTOCOL, https_rpc, load_agents, endpoint_parts

SHARE_FIELDS = frozenset({"product_description", "quantity", "unit", "destination"})
OPERATION_AUTH = {
    "qualify": ({"search_network", "share_requirements"},
                {"contact_supplier", "share_buyer_requirements"}, "business_inquiry"),
    "request_quote": ({"share_requirements", "send_rfq"},
                      {"contact_supplier", "share_buyer_requirements", "request_quote"}, "rfq"),
    "get_quote": ({"follow_up"}, {"contact_supplier", "follow_up"}, "follow_up"),
}
RESULT_STATES = {"match", "no_match", "needs_details"}
PREVIEW_TTL = timedelta(minutes=10)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()


def _confirmation(binding, nonce):
    return _digest({"binding": binding, "confirmation_nonce": str(nonce)})


def _deny():
    raise AgentError(403, "MERCHANT_NOT_AUTHORIZED",
                     "An active, exact buyer mandate and merchant authorization are required.")


def enabled():
    """Production requires the explicit complete-connector flag; no implicit egress."""
    return settings.env("BUYERMCP_MERCHANT_ENABLED") == "1" or (
        not settings.production() and settings.env("BUYERMCP_MERCHANT_QUALIFICATION_ENABLED") == "1")


def _enabled():
    if not enabled():
        raise AgentError(503, "QUALIFICATION_DISABLED",
                         "The merchant connector is not explicitly enabled.")


def _uuid(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise AgentError(422, "INVALID_ID", "A qualification identifier is invalid.")


def _text(value, maximum):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\0" in value:
        raise ValueError("Invalid merchant text")
    value.encode("utf-8")
    return value


def validate_result(agent, request_id, response):
    """Return only bounded protocol fields, never an arbitrary upstream object."""
    if not isinstance(response, dict) or any(response.get(k) != v for k, v in (
        ("protocol", PROTOCOL), ("request_id", request_id), ("agent_id", agent["agent_id"])
    )):
        raise ValueError("Merchant response identity mismatch")
    status = response.get("status")
    if status not in RESULT_STATES:
        raise ValueError("Invalid qualification status")
    result = {"status": status}
    for name in ("evidence", "questions"):
        values = response.get(name, [])
        if not isinstance(values, list) or len(values) > 20:
            raise ValueError("Invalid qualification evidence or questions")
        result[name] = [_text(value, 1000) for value in values]
    if status == "match" and not result["evidence"]:
        raise ValueError("A match requires supporting evidence")
    if status == "needs_details" and not result["questions"]:
        raise ValueError("Clarification requires a question")
    return result


def _policy_ok(mandate, agreement, supplier_id):
    # The first supported disclosure contract intentionally recognizes only
    # these exact fields. Unrecognized policy terms are not silently ignored.
    policy = mandate["policy"]
    sharing = agreement["data_sharing"]
    if not isinstance(policy, dict) or set(policy) != {"allowed_supplier_ids", "allowed_fields"}:
        return False
    if not isinstance(sharing, dict) or set(sharing) != {"buyer_identity", "allowed_fields"}:
        return False
    if sharing["buyer_identity"] != "masked" or agreement["constraints_json"] != {}:
        return False
    for value in (policy["allowed_fields"], sharing["allowed_fields"]):
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            return False
        if len(value) != len(set(value)) or set(value) != SHARE_FIELDS:
            return False
    allowed = policy["allowed_supplier_ids"]
    if not isinstance(allowed, list) or not 1 <= len(allowed) <= 50 or not all(isinstance(x, str) for x in allowed):
        return False
    try:
        canonical = [str(UUID(value)) for value in allowed]
    except (ValueError, TypeError, AttributeError):
        return False
    return len(set(canonical)) == len(canonical) and allowed == canonical and supplier_id in allowed


def _context(cur, session, project_id, supplier_id, mandate_id, registry=None, *, operation="qualify"):
    _enabled()
    if operation not in OPERATION_AUTH:
        raise AgentError(403, "OPERATION_NOT_ALLOWED", "This merchant operation is not supported.")
    mandate_scopes, partner_scopes, permission_purpose = OPERATION_AUTH[operation]
    registry = load_agents if registry is None else registry
    project_id, supplier_id, mandate_id = map(_uuid, (project_id, supplier_id, mandate_id))
    # Recheck actual site/session, not a client-supplied buyer identity.
    cur.execute("""
        SELECT p.id AS project_id, p.status AS project_status, p.buyer_org_id,
               p.requirements, r.id AS rfq_id, r.version AS rfq_version,
               r.status AS rfq_status, s.network_manager_party_id,
               i.part_name, i.quantity, i.quantity_unit
        FROM project p JOIN rfq r ON r.project_id=p.id AND r.buyer_org_id=p.buyer_org_id
        JOIN rfq_item i ON i.rfq_id=r.id AND i.line_no=1
        JOIN visitor_session v ON v.id=p.session_id AND v.buyer_org_id=p.buyer_org_id
        JOIN site s ON s.id=p.site_id AND s.id=v.site_id
        JOIN agent ag ON ag.id=v.agent_id AND ag.buyer_org_id=v.buyer_org_id
        WHERE p.id=%s AND p.session_id=%s AND p.buyer_org_id=%s AND s.id=%s
          AND ag.id=%s AND v.expires_at>clock_timestamp() AND s.status='active' AND ag.status='active'
        FOR UPDATE OF p,r
    """, (project_id, session["id"], session["buyer_org_id"], session["site_id"], session["agent_id"]))
    rows = cur.fetchall()
    if len(rows) != 1:
        raise AgentError(404, "CASE_NOT_FOUND", "The case was not found.")
    case = rows[0]
    if case["project_status"] != "active" or case["rfq_status"] not in {"pending_approval", "approved", "sent", "quoted"}:
        raise AgentError(409, "CASE_NOT_QUALIFIABLE", "The case does not allow this procurement operation.")
    manager = case["network_manager_party_id"]
    if not manager:
        _deny()
    cur.execute("""SELECT 1 FROM party p JOIN party_role pr ON pr.party_id=p.id
                   WHERE p.id=%s AND p.status='active' AND pr.role='platform_operator'
                     AND pr.status='active' FOR SHARE OF p,pr""", (manager,))
    if not cur.fetchone():
        _deny()

    # A stable project-specific, time-bounded mandate from a verified buyer
    # contact is required. Anonymous visitor creation is NOT a delegation.
    cur.execute("""SELECT m.*, c.verified_at AS buyer_verified_at FROM agent_mandate m JOIN buyer_contact c
                       ON c.id=m.authorized_by AND c.buyer_org_id=m.buyer_org_id
                   WHERE m.id=%s AND m.buyer_org_id=%s AND m.project_id=%s
                     AND m.status='active' AND m.revoked_at IS NULL
                     AND m.valid_from<=clock_timestamp() AND m.valid_until>clock_timestamp()
                     AND c.verified_at IS NOT NULL AND c.verified_at<=clock_timestamp()
                   FOR UPDATE OF m FOR SHARE OF c""",
                (mandate_id, case["buyer_org_id"], project_id))
    mandate = cur.fetchone()
    if not mandate or not mandate_scopes <= set(mandate["scopes"]):
        _deny()

    try:
        agents = [a for a in registry().values() if a["supplier_id"] == supplier_id]
        if len(agents) != 1:
            _deny()
        agent = agents[0]
        endpoint_parts(agent["endpoint"])
        endpoint_hash = security.token_hash(agent["endpoint"]).hex()
    except (ValueError, KeyError, TypeError):
        raise AgentError(503, "MERCHANT_REGISTRY_INVALID", "Merchant enrollment is unavailable.") from None

    # Permission must name this exact endpoint, purpose, partner and scope;
    # a legacy supplier role, a contact record or a category match is not consent.
    cur.execute("""
        SELECT a.*, cp.id AS permission_id, cp.verified_at AS permission_verified_at,
               cp.valid_until AS permission_valid_until, cp.evidence_id AS permission_evidence_id,
               r.relationship_type, r.started_at AS relationship_started_at,
               r.ends_at AS relationship_ends_at, r.agreement_reference,
               s.name_en, s.legal_name_zh
        FROM supplier s JOIN party partner ON partner.id=s.party_id
        JOIN network_relationship r ON r.partner_party_id=partner.id
        JOIN authorization_agreement a ON a.relationship_id=r.id
        JOIN party_contact_permission cp ON cp.party_id=partner.id
        WHERE s.id=%s AND s.status='active' AND (NOT s.is_fixture OR %s)
          AND partner.status='active' AND r.manager_party_id=%s
          AND r.relationship_type IN ('owned','authorized','strategic','oem_odm','brand_representation')
          AND r.status='active' AND r.started_at<=clock_timestamp()
          AND (r.ends_at IS NULL OR r.ends_at>clock_timestamp())
          AND length(trim(coalesce(r.agreement_reference,'')))>0
          AND a.granted_by_party_id=partner.id AND a.grantee_party_id=r.manager_party_id
          AND a.status='active' AND a.revoked_at IS NULL
          AND a.valid_from<=clock_timestamp() AND a.valid_until>clock_timestamp()
          AND a.scopes @> %s::text[]
          AND cp.channel='api' AND cp.purpose=%s AND cp.status='active'
          AND cp.destination_hash=%s AND cp.verified_at IS NOT NULL
          AND cp.verified_at<=clock_timestamp() AND cp.valid_until>clock_timestamp()
        ORDER BY a.id, cp.id
        FOR SHARE OF s,partner,r,a,cp
    """, (supplier_id, settings.fixtures_allowed(), manager, sorted(partner_scopes), permission_purpose,
          bytes.fromhex(endpoint_hash)))
    agreement = next((a for a in cur.fetchall() if _policy_ok(mandate, a, supplier_id)), None)
    if not agreement:
        _deny()

    fields = case["requirements"] or {}
    try:
        description = _text(case["part_name"], 4000)
        quantity = Decimal(case["quantity"])
        if not quantity.is_finite() or quantity <= 0 or quantity > Decimal("1000000000"):
            raise ValueError("quantity")
        payload = {"product_description": description,
                   "requirements": {"quantity": format(quantity.normalize(), "f"),
                                    "unit": _text(case["quantity_unit"], 10),
                                    "destination": _text(fields.get("destination"), 120)}}
    except (ValueError, TypeError, ArithmeticError):
        raise AgentError(422, "INVALID_REQUIREMENTS", "Review the case requirements first.") from None

    # Include trusted identities and policy in the reviewed digest. No token,
    # confidential source context, buyer identity or internal budget is sent.
    binding = {
        "operation": operation,
        "project_id": project_id, "rfq_id": str(case["rfq_id"]), "rfq_version": case["rfq_version"],
        "buyer_org_id": str(case["buyer_org_id"]),
        "supplier_id": supplier_id, "manager_id": str(manager),
        "mandate_id": mandate_id, "mandate_policy": mandate["policy"],
        "mandate_limit": mandate["supplier_limit"], "mandate_scopes": sorted(mandate["scopes"]),
        "mandate_authorized_by": str(mandate["authorized_by"]),
        "buyer_verified_at": cases.iso(mandate["buyer_verified_at"]),
        "mandate_valid_from": cases.iso(mandate["valid_from"]),
        "mandate_valid_until": cases.iso(mandate["valid_until"]),
        "relationship_id": str(agreement["relationship_id"]),
        "relationship_type": agreement["relationship_type"],
        "relationship_started_at": cases.iso(agreement["relationship_started_at"]),
        "relationship_ends_at": cases.iso(agreement["relationship_ends_at"]),
        "agreement_reference": agreement["agreement_reference"],
        "agreement_id": str(agreement["id"]), "agreement_scopes": sorted(agreement["scopes"]),
        "agreement_valid_from": cases.iso(agreement["valid_from"]),
        "agreement_valid_until": cases.iso(agreement["valid_until"]),
        "agreement_evidence_id": str(agreement["evidence_id"]) if agreement["evidence_id"] else None,
        "data_sharing": agreement["data_sharing"], "permission_id": str(agreement["permission_id"]),
        "permission_purpose": permission_purpose,
        "permission_verified_at": cases.iso(agreement["permission_verified_at"]),
        "permission_valid_until": cases.iso(agreement["permission_valid_until"]),
        "permission_evidence_id": str(agreement["permission_evidence_id"]) if agreement["permission_evidence_id"] else None,
        "agent_id": agent["agent_id"], "endpoint_hash": endpoint_hash, "payload": payload,
    }
    return binding, mandate, agent, agreement["name_en"] or agreement["legal_name_zh"]


def authorization_identity(binding):
    """Compare unchanged authority across operations with separate channel purposes."""
    return {key: value for key, value in binding.items()
            if key != "operation" and not key.startswith("permission_")}


def _pending_qualification(cur, rfq_id):
    cur.execute("SELECT status FROM rfq WHERE id=%s", (rfq_id,))
    if cur.fetchone()["status"] != "pending_approval":
        raise AgentError(409, "CASE_NOT_QUALIFIABLE", "New qualification requires a case awaiting approval.")


def _view(row):
    return {
        "qualification_id": str(row["id"]), "case_id": str(row["project_id"]),
        "rfq_version": row["rfq_version"], "supplier_id": str(row["supplier_id"]),
        "agent_id": row["agent_id"], "status": row["state"],
        "confirmation_hash": row["confirmation_hash"], "expires_at": cases.iso(row["expires_at"]),
        "payload": row["payload"], "result": row["result"],
    }


def _owned(cur, session, project_id, qualification_id, lock=False):
    cur.execute("""SELECT q.* FROM merchant_qualification q
                   JOIN project p ON p.id=q.project_id
                   WHERE q.id=%s AND p.id=%s AND p.session_id=%s
                     AND p.buyer_org_id=%s AND p.site_id=%s""" + (" FOR UPDATE OF q" if lock else ""),
                (_uuid(qualification_id), _uuid(project_id), session["id"],
                 session["buyer_org_id"], session["site_id"]))
    row = cur.fetchone()
    if not row:
        raise AgentError(404, "QUALIFICATION_NOT_FOUND", "The qualification was not found.")
    return row


def get(cur, session, project_id, qualification_id):
    return _view(_owned(cur, session, project_id, qualification_id))


def prepare(cur, session, project_id, supplier_id, mandate_id, registry=None):
    binding, mandate, _, name = _context(cur, session, project_id, supplier_id, mandate_id, registry)
    # Adopt legacy drafts into the single merchant path only after two-sided
    # authority is verified. Subsequent approval cannot fall back to email.
    cur.execute("UPDATE project SET sourcing_mode='merchant_agent' WHERE id=%s", (binding["project_id"],))
    digest = _digest(binding)
    cur.execute("""SELECT * FROM merchant_qualification WHERE project_id=%s AND rfq_id=%s
                     AND rfq_version=%s AND supplier_id=%s AND mandate_id=%s AND binding_hash=%s FOR UPDATE""",
                (binding["project_id"], binding["rfq_id"], binding["rfq_version"],
                 binding["supplier_id"], binding["mandate_id"], digest))
    existing = cur.fetchone()
    if existing:
        if existing["state"] == "prepared" and existing["expires_at"] <= cases.now():
            _pending_qualification(cur, binding["rfq_id"])
            if existing["attempted_at"] is not None:
                raise AgentError(409, "DELIVERY_UNRESOLVED", "An attempted qualification cannot be renewed.")
            nonce = uuid4()
            cur.execute("""UPDATE merchant_qualification SET confirmation_nonce=%s,
                           confirmation_hash=%s,expires_at=%s WHERE id=%s RETURNING *""",
                        (nonce, _confirmation(binding, nonce), cases.now() + PREVIEW_TTL, existing["id"]))
            existing = cur.fetchone()
            record(cur, "project", project_id, "merchant.qualification_preview_renewed", "agent", str(session["agent_id"]),
                   {"qualification_id": str(existing["id"]), "binding_hash": digest,
                    "confirmation_hash": existing["confirmation_hash"]}, project_id)
        return {**_view(existing), "merchant_name": name}
    _pending_qualification(cur, binding["rfq_id"])
    # The locked mandate serializes quota decisions across this project's requests.
    cur.execute("""SELECT DISTINCT supplier_id FROM merchant_qualification WHERE mandate_id=%s""",
                (binding["mandate_id"],))
    selected = {str(row["supplier_id"]) for row in cur.fetchall()}
    if binding["supplier_id"] not in selected and len(selected) >= mandate["supplier_limit"]:
        raise AgentError(403, "SUPPLIER_LIMIT", "The mandate supplier limit was reached.")
    nonce = uuid4()
    cur.execute("""INSERT INTO merchant_qualification
                   (project_id,rfq_id,rfq_version,supplier_id,mandate_id,agreement_id,
                    permission_id,agent_id,endpoint_hash,payload,binding_hash,confirmation_nonce,confirmation_hash,expires_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                (binding["project_id"], binding["rfq_id"], binding["rfq_version"],
                 binding["supplier_id"], binding["mandate_id"], binding["agreement_id"],
                 binding["permission_id"], binding["agent_id"], binding["endpoint_hash"],
                 Jsonb(binding["payload"]), digest, nonce, _confirmation(binding, nonce), cases.now() + PREVIEW_TTL))
    return {**_view(cur.fetchone()), "merchant_name": name}


def claim(cur, session, project_id, qualification_id, confirmation_hash, registry=None):
    """Commit the sending state BEFORE any network operation; replay is read-only."""
    _enabled()
    row = _owned(cur, session, project_id, qualification_id)
    if not isinstance(confirmation_hash, str) or confirmation_hash != row["confirmation_hash"]:
        raise AgentError(409, "CONFIRMATION_CHANGED", "Review the exact disclosure before confirming.")
    if row["state"] != "prepared":
        return _view(row), None
    if row["expires_at"] <= cases.now():
        raise AgentError(409, "PREVIEW_EXPIRED", "The disclosure preview expired.")
    binding, _, agent, _ = _context(cur, session, project_id, row["supplier_id"], row["mandate_id"], registry)
    # Lock order is project/RFQ -> mandate -> qualification (same as prepare).
    row = _owned(cur, session, project_id, qualification_id, lock=True)
    if confirmation_hash != row["confirmation_hash"]:
        raise AgentError(409, "CONFIRMATION_CHANGED", "Review the renewed disclosure before confirming.")
    if row["state"] != "prepared":
        return _view(row), None
    if (row["expires_at"] <= cases.now() or _digest(binding) != row["binding_hash"]
            or confirmation_hash != row["confirmation_hash"]):
        raise AgentError(409, "CONFIRMATION_CHANGED", "Case, recipient or authorization changed; review again.")
    _pending_qualification(cur, binding["rfq_id"])
    cur.execute("""UPDATE merchant_qualification SET state='sending', attempted_at=now()
                   WHERE id=%s AND state='prepared' RETURNING *""", (row["id"],))
    claimed = cur.fetchone()
    record(cur, "project", project_id, "merchant.qualification_confirmed", "agent", str(session["agent_id"]),
           {"qualification_id": str(row["id"]), "supplier_id": str(row["supplier_id"]),
            "binding_hash": row["binding_hash"], "confirmation_hash": row["confirmation_hash"]}, project_id)
    cur.execute("""INSERT INTO agent_mandate_event(mandate_id,event_type,actor_type,actor_id,details)
                   VALUES (%s,'used','agent',%s,%s)""",
                (row["mandate_id"], str(session["agent_id"]),
                 Jsonb({"qualification_id": str(row["id"]), "binding_hash": row["binding_hash"]})))
    return _view(claimed), agent


def execute(agent, preview, transport=None):
    try:
        transport = https_rpc if transport is None else transport
        response = transport(agent, "qualify", preview["qualification_id"], preview["payload"])
        return validate_result(agent, preview["qualification_id"], response)
    except Exception:
        # No secret, endpoint, provider text or retry in error output.
        return {"status": "delivery_unknown"}


def finish(cur, session, project_id, qualification_id, result, registry=None):
    row = _owned(cur, session, project_id, qualification_id)
    if row["state"] != "sending":
        return _view(row)
    # Validate again at the persistence boundary; callers cannot smuggle raw
    # provider fields or PostgreSQL-incompatible strings into the result store.
    try:
        if isinstance(result, dict) and result.get("status") in RESULT_STATES:
            result = validate_result({"agent_id": row["agent_id"]}, str(row["id"]),
                       {**result, "protocol": PROTOCOL, "request_id": str(row["id"]), "agent_id": row["agent_id"]})
        else:
            result = {"status": "delivery_unknown"}
    except (ValueError, TypeError, UnicodeError):
        result = {"status": "delivery_unknown"}
    try:
        binding, _, _, _ = _context(cur, session, project_id, row["supplier_id"], row["mandate_id"], registry)
        if _digest(binding) != row["binding_hash"]:
            result = {"status": "stale"}
    except AgentError:
        result = {"status": "stale"}
    row = _owned(cur, session, project_id, qualification_id, lock=True)
    if row["state"] != "sending":
        return _view(row)
    cur.execute("""UPDATE merchant_qualification SET state=%s,result=%s,finished_at=now()
                   WHERE id=%s AND state='sending' RETURNING *""",
                (result["status"], Jsonb(result), row["id"]))
    updated = cur.fetchone()
    if result["status"] == "match":
        # A merchant capability assertion becomes a proposed candidate only.
        # The existing operator approval and explicit buyer RFQ confirmation remain required.
        cur.execute("""SELECT id,supplier_ids,match_details FROM rfq_approval
                       WHERE rfq_id=%s AND rfq_version=%s AND decision='pending'
                       ORDER BY created_at DESC,id DESC LIMIT 1 FOR UPDATE""",
                    (row["rfq_id"], row["rfq_version"]))
        approval = cur.fetchone()
        if approval:
            supplier_ids = [str(value) for value in approval["supplier_ids"]]
            if str(row["supplier_id"]) not in supplier_ids:
                supplier_ids.append(str(row["supplier_id"]))
            details = [entry for entry in (approval["match_details"] or [])
                       if entry.get("supplier_id") != str(row["supplier_id"])]
            details.append({"supplier_id": str(row["supplier_id"]), "source": "merchant_agent",
                            "qualification_id": str(row["id"]), "agent_id": row["agent_id"],
                            "reasons": result["evidence"]})
            cur.execute("UPDATE rfq_approval SET supplier_ids=%s::uuid[],match_details=%s WHERE id=%s",
                        (supplier_ids, Jsonb(details), approval["id"]))
    record(cur, "project", project_id, "merchant.qualification_result", "system", "merchant-rpc",
           {"qualification_id": str(row["id"]), "status": result["status"]}, project_id)
    return _view(updated)
