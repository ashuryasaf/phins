---
artifact_contract: ce-unified-plan/v1
title: PHINS Health Marketplace — Clinical Ops Reinvention
date: 2026-12-03
product_contract_source: docs/health_marketplace_architecture.md
execution: code
authority: AGENTS.md + docs/health_marketplace_architecture.md + docs/health_marketplace_implementation_spec.md + docs/plans/2026-11-27-erp-mga-integrity-100.md
origin: cashflow PR optimization (#807 follow-ups) + marketplace clinical/ops gap
---

# PHINS Health Marketplace — Clinical Ops Reinvention

## Goal Capsule

**Objective.** Close the loop from **medical data assessment → medical services scope → delivery operations → suppliers/agents** onto the same cashflow books the ERP/MGA integrity programme hardened — without inventing a second marketplace money store or a second clinical vault.

**Means.** Reuse the existing spine modules. Make assessment facts a read-only input to eligibility and ranking. Canonicalize order money for the unified cashflow statement. Wire delivery as a fulfillment leg of `SupplierOrder`, not a parallel GMV book. Keep agent premium commission and marketplace GMV commission separate but reconcilable on one participant view.

**Authority hierarchy.**
1. Data integrity / fail-closed rules in `AGENTS.md` §10 and `docs/financial_books_unification.md`.
2. Ledger-first marketplace target in `docs/health_marketplace_architecture.md`.
3. ERP/MGA money spine (`pricing_kernel`, platform ledger, Money Gate, unified cashflow).
4. This plan’s Implementation Units.
5. Convenience UI refactors.

**Stop conditions.**
- Do **not** invent a second wallet, settlement ledger, or hash chain for marketplace cash.
- Do **not** write assessment facts into the identity vault or rewrite seals to force ranking.
- Do **not** merge referral `REF-` CAC into agent commission or marketplace GMV.
- Stop a unit if a green marketplace or cashflow integrity check goes red without a forensic journal.

---

## Product Contract

### Actors
- Customer (wallet, coverage, care orders, delivery tracking)
- Supplier (catalog, fulfillment, settlement)
- Delivery supplier / courier (bids, SLA)
- Agent / affiliate (premium commission and/or GMV)
- Underwriter / claims / assessment staff (facts → eligibility, not cash)
- Accountant (unified cashflow + Money Gate)

### Requirements

- R1. Assessment Center facts (conditions, meds, labs, coverage) project into a read-only **care eligibility** surface used by catalog ranking.
- R2. Medical services scope is a governed product graph over `SupplierOffer` (category + benefit binding), not free-form strings alone.
- R3. Checkout is quote → wallet hold → capture → order, posting through `wallet_ledger_service` / `marketplace_accounting_service` when durable mode is on.
- R4. Delivery bidding selects a fulfillment leg on the same `SupplierOrder`; delivery fee is visible on the cashflow statement.
- R5. Supplier settlement (QR / approve / dispute / release) and durable settlement runs reduce the same payable.
- R6. Agents and suppliers share a **network participant** view; GMV and premium commission stay separate books.
- R7. Unified cashflow reads one canonical fee field (`commission`, with `platform_fee` fallback) and never invents cash.

### Acceptance examples

- AE1. Customer with recorded diabetes facts sees lab/home-care offers ranked above unrelated catalog rows; no vault write.
- AE2. Order with only `platform_fee` stamped still ties `customer_price ≈ commission + supplier_payout` on `/cashflow-integrity.html`.
- AE3. Selecting a delivery bid stamps `delivery_fee` + `shipment_id` on the order; statement shows the fee; no second GMV line.
- AE4. Restart after carrier remittance settle refuses a second settle for the same binder/period (cashflow durability — landed with U9 restore).
- AE5. Agent GMV accrual on completed marketplace orders and premium commission on policies both appear on the supplier/agent desk without double-counting `REF-` rows.

### Out of scope (this plan)
- External insurer remittance recovery journey (later unit after wallet+settlement green).
- Replacing `BaseHTTPRequestHandler` or splitting a marketplace microservice.
- Rewriting assessment AI decision rules or golden sets unless eligibility projection freezes new keys.

---

## Planning Contract

### Current vs target

**Today.**
```text
Assessment Center ── facts / Customer 360 ──✗──→ Marketplace ranking
ServiceCategory taxonomy ── free-form SupplierOffer.category
SUPPLIER_ORDERS / HEALTH_WALLETS (often in-memory) ── cashflow_unified_report
Delivery bidding ── order_id link ── weak money (counters only)
Agent premium commission ‖ supply-chain GMV commission ── adjacent desks
ERP/MGA cashflow (Money Gate, remittance, books-tied) ── stronger than marketplace path
```

**Target.**
```text
Assessment facts ── care eligibility projection (read-only)
  → benefit-scoped catalog / quote over SupplierOffer
  → wallet hold → capture → SupplierOrder (durable accounting + supply-chain UX)
  → delivery bid select as fulfillment leg
  → settlement run / QR release as sole payable reducer
  → unified cashflow + Money Gate (same books as premium/fiduciary)
Network participant view: supplier desk + agent GMV/premium (REF- on CAC rail)
```

### Known technical debts (KTDs)

1. Assessment facts are not inputs to ranking or checkout.
2. `commission` vs `platform_fee` dual stamp under-reports marketplace income when only `platform_fee` is set (mitigated in this PR’s cashflow reader).
3. Delivery fee is computed in accounting helpers but not a durable cashflow line.
4. Durable marketplace tables (`database/marketplace_models.py`) and in-memory supply-chain dicts can diverge.
5. Remittance/trust/cession durability gap — remittance settle restore landed; trust/cession tables still open (scorecard U10/U11 partial).

### Implementation Units

| Unit | Title | Outcome |
|---|---|---|
| **U1** | Canonical order money → cashflow | `commission` / `platform_fee` / `delivery_fee` adapter; statement ties |
| **U2** | Assessment → eligibility projection | Read-only API; no vault/identity write |
| **U3** | Benefit-scoped catalog / quote | Rank/filter `SupplierOffer` by eligibility + category |
| **U4** | Checkout hold → capture | Prefer `wallet_ledger_service` + marketplace accounting |
| **U5** | Delivery bid → fulfillment leg | Bid select stamps order; SLA clock unchanged (B11) |
| **U6** | Settlement sole payable reducer | QR/approve UX over durable settlement rows |
| **U7** | Network participant view | GMV vs premium separation preserved; REF- on CAC |
| **U8** | Marketplace event vocabulary → BI | `marketplace_event_service` outbox into BI snapshots |
| **U9** | External payer recovery (later) | Eligibility → marketplace claim → remittance |

**This PR lands U1** (cashflow fee canonicalization) and the cashflow durability follow-ups from `docs/erp_mga_integrity_pr_performance_assessment.md` that unblock marketplace money trust (remittance settle restore, books-tied list alignment, scorecard honesty, fiduciary test isolation).

### Verification Contract

- `pytest tests/test_cashflow_unified_report.py tests/test_remittance_bordereaux.py tests/test_books_tied_certificate.py tests/test_erp_integrity_scorecard.py tests/test_jobs_adapters.py tests/test_fiduciary_store.py::test_dual_full_purge_empty_books_preserve_absent -q`
- Remittance restart probe: settle → clear memory → `build_and_create` / second settle → `already_settled`
- Scorecard claimed score reflects gate-backed bands (U10/U11 partial until durable/wired)
- Later units: delivery + marketplace settlement suites under `USE_DATABASE=true` financial CI slice

### Definition of Done (full plan)

Every care order is reproducible from assessment eligibility + offer snapshot + wallet/journal + settlement; delivery and agent rails reconcile on the unified statement without silent balance edits; Money Gate covers marketplace settle/release when those ops move cash.

### Appendix — spine modules

| Concern | Module |
|---|---|
| Assessment facts | `services/assessment_center_service.py`, `services/evidence_facts.py` |
| Catalog / orders | `services/marketplace_service.py`, `services/supply_chain_ecosystem_service.py`, `database/models.py` (`Supplier*`) |
| Delivery | `services/delivery_bidding_service.py`, `web_portal/api_delivery_bidding.py` |
| Durable marketplace money | `database/marketplace_models.py`, `services/wallet_ledger_service.py`, `services/marketplace_accounting_service.py`, `services/supplier_settlement_service.py` |
| Agents / affiliation | `services/agent_ecosystem_service.py`, `services/referral_reward_service.py` |
| Cashflow books | `services/cashflow_unified_report.py`, `services/erp/money_gate.py`, `services/mga/remittance.py` |
| Target docs | `docs/health_marketplace_architecture.md`, `docs/uml/health_marketplace_target.puml` |
