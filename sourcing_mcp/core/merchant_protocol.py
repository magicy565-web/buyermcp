"""Strict shared buyer-merchant.v1 values; no persistence or network effects."""

import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .merchant_transport import MAX_RESPONSE_BYTES, PROTOCOL

REMOTE_STATES = frozenset({"pending", "needs_details", "quoted", "declined"})


def now():
    return datetime.now(timezone.utc).isoformat()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def text_field(value, name, limit=4000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise ValueError(f"Invalid {name}")
    value.encode("utf-8")
    return value


def text_list(value, name):
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError(f"Invalid {name}")
    return [text_field(item, name, 1000) for item in value]


def requirements_field(value):
    try:
        if not isinstance(value, dict):
            raise ValueError("Requirements must be an object")
        _check_json_strings(value)
        encoded = canonical(value)
        if len(encoded.encode("utf-8")) > 16000:
            raise ValueError("Requirements exceed the size limit")
        return json.loads(encoded)
    except (TypeError, OverflowError, RecursionError) as exc:
        raise ValueError("Requirements must be finite JSON under 16000 bytes") from exc


def _check_json_strings(value):
    """Reject text that cannot be faithfully represented in PostgreSQL JSONB."""
    if isinstance(value, str):
        if "\0" in value:
            raise ValueError("JSON text cannot contain NUL")
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("JSON object keys must be strings")
            _check_json_strings(key)
            _check_json_strings(item)
    elif isinstance(value, list):
        for item in value:
            _check_json_strings(item)


def quantity_field(value):
    """Exact protocol quantity; fractional units never pass through floats."""
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,10}(?:\.\d{1,6})?", value, flags=re.ASCII):
        raise ValueError("Quantity must be a positive integer or plain decimal string")
    amount = Decimal(value)
    if not 0 < amount <= 1_000_000_000:
        raise ValueError("Quantity must be positive and at most one billion")
    return format(amount.normalize(), "f")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Quote(StrictModel):
    quote_id: str = Field(min_length=1, max_length=128)
    # Match PostgreSQL numeric(20,6) exactly. Never round an external offer.
    unit_price: str = Field(max_length=21, pattern=r"^(?:0|[1-9][0-9]{0,13})(?:\.[0-9]{1,6})?$")
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    moq: int = Field(gt=0, le=1_000_000_000)
    lead_time_days: int = Field(ge=0, le=36500)
    trade_term: str = Field(pattern=r"^(EXW|FCA|FAS|FOB|CFR|CIF|CPT|CIP|DAP|DPU|DDP)$")
    valid_until: str = Field(max_length=64)
    payment_terms: str | None = Field(default=None, max_length=2000)
    specification_notes: str | None = Field(default=None, max_length=4000)
    tax_included: bool | None = None
    tax_rate: str | None = Field(default=None, max_length=6, pattern=r"^[01](?:\.[0-9]{1,4})?$")
    quoted_by_name: str | None = Field(default=None, max_length=300)
    incoterm_place: str | None = Field(default=None, max_length=300)

    @field_validator("quote_id", "quoted_by_name", "incoterm_place")
    @classmethod
    def nonblank(cls, value):
        if value is not None and not value.strip():
            raise ValueError("Quote identifiers and supplied names must not be blank")
        return value

    @field_validator("*")
    @classmethod
    def postgres_text(cls, value):
        if isinstance(value, str):
            _check_json_strings(value)
        return value

    @field_validator("unit_price")
    @classmethod
    def positive_price(cls, value):
        if Decimal(value) <= 0:
            raise ValueError("Price must be positive")
        return value

    @field_validator("tax_rate")
    @classmethod
    def tax_fraction(cls, value):
        if value is not None and not 0 <= Decimal(value) <= 1:
            raise ValueError("Tax rate must be a fraction from zero to one")
        return value

    @field_validator("valid_until")
    @classmethod
    def aware_date(cls, value):
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("Quote validity requires a timezone")
        return stamp.astimezone(timezone.utc).isoformat()

    @model_validator(mode="after")
    def explicit_tax_rate(self):
        if self.tax_included is True and self.tax_rate is None:
            raise ValueError("A tax-inclusive offer requires its explicit tax rate")
        return self


class Qualification(StrictModel):
    status: Literal["match", "no_match", "needs_details"]
    evidence: list[str] = Field(default_factory=list, max_length=20)
    questions: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("evidence", "questions")
    @classmethod
    def bounded_text(cls, value):
        return text_list(value, "qualification text")

    @model_validator(mode="after")
    def meaningful_result(self):
        if self.status == "match" and not self.evidence:
            raise ValueError("A match needs actual merchant evidence")
        if self.status == "needs_details" and not self.questions:
            raise ValueError("A clarification needs a question")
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
        if self.status == "needs_details" and not self.questions:
            raise ValueError("A clarification needs a question")
        return self


def validate_snapshot(data, *, request_id, agent_id):
    """Validate one response; persistence enforces revision order and conflicts.

    The result contains only known fields. Unknown tax/issuer/place remain None,
    and expired offers remain historical facts rather than becoming new offers.
    A not_found response never claims a remote revision or an empty quotation.
    """
    if (not isinstance(data, dict) or data.get("protocol") != PROTOCOL
            or data.get("request_id") != request_id or data.get("agent_id") != agent_id):
        raise ValueError("Merchant response identity/protocol mismatch")
    if len(canonical(data).encode("utf-8")) > MAX_RESPONSE_BYTES:
        raise ValueError("Merchant response exceeds protocol size limit")
    identity = {"protocol": PROTOCOL, "request_id": request_id, "agent_id": agent_id}
    if data.get("status") == "not_found":
        if set(data) != {"protocol", "request_id", "agent_id", "status"}:
            raise ValueError("not_found must not include quote state")
        return {**identity, "status": "not_found"}
    revision = data.get("revision")
    if type(revision) is not int or not 0 <= revision <= 2_147_483_647:
        raise ValueError("Merchant revision must be a nonnegative integer")
    body = {key: value for key, value in data.items()
            if key not in {"protocol", "request_id", "agent_id", "revision"}}
    snapshot = Snapshot.model_validate(body).model_dump()
    return {**identity, "revision": revision, **snapshot}
