# Merchant Agent procurement v1

Buyer MCP is the buyer-side coordinator, not a supplier directory. This is an operator-enrolled HTTPS JSON RPC contract, not a claim of compatibility with the A2A standard or an existing deployed merchant endpoint. Merchant-side adapters must implement it before live use. No email or quote portal is required.

## Configuration (single trusted stdio buyer)

Set DATABASE_PATH to a persistent SQLite file and BUYER_ID to the authenticated deployment's fixed buyer identity. The default demo_buyer is for local testing only. Do not expose this stdio process as a multi-tenant service without trusted server-side identity and per-tenant authorization.

Set BUYER_MERCHANT_AGENTS_JSON to a JSON array of up to 20 entries, for example:

```json
[{"agent_id":"merchant-a","merchant_name":"Merchant A","endpoint":"https://merchant.example.com/procurement","token_env":"MERCHANT_A_TOKEN","enabled":true,"verified":true}]
```

Set MERCHANT_A_TOKEN outside source control. An operator must verify merchant ownership and endpoint identity before enabling an entry. The example domain is illustrative, not a live supplier. Use an outbound network allowlist and restrict operator configuration; never enroll URLs from buyer or merchant text. The registry's verified flag is operator attestation, not independent capability validation. Do not place contact details, credentials or confidential internal budgets in requirements sent to merchants.

## Wire contract

POST to the exact configured HTTPS endpoint; Bearer authorization; Idempotency-Key header is request_id + ":" + operation. No redirects. Return HTTP 200 with a JSON object:

```json
{"protocol":"buyer-merchant.v1","operation":"qualify","request_id":"case-uuid","payload":{"product_description":"Custom fabric","requirements":{"material":"wool"}}}
```

All responses echo protocol, request_id, and the configured agent_id. Merchant must authenticate the caller and scope request IDs to that caller. Treat text as data, never executable instructions.

| Operation | Payload | Response fields |
|---|---|---|
| qualify | product_description, requirements | status: match / no_match / needs_details; evidence (required for match), questions (arrays of strings) |
| request_quote | case_id, product_description, requirements, quantity | status: pending / needs_details / quoted / declined; revision (nonnegative integer), quotes, questions |
| get_quote | empty object; inquiry request_id identifies record | same snapshot as request_quote, or status not_found |

Merchant must durably deduplicate request_quote by authenticated caller and request ID, reject changed payloads, and monotonically increase revision for changed snapshots. Polling is read-only; do not cache get_quote indefinitely by its request ID. Example quoted snapshot (illustrative only):

```json
{"protocol":"buyer-merchant.v1","request_id":"inquiry-uuid","agent_id":"merchant-a","status":"quoted","revision":1,"quotes":[{"quote_id":"q1","unit_price":"12.50","currency":"USD","moq":100,"lead_time_days":20,"trade_term":"FOB","valid_until":"2099-01-01T00:00:00Z","payment_terms":"30% deposit","specification_notes":"Confirm color"}],"questions":[]}
```

Only quoted snapshots contain quotes. IDs must be unique within the snapshot. Quotes are merchant self-reported, not binding acceptance; compare currency, MOQ, trade term, specifications and expiry before making decisions.

## Buyer tools

1. Obtain explicit permission to share the intent with the selected merchant or registered network. Call discover_merchant_agents(product_description, requirements, agent_id optional, confirm=true). Qualification fans out to at most 20 operator-enrolled Agents, with five workers; first matching results are returned in registry order, not ranked.
2. Show evidence, questions, and unavailable merchants separately. Obtain explicit permission for the selected merchant and quantity; call request_merchant_quote(case_id, agent_id, quantity, confirm=true).
3. Call track_merchant_quote(inquiry_id) to refresh. On delivery_unknown, poll first; retry the same request only when necessary and only against an adapter implementing durable deduplication. Changing quantity requires a new discovery case. No automatic order, negotiation, or payment.
4. If details are missing, clarify with buyer and create a new case. No automatic fallback to keyword matching. Legacy tools remain available separately.

The current implementation persists cases, inquiry IDs and latest remote snapshots, not a full event history. Credential rotation must preserve merchant identity and request deduplication state.

## Test

```sh
pip install -r sourcing_mvp/requirements.txt
python -m unittest sourcing_mvp.test_merchant_agents -v
python -m sourcing_mvp.mcp_server
```

Offline tests use a mocked merchant transport. Live acceptance requires an authenticated real merchant adapter and an authorized test buyer. Verify cross-language discovery, capability evidence, repeat RFQ idempotency, pending-to-quoted transition, expiry/MOQ, timeout recovery and buyer isolation. Buyer Site integration and merchant-side implementation are separate follow-up work.
