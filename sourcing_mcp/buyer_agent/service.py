"""Authenticated orchestration shared by REST and stdio MCP.

This module owns no business tables or state machine. Claims commit before any
merchant RPC; a second short transaction records the core's validated outcome.
The trusted host supplies identity, never the model's tool arguments.
"""
from dataclasses import dataclass, field

from ..core import cases, db, merchant_qualification
from ..core.events import AgentError


@dataclass(frozen=True)
class Caller:
    site_slug: str
    service_token: str = field(repr=False)
    visitor_session: str
    site_header: str


class BuyerAgent:
    def __init__(self, caller: Caller):
        self.caller = caller

    def _session(self, cur):
        site = cases.authenticate_site(cur, self.caller.site_slug, self.caller.service_token)
        if self.caller.site_header != self.caller.site_slug:
            raise AgentError(403, "SITE_MISMATCH", "The site header does not match the request.")
        return cases.get_session(cur, site, self.caller.visitor_session)

    def _local(self, action):
        with db.connect() as conn, conn.cursor() as cur:
            return action(cur, self._session(cur))

    def prepare_draft(self, data):
        return self._local(lambda cur, session: cases.handle_chat(
            cur, session, data["message"].strip(), data.get("product_context"), start_new=data.get("start_new", False)))

    def edit_draft(self, data):
        return self._local(lambda cur, session: {"draft": cases.edit_draft(
            cur, session, data["draft_id"], data["revision"], data["fields"])})

    def create_case(self, data):
        def action(cur, session):
            case, draft, created = cases.confirm_draft(cur, session, data["draft_id"],
                                                     data["revision"], data["idempotency_key"])
            return {"case": case, "draft": draft, "replay": not created}
        return self._local(action)

    def update_case(self, data):
        return self._local(lambda cur, session: {"case": cases.update_case(
            cur, session, data["case_id"], data["expected_version"], data["fields"])})

    def get_case(self, data):
        return self._local(lambda cur, session: {"case": cases.session_case(cur, session, data["case_id"])})

    def get_state(self, data):
        return self._local(cases.session_state)

    def discover(self, data):
        from ..core import merchant_sourcing
        return self._local(lambda cur, session: merchant_sourcing.list_agents(
            cur, session, data["case_id"], data["mandate_id"]))

    def preview_qualification(self, data):
        return self._local(lambda cur, session: merchant_qualification.prepare(
            cur, session, data["case_id"], data["supplier_id"], data["mandate_id"],
            registry=merchant_qualification.load_agents))

    def confirm_qualification(self, data):
        with db.connect() as conn, conn.cursor() as cur:
            session = self._session(cur)
            preview, agent = merchant_qualification.claim(
                cur, session, data["case_id"], data["qualification_id"], data["confirmation_hash"],
                registry=merchant_qualification.load_agents)
        if agent is None:
            return preview
        result = merchant_qualification.execute(agent, preview, transport=merchant_qualification.https_rpc)
        with db.connect() as conn, conn.cursor() as cur:
            return merchant_qualification.finish(cur, session, data["case_id"], data["qualification_id"], result,
                                                 registry=merchant_qualification.load_agents)

    def get_qualification(self, data):
        return self._local(lambda cur, session: merchant_qualification.get(
            cur, session, data["case_id"], data["qualification_id"]))

    def preview_quote(self, data):
        from ..core import merchant_sourcing
        return self._local(lambda cur, session: merchant_sourcing.preview(
            cur, session, data["case_id"], data["qualification_id"]))

    def request_quote(self, data):
        return self._execute_quote(data, track=False)

    def track_quote(self, data):
        return self._execute_quote(data, track=True)

    def _execute_quote(self, data, *, track):
        from ..core import merchant_sourcing
        with db.connect() as conn, conn.cursor() as cur:
            session = self._session(cur)
            if track:
                dispatch, agent = merchant_sourcing.claim_track(cur, session, data["case_id"], data["dispatch_id"])
            else:
                dispatch, agent = merchant_sourcing.claim(cur, session, data["case_id"], data["dispatch_id"],
                                                         data["confirmation_hash"])
        if agent is None:
            return dispatch
        result = merchant_sourcing.execute(agent, dispatch, operation="get_quote" if track else "request_quote")
        with db.connect() as conn, conn.cursor() as cur:
            finish = merchant_sourcing.finish_track if track else merchant_sourcing.finish
            return finish(cur, session, data["case_id"], data["dispatch_id"], result)

    def get_quote(self, data):
        from ..core import merchant_sourcing
        return self._local(lambda cur, session: merchant_sourcing.get(cur, session, data["case_id"], data["dispatch_id"]))
