"""Buyer-to-merchant Agent procurement (operator-enrolled HTTPS RPC v1).

No fixed categories, supplier scores, email, or quote-portal tokens.
Each candidate evaluates the actual intent. Merchant responses are untrusted data.
"""
import json
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from uuid import uuid4

import requests
from pydantic import BaseModel, ConfigDict, Field, field_validator

PROTOCOL = "buyer-merchant.v1"
MAX_RESPONSE_BYTES = 256 * 1024
MAX_AGENTS = 20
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


def load_agents():
    """Only operator-provisioned, explicitly enabled/verified endpoints are callable."""
    raw = json.loads(os.environ.get("BUYER_MERCHANT_AGENTS_JSON", "[]"))
    if not isinstance(raw, list) or len(raw) > MAX_AGENTS:
        raise ValueError("Invalid merchant registry (maximum 20 entries)")
    agents = {}
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Invalid merchant registry entry")
        if item.get("enabled") is not True or item.get("verified") is not True:
            continue
        agent_id = text_field(item.get("agent_id"), "agent_id", 128)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", agent_id):
            raise ValueError("Invalid registered agent_id")
        if agent_id in agents:
            raise ValueError("Duplicate merchant agent_id")
        endpoint = text_field(item.get("endpoint"), "endpoint", 2048)
        url = urlsplit(endpoint)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or url.fragment or url.query):
            raise ValueError("Registered merchant endpoint must be an HTTPS URL without credentials or query")
        token_env = text_field(item.get("token_env"), "token_env", 128)
        token = os.environ.get(token_env)
        if not token or "\n" in token or "\r" in token:
            raise ValueError(f"Missing or invalid credential for registered agent {agent_id}")
        agents[agent_id] = {
            "agent_id": agent_id,
            "merchant_name": text_field(item.get("merchant_name"), "merchant_name", 200),
            "endpoint": endpoint,
            "token": token,
        }
    return agents


def https_rpc(agent, operation, request_id, payload):
    """Fixed registered endpoint, no redirects or response-supplied URLs."""
    headers = {
        "Authorization": "Bearer " + agent["token"],
        "Idempotency-Key": request_id + ":" + operation,
        "Accept": "application/json",
    }
    with requests.post(
        agent["endpoint"],
        json={"protocol": PROTOCOL, "operation": operation,
              "request_id": request_id, "payload": payload},
        headers=headers, timeout=(3, 8), allow_redirects=False, stream=True,
    ) as response:
        if response.status_code != 200:
            raise ValueError("Merchant endpoint returned non-200 status")
        body = bytearray()
        for chunk in response.iter_content(8192):
            body.extend(chunk)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("Merchant response exceeds size limit")
        result = json.loads(body)
    return result


class AgentProcurement:
    def __init__(self, db_path, buyer_id, registry=load_agents, transport=https_rpc):
        self.db_path = db_path
        self.buyer_id = text_field(buyer_id, "configured buyer_id", 128)
        self.registry = registry
        self.transport = transport
        with self.connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS merchant_agent_case (
                    id TEXT PRIMARY KEY, buyer_id TEXT NOT NULL,
                    intent TEXT NOT NULL, requirements TEXT NOT NULL,
                    matches TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS merchant_agent_inquiry (
                    id TEXT PRIMARY KEY, case_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL, quantity INTEGER NOT NULL,
                    status TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT -1,
                    remote_result TEXT, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(case_id, agent_id),
                    FOREIGN KEY(case_id) REFERENCES merchant_agent_case(id)
                );
            """)

    def connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return _ClosingConnection(conn)

    def _call(self, agent, operation, request_id, payload):
        response = self.transport(agent, operation, request_id, payload)
        if (not isinstance(response, dict)
                or response.get("protocol") != PROTOCOL
                or response.get("request_id") != request_id
                or response.get("agent_id") != agent["agent_id"]):
            raise ValueError("Merchant response identity/protocol mismatch")
        return response

    def discover(self, args):
        if args.get("confirm") is not True:
            raise ValueError("Confirm sharing procurement intent with registered merchant Agents first (confirm=true)")
        intent = text_field(args.get("product_description"), "product_description")
        requirements = args.get("requirements", {})
        if not isinstance(requirements, dict) or len(json.dumps(requirements)) > 16000:
            raise ValueError("Invalid procurement requirements")
        max_results = args.get("max_results", 5)
        if type(max_results) is not int or not 1 <= max_results <= 10:
            raise ValueError("max_results must be an integer from 1 to 10")
        agents = self.registry()
        target = args.get("agent_id")
        if target is not None:
            if not isinstance(target, str) or target not in agents:
                raise ValueError("Merchant Agent is not enabled and verified in the registry")
            agents = {target: agents[target]}
        if not agents:
            raise ValueError("No enabled, verified merchant Agents configured; no legacy fallback")
        case_id = str(uuid4())

        def qualify(agent):
            identity = {"agent_id": agent["agent_id"], "merchant_name": agent["merchant_name"]}
            try:
                result = self._call(agent, "qualify", case_id, {
                    "product_description": intent, "requirements": requirements,
                })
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
                return {**identity, "status": "unavailable",
                        "error": "Merchant unavailable or invalid response"}

        with ThreadPoolExecutor(max_workers=min(5, len(agents))) as executor:
            results = list(executor.map(qualify, agents.values()))
        all_matches = [item for item in results if item["status"] == "match"]
        matches = all_matches[:max_results]
        with self.connect() as conn:
            conn.execute("INSERT INTO merchant_agent_case VALUES (?, ?, ?, ?, ?, ?)",
                         (case_id, self.buyer_id, intent, json.dumps(requirements),
                          json.dumps(matches), now()))
        return {
            "case_id": case_id, "channel": "merchant_agent",
            "matches": matches, "total_matched": len(all_matches),
            "other_results": [item for item in results if item["status"] != "match"],
            "summary": ("Live merchant self-reported matches; capability evidence is not independently verified."
                        if matches else "No live merchant match; unavailable Agents and missing details are reported separately."),
        }

    def _owned_case(self, conn, case_id):
        row = conn.execute("SELECT * FROM merchant_agent_case WHERE id=? AND buyer_id=?",
                           (case_id, self.buyer_id)).fetchone()
        if row is None:
            raise ValueError("Merchant Agent case not found or access denied")
        return row

    def _owned_inquiry(self, conn, inquiry_id):
        row = conn.execute(
            """SELECT i.* FROM merchant_agent_inquiry i
               JOIN merchant_agent_case c ON c.id=i.case_id
               WHERE i.id=? AND c.buyer_id=?""",
            (inquiry_id, self.buyer_id),
        ).fetchone()
        if row is None:
            raise ValueError("Merchant Agent inquiry not found or access denied")
        return row

    def _view(self, row):
        remote = json.loads(row["remote_result"]) if row["remote_result"] else {}
        for quote in remote.get("quotes", []):
            quote["expired"] = datetime.fromisoformat(quote["valid_until"]) <= datetime.now(timezone.utc)
            quote["quantity_meets_moq"] = row["quantity"] >= quote["moq"]
        return {
            "channel": "merchant_agent", "inquiry_id": row["id"],
            "case_id": row["case_id"], "agent_id": row["agent_id"],
            "quantity": row["quantity"], "status": row["status"],
            "revision": row["revision"], "quotes": remote.get("quotes", []),
            "questions": remote.get("questions", []),
            "updated_at": row["updated_at"],
            "notice": "Merchant-provided quote; not an accepted order or independently verified offer.",
        }

    def _apply(self, inquiry_id, response):
        status = response.get("status")
        revision = response.get("revision")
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
            # Older responses cannot overwrite a newer snapshot.
            conn.execute(
                """UPDATE merchant_agent_inquiry SET status=?, revision=?, remote_result=?, updated_at=?
                   WHERE id=? AND revision<?""",
                (status, revision, json.dumps(remote), now(), inquiry_id, revision),
            )
            row = self._owned_inquiry(conn, inquiry_id)
            return self._view(row)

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
                if operation == "request_quote":
                    conn.execute(
                        """UPDATE merchant_agent_inquiry SET status='delivery_unknown', updated_at=?
                           WHERE id=? AND revision=-1""", (now(), inquiry_id),
                    )
                result = self._view(self._owned_inquiry(conn, inquiry_id))
            return {**result, "sync_error": "Merchant unavailable or invalid response; no quote inferred"}

    def request_quote(self, args):
        if args.get("confirm") is not True:
            raise ValueError("Buyer confirmation is required (confirm=true)")
        case_id = text_field(args.get("case_id"), "case_id", 128)
        agent_id = text_field(args.get("agent_id"), "agent_id", 128)
        quantity = args.get("quantity")
        if type(quantity) is not int or not 1 <= quantity <= 1_000_000_000:
            raise ValueError("quantity must be a positive integer")
        agents = self.registry()
        if agent_id not in agents:
            raise ValueError("Merchant Agent is no longer enabled and verified")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            case = self._owned_case(conn, case_id)
            if agent_id not in {item["agent_id"] for item in json.loads(case["matches"])}:
                raise ValueError("Merchant Agent was not a selected match for this case")
            row = conn.execute(
                "SELECT * FROM merchant_agent_inquiry WHERE case_id=? AND agent_id=?",
                (case_id, agent_id),
            ).fetchone()
            if row is None:
                stamp = now()
                inquiry_id = str(uuid4())
                conn.execute(
                    """INSERT INTO merchant_agent_inquiry
                       (id,case_id,agent_id,quantity,status,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (inquiry_id, case_id, agent_id, quantity, "dispatching", stamp, stamp),
                )
                row = self._owned_inquiry(conn, inquiry_id)
            elif row["quantity"] != quantity:
                raise ValueError("Quantity changed; create a new discovery case instead")
            elif row["revision"] >= 0:
                return self._view(row)
            payload = {"product_description": case["intent"],
                       "requirements": json.loads(case["requirements"]), "quantity": quantity,
                       "case_id": case_id}
        # Persist before network I/O. Replays use exactly the same request ID;
        # the merchant must deduplicate request_quote by that key.
        return self._dispatch(agents[agent_id], row, payload, "request_quote")

    def track(self, args):
        inquiry_id = text_field(args.get("inquiry_id"), "inquiry_id", 128)
        with self.connect() as conn:
            row = self._owned_inquiry(conn, inquiry_id)
        agent = self.registry().get(row["agent_id"])
        if agent is None:
            return {**self._view(row), "sync_error": "Merchant Agent is no longer enabled and verified"}
        return self._dispatch(agent, row, {}, "get_quote")


class _ClosingConnection:
    """sqlite's context manager commits/rolls back but does not close."""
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
    return AgentProcurement(
        os.environ.get("DATABASE_PATH", "sourcing_mvp.db"),
        os.environ.get("BUYER_ID", "demo_buyer"),
    )
