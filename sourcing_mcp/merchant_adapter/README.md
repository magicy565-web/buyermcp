# Merchant Agent adapter

This package is the merchant-side reference implementation of
[`buyer-merchant.v1`](../../docs/MERCHANT_AGENT_PROTOCOL.md). It accepts authenticated
qualification requests and RFQs, persists each accepted RFQ, and serves its
latest merchant-provided quote. It contains no production catalogue, default
matches, price generator, order placement, email sender, or payment integration.

## Connect a real merchant backend

Implement two synchronous methods in an operator-controlled Python module:

```python
class MerchantBackend:
    def qualify(self, *, caller_id, request_id, payload):
        # Use the merchant's actual catalogue, capabilities or agent here.
        # payload: product_description, requirements
        # Return match/no_match/needs_details, evidence=[], questions=[].
        # A match must include supporting evidence.
        ...

    def request_quote(self, *, caller_id, request_id, payload):
        # payload: case_id, product_description, requirements, quantity
        # quantity is an exact positive decimal string (e.g. "200.5").
        # Persist downstream work under (caller_id, request_id).
        # Return pending/needs_details/quoted/declined, quotes=[], questions=[].
        # Never infer a price or a successful handoff from a timeout.
        ...

def create_backend():
    return MerchantBackend()
```

The functions in this skeleton must be implemented before use. Configure the
factory explicitly; startup fails if a backend or authenticated callers are
missing. Returned dictionaries are validated against the protocol. Caller IDs
come from authenticated server configuration, never from request payloads.

For work that needs merchant review, return `pending` or `needs_details` and
publish the actual decision later through `MerchantService.publish_snapshot`.
There is no arbitrary-code or unauthenticated administration HTTP endpoint.
Keep the initial handoff short and bound your provider's own network timeouts;
long-running work should return `pending` and publish its result asynchronously.
The buyer currently allows an eight-second read timeout for the HTTP response.

## Configuration and launch

From the repository root, after installing the root package (`python -m pip install -e .`):

```sh
export MERCHANT_AGENT_ID=merchant-a
export MERCHANT_DATABASE_PATH=/var/lib/merchant-agent/intake.db
export MERCHANT_BACKEND_FACTORY=your_merchant_package.procurement:create_backend
export MERCHANT_CALLERS_JSON='[{"caller_id":"buyer-a","token_env":"BUYER_A_TOKEN"}]'
# Set BUYER_A_TOKEN through your secret manager (at least 32 ASCII characters).
python -m sourcing_mcp.merchant_adapter
```

Create the database's parent directory with permissions suitable for procurement
data. The default listener is `127.0.0.1:8081`. Terminate HTTPS at your reverse
proxy and expose only `POST /procurement`; configure the buyer's enrolled URL
to that HTTPS endpoint. `MERCHANT_BIND_HOST` and `MERCHANT_BIND_PORT` override
the local listener. The Python process does not provide TLS itself. Production
deployments should restrict inbound callers, outbound provider traffic, request
rates and database file access according to their environment.

`MERCHANT_CALLERS_JSON` maps stable caller IDs to distinct bearer token environment
variables. Credentials may rotate without changing caller identity or RFQ
deduplication state. Never reuse the same credential for different callers. The
configured merchant ID must match the identity stored in an existing adapter
database; a different merchant needs a different database.

Every request requires `Content-Type: application/json`, a valid Bearer token,
and `Idempotency-Key: <request_id>:<operation>`. The adapter validates the
envelope and bounds request size to 64 KiB. Invalid credentials return 401,
invalid requests 400, changed RFQ payloads under the same key 409, and provider
failures 503. No exception includes the RFQ text or underlying provider error.
Responses, including credential errors and quote snapshots, use
`Cache-Control: no-store`. The CLI disables Uvicorn access logging by default.
Requirements share the buyer's validator and are limited to 16,000 bytes of
canonical UTF-8 JSON; Unicode text is counted without ASCII escaping.

## Durable intake, revisions, and recovery

RFQ identity is `(authenticated caller_id, request_id)`. Before invoking the
backend, the adapter commits the canonical request payload and a `pending`
snapshot at revision 0 to SQLite. Concurrent calls and retries after a restart
return that persisted snapshot; they never dispatch the provider a second time.
Reusing the same key with a changed RFQ is rejected. `get_quote` only reads the
database and cannot start work, refresh a provider, or increment a revision.

The provider can return an immediate quote or publish a later update:

```python
current = service.get_quote("buyer-a", inquiry_id)
updated = service.publish_snapshot(
    caller_id="buyer-a", request_id=inquiry_id,
    snapshot={"status": "needs_details", "quotes": [],
              "questions": ["Which drawing revision should be quoted?"]},
    expected_revision=current["revision"],
)
```

Use the `MerchantService` owned by `app.state.merchant`, or construct another
instance with the same merchant ID, database path and real backend. The adapter
allocates revisions: a changed snapshot increments the revision; identical
content is a no-op; stale changed updates raise `RevisionConflict`. A delayed
initial provider response cannot overwrite a newer background completion. For
`quoted`, provide a nonempty list of uniquely identified quotes with positive
decimal-string prices, currency, MOQ, lead time, trade term, and timezone-aware
expiry. The same quote validator is used by the buyer.
Complete serialized responses must also fit the buyer's 256 KiB response limit;
oversized updates are rejected before changing the stored snapshot.

A crash between durable intake and provider dispatch, or a provider timeout,
cannot prove whether the downstream work happened. The adapter keeps this
request in `service.recovery_queue()` with handoff state `processing` or
`uncertain`. Buyer polling still returns the persisted state. An operator or
trusted worker must reconcile the original `(caller_id, request_id)` with the
real provider, publish its actual snapshot, and call
`service.acknowledge_recovery(caller_id=..., request_id=...)`. The queue is a local
service API, not exposed to buyers. It may contain a currently running handoff;
operators should check its age and provider state before intervening.

The adapter guarantees durable intake deduplication, **not exactly-once side
effects in an external provider**. The provider must use the same stable key for
its own idempotency and recovery. The adapter intentionally does not auto-replay
uncertain handoffs or infer that a missing result means no work occurred.

When `needs_details` requires revised buyer specifications, the buyer updates
its sourcing Case version, requalifies with explicit consent, and creates a new
inquiry with a new request ID. The old RFQ remains immutable and traceable.
The v1 protocol does not mutate an existing RFQ payload.

## Verification

```sh
python -m unittest tests_pg.test_merchant_adapter tests_pg.test_merchant_transport tests_pg.test_merchant_protocol -q
```

These are offline tests with a fixture provider and in-process HTTP client.
They cover authentication, caller isolation, contract validation, Chinese
procurement text, duplicate and concurrent requests, restart persistence,
quote revisions, read-only polling, recovery, and the protocol-to-adapter round
trip. Passing them does not establish a live merchant connection or verify
merchant capability evidence. Real acceptance requires enrolling and testing
an authorized merchant backend and HTTPS deployment.

## Storage boundary

This SQLite file belongs to the merchant and stores only its authenticated intake
and latest provider snapshot. Buyer Case/RFQ/approval/dispatch/quote records live
exclusively in the BuyerMCP PostgreSQL core. No buyer process imports this adapter
for its procurement persistence. Back up and protect the merchant intake file as
you would other merchant operational data. Optional quote tax fields remain
unknown when omitted; the adapter never defaults tax or issuer identity.
