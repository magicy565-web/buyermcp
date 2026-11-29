# Buyer agent core (Postgres)

> **Current compatibility flow.** Read the [canonical README](../README.md) for the V2 baseline, integration gaps and release gates. This document describes the already implemented PostgreSQL email/portal path; it is not proof that the private-network mandate is enforced on every dispatch. Keep external sending disabled until that integration is verified. Use a disposable test database only.

The product path. `sourcing_mvp/` (SQLite) is kept only as the earlier prototype; `sourcing_mcp/core` + `sourcing_mcp/web` replace it with the same plugin-facing HTTP contract.

## Flow

1. A site plugin (Buyersite Worker) opens a visitor session and chats. A **draft** costs nothing.
2. The buyer confirms: one `project` + `rfq` + `rfq_item` and a pending `rfq_approval` with the matched suppliers and their reasons. Row locks make repeated or concurrent confirmations return the same case.
3. An operator reviews in `/ops`, edits the email, approves (or declines with a message for the buyer). Nothing reaches a supplier before this.
4. Approval writes one `rfq_dispatch` and one outbox email per supplier. Each email carries a private quote link (only its hash is stored; the stored body is redacted after sending) and a per-dispatch reply-to address.
5. Suppliers quote through `/q/<token>` (versioned, immutable lines) or reply by email (signed inbound webhook, attached to the dispatch for triage).
6. The operator releases a checked quote; only released quotes reach the buyer. Every state change is an `event` row (hash-chained, append-only).
7. `/cron/tick` sends due mail, queues one reminder after two business days (rotating the link), expires links and quotes, trims transcripts after 30 days, and pushes signed `case_updated` / `quote_released` notifications to the site.

Buyer-visible statuses: `created`, `under_review`, `sent`, `quote_received`, `no_match`, `declined`, `closed`.

## Run locally

```bash
uv venv --python 3.12 .venv && uv pip install -r requirements.txt pgserver pytest uvicorn
.venv/bin/python -m pytest tests_pg -q -c /dev/null --rootdir=.     # embedded Postgres; or set TEST_DATABASE_URL
export DATABASE_URL=postgresql://...
python -m sourcing_mcp.cli migrate
python -m sourcing_mcp.cli create-site material-notes "Material Notes" --webhook-url https://<site>/api/buyer/agent/webhook
OPS_PASSWORD=... python -m sourcing_mcp.cli create-ops-user desk@example.com "Desk"
python -m sourcing_mcp.cli import-suppliers suppliers.csv
uvicorn api.index:app --port 8100
```

## Deploy (Vercel Python + Neon)

`vercel.json` routes everything to `api/index.py` and runs `/cron/tick` every 15 minutes (Vercel sends `Authorization: Bearer $CRON_SECRET`). Run `migrate` from a trusted machine before each deploy that adds a migration; requests never change the schema.

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | Neon pooled connection string |
| `APP_ENV=production` | Disables fixture suppliers and API docs |
| `PUBLIC_BASE_URL` | Origin used in supplier quote links |
| `CRON_SECRET` | 16+ characters, shared with Vercel Cron |
| `RESEND_API_KEY`, `OUTREACH_FROM` | Outbound email; without a key approved mail waits in the outbox |
| `INBOUND_EMAIL_DOMAIN`, `RESEND_WEBHOOK_SECRET` | Reply-to domain routed to `/webhooks/email` (Svix-signed) |
| `AI_GATEWAY_API_KEY` (or OIDC on Vercel) | Optional model refinement of extracted requirements; rules always run |

Site credentials live in the `site` table (token hashed). The Worker gets `BUYERSITE_SOURCING_URL`, `BUYERSITE_SOURCING_TOKEN` and `BUYERSITE_AGENT_WEBHOOK_SECRET`.
