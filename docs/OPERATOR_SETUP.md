# Private network and buyer authorization setup

This is the administrative path for the single PostgreSQL BuyerMCP core. The
commands below do not contact merchants, send email, or create quotes. Run them
with a database operator account against the intended development/staging
database. The operator must review the referenced evidence before recording an
attestation. A visitor session, a supplier CSV row, and an Agent registry entry
are not evidence of consent.

The current supported disclosure is **product description, quantity, unit and
destination**, with buyer identity masked. Unknown policy terms and additional
disclosure fields are rejected. Negotiation, purchase orders, signatures,
payments and brand-file disclosure are outside this workflow.

## 1. Prepare the core and create a case

Follow the root [README](../README.md) to install the package, migrate the
database, create a Site service token and start the existing Site API. Create a
visitor session and confirm a draft using that API or the canonical Buyer MCP.
The resulting `case.id` is the PostgreSQL `project.id`; do not create another
buyer database or replace the session's buyer identity.

New procurement sessions last 30 days, covering the normal seven-day RFQ
window. Preserve the same opaque visitor session ID in the trusted Site
backend; a different session does not inherit old cases. The API reports the
session expiry, and the actual stored expiry remains authoritative (older
sessions are not silently extended). This is bounded session continuity,
not an authenticated buyer account or account-recovery mechanism. Each mandate
and merchant grant keeps its own, independently enforced expiry.

Import or create an actual supplier record through the existing supplier
administration path. Record its internal UUID. The public supplier slug used
on a product page is not this UUID. Imports establish identity only.

## 2. Bind the Site to its network manager

Create an operator-reviewed `network.json`:

```json
{
  "site_slug": "material-notes",
  "legal_name": "Your verified operating company",
  "country": "GB",
  "registration_id": "VERIFIED_REGISTRATION_REFERENCE"
}
```

```bash
python -m sourcing_mcp.cli create-network network.json --actor desk@example.test
```

Use the actual legal identity and country. `country` and `registration_id` may
be omitted together when unavailable. An identical submission returns the
existing manager ID. The command refuses to silently replace an existing
different Site manager or reactivate a revoked platform role.

## 3. Enroll an authorized merchant endpoint

An authorized merchant must operate a compatible `buyer-merchant.v1` backend.
See [the protocol](MERCHANT_AGENT_PROTOCOL.md) and
[merchant adapter](../sourcing_mcp/merchant_adapter/README.md).

Create `merchant.json`, replacing the placeholder UUID and timestamp with
reviewed values:

```json
{
  "site_slug": "material-notes",
  "supplier_id": "SUPPLIER_UUID",
  "endpoint": "https://merchant.example.test/procurement",
  "relationship_type": "authorized",
  "agreement_reference": "SIGNED_AGREEMENT_REFERENCE",
  "valid_until": "FUTURE_TIMESTAMP_WITH_TIME_ZONE",
  "scopes": ["contact_supplier", "share_buyer_requirements", "request_quote", "follow_up"],
  "allowed_fields": ["product_description", "quantity", "unit", "destination"]
}
```

```bash
python -m sourcing_mcp.cli enroll-merchant merchant.json --actor desk@example.test
```

Only include scopes actually granted. Qualification needs `contact_supplier`
and `share_buyer_requirements`. `request_quote` creates an additional API
permission for the `rfq` purpose; `follow_up` creates one for `follow_up`.
The exact HTTPS endpoint is hashed into each permission. A company role or a
different endpoint cannot substitute for that permission. A future, explicit
time-zone-bearing expiry is mandatory.

An identical enrollment is idempotent. To renew changed or revoked enrollment,
use a **new reviewed agreement reference** and its corresponding expiry. This
creates a new grant and can renew the endpoint permissions; outstanding
confirmation bindings that depended on old authority become stale. The CLI
never assumes that a changed reference is evidence by itself: reviewing the
real agreement remains the operator's responsibility.

Configure the deployment's registry and credential secret independently:

```json
[
  {
    "agent_id": "reviewed-merchant-agent",
    "merchant_name": "Reviewed merchant",
    "supplier_id": "SUPPLIER_UUID",
    "endpoint": "https://merchant.example.test/procurement",
    "token_env": "REVIEWED_MERCHANT_TOKEN",
    "enabled": true,
    "verified": true
  }
]
```

Store this JSON in `BUYER_MERCHANT_AGENTS_JSON` and the agreed credential in
`REVIEWED_MERCHANT_TOKEN` through your secret manager. The credential must be at
least 32 printable ASCII characters. Do not put the credential in the registry,
operator JSON files, shell history, or Git. An enabled/verified registry entry
does not create database authorization.

## 4. Verify the buyer contact for the existing case

After independently verifying the buyer's identity and authority, create
`buyer-contact.json`:

```json
{
  "case_id": "EXISTING_CASE_UUID",
  "name": "Verified buyer contact",
  "email": "verified-buyer@example.test",
  "verification_reference": "REVIEWED_BUYER_VERIFICATION_REFERENCE"
}
```

```bash
python -m sourcing_mcp.cli verify-buyer-contact buyer-contact.json --actor desk@example.test
```

The result contains `buyer_contact_id`. The contact is attached to the buyer
organization already owning that case. This is an explicit operator attestation,
not an automated identity-verification service. Reverification changes the
contact verification timestamp and invalidates confirmations bound to older
verification evidence.

## 5. Record the buyer's bounded mandate

Create `mandate.json` using the verified contact ID and the buyer's recorded
instructions:

```json
{
  "case_id": "EXISTING_CASE_UUID",
  "buyer_contact_id": "VERIFIED_CONTACT_UUID",
  "authorization_reference": "RECORDED_BUYER_AUTHORIZATION_REFERENCE",
  "supplier_ids": ["SUPPLIER_UUID"],
  "supplier_limit": 1,
  "valid_until": "FUTURE_TIMESTAMP_WITH_TIME_ZONE",
  "scopes": ["search_network", "share_requirements", "send_rfq", "follow_up"],
  "allowed_fields": ["product_description", "quantity", "unit", "destination"]
}
```

```bash
python -m sourcing_mcp.cli authorize-case mandate.json --actor desk@example.test
```

Only explicitly listed suppliers are eligible. `supplier_limit` bounds the
number contacted under this mandate and may be lower than the listed pool.
The maximum is 50; the endpoint registry currently accepts at most 20 active
entries. The authorizing contact must belong to the case's actual buyer.
An anonymous session cannot supply a different buyer or manufacture a contact.

Identical submissions return the existing active mandate. Changed terms create
a new mandate; revoke obsolete mandates when replacing their authority. The
CLI records the operator, authorization reference and mandate events in the
same transaction as the grant.

## 6. Run the confirmed procurement flow

Enable `BUYERMCP_MERCHANT_ENABLED=1` only in a deployment configured for the
intended merchant network. The default is disabled. The older
`BUYERMCP_MERCHANT_QUALIFICATION_ENABLED=1` flag works only outside production
for backward-compatible development setup. Production rejects fixture suppliers
even if a fixture flag is set.

Use the Site API or Buyer MCP to discover the authorized registry, preview
the exact qualification disclosure and confirm its hash. A merchant's bounded
capability evidence adds a candidate to the existing RFQ approval request.
An operator must approve the qualified supplier in the existing operations
workflow before the buyer confirms a frozen RFQ preview. Tracking rechecks a
separate follow-up grant and permission. Quotes use the existing review/release
boundary before they appear in the buyer case view.

Each network action rechecks active Site/session/Agent, case/version, the
verified contact, mandate, supplier, manager, commercial relationship, grant,
scope, validity, exact endpoint and field policy. Claims are committed before
the RPC starts, and no database lock remains held during network I/O. A mandate
revocation can prevent future dispatch and acceptance of stale responses; it
cannot recall a request that was already transmitted.

## 7. Revoke authority

Create `revoke.json`:

```json
{
  "case_id": "EXISTING_CASE_UUID",
  "mandate_id": "MANDATE_UUID",
  "reason": "Buyer withdrew this mandate"
}
```

```bash
python -m sourcing_mcp.cli revoke-case-mandate revoke.json --actor desk@example.test
```

The command verifies case ownership of the mandate and records the revocation
reason. New qualification, RFQ and tracking calls fail once authority is no
longer valid. Historical records remain available to the owning session and
the operations review workflow; revocation does not delete audit history.

## Administrative limitations

The local CLI is intentionally privileged and is not exposed to visitors or
model tools. Protect database operator credentials and audit operator identities.
This version does not implement external KYC, signature verification, account
recovery, automatic mandate renewal or permission to negotiate beyond the
explicit operations above. Keep administrative JSON files with your private
operational evidence, outside the public repository. The examples contain no
real business data or valid merchant endpoints.
