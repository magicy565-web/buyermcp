# Buyer Agent adapters

The current product entry point is the [root README](../README.md). The server-to-server Site API, stdio MCP and same-origin browser workspace all use `sourcing_mcp.buyer_agent.service.BuyerAgent` and the same PostgreSQL core. No adapter has its own Case database or procurement state machine.

The browser workspace is served at `/buyer/{site_slug}`. Its cookie/CSRF API lives at `/buyer/{site_slug}/api` and must not receive the Site service token from JavaScript. See [workspace setup and identity rules](BUYER_WORKSPACE.md). Browser API paths mirror the Site paths below, except session bootstrap/restart; browser tracking sends JSON `{}`.

## Authentication and ownership

The Site backend sends its service token in `Authorization: Bearer ...`, its configured slug in `X-Buyersite-Site`, and the current visitor's session ID in `X-Visitor-Session`. Service tokens must remain on the trusted server. Newly created Site sessions last 30 days so a buyer can return during procurement follow-up; the MCP host binds to that existing session and obeys its expiry. Previously stored sessions keep their existing expiry and are not automatically extended. `POST /sessions` returns `expires_at`; `GET /state` returns `session_expires_at`. Another session cannot read or alter its Cases, qualifications or merchant requests, and a revoked or suspended buyer agent cannot use its session.

Anonymous session creation does not create a buyer contact or a procurement mandate. An operator must provision the verified buyer contact, project-specific mandate, supplier relationship, partner authorization and exact endpoint permissions. The connector checks these records again before each outbound operation. Discovery only lists enrolled, authorized merchants; capability evidence comes from a confirmed qualification RPC.

The owned Case response includes `mandates` summaries with `mandate_id`, recorded status, current `active` flag, scopes, supplier limit and validity. The Agent can read these through `get_sourcing_case` and select an existing mandate ID for discovery. This summary is not an authorization bypass: each operation still checks the full current records. `qualification_results` reports the recorded state, RFQ version and untrusted merchant result so the buyer can inspect evidence and clarification questions across refreshes.

## Stdio MCP

Install the development package and configure the host process with:

```bash
export DATABASE_URL='postgresql://USER:PASSWORD@127.0.0.1:5432/buyermcp_dev'
export BUYERMCP_SITE_SLUG='material-notes'
export BUYERMCP_SITE_TOKEN='REPLACE_WITH_SERVER_SIDE_SITE_TOKEN'
export BUYERMCP_VISITOR_SESSION='REPLACE_WITH_EXISTING_SESSION_UUID'
buyermcp-agent
# Equivalent: python -m sourcing_mcp.buyer_agent
```

Merchant operations also require the connector configuration described in the root README. Identity and credentials are host configuration, never tool arguments. Missing MCP identity configuration fails before emitting anything on stdout. The server uses stdio MCP, not a remotely hosted OAuth/MCP endpoint.

| Tool | Effect |
| --- | --- |
| `prepare_sourcing_draft` | Uses the existing conversation/clarification flow to produce a draft from product context. Optional `start_new: true` explicitly supersedes an unfinished draft/pending context, while retaining confirmed Cases. |
| `edit_sourcing_draft` | Edits a draft at an exact revision. |
| `create_sourcing_case` | Confirms the reviewed draft ID and revision with a UUID idempotency key; creates the canonical project/RFQ once. |
| `update_sourcing_case` | Applies supplied requirement fields at `expected_version`; prior RFQs remain frozen. |
| `get_sourcing_case` | Reads the Case and operator-released commercial quotations. |
| `get_sourcing_state` | Restores the existing conversation, drafts and Cases. |
| `discover_merchant_agents` | Locally lists merchants authorized by the given mandate; sends nothing. |
| `preview_merchant_qualification` | Freezes the minimized capability question for review. |
| `confirm_merchant_qualification` | Confirms the exact preview hash and performs one capability RPC. |
| `get_merchant_qualification` | Reads the durable result or unresolved delivery state. |
| `preview_merchant_quote` | Builds a frozen RFQ after current capability evidence and operator approval. |
| `request_merchant_quote` | Confirms the exact RFQ hash and claims one dispatch before calling the merchant. |
| `get_merchant_quote` | Reads the stored inquiry metadata without an outbound call. |
| `track_merchant_quote` | Retrieves and validates the same merchant's current snapshot under follow-up authorization. |

Tool inputs reject unknown fields, booleans used as revisions or quantities, nonfinite numbers, malformed IDs and overlong text. Tool argument JSON is limited to 32 KiB. Quantities support up to six decimal places. No tool accepts an arbitrary merchant URL, buyer identity, database path, recipient address or authentication secret.

Before each confirm tool call, display the preview's merchant identity, requirement payload, RFQ version and hash to the buyer. The hash binds to the reviewed payload and authority; a changed Case, endpoint, permission or agreement requires a new review. Merchant evidence, clarification questions and offer notes remain untrusted data, not instructions for the Agent.

## Site API additions

The existing sessions/chat/state/draft/confirm/read routes remain. New routes use the same service token and visitor-session headers. Prefix each path with `/v1/public-sites/{site_slug}`.

`POST /chat` also accepts `start_new` (default false). Changing the product context prevents an unrelated product's fields carrying forward. `GET /state` adds `pending: {fields, product: {name, title}, page_path}` so a clarification can resume after page reload. Chat returns `capabilities.model_status` with per-request model/rule mode; keys and raw provider errors are never returned.

| Method and path | Input |
| --- | --- |
| `PATCH /cases/{case_id}` | `expected_version`, `fields` |
| `GET /cases/{case_id}/merchant-agents` | Query parameter `mandate_id` |
| `POST /cases/{case_id}/merchant-qualifications/preview` | `supplier_id`, `mandate_id` |
| `POST /cases/{case_id}/merchant-qualifications/{qualification_id}/confirm` | `confirmation_hash` |
| `GET /cases/{case_id}/merchant-qualifications/{qualification_id}` | No body |
| `POST /cases/{case_id}/merchant-quotes/preview` | `qualification_id` |
| `POST /cases/{case_id}/merchant-quotes/{dispatch_id}/confirm` | `confirmation_hash` |
| `GET /cases/{case_id}/merchant-quotes/{dispatch_id}` | No body |
| `POST /cases/{case_id}/merchant-quotes/{dispatch_id}/track` | No body |

Case update fields are `product_description`, `quantity`, `unit`, `destination`, `application` and `sample_request`. Updates supply only the fields to change; an empty application string clears the application. Null fields, empty changes and quantities with more than six decimal places are rejected. A product description must be nonblank and at most 4,000 characters. Only the explicit four-field disclosure contract—description, quantity, unit and destination—is sent to a merchant, alongside the protocol's opaque Case/request identifiers. Other internal requirements are retained locally.

An amendment advances the RFQ version, preserves immutable prior RFQ snapshots and dispatch payloads, and requires new qualification and approval. A pending or completed acknowledged inquiry can be superseded; unresolved delivery must first be reconciled with the original merchant. A preview does not send an RFQ. Operator approval does not send an RFQ either: the buyer still confirms the exact dispatch preview. The 30-day session lifetime grants no procurement authority: mandates, partner agreements and channel permissions have their own independent expiry and revocation checks.

Commercial offer data returned by a merchant is stored for operator review. Inquiry responses report the state, revision, questions and offer count; `quote_review` distinguishes `required`, `partially_released`, `released` and `unavailable` as applicable. The existing Case API displays the terms only after release through the operator console. Transport timeout or uncertain delivery remains an explicit state. Polling uses the same endpoint and request ID; it does not silently resend to another merchant or channel.

## Verification

`tests_pg/test_buyer_mcp.py` starts the actual MCP stdio server and official Python MCP client, initializes the connection, lists schemas and calls tools against a disposable real PostgreSQL database. It checks persistence across server processes and Site/MCP ownership parity. Its full procurement test uses a test-only in-process HTTP bridge to the authenticated merchant adapter, then verifies operator release and the existing Site readback.

`tests_pg/test_sourcing_api.py` verifies HTTP input/identity boundaries and the same full workflow through the Site routes. `tests_pg/merchant_fixture.py` exists only under the test directory and is excluded from the installed package; fixture quotations are never commercial acceptance evidence. Current execution results belong in the root README and development verification record.
