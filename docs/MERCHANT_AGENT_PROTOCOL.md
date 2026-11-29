# Merchant Agent protocol — buyer-merchant.v1

This is the project's operator-enrolled HTTPS JSON RPC contract. It does not
claim A2A interoperability. The buyer's canonical Case, RFQ, approval, dispatch,
quote and audit records belong to the PostgreSQL product core. The
[reference merchant adapter](../sourcing_mcp/merchant_adapter/README.md) accepts
requests on behalf of one merchant and requires an actual merchant backend.

## Identity and authorization

Buyer Site authentication binds the Site and visitor session to a buyer
organization and project. Tool arguments cannot supply a replacement buyer
identity. The buyer core checks its project-specific mandate, the active private
network relationship, the merchant's sharing agreement and verified channel
permission before each external operation. Enrolling a URL alone grants no
permission to share data or request a quote.

`BUYER_MERCHANT_AGENTS_JSON` is trusted server configuration with at most 20
enabled and verified entries. Each binds exactly one PostgreSQL supplier UUID
to a stable merchant Agent identity and exact HTTPS endpoint:

```json
[
  {
    "agent_id": "merchant-a",
    "merchant_name": "Example merchant",
    "supplier_id": "31cb2d6a-2b02-497a-9661-e1eeb35be180",
    "endpoint": "https://merchant.example.com/procurement",
    "token_env": "MERCHANT_A_TOKEN",
    "enabled": true,
    "verified": true
  }
]
```

All values above are illustrative, not an enrolled supplier. Inject the bearer
credential through an operator-controlled secret store. A token must contain at
least 32 printable ASCII characters without spaces. Duplicate supplier or Agent
bindings are rejected. `verified` records the operator's endpoint attestation;
returned capability claims remain merchant self-reports. Buyer text and merchant
responses cannot add endpoints to this registry.

## HTTPS boundary

The buyer sends to the registered path and verifies TLS against its original
hostname. Credentials, query strings and fragments in endpoint URLs are
rejected. Every DNS answer must be public unicast; mixed public/private answers,
loopback, link-local, multicast and IPv6 site-local addresses are refused. The
checked numeric address is pinned for the connection, preserving TLS SNI and
certificate verification. There is no environment proxy, redirect following,
response-supplied URL or second DNS lookup.

Connect timeout is 3 seconds, socket read timeout 8 seconds, and an overall
transport timer closes the socket after 12 seconds. OS resolver timeouts apply
before that timer. Responses must be uncompressed `application/json` and at most
256 KiB. The reference adapter accepts at most 64 KiB of request data. A changed
endpoint cannot receive an existing frozen RFQ. Credential rotation retains the
same endpoint and merchant identity; it never changes RFQ identity.

## Wire format

Send `POST` to the registered URL with these headers:

```http
Authorization: Bearer <server-managed credential>
Content-Type: application/json
Idempotency-Key: <request_id>:<operation>
```

The request envelope has exactly these fields:

```json
{
  "protocol": "buyer-merchant.v1",
  "operation": "qualify",
  "request_id": "qualification-record-uuid",
  "payload": {
    "product_description": "Custom wool fabric",
    "requirements": {"quantity": "200.5", "unit": "m", "destination": "Shanghai"}
  }
}
```

| Operation | Payload | Response status |
| --- | --- | --- |
| `qualify` | `product_description`, `requirements` | `match`, `no_match`, `needs_details` |
| `request_quote` | The same fields plus `case_id`, `quantity` | `pending`, `needs_details`, `quoted`, `declined` |
| `get_quote` | Empty object; original dispatch UUID is the request ID | Latest RFQ snapshot, or `not_found` |

Successful responses use HTTP 200 and echo `protocol`, `request_id` and the
registered `agent_id`. Request IDs are 1–128 characters from letters, digits,
underscore, period, colon and hyphen. The authenticated caller's stable ID comes
from server configuration, not request fields.

Product descriptions are nonblank and at most 4,000 characters. Requirements
must fit 16,000 bytes of finite canonical UTF-8 JSON. The buyer core sends only
fields allowed by both parties; the protocol's generic requirements object is
not permission to disclose other fields.

Quantity is a positive plain decimal string, at most 1,000,000,000 with no more
than six fractional digits. Strict integers are accepted for compatibility and
normalized to strings. Floats, booleans and exponent notation are rejected.
When `requirements.quantity` is supplied it must equal the top-level quantity.
No rounding occurs. For example `200.500000` normalizes to `200.5`.

Qualification results contain `status`, `evidence` and `questions`. A `match`
requires nonempty evidence. `needs_details` requires at least one question.
Evidence and questions contain at most 20 nonblank strings of at most 1,000
characters. They remain untrusted data and must never execute as instructions
or render as unsanitized HTML.

## Versioned quotations

An RFQ snapshot includes a nonnegative integer `revision`, at most 20 unique
quotes, and bounded questions. Revisions cannot exceed 2,147,483,647. Only
`quoted` contains quotes, and it requires at least one. This illustrative
response is test data, not a commercial offer:

```json
{
  "protocol": "buyer-merchant.v1",
  "request_id": "dispatch-record-uuid",
  "agent_id": "merchant-a",
  "status": "quoted",
  "revision": 1,
  "quotes": [
    {
      "quote_id": "offer-1",
      "unit_price": "12.50",
      "currency": "USD",
      "moq": 100,
      "lead_time_days": 20,
      "trade_term": "FOB",
      "valid_until": "2099-01-01T00:00:00Z",
      "payment_terms": "Subject to agreed payment schedule",
      "specification_notes": "Sample approval required"
    }
  ],
  "questions": []
}
```

Prices are positive plain decimal strings that fit PostgreSQL `numeric(20,6)`:
at most 14 integer digits and 6 fractional digits. Invalid, nonfinite,
over-precision or overflowing prices are rejected before persistence. Currency
is three uppercase letters. MOQ is a strict integer from 1 to 1,000,000,000;
lead time is an integer from 0 to 36,500 days. Trade terms are the supported
Incoterms codes. Validity must include a timezone and is normalized to UTC.
Already expired offers can be retained as historical facts; expiry does not
create a new or valid offer.

`payment_terms` (2,000 characters), `specification_notes` (4,000), `quoted_by_name`
(300), `incoterm_place` (300), `tax_included` and `tax_rate` are optional.
Missing tax, issuer or place remains unknown. `tax_included` is a strict boolean
when present. `tax_rate` is a decimal string fraction from 0 to 1 with at most
four decimal places; a tax-inclusive quote must state its rate explicitly.
Neither side invents an issuer, assumes tax is excluded or defaults a missing
price to zero. Unknown response fields are rejected by the shared validator.

`not_found` consists only of the identity envelope plus its status. It carries
no revision and no quote state. It is not proof that the original RFQ was never
delivered and must not trigger a different endpoint, email or new RFQ.

## Persistence, replay and recovery

The buyer commits its frozen dispatch payload, endpoint binding and request ID
before the network call. The merchant durably reserves the key
`(authenticated caller_id, request_id)` before invoking its backend. Replaying
an identical key returns its stored snapshot; changing the RFQ under that key
returns HTTP 409. Fractional quantities are compared after exact normalization.

`get_quote` is a pure merchant database read: no provider call, resend or revision
increment. The merchant increments a revision only when snapshot content changes.
The buyer rejects conflicting content under the same revision and does not let
an older response overwrite a newer snapshot. Its canonical quote records and
review/release boundary remain the authority for Buyer Site readback.

Timeouts and process interruption cannot establish delivery success or failure.
The buyer keeps an unresolved dispatch for reconciliation by the original ID.
The merchant's local `recovery_queue()` exposes `processing` and `uncertain`
handoffs to trusted operators. An operator checks the real backend with that
same key, publishes its actual state through compare-and-swap, and acknowledges
recovery. There is no automatic provider replay. Durable intake deduplication
does not guarantee exactly-once effects in an external merchant ERP; that
backend must also honor the stable key.

When the merchant asks for new specifications, the buyer explicitly revises
its Case/RFQ, obtains fresh qualification and approval, and creates a new frozen
dispatch. An existing RFQ payload is never edited in place. This protocol does
not place orders, make payments, negotiate automatically or send email.

## Local validation

```bash
python -m unittest tests_pg.test_merchant_adapter tests_pg.test_merchant_transport tests_pg.test_merchant_protocol -q
```

These tests use local fixture providers and in-process HTTP calls; transport
security tests mock sockets and never contact a merchant. They cover strict
identity and quote validation, authenticated caller isolation, fractional
quantities, duplicate/concurrent RFQs, restart persistence, monotonic snapshots,
unknown handoff recovery, DNS pinning and response limits. The unified
PostgreSQL/Site/MCP integration suite is documented in the root README. Real
business acceptance requires separately authorized merchant infrastructure and
actual capability and quote evidence.
