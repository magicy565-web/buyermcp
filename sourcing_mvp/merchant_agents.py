"""Persistent buyer-to-merchant Agent procurement, shared by MCP and the Site API."""
import hashlib
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .merchant_transport import PROTOCOL, MAX_AGENTS, MAX_RESPONSE_BYTES, load_agents, https_rpc
from .procurement_store import encode, initialize

REMOTE_STATES = {"pending", "needs_details", "quoted", "declined"}


def now():
    return datetime.now(timezone.utc).isoformat()


def text_field(value, name, limit=4000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"Invalid {name}")
    return value


def text_list(value, name):
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError(f"Invalid {name}")
    return [text_field(item, name, 1000) for item in value]


def requirements_field(value):
    try:
        if not isinstance(value, dict) or len(encode(value).encode("utf-8")) > 16000:
            raise ValueError("Invalid procurement requirements")
        # Detach caller-owned mutable objects before parallel network work.
        return json.loads(encode(value))
    except (TypeError, OverflowError, RecursionError) as exc:
        raise ValueError("Requirements must be a finite JSON object under 16000 bytes") from exc


def trusted_arguments(args):
    if not isinstance(args, dict) or "buyer_id" in args:
        raise ValueError("Buyer identity comes from the authenticated server context")


def binding(agent):
    return hashlib.sha256(agent.get("endpoint", "").encode("utf-8")).hexdigest()


class Quote(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)
    quote_id: str = Field(min_length=1, max_length=128)
    unit_price: str = Field(min_length=1, max_length=64)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    moq: int = Field(gt=0)
    lead_time_days: int = Field(ge=0)
    trade_term: str = Field(pattern=r"^(EXW|FCA|FOB|CFR|CIF|CPT|CIP|DAP|DPU|DDP|FAS)$")
    valid_until: str
    payment_terms: str | None = Field(default=None, max_length=2000)
    specification_notes: str | None = Field(default=None, max_length=4000)

    @field_validator("unit_price")
    @classmethod
    def positive_price(cls, value):
        try:
            price = Decimal(value)
            if not price.is_finite() or price <= 0:
                raise ValueError("Price must be positive and finite")
        except InvalidOperation as exc:
            raise ValueError("Invalid decimal price") from exc
        return value

    @field_validator("valid_until")
    @classmethod
    def aware_date(cls, value):
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("Quote validity requires a timezone")
        return stamp.astimezone(timezone.utc).isoformat()



class AgentProcurement:
    def __init__(self, db_path, buyer_id, registry=load_agents, transport=https_rpc):
        self.db_path = str(db_path)
        if self.db_path == ":memory:":
            raise ValueError("Procurement requires a persistent SQLite database path")
        self.buyer_id = text_field(buyer_id, "configured buyer_id", 128)
        self.registry = registry
        self.transport = transport
        with self.connect() as conn:
            initialize(conn)

    def connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return _ClosingConnection(conn)

    def _event(self, conn, case_id, event_type, data, inquiry_id=None):
        conn.execute("""INSERT INTO procurement_event
            (case_id,inquiry_id,event_type,data,created_at) VALUES (?,?,?,?,?)""",
            (case_id, inquiry_id, event_type, encode(data), now()))

    def _owned_case(self, conn, case_id):
        row = conn.execute("SELECT * FROM sourcing_case WHERE id=? AND buyer_id=?",
                           (case_id, self.buyer_id)).fetchone()
        if row is None:
            raise ValueError("Sourcing case not found or access denied")
        return row

    def _owned_inquiry(self, conn, inquiry_id):
        row = conn.execute("""SELECT i.* FROM merchant_agent_inquiry i
            JOIN sourcing_case c ON c.id=i.case_id WHERE i.id=? AND c.buyer_id=?""",
            (inquiry_id, self.buyer_id)).fetchone()
        if row is None:
            raise ValueError("Merchant Agent inquiry not found or access denied")
        return row

    def _case_view(self, conn, case):
        inquiries = []
        for row in conn.execute("SELECT * FROM merchant_agent_inquiry WHERE case_id=? ORDER BY created_at,id",
                                (case["id"],)):
            item = self._view(row)
            item["snapshots"] = [{"revision": s["revision"], "status": s["status"],
                                   **json.loads(s["remote_result"]), "created_at": s["created_at"]}
                                  for s in conn.execute("""SELECT * FROM merchant_agent_snapshot
                                      WHERE inquiry_id=? ORDER BY revision""", (row["id"],))]
            inquiries.append(item)
        history = [{"id": e["id"], "event_type": e["event_type"], "data": json.loads(e["data"]),
                    "inquiry_id": e["inquiry_id"], "created_at": e["created_at"]}
                   for e in conn.execute("SELECT * FROM procurement_event WHERE case_id=? ORDER BY id",
                                         (case["id"],))]
        discovery = conn.execute("SELECT * FROM merchant_agent_discovery WHERE id=?",
                                 (case["discovery_id"],)).fetchone()
        results = json.loads(discovery["results"]) if discovery else []
        return {"case_id": case["id"], "version": case["version"], "channel": "merchant_agent",
                "initial_query": case["initial_query"],
                "product_description": case["product_description"] or case["initial_query"],
                "requirements": json.loads(case["requirements"] or "{}"), "status": case["status"],
                "matches": json.loads(case["agent_matches"]),
                "other_results": [r for r in results if r["status"] != "match"],
                "discovery_status": discovery["status"] if discovery else None,
                "inquiries": inquiries, "history": history,
                "created_at": case["created_at"], "updated_at": case["updated_at"]}

    def create_case(self, args):
        trusted_arguments(args)
        intent = text_field(args.get("product_description"), "product_description")
        requirements = requirements_field(args.get("requirements", {}))
        key = args.get("idempotency_key")
        if key is not None:
            key = text_field(key, "idempotency_key", 128)
        payload = encode({"product_description": intent, "requirements": requirements})
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if key is not None:
                prior = conn.execute("SELECT * FROM sourcing_case_idempotency WHERE buyer_id=? AND key=?",
                                     (self.buyer_id, key)).fetchone()
                if prior:
                    if prior["payload"] != payload:
                        raise ValueError("Idempotency key already used with a different case payload")
                    return self._case_view(conn, self._owned_case(conn, prior["case_id"]))
            case_id, stamp = str(uuid4()), now()
            conn.execute("""INSERT INTO sourcing_case
                (id,buyer_id,initial_query,product_description,requirements,status,
                 discovered_suppliers,created_at,updated_at)
                VALUES (?,?,?,?,?,'discovering','[]',?,?)""",
                (case_id, self.buyer_id, intent, intent, encode(requirements), stamp, stamp))
            if key is not None:
                conn.execute("INSERT INTO sourcing_case_idempotency VALUES (?,?,?,?,?)",
                             (self.buyer_id, key, case_id, payload, stamp))
            self._event(conn, case_id, "case_created", {"version": 1,
                        "product_description": intent, "requirements": requirements})
            return self._case_view(conn, self._owned_case(conn, case_id))

    def get_case(self, args):
        trusted_arguments(args)
        case_id = text_field(args.get("case_id"), "case_id", 128)
        with self.connect() as conn:
            # One read transaction yields a coherent case/inquiry/history view.
            conn.execute("BEGIN")
            return self._case_view(conn, self._owned_case(conn, case_id))

    def update_case(self, args):
        trusted_arguments(args)
        case_id = text_field(args.get("case_id"), "case_id", 128)
        expected = args.get("expected_version")
        if type(expected) is not int or expected < 1:
            raise ValueError("expected_version must be a positive integer")
        if not ({"product_description", "requirements"} & args.keys()):
            raise ValueError("Provide product_description or requirements to update")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            case = self._owned_case(conn, case_id)
            if case["version"] != expected:
                raise ValueError("Case version conflict; reload the case before editing")
            intent = text_field(args.get("product_description", case["product_description"] or case["initial_query"]),
                                "product_description")
            requirements = requirements_field(args.get("requirements", json.loads(case["requirements"] or "{}")))
            if (intent == (case["product_description"] or case["initial_query"])
                    and requirements == json.loads(case["requirements"] or "{}")):
                return self._case_view(conn, case)
            conn.execute("""UPDATE sourcing_case SET product_description=?,requirements=?,version=version+1,
                agent_matches='[]',discovery_id=NULL,status='discovering',updated_at=? WHERE id=?""",
                (intent, encode(requirements), now(), case_id))
            self._event(conn, case_id, "case_updated", {"version": expected + 1,
                        "product_description": intent, "requirements": requirements})
            return self._case_view(conn, self._owned_case(conn, case_id))

    def _call(self, agent, operation, request_id, payload):
        response = self.transport(agent, operation, request_id, payload)
        if (not isinstance(response, dict) or response.get("protocol") != PROTOCOL
                or response.get("request_id") != request_id or response.get("agent_id") != agent["agent_id"]):
            raise ValueError("Merchant response identity/protocol mismatch")
        return response

    def discover(self, args):
        trusted_arguments(args)
        if args.get("confirm") is not True:
            raise ValueError("Confirm sharing procurement intent with registered merchant Agents first (confirm=true)")
        max_results = args.get("max_results", 5)
        if type(max_results) is not int or not 1 <= max_results <= 10:
            raise ValueError("max_results must be an integer from 1 to 10")
        agents = self.registry()
        if not isinstance(agents, dict) or len(agents) > MAX_AGENTS:
            raise ValueError("Invalid merchant registry")
        target = args.get("agent_id")
        if target is not None:
            if not isinstance(target, str) or target not in agents:
                raise ValueError("Merchant Agent is not enabled and verified in the registry")
            agents = {target: agents[target]}
        if not agents:
            raise ValueError("No enabled, verified merchant Agents configured; no legacy fallback")
        case_id = args.get("case_id")
        if case_id is None:
            # Compatibility with the pre-Site MCP. The dedicated MCP creates a
            # persistent case first and only accepts case_id here.
            case_id = self.create_case({"product_description": args.get("product_description"),
                                       "requirements": args.get("requirements", {})})["case_id"]
        else:
            text_field(case_id, "case_id", 128)
            if "product_description" in args or "requirements" in args:
                raise ValueError("Update the case explicitly before discovering with new requirements")
        discovery_id = str(uuid4())
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            case = self._owned_case(conn, case_id)
            version = case["version"]
            payload = {"product_description": case["product_description"] or case["initial_query"],
                       "requirements": json.loads(case["requirements"] or "{}")}
            conn.execute("""INSERT INTO merchant_agent_discovery
                (id,case_id,case_version,status,created_at) VALUES (?,?,?,'in_progress',?)""",
                (discovery_id, case_id, version, now()))
            conn.execute("UPDATE sourcing_case SET discovery_id=?,agent_matches='[]',updated_at=? WHERE id=?",
                         (discovery_id, now(), case_id))
            self._event(conn, case_id, "discovery_authorized", {"discovery_id": discovery_id,
                        "case_version": version, "agent_ids": list(agents), "payload": payload})

        def qualify(agent):
            identity = {"agent_id": agent["agent_id"], "merchant_name": agent["merchant_name"]}
            try:
                result = self._call(agent, "qualify", discovery_id, json.loads(encode(payload)))
                status = result.get("status")
                if status not in ("match", "no_match", "needs_details"):
                    raise ValueError("Invalid qualification status")
                evidence = text_list(result.get("evidence", []), "evidence")
                questions = text_list(result.get("questions", []), "questions")
                if status == "match" and not evidence:
                    raise ValueError("A match must include supporting evidence")
                return {**identity, "status": status, "evidence": evidence,
                        "questions": questions, "evidence_source": "merchant_self_reported"}
            except Exception:
                return {**identity, "status": "unavailable", "error": "Merchant unavailable or invalid response"}

        with ThreadPoolExecutor(max_workers=min(5, len(agents))) as executor:
            results = list(executor.map(qualify, agents.values()))
        all_matches = [item for item in results if item["status"] == "match"]
        matches = all_matches[:max_results]
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._owned_case(conn, case_id)
            stale = current["version"] != version or current["discovery_id"] != discovery_id
            conn.execute("UPDATE merchant_agent_discovery SET status=?,results=?,completed_at=? WHERE id=?",
                         ("stale" if stale else "complete", encode(results), now(), discovery_id))
            if not stale:
                conn.execute("UPDATE sourcing_case SET agent_matches=?,updated_at=? WHERE id=?",
                             (encode(matches), now(), case_id))
            self._event(conn, case_id, "discovery_stale" if stale else "discovery_completed",
                        {"discovery_id": discovery_id, "case_version": version, "results": results})
        if stale:
            raise ValueError("Case changed or a newer discovery started; stale qualification was not applied")
        return {"case_id": case_id, "version": version, "discovery_id": discovery_id,
                "channel": "merchant_agent", "matches": matches, "total_matched": len(all_matches),
                "other_results": [item for item in results if item["status"] != "match"],
                "summary": ("Live merchant self-reported matches; capability evidence is not independently verified."
                            if matches else "No live merchant match; unavailable Agents and missing details are reported separately.")}

    def _view(self, row):
        remote = json.loads(row["remote_result"]) if row["remote_result"] else {}
        for quote in remote.get("quotes", []):
            quote["expired"] = datetime.fromisoformat(quote["valid_until"].replace("Z", "+00:00")) <= datetime.now(timezone.utc)
            quote["quantity_meets_moq"] = row["quantity"] >= quote["moq"]
        return {"channel": "merchant_agent", "inquiry_id": row["id"], "case_id": row["case_id"],
                "case_version": row["case_version"], "request_payload": json.loads(row["request_payload"]),
                "agent_id": row["agent_id"], "quantity": row["quantity"], "status": row["status"],
                "revision": row["revision"], "quotes": remote.get("quotes", []),
                "questions": remote.get("questions", []), "updated_at": row["updated_at"],
                "notice": "Merchant-provided quote; not an accepted order or independently verified offer."}

    def _apply(self, inquiry_id, response):
        status, revision = response.get("status"), response.get("revision")
        if status not in REMOTE_STATES or type(revision) is not int or revision < 0:
            raise ValueError("Invalid merchant inquiry state or revision")
        raw_quotes = response.get("quotes", [])
        if not isinstance(raw_quotes, list) or len(raw_quotes) > 20:
            raise ValueError("Invalid quote list")
        quotes = [Quote.model_validate(item).model_dump() for item in raw_quotes]
        if (status == "quoted") != bool(quotes):
            raise ValueError("Only quoted responses may include quotes; quoted requires at least one quote")
        if len({q["quote_id"] for q in quotes}) != len(quotes):
            raise ValueError("Duplicate quote IDs")
        remote = {"quotes": quotes, "questions": text_list(response.get("questions", []), "questions")}
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._owned_inquiry(conn, inquiry_id)
            if revision == row["revision"]:
                if status != row["status"] or remote != json.loads(row["remote_result"] or "{}"):
                    raise ValueError("Conflicting merchant snapshot for the same revision")
            elif revision > row["revision"]:
                stamp = now()
                conn.execute("INSERT INTO merchant_agent_snapshot VALUES (?,?,?,?,?)",
                             (inquiry_id, revision, status, encode(remote), stamp))
                conn.execute("""UPDATE merchant_agent_inquiry SET status=?,revision=?,remote_result=?,updated_at=?
                    WHERE id=?""", (status, revision, encode(remote), stamp, inquiry_id))
                self._event(conn, row["case_id"], "quote_snapshot_received",
                            {"revision": revision, "status": status}, inquiry_id)
                self._refresh_case_status(conn, row["case_id"], row["case_version"])
            return self._view(self._owned_inquiry(conn, inquiry_id))

    def _refresh_case_status(self, conn, case_id, version):
        states = {r[0] for r in conn.execute("""SELECT status FROM merchant_agent_inquiry
                   WHERE case_id=? AND case_version=?""", (case_id, version))}
        status = "quoted" if "quoted" in states else "inquiring"
        conn.execute("UPDATE sourcing_case SET status=?,updated_at=? WHERE id=? AND version=?",
                     (status, now(), case_id, version))

    def _dispatch(self, agent, row, payload, operation):
        inquiry_id = row["id"]
        try:
            response = self._call(agent, operation, inquiry_id, payload)
            if operation == "get_quote" and response.get("status") == "not_found":
                with self.connect() as conn:
                    result = self._view(self._owned_inquiry(conn, inquiry_id))
                return {**result, "sync_error": "Merchant has no record for this request yet"}
            return self._apply(inquiry_id, response)
        except Exception:
            with self.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                current = self._owned_inquiry(conn, inquiry_id)
                if operation == "request_quote" and current["revision"] == -1:
                    conn.execute("UPDATE merchant_agent_inquiry SET status='delivery_unknown',updated_at=? WHERE id=?",
                                 (now(), inquiry_id))
                self._event(conn, current["case_id"], "merchant_sync_failed", {"operation": operation}, inquiry_id)
                result = self._view(self._owned_inquiry(conn, inquiry_id))
            return {**result, "sync_error": "Merchant unavailable or invalid response; no quote inferred"}

    def request_quote(self, args):
        trusted_arguments(args)
        if args.get("confirm") is not True:
            raise ValueError("Buyer confirmation is required (confirm=true)")
        case_id = text_field(args.get("case_id"), "case_id", 128)
        agent_id = text_field(args.get("agent_id"), "agent_id", 128)
        quantity = args.get("quantity")
        if type(quantity) is not int or not 1 <= quantity <= 1_000_000_000:
            raise ValueError("quantity must be a positive integer")
        inquiry_id = args.get("inquiry_id")
        if inquiry_id is not None:
            text_field(inquiry_id, "inquiry_id", 128)
        agents = self.registry()
        if agent_id not in agents:
            raise ValueError("Merchant Agent is no longer enabled and verified")
        agent = agents[agent_id]
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            case = self._owned_case(conn, case_id)
            row = (self._owned_inquiry(conn, inquiry_id) if inquiry_id is not None else conn.execute(
                "SELECT * FROM merchant_agent_inquiry WHERE case_id=? AND agent_id=? AND case_version=?",
                (case_id, agent_id, case["version"])).fetchone())
            if row is not None:
                if row["case_id"] != case_id or row["agent_id"] != agent_id or row["quantity"] != quantity:
                    raise ValueError("RFQ payload changed; update the case and requalify before a new request")
                if row["agent_binding"] and row["agent_binding"] != binding(agent):
                    raise ValueError("Registered merchant endpoint changed; original RFQ cannot be rerouted")
                if row["agent_binding"] is None:
                    conn.execute("UPDATE merchant_agent_inquiry SET agent_binding=? WHERE id=?",
                                 (binding(agent), row["id"]))
                if row["revision"] >= 0:
                    return self._view(row)
            else:
                if agent_id not in {item["agent_id"] for item in json.loads(case["agent_matches"])}:
                    raise ValueError("Merchant Agent was not a selected match for this case version")
                stamp, inquiry_id = now(), str(uuid4())
                payload = {"product_description": case["product_description"] or case["initial_query"],
                           "requirements": json.loads(case["requirements"] or "{}"),
                           "quantity": quantity, "case_id": case_id}
                conn.execute("""INSERT INTO merchant_agent_inquiry
                    (id,case_id,case_version,agent_id,quantity,request_payload,agent_binding,status,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,'dispatching',?,?)""",
                    (inquiry_id, case_id, case["version"], agent_id, quantity, encode(payload), binding(agent), stamp, stamp))
                row = self._owned_inquiry(conn, inquiry_id)
                self._refresh_case_status(conn, case_id, case["version"])
            # Bind migrated inquiries at first authorized use, without storing credentials.
            if row["agent_binding"] is None:
                conn.execute("UPDATE merchant_agent_inquiry SET agent_binding=? WHERE id=?",
                             (binding(agent), row["id"]))
            payload = json.loads(row["request_payload"])
            self._event(conn, case_id, "rfq_authorized", {"case_version": row["case_version"],
                        "agent_id": agent_id, "quantity": quantity}, row["id"])
        # The durable frozen payload and ID survive timeouts, edits and restarts.
        # Merchant adapters must durably deduplicate concurrent dispatches.
        return self._dispatch(agent, row, payload, "request_quote")

    def track(self, args):
        trusted_arguments(args)
        inquiry_id = text_field(args.get("inquiry_id"), "inquiry_id", 128)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._owned_inquiry(conn, inquiry_id)
            agent = self.registry().get(row["agent_id"])
            if agent is None:
                return {**self._view(row), "sync_error": "Merchant Agent is no longer enabled and verified"}
            if row["agent_binding"] and row["agent_binding"] != binding(agent):
                return {**self._view(row), "sync_error": "Registered merchant endpoint changed; RFQ cannot be rerouted"}
            if row["agent_binding"] is None:
                conn.execute("UPDATE merchant_agent_inquiry SET agent_binding=? WHERE id=?",
                             (binding(agent), row["id"]))
        return self._dispatch(agent, row, {}, "get_quote")


class _ClosingConnection:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn.__enter__()

    def __exit__(self, typ, value, traceback):
        try:
            return self.conn.__exit__(typ, value, traceback)
        finally:
            self.conn.close()


def configured_procurement():
    return AgentProcurement(os.environ.get("DATABASE_PATH", "sourcing_mvp.db"),
                            text_field(os.environ.get("BUYER_ID"), "configured BUYER_ID", 128))
