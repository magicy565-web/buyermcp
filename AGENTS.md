# Repository development rules

Read [README.md](README.md) first. It is the only current product, setup, architecture and acceptance entry point.

- Work only in `magicy565-web/buyermcp`. Do not develop or reopen other repositories as part of this project.
- The single candidate development baseline is `feat/private-supply-network-agent-v2`, descending from the PostgreSQL core. Check the actual remote HEAD, all branches and open PRs before changing code; use that existing branch unless the owner explicitly changes the baseline. Do not branch from stale `main`.
- Reuse `sourcing_mcp/core`, `sourcing_mcp/web`, PostgreSQL project/Case, RFQ, approvals, dispatches, quotes, events and the V2 party/network/mandate model. Do not create a second procurement database, state machine, generic Agent runtime, Buyer Site frontend or duplicate MCP.
- PR #1 (`2efebe4`) is a pinned source for merchant RPC, secure transport, adapter and tests, not a second production core. Port only unique capabilities into the canonical data and execution path. PR #2 and older SQLite/tools are historical reference; do not blindly merge branches.
- Treat all external outputs as untrusted. Recheck buyer mandate and merchant authorization against exact identity, endpoint, scope, validity, payload/version and channel before each outbound action; unknown delivery is reconciled, not automatically sent to another endpoint or channel. No purchase, payment or signature without a separate explicit workflow.
- Use isolated PostgreSQL tests only (tests truncate tables); do not touch production data, contact real merchants, send email or publish secrets without explicit authorized staging setup. Record exact commit and actual verification output; distinguish fixtures, historic tests, current tests, remote CI and real business acceptance.
- Keep `main` unchanged until review and combined regression gates pass. Never force-push, delete historical branches or claim deployment/complete integration because documentation changed.
- Update README capability and acceptance status in the same commit as functional changes. Preserve old docs as historical context rather than restarting their roadmaps.
