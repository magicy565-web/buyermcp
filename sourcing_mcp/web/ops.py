"""Operator console: approval queue, case review, quote release, supplier registry and reply triage."""
import secrets
from datetime import timedelta
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..core import cases, db, merchant_sourcing, outreach, portal, security, settings, suppliers
from ..core.events import AgentError
from .app import TEMPLATES

COOKIE = "ops_session"
SESSION_TTL = timedelta(hours=12)


def _operator(cur, request: Request) -> Optional[dict]:
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    cur.execute("""SELECT u.id, u.email, u.name, u.role, s.csrf FROM ops_session s JOIN ops_user u ON u.id = s.ops_user_id
                   WHERE s.token_hash = %s AND s.expires_at > now() AND u.disabled_at IS NULL""", (security.token_hash(token),))
    return cur.fetchone()


def _check_post(request: Request, operator: dict, form) -> None:
    origin = request.headers.get("origin")
    if origin and urlparse(origin).netloc != request.headers.get("host"):
        raise AgentError(403, "ORIGIN_REJECTED", "Cross-site form submission rejected.")
    if not secrets.compare_digest(str(form.get("csrf", "")), operator["csrf"]):
        raise AgentError(403, "CSRF", "The form expired. Reload the page and try again.")


def _login_redirect() -> RedirectResponse:
    return RedirectResponse("/ops/login", status_code=303)


def ops_router() -> APIRouter:
    router = APIRouter(prefix="/ops")

    @router.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        return TEMPLATES.TemplateResponse(request, "ops_login.html", {"error": None})

    @router.post("/login", response_class=HTMLResponse)
    async def login(request: Request):
        form = await request.form()
        email, password = str(form.get("email", "")).strip().lower(), str(form.get("password", ""))
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, password_hash FROM ops_user WHERE lower(email) = %s AND disabled_at IS NULL", (email,))
            user = cur.fetchone()
            if not user or not security.check_password(password, user["password_hash"]):
                return TEMPLATES.TemplateResponse(request, "ops_login.html", {"error": "Email or password is not right."}, status_code=401)
            token = security.new_token()
            cur.execute("INSERT INTO ops_session (token_hash, ops_user_id, csrf, expires_at) VALUES (%s, %s, %s, now() + %s)",
                        (security.token_hash(token), user["id"], security.new_token(16), SESSION_TTL))
        response = RedirectResponse("/ops", status_code=303)
        response.set_cookie(COOKIE, token, httponly=True, secure=settings.production(), samesite="lax", path="/ops",
                            max_age=int(SESSION_TTL.total_seconds()))
        return response

    @router.post("/logout")
    async def logout(request: Request):
        with db.connect() as conn, conn.cursor() as cur:
            operator = _operator(cur, request)
            if operator:
                _check_post(request, operator, await request.form())
                cur.execute("DELETE FROM ops_session WHERE token_hash = %s", (security.token_hash(request.cookies[COOKIE]),))
        response = _login_redirect()
        response.delete_cookie(COOKIE, path="/ops")
        return response

    @router.get("", response_class=HTMLResponse)
    def queue(request: Request):
        with db.connect() as conn, conn.cursor() as cur:
            operator = _operator(cur, request)
            if not operator:
                return _login_redirect()
            cur.execute("""SELECT p.id, p.title, p.created_at, p.requirements, a.supplier_ids, s.slug AS site
                           FROM project p JOIN rfq r ON r.project_id = p.id
                           JOIN LATERAL (SELECT * FROM rfq_approval WHERE rfq_id = r.id ORDER BY created_at DESC LIMIT 1) a ON true
                           LEFT JOIN site s ON s.id = p.site_id
                           WHERE r.status = 'pending_approval' ORDER BY p.created_at""")
            pending = cur.fetchall()
            cur.execute("""SELECT q.id, q.currency, q.submitted_at, r.project_id, r.title, coalesce(s.name_en, s.legal_name_zh) AS supplier
                           FROM quote q JOIN rfq r ON r.id = q.rfq_id JOIN supplier s ON s.id = q.supplier_id
                           WHERE q.released_at IS NULL AND q.status = 'submitted' ORDER BY q.submitted_at""")
            quotes = cur.fetchall()
            cur.execute("SELECT id, from_address, subject, received_at FROM inbound_email WHERE triage_status = 'new' ORDER BY received_at DESC LIMIT 50")
            inbound = cur.fetchall()
            cur.execute("""SELECT d.id, d.failure_reason, r.project_id, r.title, coalesce(s.name_en, s.legal_name_zh) AS supplier
                           FROM rfq_dispatch d JOIN rfq r ON r.id = d.rfq_id JOIN supplier s ON s.id = d.supplier_id
                           WHERE d.status = 'failed' ORDER BY d.created_at DESC LIMIT 50""")
            failed = cur.fetchall()
            cur.execute("SELECT count(*) AS n FROM outbox_email WHERE status = 'pending'")
            outbox = cur.fetchone()["n"]
        return TEMPLATES.TemplateResponse(request, "ops_queue.html", {"operator": operator, "pending": pending, "quotes": quotes,
                                          "inbound": inbound, "failed": failed, "outbox": outbox,
                                          "transport": request.app.state.transport is not None})

    @router.get("/cases/{project_id}", response_class=HTMLResponse)
    def case_detail(request: Request, project_id: str, error: Optional[str] = None):
        if not cases.UUID.match(project_id):
            raise AgentError(404, "CASE_NOT_FOUND", "The case was not found.")
        with db.connect() as conn, conn.cursor() as cur:
            operator = _operator(cur, request)
            if not operator:
                return _login_redirect()
            preview = outreach.approval_preview(cur, project_id)
            cur.execute("SELECT EXISTS(SELECT 1 FROM merchant_qualification WHERE project_id=%s) AS active", (project_id,))
            merchant_mode = preview["buyer_view"]["outreach"] == "merchant_agent" or cur.fetchone()["active"]
            cur.execute("""SELECT d.*, coalesce(s.name_en, s.legal_name_zh) AS supplier FROM rfq_dispatch d JOIN supplier s ON s.id = d.supplier_id
                           WHERE d.rfq_id = %s ORDER BY d.created_at""", (preview["rfq"]["rfq_id"],))
            dispatches = cur.fetchall()
            cur.execute("""SELECT q.*, l.unit_price, l.moq, l.lead_time_days, coalesce(s.name_en, s.legal_name_zh) AS supplier
                           FROM quote q JOIN quote_line l ON l.quote_id = q.id JOIN supplier s ON s.id = q.supplier_id
                           WHERE q.rfq_id = %s ORDER BY q.submitted_at DESC""", (preview["rfq"]["rfq_id"],))
            quotes = cur.fetchall()
            cur.execute("""SELECT m.*, coalesce(s.name_en, s.legal_name_zh) AS supplier FROM message m JOIN supplier s ON s.id = m.supplier_id
                           WHERE m.rfq_id = %s ORDER BY m.created_at""", (preview["rfq"]["rfq_id"],))
            messages = cur.fetchall()
            cur.execute("SELECT seq, type, actor_type, actor_id, occurred_at, payload FROM event WHERE project_id = %s ORDER BY seq", (project_id,))
            events = cur.fetchall()
            cur.execute("""SELECT s.id, coalesce(s.name_en, s.legal_name_zh) AS name, s.categories, s.is_fixture,
                                  EXISTS (SELECT 1 FROM supplier_contact c WHERE c.supplier_id = s.id AND c.email IS NOT NULL) AS has_email
                           FROM supplier s WHERE s.status = 'active' ORDER BY name""")
            all_suppliers = cur.fetchall()
            if merchant_mode:
                cur.execute("""SELECT DISTINCT supplier_id FROM merchant_qualification
                               WHERE project_id=%s AND rfq_version=%s AND state='match'""",
                            (project_id, preview["buyer_view"]["version"]))
                eligible = {row["supplier_id"] for row in cur.fetchall()}
                all_suppliers = [row for row in all_suppliers if row["id"] in eligible]
        return TEMPLATES.TemplateResponse(request, "ops_case.html", {
            "operator": operator, "p": preview, "dispatches": dispatches, "quotes": quotes, "messages": messages,
            "events": events, "suppliers": all_suppliers, "error": error, "merchant_mode": merchant_mode,
            "proposed": {str(s) for s in (preview["approval"]["supplier_ids"] or [])}})

    @router.post("/cases/{project_id}/approve")
    async def approve(request: Request, project_id: str):
        form = await request.form()
        try:
            with db.connect() as conn, conn.cursor() as cur:
                operator = _operator(cur, request)
                if not operator:
                    return _login_redirect()
                _check_post(request, operator, form)
                cur.execute("""SELECT sourcing_mode,EXISTS(SELECT 1 FROM merchant_qualification q
                               WHERE q.project_id=p.id) AS has_qualification FROM project p WHERE id=%s""", (project_id,))
                project = cur.fetchone()
                merchant_mode = project and (project["sourcing_mode"] == "merchant_agent" or project["has_qualification"])
                selected = [str(v) for v in form.getlist("supplier_ids")]
                if merchant_mode:
                    merchant_sourcing.approve(cur, project_id, operator["email"], selected)
                else:
                    outreach.approve(cur, project_id, operator["email"], selected,
                                     str(form.get("subject", "")).strip()[:300], str(form.get("body", ""))[:10_000])
        except AgentError as error:
            if error.status in (409, 422):
                return case_detail(request, project_id, error.message)
            raise
        if not merchant_mode:
            with db.connect() as conn:
                outreach.process_outbox(conn, request.app.state.transport)
        return RedirectResponse(f"/ops/cases/{project_id}", status_code=303)

    @router.post("/cases/{project_id}/reject")
    async def reject(request: Request, project_id: str):
        form = await request.form()
        try:
            with db.connect() as conn, conn.cursor() as cur:
                operator = _operator(cur, request)
                if not operator:
                    return _login_redirect()
                _check_post(request, operator, form)
                outreach.reject(cur, project_id, operator["email"], str(form.get("reason", "")))
        except AgentError as error:
            if error.status in (409, 422):
                return case_detail(request, project_id, error.message)
            raise
        return RedirectResponse(f"/ops/cases/{project_id}", status_code=303)

    @router.post("/quotes/{quote_id}/release")
    async def release(request: Request, quote_id: str):
        form = await request.form()
        with db.connect() as conn, conn.cursor() as cur:
            operator = _operator(cur, request)
            if not operator:
                return _login_redirect()
            _check_post(request, operator, form)
            portal.release(cur, quote_id, operator["email"])
            cur.execute("SELECT r.project_id FROM quote q JOIN rfq r ON r.id = q.rfq_id WHERE q.id = %s", (quote_id,))
            project_id = cur.fetchone()["project_id"]
        return RedirectResponse(f"/ops/cases/{project_id}", status_code=303)

    @router.post("/inbound/{inbound_id}/ignore")
    async def ignore(request: Request, inbound_id: str):
        form = await request.form()
        with db.connect() as conn, conn.cursor() as cur:
            operator = _operator(cur, request)
            if not operator:
                return _login_redirect()
            _check_post(request, operator, form)
            cur.execute("UPDATE inbound_email SET triage_status = 'ignored' WHERE id = %s", (inbound_id,))
        return RedirectResponse("/ops", status_code=303)

    @router.get("/suppliers", response_class=HTMLResponse)
    def supplier_list(request: Request, message: Optional[str] = None):
        with db.connect() as conn, conn.cursor() as cur:
            operator = _operator(cur, request)
            if not operator:
                return _login_redirect()
            cur.execute("""SELECT s.id, s.public_id, coalesce(s.name_en, s.legal_name_zh) AS name, s.categories, s.moq_min, s.moq_unit,
                                  s.is_fixture, s.status,
                                  (SELECT max(level_granted) FROM supplier_verification v WHERE v.supplier_id = s.id AND v.result = 'pass'
                                     AND (v.expires_at IS NULL OR v.expires_at > now())) AS level,
                                  (SELECT count(*) FROM supplier_contact c WHERE c.supplier_id = s.id AND c.email IS NOT NULL) AS contacts
                           FROM supplier s ORDER BY name""")
            rows = cur.fetchall()
        return TEMPLATES.TemplateResponse(request, "ops_suppliers.html", {"operator": operator, "rows": rows, "message": message,
                                          "columns": ", ".join(suppliers.COLUMNS), "checks": list(suppliers.CHECKS)})

    @router.post("/suppliers/import", response_class=HTMLResponse)
    async def supplier_import(request: Request):
        form = await request.form()
        try:
            with db.connect() as conn, conn.cursor() as cur:
                operator = _operator(cur, request)
                if not operator:
                    return _login_redirect()
                _check_post(request, operator, form)
                result = suppliers.import_rows(cur, suppliers.parse_csv(str(form.get("csv", ""))[:500_000]), operator["email"])
        except AgentError as error:
            return supplier_list(request, error.message)
        return supplier_list(request, f"Imported: {result['created']} new, {result['updated']} updated.")

    @router.post("/suppliers/{supplier_id}/checks", response_class=HTMLResponse)
    async def supplier_check(request: Request, supplier_id: str):
        form = await request.form()
        try:
            with db.connect() as conn, conn.cursor() as cur:
                operator = _operator(cur, request)
                if not operator:
                    return _login_redirect()
                _check_post(request, operator, form)
                suppliers.add_check(cur, supplier_id, str(form.get("check_type", "")), str(form.get("result", "")),
                                    str(form.get("note", "")), operator["email"])
        except AgentError as error:
            return supplier_list(request, error.message)
        return supplier_list(request, "Check recorded.")

    return router
