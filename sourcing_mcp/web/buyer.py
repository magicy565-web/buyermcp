"""Same-origin buyer workspace over the existing authenticated BuyerAgent.

The browser never receives the Site service token. A signed, site-bound HttpOnly
cookie selects the existing PostgreSQL visitor session; no second user or Case
store is introduced here. An anonymous session is not a purchasing mandate.
"""
import hashlib
import hmac
import re
from urllib.parse import urlsplit

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from ..buyer_agent import BuyerAgent, Caller
from ..buyer_agent import models
from ..buyer_agent.tools import invoke_tool
from ..core import cases, db, extract, settings
from ..core.events import AgentError

MAX_BODY_BYTES = 32 * 1024


class ChatBody(models.PrepareDraft):
    page_url: str = Field("", max_length=2000)


class DraftBody(models.ToolInput):
    revision: int = Field(ge=1)
    fields: models.CaseFields


class ConfirmDraftBody(models.ToolInput):
    revision: int = Field(ge=1)


def _configured_site(site_slug):
    slug = settings.env("BUYERMCP_SITE_SLUG")
    token = settings.env("BUYERMCP_SITE_TOKEN")
    if not slug or not token or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}", slug):
        raise AgentError(503, "BUYER_WORKSPACE_UNAVAILABLE", "The buyer workspace has not been configured.")
    if site_slug != slug:
        raise AgentError(404, "SITE_NOT_FOUND", "The buyer workspace was not found.")
    return slug, token


def _secret(request):
    configured = settings.env("BUYERMCP_BROWSER_SECRET")
    if configured:
        if len(configured) < 32:
            raise AgentError(503, "BUYER_WORKSPACE_UNAVAILABLE", "The buyer workspace session configuration is incomplete.")
        return configured.encode()
    if settings.production():
        raise AgentError(503, "BUYER_WORKSPACE_UNAVAILABLE", "The buyer workspace session configuration is incomplete.")
    return request.app.state.buyer_browser_secret


def _cookie_name(slug):
    prefix = "__Host-buyermcp_buyer_" if settings.production() else "buyermcp_buyer_"
    return prefix + hashlib.sha256(slug.encode()).hexdigest()[:12]


def _mac(secret, purpose, slug, value):
    return hmac.new(secret, f"{purpose}\n{slug}\n{value}".encode(), hashlib.sha256).hexdigest()


def _signed_cookie(request, slug, session):
    value = f"v1.{session['id']}.{int(session['expires_at'].timestamp())}"
    return value + "." + _mac(_secret(request), "session", slug, value)


def _session_id(request, slug):
    cookie = request.cookies.get(_cookie_name(slug), "")
    parts = cookie.split(".")
    if (len(parts) != 4 or parts[0] != "v1" or not cases.UUID.fullmatch(parts[1])
            or not re.fullmatch(r"[0-9]{1,12}", parts[2]) or not re.fullmatch(r"[0-9a-f]{64}", parts[3])):
        raise AgentError(401, "SESSION_EXPIRED", "This conversation expired. Start a new one explicitly to continue.")
    value = ".".join(parts[:3])
    if (len(parts[2]) > 12 or int(parts[2]) <= int(cases.now().timestamp())
            or not hmac.compare_digest(parts[3], _mac(_secret(request), "session", slug, value))):
        raise AgentError(401, "SESSION_EXPIRED", "This conversation expired. Start a new one explicitly to continue.")
    return parts[1]


def _csrf(request, slug, cookie=None):
    value = cookie if cookie is not None else request.cookies.get(_cookie_name(slug), "")
    return _mac(_secret(request), "csrf", slug, value)


def _origin(value):
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            return None
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return None
        return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None


def _same_origin(request):
    origin = request.headers.get("origin")
    expected = _origin(settings.public_base_url())
    actual = _origin(f"{request.url.scheme}://{request.url.netloc}")
    if not expected or (settings.production() and expected[0] != "https"):
        raise AgentError(503, "BUYER_WORKSPACE_UNAVAILABLE", "The buyer workspace origin configuration is incomplete.")
    if actual != expected:
        raise AgentError(403, "ORIGIN_REJECTED", "Open this workspace at its configured address.")
    if origin is not None and (not expected or _origin(origin) != expected):
        raise AgentError(403, "ORIGIN_REJECTED", "Open this workspace directly before continuing.")
    if request.headers.get("sec-fetch-site", "none") not in ("same-origin", "none"):
        raise AgentError(403, "ORIGIN_REJECTED", "Open this workspace directly before continuing.")


def _mutation(request, slug):
    _same_origin(request)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise AgentError(415, "JSON_REQUIRED", "Send a JSON request from the buyer workspace.")
    _session_id(request, slug)
    supplied = request.headers.get("x-csrf-token", "")
    if not re.fullmatch(r"[0-9a-f]{64}", supplied) or not hmac.compare_digest(supplied, _csrf(request, slug)):
        raise AgentError(403, "CSRF_INVALID", "Refresh this workspace before trying again.")


def _agent(request, site_slug, *, write=False):
    slug, token = _configured_site(site_slug)
    if write:
        _mutation(request, slug)
    else:
        _same_origin(request)
    return BuyerAgent(Caller(slug, token, _session_id(request, slug), slug))


def _invoke(request, site_slug, name, data, *, write=False):
    try:
        return invoke_tool(_agent(request, site_slug, write=write), name, data)
    except ValueError as error:
        raise AgentError(422, "INVALID_ARGUMENTS", str(error)) from error


def _bootstrap(request, site_slug, *, restart=False):
    slug, token = _configured_site(site_slug)
    _secret(request)
    _same_origin(request)
    existing = request.cookies.get(_cookie_name(slug))
    with db.connect() as conn, conn.cursor() as cur:
        site = cases.authenticate_site(cur, slug, token)
        if existing and not restart:
            session = cases.get_session(cur, site, _session_id(request, slug))
            cookie = existing
        else:
            session_id = cases.create_session(cur, site, f"/buyer/{slug}", "zh-CN")
            session = cases.get_session(cur, site, session_id)
            cookie = _signed_cookie(request, slug, session)
        state = cases.session_state(cur, session)
    response = JSONResponse({"site": {"slug": slug, "title": site["name"]},
                             "csrf_token": _csrf(request, slug, cookie),
                             "state": state, "model": extract.model_status()})
    response.set_cookie(_cookie_name(slug), cookie, path="/" if settings.production() else f"/buyer/{slug}",
                        max_age=max(0, int(session["expires_at"].timestamp() - cases.now().timestamp())),
                        httponly=True, secure=settings.production() or request.url.scheme == "https", samesite="strict")
    return response


def buyer_router(templates):
    router = APIRouter(prefix="/buyer/{site_slug}")

    @router.get("")
    def workspace(request: Request, site_slug: str):
        slug, token = _configured_site(site_slug)
        _secret(request)
        _same_origin(request)
        with db.connect() as conn, conn.cursor() as cur:
            site = cases.authenticate_site(cur, slug, token)
        return templates.TemplateResponse(request, "buyer_workspace.html", {"site_slug": slug, "site_title": site["name"]})

    @router.get("/api/bootstrap")
    def bootstrap(request: Request, site_slug: str):
        return _bootstrap(request, site_slug)

    @router.post("/api/session/new")
    def new_session(request: Request, site_slug: str, body: models.EmptyInput):
        _same_origin(request)
        if (request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json"
                or request.headers.get("x-buyer-workspace") != "1"):
            raise AgentError(403, "CSRF_INVALID", "Start a new conversation from the buyer workspace.")
        # A custom header and same-origin policy protect this explicit reset.
        # Expired sessions cannot supply a fresh session-bound CSRF token.
        return _bootstrap(request, site_slug, restart=True)

    @router.get("/api/state")
    def state(request: Request, site_slug: str):
        return _invoke(request, site_slug, "get_sourcing_state", {})

    @router.post("/api/chat")
    def chat(request: Request, site_slug: str, body: ChatBody):
        data = {"message": body.message, "start_new": body.start_new}
        if body.product_context:
            # This workspace collects buyer intent, not published supplier facts.
            context = body.product_context
            data["product_context"] = {"page_path": f"/buyer/{site_slug}", "title": context.title,
                                       "product_name": context.product_name, "evidence": [], "unconfirmed": []}
        return _invoke(request, site_slug, "prepare_sourcing_draft", data, write=True)

    @router.patch("/api/drafts/{draft_id}")
    def edit(request: Request, site_slug: str, draft_id: str, body: DraftBody):
        return _invoke(request, site_slug, "edit_sourcing_draft",
                       {"draft_id": draft_id, **body.model_dump(exclude_none=True)}, write=True)

    @router.post("/api/drafts/{draft_id}/confirm")
    def confirm(request: Request, site_slug: str, draft_id: str, body: ConfirmDraftBody,
                idempotency_key: str = Header("")):
        result = _invoke(request, site_slug, "create_sourcing_case",
                         {"draft_id": draft_id, "revision": body.revision, "idempotency_key": idempotency_key}, write=True)
        return JSONResponse(result, status_code=200 if result["replay"] else 201)

    @router.get("/api/cases/{case_id}")
    def get_case(request: Request, site_slug: str, case_id: str):
        return _invoke(request, site_slug, "get_sourcing_case", {"case_id": case_id})

    @router.patch("/api/cases/{case_id}")
    def update_case(request: Request, site_slug: str, case_id: str, body: models.CaseUpdateBody):
        return _invoke(request, site_slug, "update_sourcing_case", {"case_id": case_id, **body.model_dump(exclude_none=True)}, write=True)

    @router.get("/api/cases/{case_id}/merchant-agents")
    def merchant_agents(request: Request, site_slug: str, case_id: str, mandate_id: str):
        return _invoke(request, site_slug, "discover_merchant_agents", {"case_id": case_id, "mandate_id": mandate_id})

    @router.post("/api/cases/{case_id}/merchant-qualifications/preview")
    def qualification_preview(request: Request, site_slug: str, case_id: str, body: models.QualificationPreviewBody):
        return _invoke(request, site_slug, "preview_merchant_qualification", {"case_id": case_id, **body.model_dump()}, write=True)

    @router.post("/api/cases/{case_id}/merchant-qualifications/{qualification_id}/confirm")
    def qualification_confirm(request: Request, site_slug: str, case_id: str, qualification_id: str, body: models.ConfirmationBody):
        return _invoke(request, site_slug, "confirm_merchant_qualification",
                       {"case_id": case_id, "qualification_id": qualification_id, **body.model_dump()}, write=True)

    @router.get("/api/cases/{case_id}/merchant-qualifications/{qualification_id}")
    def qualification_get(request: Request, site_slug: str, case_id: str, qualification_id: str):
        return _invoke(request, site_slug, "get_merchant_qualification", {"case_id": case_id, "qualification_id": qualification_id})

    @router.post("/api/cases/{case_id}/merchant-quotes/preview")
    def quote_preview(request: Request, site_slug: str, case_id: str, body: models.QuotePreviewBody):
        return _invoke(request, site_slug, "preview_merchant_quote", {"case_id": case_id, **body.model_dump()}, write=True)

    @router.post("/api/cases/{case_id}/merchant-quotes/{dispatch_id}/confirm")
    def quote_confirm(request: Request, site_slug: str, case_id: str, dispatch_id: str, body: models.ConfirmationBody):
        return _invoke(request, site_slug, "request_merchant_quote",
                       {"case_id": case_id, "dispatch_id": dispatch_id, **body.model_dump()}, write=True)

    @router.get("/api/cases/{case_id}/merchant-quotes/{dispatch_id}")
    def quote_get(request: Request, site_slug: str, case_id: str, dispatch_id: str):
        return _invoke(request, site_slug, "get_merchant_quote", {"case_id": case_id, "dispatch_id": dispatch_id})

    @router.post("/api/cases/{case_id}/merchant-quotes/{dispatch_id}/track")
    def quote_track(request: Request, site_slug: str, case_id: str, dispatch_id: str, body: models.EmptyInput):
        return _invoke(request, site_slug, "track_merchant_quote", {"case_id": case_id, "dispatch_id": dispatch_id}, write=True)

    return router
