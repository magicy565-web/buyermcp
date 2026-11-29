"""Trusted operator provisioning for the existing private supply network.

These functions are exposed only by the local administration CLI. Database
operator access is the trust boundary: an operator must verify the referenced
merchant agreement and buyer authorization before recording an attestation.
No visitor, model argument, imported supplier, or registry entry grants consent.
"""
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator, model_validator
from psycopg.types.json import Jsonb

from . import cases, network, security, settings
from .events import AgentError, record
from .merchant_qualification import SHARE_FIELDS
from .merchant_transport import endpoint_parts


class AdminInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CreateNetwork(AdminInput):
    site_slug: str = Field(min_length=1, max_length=100, pattern=r"^[a-z0-9][a-z0-9-]*$")
    legal_name: str = Field(min_length=1, max_length=300)
    country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    registration_id: str | None = Field(default=None, min_length=1, max_length=100)


class EnrollMerchant(AdminInput):
    site_slug: str = Field(min_length=1, max_length=100, pattern=r"^[a-z0-9][a-z0-9-]*$")
    supplier_id: UUID
    endpoint: str = Field(min_length=1, max_length=2048)
    relationship_type: Literal["owned", "authorized", "strategic", "oem_odm", "brand_representation"]
    agreement_reference: str = Field(min_length=1, max_length=1000)
    valid_until: AwareDatetime
    scopes: list[Literal["contact_supplier", "share_buyer_requirements", "request_quote", "follow_up"]] = Field(min_length=2, max_length=4)
    allowed_fields: list[str] = Field(min_length=4, max_length=4)

    @field_validator("endpoint")
    @classmethod
    def endpoint_is_https(cls, value):
        endpoint_parts(value)
        return value

    @field_validator("valid_until")
    @classmethod
    def future_expiry(cls, value):
        if value <= cases.now():
            raise ValueError("The agreement must have a future expiry.")
        return value

    @field_validator("scopes")
    @classmethod
    def supported_scopes(cls, value):
        if len(value) != len(set(value)) or not {"contact_supplier", "share_buyer_requirements"} <= set(value):
            raise ValueError("Unique qualification scopes are required; add RFQ/follow-up only when granted.")
        return sorted(value)

    @field_validator("allowed_fields")
    @classmethod
    def disclosure_contract(cls, value):
        if set(value) != SHARE_FIELDS:
            raise ValueError("The supported masked disclosure is product description, quantity, unit, destination.")
        return sorted(value)


class VerifyBuyerContact(AdminInput):
    case_id: UUID
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(min_length=3, max_length=254)
    verification_reference: str = Field(min_length=1, max_length=1000)

    @field_validator("email")
    @classmethod
    def email_address(cls, value):
        if "@" not in value or any(character.isspace() for character in value):
            raise ValueError("Use the verified buyer's email address.")
        return value.lower()


class AuthorizeCase(AdminInput):
    case_id: UUID
    buyer_contact_id: UUID
    authorization_reference: str = Field(min_length=1, max_length=1000)
    supplier_ids: list[UUID] = Field(min_length=1, max_length=50)
    supplier_limit: StrictInt = Field(ge=1, le=50)
    valid_until: AwareDatetime
    scopes: list[Literal["search_network", "share_requirements", "send_rfq", "follow_up"]] = Field(min_length=2, max_length=4)
    allowed_fields: list[str] = Field(min_length=4, max_length=4)

    @field_validator("valid_until")
    @classmethod
    def future_expiry(cls, value):
        if value <= cases.now():
            raise ValueError("The buyer mandate must have a future expiry.")
        return value

    @field_validator("scopes")
    @classmethod
    def supported_scopes(cls, value):
        if len(value) != len(set(value)) or not {"search_network", "share_requirements"} <= set(value):
            raise ValueError("Unique search and disclosure scopes are required.")
        return sorted(value)

    @field_validator("allowed_fields")
    @classmethod
    def disclosure_contract(cls, value):
        if set(value) != SHARE_FIELDS:
            raise ValueError("Unsupported disclosure fields.")
        return sorted(value)

    @model_validator(mode="after")
    def supplier_selection(self):
        if len(set(self.supplier_ids)) != len(self.supplier_ids):
            raise ValueError("Supplier IDs must be unique.")
        if self.supplier_limit > len(self.supplier_ids):
            raise ValueError("The supplier limit must not exceed the explicit supplier selection.")
        return self


class RevokeMandate(AdminInput):
    case_id: UUID
    mandate_id: UUID
    reason: str = Field(min_length=1, max_length=1000)


def _validated(model, data):
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        # ValidationError's normal string rendering includes inputs; do not print
        # arbitrary operator-file contents or secrets passed under an invalid key.
        errors = "; ".join(".".join(map(str, error["loc"])) + ": " + error["msg"]
                           for error in exc.errors(include_input=False, include_context=False))
        raise AgentError(422, "INVALID_PROVISIONING", errors) from None


def _site(cur, slug):
    cur.execute("SELECT * FROM site WHERE slug=%s AND status='active' FOR UPDATE", (slug,))
    site = cur.fetchone()
    if not site:
        raise AgentError(404, "SITE_NOT_FOUND", "An active site is required.")
    return site


def _manager(cur, site):
    manager_id = site["network_manager_party_id"]
    cur.execute("""SELECT p.id FROM party p JOIN party_role pr ON pr.party_id=p.id
                   WHERE p.id=%s AND p.status='active' AND pr.role='platform_operator'
                     AND pr.status='active' FOR SHARE OF p,pr""", (manager_id,))
    if not cur.fetchone():
        raise AgentError(409, "NETWORK_REQUIRED", "Create an active network manager for the site first.")
    return str(manager_id)


def _project(cur, case_id):
    cur.execute("""SELECT p.* FROM project p JOIN site s ON s.id=p.site_id
                   WHERE p.id=%s AND p.status='active' AND s.status='active' FOR UPDATE OF p""", (case_id,))
    project = cur.fetchone()
    if not project:
        raise AgentError(404, "CASE_NOT_FOUND", "An active Site case is required.")
    return project


def create_network(cur, data, actor="cli"):
    value = _validated(CreateNetwork, data)
    site = _site(cur, value.site_slug)
    if site["network_manager_party_id"]:
        manager_id = _manager(cur, site)
        manager = cur.execute("SELECT * FROM party WHERE id=%s", (manager_id,)).fetchone()
        if (manager["legal_name"], manager["country"], manager["registration_id"]) != (
                value.legal_name, value.country, value.registration_id):
            raise AgentError(409, "NETWORK_EXISTS", "This site already has a different network manager.")
        return {"site_slug": value.site_slug, "manager_party_id": manager_id}
    cur.execute("""SELECT id,legal_name,status FROM party WHERE country=%s AND registration_id=%s
                   FOR UPDATE""", (value.country, value.registration_id))
    existing = cur.fetchone() if value.country and value.registration_id else None
    if existing:
        if existing["status"] != "active" or existing["legal_name"] != value.legal_name:
            raise AgentError(409, "PARTY_CONFLICT", "The registered legal identity requires operator review.")
        manager_id = str(existing["id"])
        role = cur.execute("SELECT status FROM party_role WHERE party_id=%s AND role='platform_operator'",
                           (manager_id,)).fetchone()
        if role and role["status"] != "active":
            raise AgentError(409, "NETWORK_INACTIVE", "The existing platform role is not active.")
    else:
        cur.execute("""INSERT INTO party(party_type,legal_name,country,registration_id,metadata)
                       VALUES ('company',%s,%s,%s,%s) RETURNING id""",
                    (value.legal_name, value.country, value.registration_id,
                     Jsonb({"created_by": actor, "site_slug": value.site_slug})))
        manager_id = str(cur.fetchone()["id"])
    cur.execute("INSERT INTO party_role(party_id,role) VALUES (%s,'platform_operator') ON CONFLICT DO NOTHING", (manager_id,))
    cur.execute("UPDATE site SET network_manager_party_id=%s WHERE id=%s", (manager_id, site["id"]))
    return {"site_slug": value.site_slug, "manager_party_id": manager_id}


def enroll_merchant(cur, data, actor="cli"):
    value = _validated(EnrollMerchant, data)
    site = _site(cur, value.site_slug)
    manager_id = _manager(cur, site)
    supplier_id = str(value.supplier_id)
    supplier = cur.execute("SELECT * FROM supplier WHERE id=%s AND status='active' FOR UPDATE",
                           (supplier_id,)).fetchone()
    if not supplier or (supplier["is_fixture"] and not settings.fixtures_allowed()):
        raise AgentError(404, "SUPPLIER_NOT_FOUND", "An active eligible supplier is required.")
    partner_id = network.link_supplier_party(cur, supplier_id)
    sharing = {"buyer_identity": "masked", "allowed_fields": value.allowed_fields}
    cur.execute("""SELECT * FROM network_relationship
                   WHERE manager_party_id=%s AND partner_party_id=%s AND relationship_type=%s
                     AND agreement_reference=%s ORDER BY created_at DESC LIMIT 1 FOR UPDATE""",
                (manager_id, partner_id, value.relationship_type, value.agreement_reference))
    existing = cur.fetchone()
    if existing:
        if existing["status"] != "active" or existing["ends_at"] != value.valid_until:
            raise AgentError(409, "ENROLLMENT_CHANGED", "Use a new agreement reference for changed or revoked enrollment.")
        relationship_id = str(existing["id"])
        cur.execute("""SELECT * FROM authorization_agreement WHERE relationship_id=%s
                       ORDER BY created_at DESC LIMIT 1 FOR UPDATE""", (relationship_id,))
        grant = cur.fetchone()
        if (not grant or grant["status"] != "active" or grant["revoked_at"] is not None
                or grant["valid_until"] != value.valid_until or sorted(grant["scopes"]) != value.scopes
                or grant["data_sharing"] != sharing or grant["constraints_json"] != {}):
            raise AgentError(409, "ENROLLMENT_CHANGED", "The agreement is not an identical active enrollment.")
        agreement_id = str(grant["id"])
    else:
        relationship_id = network.add_network_relationship(cur, manager_id, partner_id, value.relationship_type,
                                agreement_reference=value.agreement_reference, ends_at=value.valid_until)
        agreement_id = network.create_authorization(cur, relationship_id, partner_id, manager_id,
                            value.scopes, data_sharing=sharing, valid_until=value.valid_until, activate=True)
    purposes = ["business_inquiry"]
    if "request_quote" in value.scopes:
        purposes.append("rfq")
    if "follow_up" in value.scopes:
        purposes.append("follow_up")
    permissions = {}
    for purpose in purposes:
        cur.execute("""SELECT * FROM party_contact_permission WHERE party_id=%s AND channel='api'
                       AND destination_hash=%s AND purpose=%s FOR UPDATE""",
                    (partner_id, security.token_hash(value.endpoint), purpose))
        permission = cur.fetchone()
        if permission:
            if (permission["status"] != "active" or not permission["verified_at"]
                    or permission["valid_until"] != value.valid_until):
                if existing:
                    raise AgentError(409, "PERMISSION_CHANGED", "Use a new reviewed agreement reference to renew endpoint permission.")
                # A new, explicitly reviewed merchant agreement may renew an
                # expired/revoked endpoint permission; cached bindings change.
                cur.execute("""UPDATE party_contact_permission SET status='active',verified_at=clock_timestamp(),
                               valid_until=%s WHERE id=%s""", (value.valid_until, permission["id"]))
            permissions[purpose] = str(permission["id"])
        else:
            cur.execute("""INSERT INTO party_contact_permission
                           (party_id,channel,destination_hash,purpose,verified_at,valid_until)
                           VALUES (%s,'api',%s,%s,now(),%s) RETURNING id""",
                        (partner_id, security.token_hash(value.endpoint), purpose, value.valid_until))
            permissions[purpose] = str(cur.fetchone()["id"])
    record(cur, "supplier", supplier_id, "merchant.enrolled", "operator", actor,
           {"manager_party_id": manager_id, "relationship_id": relationship_id,
            "agreement_id": agreement_id, "agreement_reference": value.agreement_reference,
            "endpoint_hash": security.token_hash(value.endpoint).hex(), "scopes": value.scopes,
            "valid_until": cases.iso(value.valid_until), "permissions": permissions})
    return {"supplier_id": supplier_id, "partner_party_id": partner_id, "manager_party_id": manager_id,
            "relationship_id": relationship_id, "agreement_id": agreement_id,
            "permission_ids": permissions, "valid_until": cases.iso(value.valid_until)}


def verify_buyer_contact(cur, data, actor="cli"):
    value = _validated(VerifyBuyerContact, data)
    project = _project(cur, str(value.case_id))
    cur.execute("""INSERT INTO buyer_contact(buyer_org_id,name,email,role,verified_at)
                   VALUES (%s,%s,%s,'authorized buyer contact',now())
                   ON CONFLICT (buyer_org_id,email) DO UPDATE SET name=excluded.name,
                     verified_at=excluded.verified_at RETURNING id""",
                (project["buyer_org_id"], value.name, value.email))
    contact_id = str(cur.fetchone()["id"])
    record(cur, "project", project["id"], "buyer.contact_verified", "operator", actor,
           {"buyer_contact_id": contact_id, "verification_reference": value.verification_reference}, project["id"])
    return {"case_id": str(value.case_id), "buyer_contact_id": contact_id}


def authorize_case(cur, data, actor="cli"):
    value = _validated(AuthorizeCase, data)
    project = _project(cur, str(value.case_id))
    contact = cur.execute("""SELECT id FROM buyer_contact WHERE id=%s AND buyer_org_id=%s
                             AND verified_at IS NOT NULL AND verified_at<=now() FOR SHARE""",
                          (value.buyer_contact_id, project["buyer_org_id"])).fetchone()
    if not contact:
        raise AgentError(403, "CONTACT_NOT_AUTHORIZED", "A verified contact of this case's buyer is required.")
    cur.execute("""SELECT id FROM supplier WHERE id=ANY(%s::uuid[]) AND status='active'
                   AND (NOT is_fixture OR %s) FOR SHARE""",
                (value.supplier_ids, settings.fixtures_allowed()))
    if {row["id"] for row in cur.fetchall()} != set(value.supplier_ids):
        raise AgentError(422, "INVALID_SUPPLIERS", "Every selected supplier must be active and eligible.")
    policy = {"allowed_supplier_ids": sorted(str(supplier) for supplier in value.supplier_ids),
              "allowed_fields": value.allowed_fields}
    # A repeated identical operator-file submission returns the existing mandate.
    cur.execute("""SELECT id FROM agent_mandate WHERE project_id=%s AND buyer_org_id=%s
                   AND authorized_by=%s AND status='active' AND revoked_at IS NULL
                   AND scopes=%s::text[] AND policy=%s AND supplier_limit=%s AND valid_until=%s
                   ORDER BY created_at DESC LIMIT 1 FOR UPDATE""",
                (project["id"], project["buyer_org_id"], value.buyer_contact_id, value.scopes,
                 Jsonb(policy), value.supplier_limit, value.valid_until))
    existing = cur.fetchone()
    if existing:
        return {"case_id": str(value.case_id), "mandate_id": str(existing["id"]),
                "valid_until": cases.iso(value.valid_until)}
    mandate_id = network.activate_mandate(cur, str(project["buyer_org_id"]), value.scopes,
                    authorized_by=str(value.buyer_contact_id), project_id=str(project["id"]),
                    supplier_limit=value.supplier_limit, policy=policy, valid_until=value.valid_until)
    cur.execute("""UPDATE agent_mandate_event SET actor_type='operator',actor_id=%s,details=details||%s
                   WHERE mandate_id=%s AND event_type='activated'""",
                (actor, Jsonb({"authorization_reference": value.authorization_reference}), mandate_id))
    record(cur, "project", project["id"], "buyer.mandate_authorized", "operator", actor,
           {"mandate_id": mandate_id, "buyer_contact_id": str(value.buyer_contact_id),
            "authorization_reference": value.authorization_reference, "scopes": value.scopes,
            "supplier_limit": value.supplier_limit, "valid_until": cases.iso(value.valid_until)}, project["id"])
    return {"case_id": str(value.case_id), "mandate_id": mandate_id, "valid_until": cases.iso(value.valid_until)}


def revoke_case_mandate(cur, data, actor="cli"):
    value = _validated(RevokeMandate, data)
    project = _project(cur, str(value.case_id))
    mandate = cur.execute("SELECT project_id FROM agent_mandate WHERE id=%s FOR UPDATE",
                          (value.mandate_id,)).fetchone()
    if not mandate or mandate["project_id"] != value.case_id:
        raise AgentError(404, "MANDATE_NOT_FOUND", "The mandate does not belong to this case.")
    network.revoke_mandate(cur, str(value.mandate_id), str(project["buyer_org_id"]), "operator", actor)
    record(cur, "project", project["id"], "buyer.mandate_revoked", "operator", actor,
           {"mandate_id": str(value.mandate_id), "reason": value.reason}, project["id"])
    return {"case_id": str(value.case_id), "mandate_id": str(value.mandate_id), "status": "revoked"}
