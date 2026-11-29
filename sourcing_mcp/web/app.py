"""
HTTP surface of the product core:
  /v1/public-sites/{slug}/...   server-to-server API for site plugins (Bearer service token)
  /q/{token}                    supplier quote portal (one-time link)
  /ops/...                      operator console (session cookie + CSRF)
  /webhooks/email               provider events and inbound replies (Svix signature)
  /cron/tick                    scheduled work (Bearer CRON_SECRET)
"""
import hmac
import json
from decimal import Decimal
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, FastAPI, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field

from ..core import cases, db, notify, outreach, portal, security, settings
from ..core.events import AgentError

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
# Plain decimal text: Decimal.normalize() alone renders 200 as "2E+2".
TEMPLATES.env.filters["num"] = lambda value: "—" if value is None else format(Decimal(value).normalize(), "f")


class ProductContext(BaseModel):
    model_config = ConfigDict(extra="ignore")
    page_path: str = Field(max_length=240)
    title: str = Field(max_length=400)
    product_name: str = Field("", max_length=300)
    product_id: Optional[str] = Field(None, max_length=200)
    supplier_id: Optional[str] = Field(None, max_length=200)
    knowledge_revision: Optional[str] = Field(None, max_length=128)
    unconfirmed: list[dict] = Field(default_factory=list, max_length=20)
    evidence: list[dict] = Field(default_factory=list, max_length=100)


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


def _bearer(value: str) -> str:
    return value.removeprefix("Bearer ").strip() if value else ""


def _site(cur, slug: str, authorization: str, site_header: Optional[str]) -> dict:
    site = cases.authenticate_site(cur, slug, _bearer(authorization))
    if site_header != slug:
        raise AgentError(403, "SITE_MISMATCH", "The site header does not match the request.")
    return site


def agent_router() -> APIRouter:
    router = APIRouter(prefix="/v1/public-sites/{site_slug}")

    @router.post("/sessions", status_code=201)
    def create_session(site_slug: str, body: SessionIn, authorization: str = Header(""), x_buyersite_site: Optional[str] = Header(None)):
        with db.connect() as conn, conn.cursor() as cur:
            site = _site(cur, site_slug, authorization, x_buyersite_site)
            return {"session_id": cases.create_session(cur, site, body.page_url, body.locale)}

    @router.post("/chat")
    def chat(site_slug: str, body: ChatIn, authorization: str = Header(""), x_buyersite_site: Optional[str] = Header(None),
             x_visitor_session: Optional[str] = Header(None)):
        with db.connect() as conn, conn.cursor() as cur:
            session = cases.get_session(cur, _site(cur, site_slug, authorization, x_buyersite_site), x_visitor_session)
            context = body.product_context.model_dump() if body.product_context else None
            return cases.handle_chat(cur, session, body.message.strip(), context)

    @router.get("/state")
    def state(site_slug: str, authorization: str = Header(""), x_buyersite_site: Optional[str] = Header(None),
              x_visitor_session: Optional[str] = Header(None)):
        with db.connect() as conn, conn.cursor() as cur:
            session = cases.get_session(cur, _site(cur, site_slug, authorization, x_buyersite_site), x_visitor_session)
            return cases.session_state(cur, session)

    @router.patch("/drafts/{draft_id}")
    def edit(site_slug: str, draft_id: str, body: DraftEdit, authorization: str = Header(""),
             x_buyersite_site: Optional[str] = Header(None), x_visitor_session: Optional[str] = Header(None)):
        with db.connect() as conn, conn.cursor() as cur:
            session = cases.get_session(cur, _site(cur, site_slug, authorization, x_buyersite_site), x_visitor_session)
            return {"draft": cases.edit_draft(cur, session, draft_id, body.revision, body.fields.model_dump(exclude_none=True))}

    @router.post("/drafts/{draft_id}/confirm")
    def confirm(site_slug: str, draft_id: str, body: ConfirmIn, authorization: str = Header(""),
                x_buyersite_site: Optional[str] = Header(None), x_visitor_session: Optional[str] = Header(None),
                idempotency_key: Optional[str] = Header(None)):
        if not idempotency_key or not cases.UUID.match(idempotency_key):
            raise AgentError(400, "INVALID_IDEMPOTENCY_KEY", "Refresh the page before trying again.")
        with db.connect() as conn, conn.cursor() as cur:
            session = cases.get_session(cur, _site(cur, site_slug, authorization, x_buyersite_site), x_visitor_session)
            case, draft, created = cases.confirm_draft(cur, session, draft_id, body.revision, idempotency_key)
        return JSONResponse({"case": case, "draft": draft, "replay": not created}, status_code=201 if created else 200)

    @router.get("/cases/{case_id}")
    def get_case(site_slug: str, case_id: str, authorization: str = Header(""), x_buyersite_site: Optional[str] = Header(None),
                 x_visitor_session: Optional[str] = Header(None)):
        with db.connect() as conn, conn.cursor() as cur:
            session = cases.get_session(cur, _site(cur, site_slug, authorization, x_buyersite_site), x_visitor_session)
            return {"case": cases.session_case(cur, session, case_id)}

    return router


def portal_router() -> APIRouter:
    router = APIRouter()

    @router.get("/q/{token}", response_class=HTMLResponse)
    def quote_form(request: Request, token: str):
        try:
            with db.connect() as conn, conn.cursor() as cur:
                row = portal.load(cur, token)
        except AgentError as error:
            return TEMPLATES.TemplateResponse(request, "portal_closed.html", {"message": error.message}, status_code=error.status)
        return TEMPLATES.TemplateResponse(request, "portal_form.html", {"row": row, "currencies": portal.CURRENCIES,
                                                                       "incoterms": portal.INCOTERMS, "error": None, "form": {}})

    @router.post("/q/{token}", response_class=HTMLResponse)
    async def quote_submit(request: Request, token: str):
        form = {key: str(value) for key, value in (await request.form()).items()}
        try:
            with db.connect() as conn, conn.cursor() as cur:
                portal.submit(cur, token, form)
        except AgentError as error:
            if error.status != 422:
                return TEMPLATES.TemplateResponse(request, "portal_closed.html", {"message": error.message}, status_code=error.status)
            with db.connect() as conn, conn.cursor() as cur:
                row = portal.load(cur, token)
            return TEMPLATES.TemplateResponse(request, "portal_form.html", {"row": row, "currencies": portal.CURRENCIES,
                                              "incoterms": portal.INCOTERMS, "error": error.message, "form": form}, status_code=422)
        return TEMPLATES.TemplateResponse(request, "portal_done.html", {})

    return router


def hooks_router() -> APIRouter:
    router = APIRouter()

    @router.post("/webhooks/email")
    async def email_events(request: Request, svix_id: str = Header(""), svix_timestamp: str = Header(""), svix_signature: str = Header("")):
        secret = settings.env("RESEND_WEBHOOK_SECRET")
        body = await request.body()
        if not secret:
            raise AgentError(503, "WEBHOOK_NOT_CONFIGURED", "Email webhooks are not configured.")
        if len(body) > 1_000_000 or not security.verify_svix(secret, svix_id, svix_timestamp, svix_signature, body):
            raise AgentError(401, "BAD_SIGNATURE", "The webhook signature is not valid.")
        try:
            payload = json.loads(body)
        except ValueError:
            raise AgentError(400, "INVALID_JSON", "The webhook body is not JSON.")
        with db.connect() as conn, conn.cursor() as cur:
            return {"result": outreach.handle_provider_event(cur, payload)}

    @router.api_route("/cron/tick", methods=["GET", "POST"])
    def tick(request: Request, authorization: str = Header("")):
        secret = settings.env("CRON_SECRET")
        if len(secret) < 16 or not hmac.compare_digest(_bearer(authorization), secret):
            raise AgentError(401, "UNAUTHORIZED", "Cron authentication is required.")
        with db.connect() as conn:
            with conn.cursor() as cur:
                reminders = outreach.queue_reminders(cur)
                expired = outreach.expire(cur)
            conn.commit()
            sent = outreach.process_outbox(conn, request.app.state.transport)
            pushed = notify.deliver(conn, request.app.state.post)
        return {"reminders": reminders, "expired": expired, "outbox": sent, "notifications": pushed}

    @router.get("/health")
    def health():
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS pending FROM outbox_email WHERE status = 'pending'")
            pending = cur.fetchone()["pending"]
        return {"ok": True, "database": "ok", "email": "configured" if settings.env("RESEND_API_KEY") else "not_configured",
                "outbox_pending": pending}

    return router


def create_app(transport=None, post=None) -> FastAPI:
    from .ops import ops_router

    app = FastAPI(title="Buyer agent core", version="1.0.0", docs_url=None if settings.production() else "/docs")
    app.state.transport = transport if transport is not None else outreach.default_transport()
    app.state.post = post

    @app.exception_handler(AgentError)
    async def agent_error(_: Request, error: AgentError):
        return JSONResponse({"error": {"code": error.code, "message": error.message}}, status_code=error.status)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.include_router(agent_router())
    app.include_router(portal_router())
    app.include_router(hooks_router())
    app.include_router(ops_router())
    return app
