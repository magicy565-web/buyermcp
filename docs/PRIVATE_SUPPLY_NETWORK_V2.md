# BuyerMCP V2 — Private Supply Network & Delegated Agent

> **Current V2 domain reference.** The [root README](../README.md) defines the single development baseline and remaining integration/release gates. The domain helpers and migration here are not yet connected to all matching, RFQ approval, dispatch and retry paths. The direct merchant RPC remains on PR #1 until ported into the single PostgreSQL core.

## Product decision

BuyerMCP is a private, evidence-led sourcing network for owned factories, authorized and strategic partner factories, OEM/ODM partners and brand owners, serving overseas buyers, importers, distributors and brand customers.

It is not a public supplier directory. The managed network is the default sourcing universe. External discovery is a separate expansion path and never silently upgrades an unverified company into an authorized partner.

## Identity and relationship model

`party` is the canonical legal/commercial identity. `party_role` allows one party to have multiple roles. Existing `supplier` and `buyer_org` records remain domain aggregates and link to the canonical party through `party_id`.

`network_relationship` records the relationship between the network operator and a partner. `authorization_agreement` records the partner's explicit scopes, data-sharing terms, constraints, evidence and validity. Relationship status and authorization status are independently checked.

A supplier's relationship tier, verification evidence and observed performance are separate dimensions. Long-term cooperation does not itself prove current production capability, certification or legal status.

## Buyer mandate

`agent_mandate` is the buyer's explicit delegation to the Agent. It is scoped to a buyer and optionally a project, with supplier-count and negotiation-round limits, a policy document and a validity window. It is revocable. Every lifecycle change is recorded in `agent_mandate_event`.

Initial scopes: `search_network`, `view_authorized_supplier_details`, `share_requirements`, `send_rfq`, `follow_up`, `negotiate_within_policy`, and `prepare_sample_request`.

A mandate does not authorize a purchase order, contract signature, payment, disclosure of the buyer's maximum budget, or sharing confidential brand files unless separately authorized by a dedicated workflow.

## Supplier authorization

Before external contact, the execution path must verify:
1. the supplier is linked to a canonical party;
2. the network relationship is active and in date;
3. the partner has granted the network operator the exact requested scope;
4. the authorization is active and in date;
5. the destination channel is permitted for the stated purpose;
6. the buyer mandate also grants the matching operation;
7. the payload complies with the agreement's data-sharing terms.

No permission is inferred from a contact record, historical email, or supplier's presence in the database.

## Data boundaries

- Buyers only see supplier information allowed by the network agreement and buyer-facing disclosure policy.
- Supplier-facing messages include only buyer-approved requirements.
- Internal cost, commission, other buyers' activity, confidential supplier terms and the buyer's maximum budget remain private.
- Brand designs, drawings, artwork and tooling files require their own sharing authorization and access expiry.
- If the platform or its affiliate is the seller/manufacturer, the commercial role and any commission/conflict are disclosed to both sides.

## Implementation in this increment

- Additive PostgreSQL migration `0003_private_supply_network.sql`.
- Party identity and multi-role model linked to existing supplier and buyer aggregates.
- Network relationship and authorization agreement records.
- Buyer-side delegated mandate with expiry, revocation, scope checks and event history.
- Domain service helpers in `sourcing_mcp/core/network.py`.
- PostgreSQL tests in `tests_pg/test_private_network.py`.

This is the P0/P1 domain foundation, not a complete operator UI or production deployment. API/ops workflows, CSV import mapping, tenant policy integration, migration execution against production and real agreement/evidence onboarding remain follow-up work.
