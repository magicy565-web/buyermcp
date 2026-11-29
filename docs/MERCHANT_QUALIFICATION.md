# Merchant qualification in the unified V2 core

Qualification is the first network action in the canonical PostgreSQL
procurement flow. It uses the existing Site session, project/Case, RFQ and
approval request. It does not create a parallel Case store or invent a quote.
The subsequent RFQ/quote implementation is in
[`merchant_sourcing.py`](../sourcing_mcp/core/merchant_sourcing.py), exposed
through the same [Site API and Buyer MCP](BUYER_AGENT_API.md).

The qualification, authorization and operator-provisioning regressions have
been executed against real isolated PostgreSQL in the development environment.
The root [README](../README.md) records combined acceptance results and their
limits. This is development verification with fixture merchants, not evidence
of a live supplier transaction or production deployment.

## Trusted identity and authority

Use the [operator setup guide](OPERATOR_SETUP.md) to create the Site's network
manager, enroll a merchant endpoint, verify a buyer contact and record the
buyer's project-specific mandate. Those operations use a trusted local CLI
and are not exposed to a visitor or model as identity-granting tools.

Before each outbound operation, the shared authority check verifies:

- The actual owning Site, visitor session, buyer Agent, project and RFQ version.
- An active network manager with an active `platform_operator` role.
- An active supplier and commercial relationship with an agreement reference.
- A finite, active merchant grant from the supplier party to the Site manager.
- A verified, finite API contact permission for the exact endpoint and purpose.
- A verified contact belonging to the actual buyer and an active, finite,
  project-bound mandate with an explicit supplier list and supplier limit.
- The exact supported field policy, relevant scopes, current validity and
  revocation state. Runtime checks use database wall-clock time, including
  decisions that waited for row locks.

| Operation | Buyer mandate scopes | Merchant grant scopes | API permission purpose |
| --- | --- | --- | --- |
| `qualify` | `search_network`, `share_requirements` | `contact_supplier`, `share_buyer_requirements` | `business_inquiry` |
| `request_quote` | `share_requirements`, `send_rfq` | `contact_supplier`, `share_buyer_requirements`, `request_quote` | `rfq` |
| `get_quote` | `follow_up` | `contact_supplier`, `follow_up` | `follow_up` |

Legacy supplier type, a registry entry or an anonymous session never grants
these permissions. The implementation validates recorded authority; it does
not verify legal documents, signatures or a person's identity independently.

## Supported disclosure

The supported policy explicitly lists `product_description`, `quantity`,
`unit` and `destination`. Buyer identity remains masked. Merchant policy must
use `buyer_identity: masked`, the same allowed fields and empty constraints.
Unknown policy keys and unsupported constraints fail closed.

A qualification payload contains only:

```json
{
  "product_description": "The buyer-reviewed product description",
  "requirements": {
    "quantity": "200",
    "unit": "m",
    "destination": "The buyer-reviewed destination"
  }
}
```

Internal budgets, buyer contact details, brand attachments and source-page
metadata are not sent. Application/sample notes remain in the local Case;
information needed by a merchant must be included in a reviewed supported
field, with a new RFQ version when requirements change.

## Configuration and transport

The complete connector defaults to disabled. Explicitly setting
`BUYERMCP_MERCHANT_ENABLED=1` enables its code path in the configured
environment; it does not substitute for the database grants above. The legacy
`BUYERMCP_MERCHANT_QUALIFICATION_ENABLED=1` flag is accepted only outside
production. Fixture suppliers are rejected in production even when a fixture
configuration flag is present.

`BUYER_MERCHANT_AGENTS_JSON` binds a unique merchant Agent ID to a unique
supplier UUID, exact HTTPS endpoint and credential environment-variable name.
Credentials remain in server secrets. The shared transport validates all DNS
answers as public, connects to a checked numeric address while preserving TLS
hostname verification, and refuses redirects, URL credentials, proxies,
non-JSON/encoded responses and oversized responses. No alternate endpoint,
merchant or email channel is selected on failure. The custom
[`buyer-merchant.v1` protocol](MERCHANT_AGENT_PROTOCOL.md) is not advertised as
an implementation of an unrelated Agent interoperability standard.

## Preview, confirmation and persistence

HTTP base:

`/v1/public-sites/{site_slug}/cases/{case_id}/merchant-qualifications`

Requests require the existing service bearer, matching `X-Buyersite-Site`
header and owning `X-Visitor-Session`.

1. `POST /preview` with `supplier_id` and `mandate_id` checks both sides of
   authorization, binds the current RFQ/version and exact recipient, enforces
   the mandate's supplier limit, and persists the frozen disclosure. It makes
   no merchant request. Creating an authorized qualification adopts an existing
   legacy Case into the merchant execution mode.
2. Present the merchant identity and exact payload for buyer review.
   `POST /{qualification_id}/confirm` requires the preview's
   `confirmation_hash`. The server rechecks authority and locks the current
   record, then checks that hash again after acquiring the locks. Only one
   concurrent caller may move a prepared record to `sending`.
3. Commit the sending state and audit events **before** calling `qualify` with
   the stable qualification UUID. No database lock spans network I/O.
4. Recheck authority/version when recording the bounded response. Supported
   states are `match`, `no_match` and `needs_details`. A match requires evidence;
   clarification requires a question. Strings and arrays are bounded, and
   values that PostgreSQL cannot preserve, such as NUL or invalid UTF-8, are
   rejected. Timeout or invalid output becomes `delivery_unknown`; a changed
   authority or RFQ becomes `stale`.
5. `GET /{qualification_id}` and repeated confirmation read the persisted
   result belonging to the same session. A match adds an evidence-backed
   candidate to the existing pending RFQ approval. It does not approve the RFQ,
   send a quote request or make the supplier's claims independently verified.

The cryptographic binding includes the project/RFQ version, exact supplier,
manager, mandate, verified contact, agreement, permission, Agent ID, endpoint,
field policies, scope/validity metadata and normalized payload. Secrets are
excluded. The static `binding_hash` is separate from the user-facing
confirmation hash so an unattempted preview can be renewed safely.

## Expiry, renewal and uncertain delivery

Prepared previews expire after ten minutes. Calling preview again after that
expiry can renew an **unattempted prepared** record: the qualification UUID,
static authority binding and payload stay the same, while a fresh nonce,
confirmation hash and expiry are recorded with an audit event. The old hash
is rejected. A repeated preview before expiry is idempotent.

An attempted `sending` or `delivery_unknown` qualification is never renewed or
resent by this path. A process crash after the claim may leave `sending`; that
is unresolved delivery, not success. Controlled requalification after an
operator reviews the uncertainty requires newly reviewed authority or a new
RFQ revision; no automatic merchant/channel fallback is implemented.

Revocation can prevent future dispatch and quarantine a response from an
already-started operation. It cannot recall a request already transmitted
between committing the claim and receiving the remote response. A confirmation
hash proves which server-generated disclosure was confirmed; the trusted Site
or Agent host remains responsible for obtaining the buyer's actual approval.

## Verification

Use a disposable database; test setup migrates and truncates product tables.
Do not set `TEST_DATABASE_URL` to a shared business or production database.
The default test helper starts an isolated real PostgreSQL server on loopback
TCP. Its network transport fixtures do not contact real merchants.

```bash
python -m pip install -e '.[dev]'
python -m pytest tests_pg -q
```

Qualification-specific coverage includes exact identity/network affinity,
production fixture rejection, unsupported policy, scope/version/endpoint
changes, concurrent confirmations, committed claims, in-flight revocation,
bounded protocol evidence, malformed text, expired preview renewal with old
hash rejection, and no resend after uncertain delivery. Operator CLI tests
also verify idempotent setup, finite grants, distinct channel purposes, buyer
contact ownership and mandate revocation. See the root README for the complete
Site/MCP/merchant-adapter and quote-version regression evidence.
