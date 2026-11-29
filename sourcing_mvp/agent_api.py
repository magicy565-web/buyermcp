"""
Public-site agent API.

Buyersite's Worker calls this service server-to-server (Bearer token). The browser
never sees buyer ids, supplier contacts or quote links. A draft costs nothing; a
sourcing case exists only after the buyer confirms a draft.

Run: uvicorn sourcing_mvp.agent_api:app --port 8100
"""
import asyncio
import hashlib
import hmac
import math
import os
import re
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import agent_extract, agent_store
from .database import db
from .tools.create_quote_request import create_quote_request
from .tools.discover import discover_suppliers

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
MAX_OUTREACH = 3

app = FastAPI(title="Buyersite Agent API", version="0.1.0")
router = APIRouter(prefix="/v1/public-sites/{site_slug}")
agent_store.init()


class AgentError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message


@app.exception_handler(AgentError)
async def agent_error(_: Request, error: AgentError):
    return JSONResponse({"error": {"code": error.code, "message": error.message}}, status_code=error.status)


# ---------------------------------------------------------------- models

class Unconfirmed(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(max_length=120)
    label: str = Field(max_length=200)


class Evidence(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(max_length=120)
    claim: str = Field(max_length=2000)
    value: str = Field(max_length=4000)
    status: Optional[str] = Field("", max_length=80)


class ProductContext(BaseModel):
    model_config = ConfigDict(extra="ignore")
    page_path: str = Field(max_length=240)
    title: str = Field(max_length=400)
    product_name: str = Field("", max_length=300)
    product_id: Optional[str] = Field(None, max_length=200)
    supplier_id: Optional[str] = Field(None, max_length=200)
    knowledge_revision: Optional[str] = Field(None, max_length=128)
    unconfirmed: list[Unconfirmed] = Field(default_factory=list, max_length=20)
    evidence: list[Evidence] = Field(default_factory=list, max_length=100)


class SessionIn(BaseModel):
    page_url: str = Field(max_length=2000)
    locale: str = Field("en", max_length=20)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    page_url: str = Field(max_length=2000)
    product_context: Optional[ProductContext] = None


class FieldsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quantity: Optional[float] = Field(None, gt=0, le=1_000_000_000)
    unit: Optional[str] = Field(None, max_length=10)
    application: Optional[str] = Field(None, max_length=200)
    destination: Optional[str] = Field(None, max_length=120)
    sample_request: Optional[bool] = None


class DraftEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    fields: FieldsIn


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)


# ---------------------------------------------------------------- auth

def _same(actual: str, expected: str) -> bool:
    return hmac.compare_digest(hashlib.sha256(actual.encode()).digest(), hashlib.sha256(expected.encode()).digest())


def service(site_slug: str, authorization: str, site_header: Optional[str]) -> None:
    expected = os.environ.get("BUYERSITE_SOURCING_TOKEN", "")
    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    if len(expected) < 16 or not _same(token, expected):
        raise AgentError(401, "UNAUTHORIZED", "Service authentication is required.")
    if site_header != site_slug:
        raise AgentError(403, "SITE_MISMATCH", "The site header does not match the request.")


def visitor(site_slug: str, authorization: str, site_header: Optional[str], session_header: Optional[str]) -> dict:
    service(site_slug, authorization, site_header)
    session = agent_store.get_session(site_slug, session_header) if session_header and UUID.match(session_header) else None
    if session is None:
        raise AgentError(401, "SESSION_EXPIRED", "This conversation expired. Start a new one.")
    return session


# ---------------------------------------------------------------- views

def _status(draft: dict) -> str:
    if draft["status"] == "open" and draft["expires_at"] <= agent_store.iso(agent_store.now()):
        return "expired"
    return "confirming" if draft["status"] == "confirming" else draft["status"]


def draft_view(draft: dict) -> dict:
    return {
        "id": draft["id"], "revision": draft["revision"], "status": _status(draft),
        "expires_at": draft["expires_at"], "case_id": draft["case_id"], "page_path": draft["page_path"],
        "product": {"name": draft["product"]["name"], "title": draft["product"]["title"]},
        "fields": draft["fields"], "open_questions": draft["open_questions"],
    }


def _latest_quotes(case_id: str) -> list[dict]:
    seen: dict[str, dict] = {}
    for quote in db.get_quotes_by_case(case_id):
        current = seen.get(quote["quote_request_id"])
        if current is None or quote["version"] > current["version"]:
            seen[quote["quote_request_id"]] = quote
    views = []
    for quote in seen.values():
        supplier = db.get_supplier(quote["supplier_id"])
        try:
            valid = datetime.fromisoformat(quote["quote_valid_until"].replace("Z", "+00:00"))
            valid = valid if valid.tzinfo else valid.replace(tzinfo=timezone.utc)
            expired = valid < agent_store.now()
        except ValueError:
            expired = False
        views.append({
            "id": quote["id"], "supplier_name": supplier["name"] if supplier else "Supplier",
            "currency": quote["currency"], "unit_price": quote["unit_price"], "moq": quote["moq"],
            "lead_time_days": quote["lead_time_days"], "trade_term": quote["trade_term"],
            "valid_until": quote["quote_valid_until"], "is_expired": expired,
            "payment_terms": quote["payment_terms"], "notes": quote["specification_notes"],
            "submitted_at": quote["submitted_at"],
        })
    return sorted(views, key=lambda item: item["submitted_at"], reverse=True)


def case_view(case_id: str, draft: dict) -> Optional[dict]:
    case = db.get_case(case_id)
    if case is None:
        return None
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT id, supplier_id, status, quote_deadline FROM quote_request WHERE case_id = ? ORDER BY created_at", (case_id,)).fetchall()
    requests = []
    for row in rows:
        supplier = db.get_supplier(row["supplier_id"])
        requests.append({"id": row["id"], "supplier_name": supplier["name"] if supplier else "Supplier",
                         "status": row["status"], "deadline": row["quote_deadline"]})
    quotes = _latest_quotes(case_id)
    status = "quote_received" if quotes else "quote_requested" if requests else "no_match" if not case["discovered_suppliers"] else "created"
    return {
        "id": case_id, "status": status, "created_at": case["created_at"],
        "product": {"name": draft["product"]["name"], "title": draft["product"]["title"]},
        "fields": draft["fields"], "requests": requests, "quotes": quotes, "outreach": "manual",
    }


# ---------------------------------------------------------------- chat helpers

def _format_quantity(fields: dict) -> str:
    return f"{fields['quantity']:g} {fields['unit']}"


def _answer_from_evidence(text: str, context: Optional[ProductContext]) -> str:
    words = {w for w in re.findall(r"[a-z0-9\u4e00-\u9fff]{3,}", text.lower())}
    scored = []
    for item in (context.evidence if context else []):
        haystack = (item.claim + " " + item.value).lower()
        score = sum(1 for word in words if word in haystack)
        if score:
            scored.append((score, item))
    scored.sort(key=lambda pair: -pair[0])
    if not scored:
        return ("I can answer from the facts published on this page, and I can draft a sourcing request for you. "
                "Tell me the quantity, what it is for and where it should go.")
    lines = [f"{item.claim}: {item.value}" + (f" ({item.status.replace('-', ' ')})" if item.status else "") for _, item in scored[:2]]
    return "From the published record: " + " ".join(lines) + " Price, minimum order and lead time are not confirmed until a supplier quotes."


def handle_chat(session: dict, body: ChatIn) -> dict:
    context = body.product_context
    text = body.message.strip()
    session_id = session["id"]
    agent_store.add_message(session_id, "user", "text", text)
    current = agent_store.open_draft(session_id)
    known = {**session["pending"], **(current["fields"] if current else {})}
    product_name = (context.product_name or context.title) if context else ""
    extracted = agent_extract.extract(text, product_name, known)
    intends_to_buy = bool(extracted) or bool(agent_extract.BUY_INTENT.search(text)) or current is not None or bool(session["pending"])
    capabilities = {"model": agent_extract.model_configured(), "drafts": True, "cases": True}

    if not intends_to_buy or context is None:
        answer = _answer_from_evidence(text, context) if context else (
            "Open a product article first so I can attach its specification, then tell me what you need.")
        agent_store.add_message(session_id, "assistant", "text", answer)
        return {"answer": answer, "capabilities": capabilities}

    merged = {**known, **extracted}
    missing = [key for key in ("quantity", "destination") if not merged.get(key)]
    if missing:
        agent_store.set_pending(session_id, merged)
        question = ("How much do you need, and in what unit? For example, 200 m." if missing[0] == "quantity"
                    else "Where should it be delivered? A city or country is enough.")
        agent_store.add_message(session_id, "assistant", "clarify", question)
        return {"answer": question, "clarify": {"field": missing[0]}, "capabilities": capabilities}

    open_questions = [{"id": item.id, "label": item.label} for item in context.unconfirmed[:3]]
    if merged.get("sample_request") and not any(q["id"] == "samples" for q in open_questions):
        open_questions.insert(0, {"id": "samples", "label": "Sample availability and charges"})
    product = {"name": product_name, "title": context.title, "product_id": context.product_id,
               "supplier_id": context.supplier_id, "knowledge_revision": context.knowledge_revision}
    if current and current["fields"] == merged and current["page_path"] == context.page_path:
        draft = current
    else:
        draft = agent_store.create_draft(session_id, context.page_path, product, merged, open_questions)
    agent_store.set_pending(session_id, {})
    note = " Sample availability still needs confirmation." if merged.get("sample_request") else " Price and lead time stay unconfirmed until a supplier quotes."
    answer = "I've drafted the request." + note + " Review it, then create the case or edit the details."
    agent_store.add_message(session_id, "assistant", "draft", answer, draft_id=draft["id"])
    return {"answer": answer, "draft": draft_view(draft), "capabilities": capabilities}


def _requirements(draft: dict) -> tuple[str, dict]:
    fields = draft["fields"]
    parts = [draft["product"]["name"] or draft["product"]["title"]]
    if fields.get("application"):
        parts.append("for " + fields["application"])
    description = " ".join(parts) + f". Quantity {_format_quantity(fields)}. Deliver to {fields['destination']}."
    return description, {
        "quantity": fields["quantity"], "unit": fields["unit"], "destination": fields["destination"],
        "application": fields.get("application"), "sample_request": bool(fields.get("sample_request")),
        "source_page": draft["page_path"],
    }


def confirm_draft(session: dict, draft: dict, revision: int, key: str) -> tuple[dict, bool]:
    session_id = session["id"]
    key_hash = hashlib.sha256(key.encode()).hexdigest()
    if not agent_store.claim_confirmation(draft["id"], session_id, revision, key_hash):
        latest = agent_store.get_draft(draft["id"], session_id)
        status = _status(latest)
        if status == "confirmed" and latest["revision"] == revision:
            return case_view(latest["case_id"], latest), False
        if status == "superseded":
            raise AgentError(409, "DRAFT_SUPERSEDED", "A newer draft replaced this one. Review the latest draft.")
        if status == "expired":
            raise AgentError(410, "DRAFT_EXPIRED", "This draft expired. Describe the request again.")
        if status == "confirming":
            raise AgentError(409, "CONFIRMATION_IN_PROGRESS", "This request is already being created.")
        raise AgentError(409, "DRAFT_CHANGED", "The draft changed. Review it before confirming.")
    try:
        description, requirements = _requirements(draft)
        found = asyncio.run(discover_suppliers({
            "product_description": description, "requirements": requirements,
            "max_results": MAX_OUTREACH, "buyer_id": session["buyer_id"]}))
        case_id = str(found["case_id"])
        # The case row exists from here on, so link it before anything that can fail.
        agent_store.finish_confirmation(draft["id"], case_id)
        base_url = os.environ.get("QUOTE_PORTAL_BASE_URL", "http://localhost:8000")
        for match in found["matches"]:
            created = asyncio.run(create_quote_request({
                "case_id": case_id, "supplier_id": match["supplier_id"],
                "product_name": draft["product"]["name"] or draft["product"]["title"],
                "product_description": description, "quantity": max(1, math.ceil(draft["fields"]["quantity"])),
                "specifications": requirements, "buyer_id": session["buyer_id"], "confirm": True, "base_url": base_url}))
            agent_store.save_quote_link(created["quote_request_id"], case_id, match["supplier_id"], created["quote_link"])
        if found["matches"]:
            db.update_case(case_id, {"status": "inquiring"})
    except Exception:
        if not agent_store.get_draft(draft["id"], session_id)["case_id"]:
            agent_store.release_confirmation(draft["id"])
        raise
    confirmed = agent_store.get_draft(draft["id"], session_id)
    text = ("The case is created. I have not found a matching supplier yet." if not found["matches"]
            else "The case is created and the quote requests are ready. A person forwards them to suppliers; I'll show each quote here as it arrives.")
    agent_store.add_message(session_id, "assistant", "case", text, draft_id=draft["id"], case_id=case_id)
    return case_view(case_id, confirmed), True


# ---------------------------------------------------------------- routes

@router.post("/sessions", status_code=201)
def create_session(site_slug: str, body: SessionIn, authorization: str = Header(""), x_buyersite_site: Optional[str] = Header(None)):
    service(site_slug, authorization, x_buyersite_site)
    return {"session_id": agent_store.create_session(site_slug, body.page_url, body.locale)["id"]}


@router.post("/chat")
def chat(site_slug: str, body: ChatIn, authorization: str = Header(""), x_buyersite_site: Optional[str] = Header(None),
         x_visitor_session: Optional[str] = Header(None)):
    return handle_chat(visitor(site_slug, authorization, x_buyersite_site, x_visitor_session), body)


@router.get("/state")
def state(site_slug: str, authorization: str = Header(""), x_buyersite_site: Optional[str] = Header(None),
          x_visitor_session: Optional[str] = Header(None)):
    session = visitor(site_slug, authorization, x_buyersite_site, x_visitor_session)
    drafts = agent_store.list_drafts(session["id"])
    return {
        "messages": [{"id": m["seq"], "role": m["role"], "kind": m["kind"], "text": m["text"],
                      "draft_id": m["draft_id"], "case_id": m["case_id"], "created_at": m["created_at"]}
                     for m in agent_store.list_messages(session["id"])],
        "drafts": {d["id"]: draft_view(d) for d in drafts},
        "cases": {d["case_id"]: case_view(d["case_id"], d) for d in drafts if d["case_id"]},
    }


@router.patch("/drafts/{draft_id}")
def edit_draft(site_slug: str, draft_id: str, body: DraftEdit, authorization: str = Header(""),
               x_buyersite_site: Optional[str] = Header(None), x_visitor_session: Optional[str] = Header(None)):
    session = visitor(site_slug, authorization, x_buyersite_site, x_visitor_session)
    draft = agent_store.get_draft(draft_id, session["id"]) if UUID.match(draft_id) else None
    if draft is None:
        raise AgentError(404, "DRAFT_NOT_FOUND", "The draft was not found.")
    supplied = body.fields.model_dump(exclude_none=True)
    clear_application = supplied.get("application") == ""
    if clear_application:
        supplied.pop("application")
    changes = agent_extract.sanitize(supplied)
    if any(key not in changes for key in supplied):
        raise AgentError(422, "INVALID_FIELD", "Check the quantity, unit and destination.")
    if "quantity" in supplied and "unit" not in supplied:
        changes["unit"] = draft["fields"]["unit"]
    merged = {**draft["fields"], **changes}
    if clear_application:
        merged.pop("application", None)
    if _status(draft) != "open":
        raise AgentError(409, "DRAFT_NOT_EDITABLE", "This draft can no longer be edited.")
    if agent_store.edit_draft(draft_id, session["id"], body.revision, merged) != "ok":
        raise AgentError(409, "DRAFT_CHANGED", "The draft changed. Review it before editing.")
    return {"draft": draft_view(agent_store.get_draft(draft_id, session["id"]))}


@router.post("/drafts/{draft_id}/confirm")
def confirm(site_slug: str, draft_id: str, body: ConfirmIn, authorization: str = Header(""),
            x_buyersite_site: Optional[str] = Header(None), x_visitor_session: Optional[str] = Header(None),
            idempotency_key: Optional[str] = Header(None)):
    session = visitor(site_slug, authorization, x_buyersite_site, x_visitor_session)
    if not idempotency_key or not UUID.match(idempotency_key):
        raise AgentError(400, "INVALID_IDEMPOTENCY_KEY", "Refresh the page before trying again.")
    draft = agent_store.get_draft(draft_id, session["id"]) if UUID.match(draft_id) else None
    if draft is None:
        raise AgentError(404, "DRAFT_NOT_FOUND", "The draft was not found.")
    case, created = confirm_draft(session, draft, body.revision, idempotency_key)
    return JSONResponse({"case": case, "draft": draft_view(agent_store.get_draft(draft_id, session["id"])), "replay": not created},
                        status_code=201 if created else 200)


@router.get("/cases/{case_id}")
def get_case(site_slug: str, case_id: str, authorization: str = Header(""), x_buyersite_site: Optional[str] = Header(None),
             x_visitor_session: Optional[str] = Header(None)):
    session = visitor(site_slug, authorization, x_buyersite_site, x_visitor_session)
    draft = agent_store.get_draft_by_case(case_id, session["id"]) if UUID.match(case_id) else None
    case = case_view(case_id, draft) if draft else None
    if case is None:
        raise AgentError(404, "CASE_NOT_FOUND", "The case was not found.")
    return {"case": case}


@router.get("/admin/cases/{case_id}/quote-links")
def admin_quote_links(site_slug: str, case_id: str, authorization: str = Header("")):
    expected = os.environ.get("BUYERMCP_ADMIN_TOKEN", "")
    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    if len(expected) < 32 or not _same(token, expected):
        raise AgentError(401, "OWNER_AUTH_REQUIRED", "Owner authentication is required.")
    return {"links": agent_store.quote_links(case_id)}


@app.get("/health")
def health():
    return {"ok": True}


app.include_router(router)
