"""Private supply network and delegated buyer mandate domain services.

The module separates party identity, commercial roles, network authorization,
and the buyer's mandate to an agent.
"""
from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from psycopg.types.json import Jsonb

from .events import AgentError

SUPPLIER_ROLES = {
    "owned_factory", "authorized_factory", "strategic_partner",
    "oem_odm_partner", "brand_owner", "service_provider",
}
RELATIONSHIPS = {"owned", "authorized", "strategic", "oem_odm", "brand_representation", "buyer_service"}
MANDATE_SCOPES = {
    "search_network", "view_authorized_supplier_details", "share_requirements",
    "send_rfq", "follow_up", "negotiate_within_policy", "prepare_sample_request",
}


def _now():
    return datetime.now(timezone.utc)


def _uuid(value: str, field: str) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise AgentError(422, "INVALID_ID", f"The {field} is not valid.")


def _scopes(value, allowed):
    if (not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value)
            or len(set(value)) != len(value) or not set(value) <= allowed):
        raise AgentError(422, "INVALID_SCOPES", "The requested authorization scopes are not valid.")


def _time(value):
    if value is not None and (not isinstance(value, datetime) or value.tzinfo is None
                              or value.utcoffset() is None):
        raise AgentError(422, "INVALID_VALIDITY", "Use a timestamp with an explicit time zone.")


def link_supplier_party(cur, supplier_id: str, party_type: str = "company") -> str:
    """Create or return the canonical party identity for an existing supplier."""
    supplier_id = _uuid(supplier_id, "supplier id")
    if party_type not in {"company", "individual"}:
        raise AgentError(422, "INVALID_PARTY", "The party type is not valid.")
    cur.execute("SELECT id, party_id, legal_name_zh, name_en, uscc FROM supplier WHERE id = %s FOR UPDATE",
                (supplier_id,))
    supplier = cur.fetchone()
    if supplier is None:
        raise AgentError(404, "SUPPLIER_NOT_FOUND", "The supplier was not found.")
    if supplier["party_id"]:
        return str(supplier["party_id"])
    cur.execute(
        """INSERT INTO party (party_type, legal_name, display_name, country, registration_id, metadata)
           VALUES (%s, %s, %s, 'CN', nullif(trim(%s), ''), %s) RETURNING id""",
        (party_type, supplier["legal_name_zh"], supplier["name_en"] or supplier["legal_name_zh"],
         supplier["uscc"] or "", Jsonb({"created_from": "supplier_registry", "supplier_id": supplier_id})))
    party_id = cur.fetchone()["id"]
    cur.execute("UPDATE supplier SET party_id = %s WHERE id = %s", (party_id, supplier_id))
    # Registry identity does not imply a commercial authorization or production capability.
    role = "supplier"
    cur.execute("INSERT INTO party_role (party_id, role) VALUES (%s, %s) ON CONFLICT DO NOTHING", (party_id, role))
    return str(party_id)


def add_network_relationship(cur, manager_party_id: str, partner_party_id: str,
                             relationship_type: str, agreement_reference: Optional[str] = None,
                             starts_at: Optional[datetime] = None, ends_at: Optional[datetime] = None) -> str:
    manager_party_id = _uuid(manager_party_id, "manager party id")
    partner_party_id = _uuid(partner_party_id, "partner party id")
    if relationship_type not in RELATIONSHIPS or manager_party_id == partner_party_id:
        raise AgentError(422, "INVALID_RELATIONSHIP", "The network relationship is not valid.")
    _time(starts_at)
    _time(ends_at)
    starts_at = starts_at or _now()
    if ends_at is not None and (ends_at <= starts_at or ends_at <= _now()):
        raise AgentError(422, "INVALID_VALIDITY", "The relationship expiry must follow its start and be in the future.")
    for party_id in (manager_party_id, partner_party_id):
        cur.execute("SELECT 1 FROM party WHERE id = %s AND status='active'", (party_id,))
        if not cur.fetchone():
            raise AgentError(404, "PARTY_NOT_FOUND", "A network party was not found.")
    cur.execute(
        """INSERT INTO network_relationship
           (manager_party_id, partner_party_id, relationship_type, status, started_at, ends_at, agreement_reference)
           VALUES (%s, %s, %s, 'active', %s, %s, %s) RETURNING id""",
        (manager_party_id, partner_party_id, relationship_type, starts_at, ends_at, agreement_reference))
    return str(cur.fetchone()["id"])


def create_authorization(cur, relationship_id: str, granted_by_party_id: str, grantee_party_id: str,
                         scopes: list[str], data_sharing: Optional[dict] = None,
                         constraints: Optional[dict] = None, valid_until: Optional[datetime] = None,
                         evidence_id: Optional[str] = None, activate: bool = False) -> str:
    relationship_id = _uuid(relationship_id, "relationship id")
    granted_by_party_id = _uuid(granted_by_party_id, "granting party id")
    grantee_party_id = _uuid(grantee_party_id, "grantee party id")
    _scopes(scopes, {
        "view_supplier_profile", "share_buyer_requirements", "contact_supplier", "request_quote",
        "follow_up", "negotiate_within_policy", "request_sample", "share_brand_specification"
    })
    _time(valid_until)
    if (data_sharing is not None and not isinstance(data_sharing, dict)
            or constraints is not None and not isinstance(constraints, dict)):
        raise AgentError(422, "INVALID_POLICY", "Sharing and constraint policies must be objects.")
    cur.execute(
        "SELECT manager_party_id, partner_party_id, status, ends_at FROM network_relationship WHERE id = %s FOR UPDATE",
        (relationship_id,))
    relationship = cur.fetchone()
    if not relationship or relationship["status"] != "active":
        raise AgentError(409, "RELATIONSHIP_INACTIVE", "An active network relationship is required.")
    if (str(relationship["partner_party_id"]) != granted_by_party_id
            or str(relationship["manager_party_id"]) != grantee_party_id):
        raise AgentError(403, "RELATIONSHIP_PARTIES_MISMATCH", "The authorization parties do not match the relationship.")
    now = _now()
    if relationship["ends_at"] and relationship["ends_at"] <= now:
        raise AgentError(409, "RELATIONSHIP_EXPIRED", "The network relationship has expired.")
    if valid_until and valid_until <= now:
        raise AgentError(422, "INVALID_VALIDITY", "The authorization expiry must be in the future.")
    if relationship["ends_at"] and (valid_until is None or valid_until > relationship["ends_at"]):
        valid_until = relationship["ends_at"]
    cur.execute(
        """INSERT INTO authorization_agreement
           (relationship_id, granted_by_party_id, grantee_party_id, scopes, data_sharing, constraints_json,
            status, valid_from, valid_until, evidence_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
        (relationship_id, granted_by_party_id, grantee_party_id, scopes,
         Jsonb(data_sharing or {}), Jsonb(constraints or {}), "active" if activate else "pending",
         now, valid_until, _uuid(evidence_id, "evidence id") if evidence_id else None))
    return str(cur.fetchone()["id"])


def activate_mandate(cur, buyer_org_id: str, scopes: list[str], authorized_by: Optional[str] = None,
                     project_id: Optional[str] = None, supplier_limit: int = 5,
                     max_negotiation_rounds: int = 0, policy: Optional[dict] = None,
                     valid_until: Optional[datetime] = None) -> str:
    buyer_org_id = _uuid(buyer_org_id, "buyer organization id")
    _scopes(scopes, MANDATE_SCOPES)
    if (type(supplier_limit) is not int or type(max_negotiation_rounds) is not int
            or not 1 <= supplier_limit <= 50 or not 0 <= max_negotiation_rounds <= 10):
        raise AgentError(422, "INVALID_POLICY", "The mandate limits are not valid.")
    _time(valid_until)
    if policy is not None and not isinstance(policy, dict):
        raise AgentError(422, "INVALID_POLICY", "The mandate policy must be an object.")
    now = _now()
    if valid_until and valid_until <= now:
        raise AgentError(422, "INVALID_VALIDITY", "The mandate expiry must be in the future.")
    if project_id:
        project_id = _uuid(project_id, "project id")
        cur.execute("SELECT 1 FROM project WHERE id = %s AND buyer_org_id = %s", (project_id, buyer_org_id))
        if not cur.fetchone():
            raise AgentError(404, "PROJECT_NOT_FOUND", "The buyer project was not found.")
    if authorized_by:
        authorized_by = _uuid(authorized_by, "authorizing contact id")
        cur.execute("SELECT 1 FROM buyer_contact WHERE id = %s AND buyer_org_id = %s", (authorized_by, buyer_org_id))
        if not cur.fetchone():
            raise AgentError(403, "CONTACT_NOT_AUTHORIZED", "The authorizing contact does not belong to this buyer.")
    cur.execute(
        """INSERT INTO agent_mandate
           (buyer_org_id, project_id, authorized_by, scopes, supplier_limit, max_negotiation_rounds,
            policy, status, valid_from, valid_until)
           VALUES (%s, %s, %s, %s, %s, %s, %s, 'active', %s, %s) RETURNING id""",
        (buyer_org_id, project_id, authorized_by, scopes, supplier_limit, max_negotiation_rounds,
         Jsonb(policy or {}), now, valid_until))
    mandate_id = str(cur.fetchone()["id"])
    cur.execute(
        """INSERT INTO agent_mandate_event (mandate_id, event_type, actor_type, actor_id, details)
           VALUES (%s, 'activated', 'buyer', %s, %s)""",
        (mandate_id, authorized_by, Jsonb({"scopes": scopes, "supplier_limit": supplier_limit,
                                           "max_negotiation_rounds": max_negotiation_rounds})))
    return mandate_id


def require_mandate(cur, mandate_id: str, buyer_org_id: str, scope: str) -> dict:
    """Fail closed unless an active, in-date mandate grants the exact requested scope."""
    mandate_id = _uuid(mandate_id, "mandate id")
    buyer_org_id = _uuid(buyer_org_id, "buyer organization id")
    if scope not in MANDATE_SCOPES:
        raise AgentError(403, "SCOPE_NOT_ALLOWED", "This agent operation is not authorized.")
    cur.execute("SELECT * FROM agent_mandate WHERE id = %s AND buyer_org_id = %s", (mandate_id, buyer_org_id))
    mandate = cur.fetchone()
    now = _now()
    if (not mandate or mandate["status"] != "active" or mandate["revoked_at"] is not None or
        (mandate["valid_from"] and mandate["valid_from"] > now) or
        (mandate["valid_until"] and mandate["valid_until"] <= now) or
        scope not in mandate["scopes"]):
        raise AgentError(403, "MANDATE_REQUIRED", "An active mandate for this operation is required.")
    return mandate


def revoke_mandate(cur, mandate_id: str, buyer_org_id: str, actor_type: str, actor_id: str) -> None:
    mandate_id = _uuid(mandate_id, "mandate id")
    buyer_org_id = _uuid(buyer_org_id, "buyer organization id")
    if actor_type not in {"buyer", "operator"}:
        raise AgentError(403, "REVOCATION_NOT_ALLOWED", "This actor cannot revoke the mandate.")
    cur.execute(
        """UPDATE agent_mandate SET status = 'revoked', revoked_at = now()
           WHERE id = %s AND buyer_org_id = %s AND status = 'active' RETURNING id""",
        (mandate_id, buyer_org_id))
    if not cur.fetchone():
        raise AgentError(404, "MANDATE_NOT_ACTIVE", "The active mandate was not found.")
    cur.execute(
        """INSERT INTO agent_mandate_event (mandate_id, event_type, actor_type, actor_id)
           VALUES (%s, 'revoked', %s, %s)""", (mandate_id, actor_type, actor_id))


def eligible_supplier(cur, supplier_id: str, manager_party_id: str, required_scope: str) -> bool:
    """Check partner authorization before a supplier-facing operation."""
    supplier_id = _uuid(supplier_id, "supplier id")
    manager_party_id = _uuid(manager_party_id, "manager party id")
    if required_scope not in {"contact_supplier", "request_quote", "follow_up", "negotiate_within_policy"}:
        raise AgentError(403, "SCOPE_NOT_ALLOWED", "This supplier operation is not authorized.")
    cur.execute("SELECT party_id FROM supplier WHERE id = %s AND status = 'active'", (supplier_id,))
    supplier = cur.fetchone()
    if not supplier or not supplier["party_id"]:
        return False
    cur.execute(
        """SELECT 1 FROM network_relationship r
           JOIN authorization_agreement a ON a.relationship_id = r.id
           JOIN party manager ON manager.id = r.manager_party_id AND manager.status='active'
           JOIN party partner ON partner.id = r.partner_party_id AND partner.status='active'
           WHERE r.manager_party_id = %s AND r.partner_party_id = %s
             AND r.status = 'active' AND (r.started_at IS NULL OR r.started_at <= clock_timestamp())
             AND a.revoked_at IS NULL AND a.granted_by_party_id = r.partner_party_id
             AND a.grantee_party_id = r.manager_party_id AND a.status = 'active'
             AND a.valid_from <= clock_timestamp() AND (a.valid_until IS NULL OR a.valid_until > clock_timestamp())
             AND r.relationship_type IN ('owned','authorized','strategic','oem_odm','brand_representation')
             AND %s = ANY(a.scopes) AND (r.ends_at IS NULL OR r.ends_at > clock_timestamp())
           LIMIT 1""", (manager_party_id, supplier["party_id"], required_scope))
    return cur.fetchone() is not None
