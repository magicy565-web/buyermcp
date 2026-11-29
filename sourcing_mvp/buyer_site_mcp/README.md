# Buyer Site MCP

This is the dedicated buyer-facing entry point. It exposes only the Agentic Sourcing workflow, reusing `AgentProcurement` and the canonical `sourcing_case` store. The older `sourcing_mvp.mcp_server` remains a separate compatibility entry point.

## Six tools

| Tool | Purpose | Merchant contact |
| --- | --- | --- |
| `create_sourcing_case` | Save description and requirements; optional create idempotency key | None |
| `update_sourcing_case` | Edit a case using `expected_version`; requirements replace the previous object | None |
| `get_sourcing_case` | Read current case, candidates, inquiries and history | None |
| `discover_merchant_agents` | Qualify the saved intent with registered merchants after explicit consent | `qualify` |
| `request_merchant_quote` | Request a selected, qualified merchant's quote after confirmation | `request_quote` |
| `track_merchant_quote` | Read current remote status and save its validated revision | `get_quote` |

All tool inputs reject unknown properties, including `buyer_id`. Identity comes from the trusted server configuration or authenticated Site backend. Integers and booleans are strict: `quantity: true` and `confirm: "true"` are rejected.

Creating and editing a case are local actions. Before discovery, show the buyer which description and requirements will be shared, and with which merchants. Before an RFQ, show the chosen merchant and quantity. Send `confirm: true` only after the respective buyer action. The flag records the caller's authorization; it cannot replace a confirmation UI in the Site.

## Stdio MCP

Run from the repository root after installing `sourcing_mvp/requirements.txt`:

```bash
export BUYER_ID='buyer-account-123'
export DATABASE_PATH='/absolute/private/path/buyer.sqlite'
python -m sourcing_mvp.buyer_site_mcp
```

`BUYER_ID` is required. One stdio process serves one trusted buyer; do not multiplex unrelated users through that process. Its stdout is reserved for MCP messages. Tool failures use MCP `isError: true`, and successful responses include JSON text and `structuredContent`.

An MCP client configuration can use:

```json
{
  "mcpServers": {
    "buyer-site": {
      "command": "/absolute/path/to/python",
      "args": ["-m", "sourcing_mvp.buyer_site_mcp"],
      "cwd": "/absolute/path/to/buyermcp",
      "env": {
        "BUYER_ID": "buyer-account-123",
        "DATABASE_PATH": "/absolute/private/path/buyer.sqlite"
      }
    }
  }
}
```

The merchant registry and credentials are server configuration, described in [`../MERCHANT_AGENT_PROTOCOL.md`](../MERCHANT_AGENT_PROTOCOL.md). With an empty registry the create/update/get tools still work; discovery fails explicitly and never falls back to fixed keyword matching.

## Existing Buyer Site integration

For a Site backend, run the authenticated JSON bridge:

```bash
# Generate and inject real secrets via your deployment's secret manager.
export BUYER_SITE_TOKENS_JSON='[{"buyer_id":"buyer-account-123","token_env":"BUYER_ACCOUNT_123_TOKEN"}]'
export DATABASE_PATH='/absolute/private/path/buyer.sqlite'
python -m sourcing_mvp.buyer_site_mcp --transport http --host 127.0.0.1 --port 8020
```

`BUYER_ACCOUNT_123_TOKEN` must already contain a secret of at least 32 characters. Startup fails if credentials are missing, invalid, or duplicated. Each credential maps to exactly one buyer. Keep these credentials in the existing Site backend, never in browser JavaScript, URLs, local storage, or MCP tool arguments. The Site backend must authenticate its user and select that user's configured credential; it must not trust a buyer ID supplied by the browser.

The HTTP bridge is a REST integration surface, **not MCP Streamable HTTP**. Put it behind an HTTPS reverse proxy for remote use; the CLI binds to loopback by default. No cross-origin browser access is enabled. Terminate TLS and configure request timeouts and rate limits at the proxy. API responses use `Cache-Control: no-store`, request bodies are bounded to 32 KiB, and access logs are disabled by the CLI.

Endpoints:

- `GET /healthz`: minimal process health, no buyer data.
- `GET /v1/tools`: authenticated tool names and complete input schemas.
- `POST /v1/tools/{tool_name}`: authenticated call with `{"arguments": {...}}`; returns the same JSON object as the MCP tool.

Send `Authorization: Bearer <buyer-specific-server-secret>` on the last two endpoints. Invalid credentials return `401`, unknown tools `404`, invalid or unauthorized case operations `400`, malformed envelopes `422`, oversized bodies `413`, and unexpected operational failures `500` with a sanitized message. Ownership failures deliberately use the same message for absent and foreign cases.

### Example backend flow

The following calls are made by the Site backend after its own session authentication. Replace IDs with the returned values and read the current `version` before editing:

```json
{"tool":"create_sourcing_case","arguments":{"product_description":"玄武岩纤维户外面料","requirements":{"color":"灰色"},"idempotency_key":"site-action-123"}}
{"tool":"discover_merchant_agents","arguments":{"case_id":"<case_id>","confirm":true}}
{"tool":"request_merchant_quote","arguments":{"case_id":"<case_id>","agent_id":"<selected_agent_id>","quantity":100,"confirm":true}}
{"tool":"track_merchant_quote","arguments":{"inquiry_id":"<inquiry_id>"}}
{"tool":"get_sourcing_case","arguments":{"case_id":"<case_id>"}}
```

Here `tool` names the URL suffix; send only the `arguments` wrapper in the HTTP request body. For example:

```python
import os
import httpx

# In the authenticated Site backend only. The token must belong to that user.
with httpx.Client(base_url="http://127.0.0.1:8020", timeout=60) as client:
    response = client.post(
        "/v1/tools/create_sourcing_case",
        headers={"Authorization": "Bearer " + os.environ["BUYER_ACCOUNT_123_TOKEN"]},
        json={"arguments": {
            "product_description": "玄武岩纤维户外面料",
            "requirements": {"color": "灰色"},
            "idempotency_key": "site-action-123",
        }},
    )
    response.raise_for_status()
    case = response.json()
```

Persist `case_id` and `inquiry_id` in the Site's conversation state. Refresh with `get_sourcing_case` on return visits. Display merchant claims as unverified supplier-provided evidence, render merchant text as plain text, and show quote currency, MOQ, lead time, expiry, and case version. Historical RFQs retain their original payload after a case edit, so do not present their prices as offers for the revised request.

To edit, call `update_sourcing_case` with `case_id`, the latest `expected_version`, and a replacement description and/or requirements. A conflicting version returns an error; reload before reconciling changes. Editing invalidates current qualification results. Qualify the new version again before a new RFQ.

An RFQ in `delivery_unknown` may already have reached the merchant. Poll its `inquiry_id` before retrying. An explicit retry may pass `inquiry_id` with the original case, merchant, and quantity even after the case was edited; the server validates these identifiers and reuses the frozen payload and idempotency key. A quote is an offer snapshot; none of these tools place an order, negotiate automatically, or make a payment.

## Verification

```bash
python -m unittest sourcing_mvp.test_buyer_site_mcp sourcing_mvp.test_buyer_site_api -v
```

Tests use real MCP client/server subprocesses and the FastAPI ASGI app with injected merchant test doubles. They cover the six-tool contract, strict validation, local persistence, explicit consent, caller isolation, idempotent RFQs, quote tracking, authentication failures, request limits, and error redaction. These tests do not contact a real merchant or prove production acceptance. Wiring the authenticated Site session and deploying real merchant credentials still requires the corresponding application and infrastructure.
