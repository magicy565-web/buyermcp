"""Durable RFQ intake, caller isolation, and merchant-owned quote revisions."""

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..merchant_agents import MAX_RESPONSE_BYTES, PROTOCOL, Quote, now, requirements_field, text_field, text_list


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class RpcRequest(StrictModel):
    protocol: Literal["buyer-merchant.v1"]
    operation: Literal["qualify", "request_quote", "get_quote"]
    request_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    payload: dict[str, Any]


class QualificationInput(StrictModel):
    product_description: str = Field(min_length=1, max_length=4000)
    requirements: dict[str, Any]

    @field_validator("product_description")
    @classmethod
    def nonblank_description(cls, value):
        return text_field(value, "product_description")

    @field_validator("requirements")
    @classmethod
    def bounded_requirements(cls, value):
        return requirements_field(value)


class QuoteInput(QualificationInput):
    case_id: str = Field(min_length=1, max_length=128)
    quantity: int = Field(ge=1, le=1_000_000_000)

    @field_validator("case_id")
    @classmethod
    def nonblank_case(cls, value):
        return text_field(value, "case_id", 128)


class Qualification(StrictModel):
    status: Literal["match", "no_match", "needs_details"]
    evidence: list[str] = Field(default_factory=list, max_length=20)
    questions: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("evidence", "questions")
    @classmethod
    def bounded_text(cls, value):
        return text_list(value, "qualification text")

    @model_validator(mode="after")
    def evidence_for_match(self):
        if self.status == "match" and not self.evidence:
            raise ValueError("A match needs actual merchant evidence")
        return self


class Snapshot(StrictModel):
    status: Literal["pending", "needs_details", "quoted", "declined"]
    quotes: list[Quote] = Field(default_factory=list, max_length=20)
    questions: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("questions")
    @classmethod
    def bounded_questions(cls, value):
        return text_list(value, "questions")

    @model_validator(mode="after")
    def valid_quotes(self):
        if (self.status == "quoted") != bool(self.quotes):
            raise ValueError("Only quoted snapshots contain quotes; quoted requires a quote")
        if len({quote.quote_id for quote in self.quotes}) != len(self.quotes):
            raise ValueError("Duplicate quote IDs")
        return self


class MerchantBackend(Protocol):
    """Merchant-owned implementation backed by real capabilities and prices.

    These synchronous methods return plain dictionaries. request_quote is
    invoked after durable intake; use (caller_id, request_id) for any downstream
    idempotency. Async work may return pending/needs_details and publish later.
    """

    def qualify(self, *, caller_id: str, request_id: str, payload: dict) -> dict: ...

    def request_quote(self, *, caller_id: str, request_id: str, payload: dict) -> dict: ...


class PayloadConflict(ValueError):
    """An existing request ID was reused with a different RFQ."""


class RevisionConflict(ValueError):
    """A writer tried to replace a snapshot it had not read."""


class BackendUnavailable(RuntimeError):
    """The merchant provider failed; do not expose its internal exception."""


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


class MerchantService:
    def __init__(self, *, agent_id: str, db_path: str, backend: MerchantBackend):
        if not isinstance(agent_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", agent_id):
            raise ValueError("Invalid merchant agent_id")
        if not db_path or db_path == ":memory:":
            raise ValueError("A persistent SQLite file is required")
        if not callable(getattr(backend, "qualify", None)) or not callable(getattr(backend, "request_quote", None)):
            raise ValueError("A merchant backend implementing qualify and request_quote is required")
        self.agent_id = agent_id
        self.db_path = db_path
        self.backend = backend
        with self.connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS merchant_adapter_metadata (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS merchant_adapter_request (
                    caller_id TEXT NOT NULL, request_id TEXT NOT NULL,
                    payload_hash TEXT NOT NULL, payload_json TEXT NOT NULL,
                    revision INTEGER NOT NULL CHECK(revision >= 0),
                    snapshot_json TEXT NOT NULL,
                    handoff_state TEXT NOT NULL CHECK(handoff_state IN ('processing','complete','uncertain')),
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY(caller_id, request_id)
                );
            """)
            conn.execute("INSERT OR IGNORE INTO merchant_adapter_metadata VALUES ('agent_id', ?)", (agent_id,))
            stored_id = conn.execute("SELECT value FROM merchant_adapter_metadata WHERE key='agent_id'").fetchone()[0]
            if stored_id != agent_id:
                raise ValueError("Adapter database belongs to a different merchant identity")

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def envelope(self, request_id, values):
        result = {"protocol": PROTOCOL, "request_id": request_id, "agent_id": self.agent_id, **values}
        if len(canonical(result).encode("utf-8")) > MAX_RESPONSE_BYTES:
            raise ValueError("Merchant response exceeds protocol size limit")
        return result

    def _view(self, row):
        return self.envelope(row["request_id"], {
            **json.loads(row["snapshot_json"]), "revision": row["revision"],
        })

    def _row(self, conn, caller_id, request_id):
        return conn.execute(
            "SELECT * FROM merchant_adapter_request WHERE caller_id=? AND request_id=?",
            (caller_id, request_id),
        ).fetchone()

    def get_quote(self, caller_id, request_id):
        """A pure local read: no backend dispatch and no revision increment."""
        with self.connect() as conn:
            row = self._row(conn, caller_id, request_id)
        return self._view(row) if row else self.envelope(request_id, {"status": "not_found"})

    def publish_snapshot(self, *, caller_id, request_id, snapshot, expected_revision):
        """Publish a real provider/operator update using optimistic concurrency.

        The adapter allocates revisions. An identical update is an idempotent
        no-op; a changed update must name the current revision. This is a local
        service API, deliberately not an unauthenticated public HTTP endpoint.
        """
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("expected_revision must be a nonnegative integer")
        encoded = canonical(Snapshot.model_validate(snapshot).model_dump())
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._row(conn, caller_id, request_id)
            if row is None:
                raise KeyError("Merchant request not found")
            if row["snapshot_json"] == encoded:
                return self._view(row)
            if row["revision"] != expected_revision:
                raise RevisionConflict("Snapshot changed; read its current revision before publishing")
            # Check the entire serialized envelope before committing a quote
            # that the buyer's response-size limit would make unreadable.
            self.envelope(request_id, {**json.loads(encoded), "revision": row["revision"] + 1})
            conn.execute(
                """UPDATE merchant_adapter_request
                   SET revision=revision+1, snapshot_json=?, updated_at=?
                   WHERE caller_id=? AND request_id=?""",
                (encoded, now(), caller_id, request_id),
            )
            return self._view(self._row(conn, caller_id, request_id))

    def recovery_queue(self, *, limit=100):
        """Local operator view of failed/interrupted handoffs; never auto-replay.

        An operator reconciles the original key with the backend and publishes
        its actual state. This method does not issue another RFQ.
        """
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be from 1 to 1000")
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM merchant_adapter_request
                   WHERE handoff_state != 'complete' ORDER BY created_at LIMIT ?""", (limit,),
            ).fetchall()
        return [{"caller_id": row["caller_id"], "request_id": row["request_id"],
                 "payload": json.loads(row["payload_json"]),
                 "handoff_state": row["handoff_state"],
                 "snapshot": self._view(row)} for row in rows]

    def acknowledge_recovery(self, *, caller_id, request_id):
        """Mark a handoff reconciled after the real provider state was checked."""
        with self.connect() as conn:
            changed = conn.execute(
                """UPDATE merchant_adapter_request SET handoff_state='complete', updated_at=?
                   WHERE caller_id=? AND request_id=?""", (now(), caller_id, request_id),
            ).rowcount
            if not changed:
                raise KeyError("Merchant request not found")

    def request_quote(self, caller_id, request_id, payload):
        encoded = canonical(QuoteInput.model_validate(payload).model_dump())
        fingerprint = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._row(conn, caller_id, request_id)
            if row is not None:
                if row["payload_hash"] != fingerprint or row["payload_json"] != encoded:
                    raise PayloadConflict("Request ID was already used with a different RFQ")
                return self._view(row)
            stamp = now()
            conn.execute(
                """INSERT INTO merchant_adapter_request
                   (caller_id,request_id,payload_hash,payload_json,revision,snapshot_json,
                    handoff_state,created_at,updated_at)
                   VALUES (?,?,?,?,0,?,'processing',?,?)""",
                (caller_id, request_id, fingerprint, encoded,
                 canonical(Snapshot(status="pending").model_dump()), stamp, stamp),
            )
        # The durable key exists before the provider can perform a side effect.
        # Concurrent/restarted buyer retries return the stored snapshot above.
        try:
            snapshot = self.backend.request_quote(
                caller_id=caller_id, request_id=request_id, payload=json.loads(encoded),
            )
            try:
                self.publish_snapshot(caller_id=caller_id, request_id=request_id,
                                      snapshot=snapshot, expected_revision=0)
            except RevisionConflict:
                # A background completion arrived before this initial response.
                # Its newer snapshot must not be overwritten by stale pending.
                pass
        except Exception as exc:
            with self.connect() as conn:
                conn.execute(
                    """UPDATE merchant_adapter_request SET handoff_state='uncertain', updated_at=?
                       WHERE caller_id=? AND request_id=?""", (now(), caller_id, request_id),
                )
            raise BackendUnavailable("RFQ recorded; merchant backend handoff needs reconciliation") from exc
        self.acknowledge_recovery(caller_id=caller_id, request_id=request_id)
        return self.get_quote(caller_id, request_id)

    def handle(self, caller_id, request: RpcRequest):
        if request.operation == "get_quote":
            if request.payload:
                raise ValueError("get_quote payload must be empty")
            return self.get_quote(caller_id, request.request_id)
        if request.operation == "request_quote":
            return self.request_quote(caller_id, request.request_id, request.payload)
        payload = QualificationInput.model_validate(request.payload).model_dump()
        try:
            result = self.backend.qualify(caller_id=caller_id, request_id=request.request_id, payload=payload)
            result = Qualification.model_validate(result).model_dump()
        except Exception as exc:
            raise BackendUnavailable("Merchant qualification backend unavailable or invalid response") from exc
        return self.envelope(request.request_id, result)
