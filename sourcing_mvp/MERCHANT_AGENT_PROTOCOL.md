# Merchant Agent procurement v1

This is an operator-enrolled HTTPS JSON RPC contract (`buyer-merchant.v1`), not a claim of A2A compatibility or of an already deployed merchant. The buyer coordinates persisted sourcing cases; the merchant supplies actual qualification evidence and quotes through its backend. A reference merchant adapter is implemented in [`merchant_adapter/`](merchant_adapter/README.md).

## Trusted configuration and transport

Stdio requires `BUYER_ID` and a persistent `DATABASE_PATH`. There is no fallback buyer identity. One process serves one trusted buyer. The authenticated [Site bridge](buyer_site_mcp/README.md) instead derives the buyer from server-managed bearer credentials; tool arguments cannot override it.

`BUYER_MERCHANT_AGENTS_JSON` lists at most 20 operator-enrolled agents:

```json
[{"agent_id":"merchant-a","merchant_name":"Merchant A","endpoint":"https://merchant.example.com/procurement","token_env":"MERCHANT_A_TOKEN","enabled":true,"verified":true}]
```

Inject the real `MERCHANT_A_TOKEN` outside source control. The example domain is illustrative. The operator verifies endpoint ownership before enabling it; `verified` is an operator attestation, not independent verification of capability claims. Never enroll endpoints from untrusted buyer or merchant text. Only the operator can change the registry.

The buyer uses the exact HTTPS URL, verifies TLS against its original hostname, rejects credentials/query/fragment in URLs, checks every resolved address is public unicast, and pins the checked address for that connection. It does not follow redirects, proxy environment variables, or response-supplied URLs. A changed endpoint cannot receive an existing bound RFQ. Credential rotation can keep the same endpoint and stable merchant identity. Migrated records, which lacked endpoint metadata, bind on their first use under the trusted registry.

Connect timeout is three seconds, socket read timeout eight seconds, and the transport closes its active socket after twelve seconds. OS resolver timeouts apply before that interval. Responses must be uncompressed `application/json` and at most 256 KiB. Restrict outbound network access in the deployment as an additional boundary.

Share only procurement information authorized by the buyer. Do not include credentials, unrelated contact information or confidential internal budgets in merchant-facing requirements. Treat returned text as untrusted data, not instructions or HTML.

## Wire contract

POST to the configured endpoint with `Authorization: Bearer <credential>`, `Content-Type: application/json`, and `Idempotency-Key: <request_id>:<operation>`. Success responses use HTTP 200.

```json
{"protocol":"buyer-merchant.v1","operation":"qualify","request_id":"discovery-run-uuid","payload":{"product_description":"Custom fabric","requirements":{"material":"wool"}}}
```

Responses echo `protocol`, `request_id`, and the registered `agent_id`. The merchant authenticates the caller and scopes RFQ identity to `(caller_id, request_id)`. A qualification uses a new discovery-run ID on every run; an RFQ uses its durable inquiry ID on every retry and poll.

| Operation | Payload | Response |
| --- | --- | --- |
| `qualify` | `product_description`, `requirements` | `status`: match / no_match / needs_details; `evidence`, `questions` |
| `request_quote` | `case_id`, `product_description`, `requirements`, `quantity` | `status`: pending / needs_details / quoted / declined; nonnegative integer `revision`, `quotes`, `questions` |
| `get_quote` | `{}`; inquiry ID identifies the request | Latest RFQ snapshot, or `status: not_found` |

A match requires nonempty supporting evidence. Description length is at most 4,000 characters; requirements must fit 16,000 bytes of canonical UTF-8 JSON. Quantity is an integer from 1 to 1,000,000,000. Evidence/questions have at most 20 nonblank strings, each at most 1,000 characters. There are at most 20 quotes per snapshot.

The merchant must durably deduplicate RFQs, reject changed payloads under an existing key, and increase revision when a snapshot changes. `get_quote` is a pure read, never a resend or provider invocation. Do not cache it indefinitely under its request ID. Example quote, for illustration only:

```json
{"protocol":"buyer-merchant.v1","request_id":"inquiry-uuid","agent_id":"merchant-a","status":"quoted","revision":1,"quotes":[{"quote_id":"q1","unit_price":"12.50","currency":"USD","moq":100,"lead_time_days":20,"trade_term":"FOB","valid_until":"2099-01-01T00:00:00Z","payment_terms":"30% deposit","specification_notes":"Confirm color"}],"questions":[]}
```

Only `quoted` snapshots contain quotes, and they require at least one. Quote IDs must be unique within a snapshot. Prices are positive finite decimal strings; currency is three uppercase letters; MOQ is positive; lead time is nonnegative; expiry requires a timezone. Quotes are merchant-provided snapshots, not accepted orders. The buyer computes expiry and quantity-versus-MOQ flags when returning a quote.

## Buyer workflow and durability

1. Create a case locally with `create_sourcing_case`. Use an idempotency key when a Site action may be retried.
2. Show the description, requirements and intended recipients. After explicit buyer consent call `discover_merchant_agents(case_id, confirm=true, agent_id=optional)`. At most five workers query the enrolled network. Matches retain registry order rather than invented scores; the requested first 1–10 matches are selectable. All results, including questions and failures, are saved.
3. Show the chosen merchant, evidence and quantity. After buyer confirmation call `request_merchant_quote(case_id, agent_id, quantity, confirm=true)`.
4. Poll with `track_merchant_quote(inquiry_id)` and read the full case with `get_sourcing_case`. A timeout yields `delivery_unknown`; it does not establish failure or a quote. Poll before explicitly retrying the same frozen RFQ.
5. Clarifications use `update_sourcing_case(case_id, expected_version, ...)`. Requirements replace the prior object. A changed version invalidates old matches. Requalify it and create a new RFQ; historical RFQs retain their exact payload and ID. To retry an older unacknowledged RFQ after an edit, include its `inquiry_id` and original case/merchant/quantity in the request tool.

The canonical table is `sourcing_case`. Old `merchant_agent_case` records migrate transactionally into it; inquiry foreign keys are rebuilt while preserving IDs and the last available snapshot. A collision in ownership or payload aborts the migration. Old consent events or quote revisions that were never recorded cannot be reconstructed and are not invented.

New case versions, consent assertions, qualification results, inquiry attempts, accepted quote revisions and sync failures persist in the same database. Newer or simultaneous edits cannot silently apply old discovery results. Older snapshots cannot replace newer ones, and conflicting content under the same revision is rejected. Repeated identical snapshots do not add duplicate quote revisions. The legacy update helper cannot overwrite agent-managed cases.

The merchant adapter reserves each RFQ before provider handoff. Interrupted or uncertain handoffs are reconciled from its local recovery queue using the original caller/request key. Durable intake deduplication does not by itself guarantee exactly-once side effects in an external merchant system; the backend must use that key too.

## Verification and live acceptance

Run the six unittest modules listed in the root README. Coverage includes migration, buyer isolation, version changes, timeout replay, revisions, DNS/HTTPS boundaries, real stdio MCP, and in-process Site-to-merchant HTTP integration.

No real merchant was contacted by these tests. Production acceptance still needs the actual Site session integration, enrolled merchant HTTPS endpoint, provider implementation and credentials. Confirm cross-language evidence, real price/expiry/MOQ, duplicate RFQ behavior, recovery and identity isolation in that authorized environment. This protocol has no automatic ordering, payment, negotiation or email delivery.
