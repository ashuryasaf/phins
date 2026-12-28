# AGENTS.md - PHINS Agent Playbook

Use this file as concise, repo-specific guidance for PHINS contributions.
Keep changes narrow, follow existing patterns, and let direct user instructions
override this document.

## 1) Quick Mental Model

PHINS is a Python platform built around:

- a large `BaseHTTPRequestHandler` app in `web_portal/server.py` (~74k lines)
- optional extension routing in `web_portal/api_extensions.py` (~5150 lines)
  and domain-specific API modules (`api_bi_analytics.py`,
  `api_delivery_bidding.py`, `api_agent_ecosystem.py`,
  `api_assessment_center.py`, `api_chat_application.py` (chat-style policy
  intake / "Phin"), `api_claims_chat.py` (public claims chat),
  `api_customer_identity.py` (ID + nationality master),
  `api_customer_vault.py` (medical portfolio and private model reader),
  `api_admin_ai_bi.py` (Admin AI Mic data desk),
  `api_admin_desk.py` (admin desk / mailboxes / diary),
  `api_referral_rewards.py` (referral CAC + professional-role requests),
  `api_wallet_withdrawal.py` (health-wallet withdrawal chat + retention desk),
  `api_finance.py`, `api_fiduciary.py`, and `api_mga.py` (cashflow, fiduciary
  health, remittance, trust, and premium tax), and
  `api_supplier_storyboards.py` (supplier-desk text storyboards))
- service-layer logic in `services/` (167 top-level modules plus the
  `automation/`, `customer_agent/`, `erp/`, `fiduciary/`, `jobs/`, `mga/`,
  `pension/`, `risk_reports/`, `underwriting_bot/`, and `vault/` packages)
- database access in `database/`
- security utilities in `security/`
- scheduled tasks in `scheduler/`
- operational scripts in `scripts/`
- both `tests/test_*.py` (327 files) and root-level `test_*.py` (11 files)
- one generalized job queue (`services/agent_job_queue.py`, table
 `document_processing_jobs`, rows keyed by `subject_type`/`subject_id` and
 `submitted_by`; retries, dead-letter, idempotency keys, handler registry —
 a worker only claims job types it has a handler for). Documents enqueue
 enrichment under `PHINS_DOC_ASYNC=true` via the `document_job_worker.py`
 binding; the agent routes (claims probability report, underwriting
 AI-assess, risk-report analyze/generate, Mislaka import, video submit)
 enqueue under `PHINS_AGENT_ASYNC=true` via `services/jobs/*_job.py`
 adapters and answer `202 {job_id, status, poll_url}`; clients poll
 `GET /api/jobs/{id}` (submitter or staff only, 404 otherwise) —
 dashboards do this through `static/agent-jobs.js` (`phinsAwaitJob`).
 With the flags off the same adapter functions run inline (golden parity).
- durable agent state (`services/hydrated_store.py`, A4): each agent's own
 working records — Claims Bot probability reports, Underwriting Bot
 assessments/metadata/reports, AI Risk Reports documents/analyses/reports —
 live in `agent_artifacts` (one generic table, lossless dataclass codec,
 sha256 checksum verified on load) and Video Agents jobs in `video_jobs`,
 behind a `HydratedStore` read-through cache (TTL-coalesced incremental
 hydration by `updated_date`, periodic full resync, durable write before
 cache write; a failed durable write is reported and retained, never
 silently dropped). Retention caps are DB-side prunes. In memory mode the
 same objects are plain per-instance dicts, so both flows behave as before.
 Because that state is durable, `entrypoint.sh worker` binds every agent
 adapter over the database-backed stores (`services.jobs.worker_context`).
 Facts carry evidence provenance (source snippet, char offsets, PDF page,
 audio/video timestamps) and cross-document contradictions are recorded as
 `contradiction` facts, never silently resolved
- an evaluation and calibration loop (`services/agent_eval.py`, A6): agent
 decisions are **replayed** read-only against recorded human outcomes
 (`ai_decision_log` overrides for the automation controller, `claims_fraud`
 assessment records for the Claims Bot) into per-segment
 precision/recall/confusion reports; `propose_thresholds` only
 **recommends** cut-offs (target precision, monotone, evidence floor — never
 into a score band nobody reviewed) and promotion is a separate audited
 admin step (`POST /api/admin/ai-agents/thresholds/promote` writes
 before/after to `ai_decision_log` and the audit trail, fail-closed).
 Golden sets in `tests/golden/<agent>/*.json` freeze the listed `expected`
 keys per agent and gate CI (`.github/workflows/agent_golden_sets.yml`,
 `scripts/run_agent_eval.py golden`); `--update` is a deliberate, reviewed
 change, never an automatic one
- rule/orchestration split for the automation controller (B2): the pure rules
 live in `services/automation/{quoting,underwriting_gate,fraud,claims_gate,
 billing_schedule,types}.py`; `ai_automation_controller.py` orchestrates
 (metrics, decision log, registry) and re-exports every historical name.
 Underwriting results carry `segment`, `confidence_band`, `threshold_margin`.
 `billing_schedule.invoice_due_date` is the single due-date path
- prompt provenance (B3): every registered `PromptTemplate` exposes
 `provenance()` (`prompt_id`, `prompt_version`, `prompt_version_number`,
 `prompt_sha256`) and the Assessment AI stamps it, plus `schema_id` and any
 `fallback_reason`, on the narrative, the audit record and the persisted
 artefact; `narrative-v2` is structured (`schemas/assessment_narrative.json`)
 and a schema-invalid or unavailable LLM reply falls back to the
 deterministic narrative rather than an unvalidated one
- a shared evidence pipeline for the Underwriting Bot and the Claims Bot (B1):
 `services/evidence_facts.py` is the read side of the fact store
 (`facts_for`, `bundle_for_entity`, SHA-keyed `FeatureCache`); a metadata item
 linked to a `document_id` consumes the pipeline's facts with provenance
 (bytes still win when supplied) and a recorded contradiction sends it to
 `SUSPICIOUS` / lowers the claim document score — never resolved by a bot.
 Audio goes through `transcription_providers` (`NO_STT_AVAILABLE` only when
 disabled, `STT_FAILED` on provider error). Both bots log every
 recommendation to `ai_decision_log` (`underwriting_bot_assessment`,
 `claims_bot_assessment`) with `rule_score` / `model_score` / `divergence`
 from `services/model_shadow.py` — the registry model (`uw_scorer`,
 `claims_scorer`) never changes a decision; p95 drift over
 `PHINS_AI_DRIFT_THRESHOLD` writes an `ai_model_drift` audit row once per
 episode. Human `apply_decision` counter-decisions are recorded as overrides,
 so `evaluate('underwriting_bot')` replays them. The bot lives in
 `services/underwriting_bot/{report,features,service}.py`;
 `services/underwriting_bot_service.py` is the re-exporting facade
- fact-store indexes and an OCR page cache (B4): `AssessmentCenterService`
 keeps `_by_document` / `_by_field` indexes (`facts_for_documents`,
 contradiction detection as bucket lookups); `DocumentProcessingService`
 caches OCR per `(sha256, page, langs, dpi)` and fans pages out over
 `PHINS_OCR_POOL_SIZE` threads — a failed page is never cached
- the Pension Data Agent as a package (B5): `services/pension/{schema,profile,
 parsers,report,cache,agent}.py`, with `services/pension_data_agent.py` the
 re-exporting facade (`MislakaSchemaMapping` still imports from there). Tag
 spellings are precompiled once (`CompiledFields`), `_find_text` reads a
 per-parse thread-local text index, and files at or above
 `PHINS_PENSION_STREAM_MIN_BYTES` (8 MiB) go through the `defusedxml`
 `iterparse` path that harvests and releases one provider block at a time —
 same output as the tree parser, malformed XML and entities still rejected.
 `ParseResultCache` keys the *parser output* (XML dict, ZIP profile) by
 `sha256 + PARSER_VERSION` in a process LRU plus `agent_artifacts`
 (`pension_data_agent` / `parse_result`) in DB mode; values are deep-copied
 both ways, a bad checksum or old version is skipped, and the durable tier
 pauses 60 s after a DB error. Bump `PARSER_VERSION` when parser output
 changes
- AI Risk Reports as a package (B9): `services/risk_reports/{models,parsers,
 analysis,charts,render,service}.py`; `services/ai_risk_reports_service.py`
 is the facade and forwards `AI_REPORTS_DATA_FILE` and the singleton slot in
 both directions, so patching the facade still steers the service.
 `parse_content()` is the pure dispatcher `parse_file()` wraps. PDF and
 image text comes from `DocumentProcessingService` (pypdf → regex → OCR with
 the B4 page cache) as `page_N_text` / `ocr_text` rows plus `parsed['text']`
 and `text_pages`; when present it decides the analysis language and feeds
 Hebrew field extraction. Charts are client-rendered JSON configs built
 eagerly (0.03–0.16 ms; no lazy render or chart cache by design)
- customer-facing agents as a package (B6): `services/customer_agent/
 {communication,service_desk,interaction_log,consent,escalation}.py`;
 `services/customer_communication_agent.py` and root `service_agent.py` are
 shims (agent ids `customer_communication` / `customer_service` unchanged).
 Both facades write every touch to one `InteractionLog` (`agent_artifacts`
 `customer_agent` / `interaction`, durable in DB mode) — `pending` before the
 provider call, `sent` / `failed` / `refused` after, recipients masked. A
 WhatsApp/SMS send passes `MessagingPolicy.authorize` first: relational copy
 (`message`, `offer`) needs consent on file (explicit `ConsentRegistry` entry,
 else customer-record flags), transactional copy (`welcome`, `bill`,
 `reminder`, service acks) is blocked only by an explicit opt-out, and the
 per-customer daily cap counts durable `sent` + `pending` rows. An OTP
 verified against the WhatsApp number is recorded as `otp_verified` consent.
 Escalations go through `EscalationDesk` (durable record → `AuditService`
 `customer_agent.escalated` → timeline row). Service-desk copy lives in the
 process-wide `TemplateEngine` registry (`register_template` /
 `render_registered`). Admin surfaces: `POST /api/admin/customers/{id}/consent`,
 `GET /api/admin/customers/{id}/interactions`; use `customer_record=` when
 calling `send_customer_outreach` so record flags are honoured
- marketing plans are content-addressed and ledger-anchored (B7):
 `compute_input_hash` (scope + BI signals + cohorts + `PLAN_VERSION`) seeds
 the `campaign_id`, sits inside the signed payload and keys an in-process
 LRU; `anchor_publication` appends `marketing_campaign_published` to the
 platform ledger **before** any publish side effect (409 on integrity
 mismatch, 503 on ledger failure), `verify_publication` re-checks `/latest`.
 BI cohorts (`derive_cohorts`) are opt-in per request (`cohorts=1`)
- delivery bidding (B11): a pure-Python geohash index over open requests
 (`find_open_requests_near`), supplier eligibility by haversine radius when
 coordinates exist, `reliability_for` blends self-reported on-time % with
 executed settlement outcomes (`SupplierSettlementService.get_settled_outcomes`,
 ≥ 3 settled orders), and `expire_bidding_windows` closes elapsed windows
 exactly once (`BIDDING_CLOSED` / `CANCELLED`) with one
 `delivery.bidding_window_closed` outbox event — driven by the
 `delivery_bidding_sla_tick` self-rescheduling queue row (`ensure_sla_clock`)
 and lazily on read/bid. `/api/delivery/*` is wired through
 `web_portal/api_delivery_bidding.py` with customer/supplier/admin scoping.
 An approved delivery supplier's board is `GET /api/delivery/my-jobs`
 (`jobs_for_supplier`) on the Delivery jobs tab of `/supplier-portal.html`
 (`?tab=delivery-jobs`). Creating a request emails eligible couriers
 (`delivery.bidding_opened`) with that board link; the send is fail-open
 and does not block create. Open jobs and courier alerts show city and
 area only. Nearby reads return geohash and distance, not a street. The
 street is on the card only for the assigned courier. Fulfilment status
 updates run under `_window_lock`. Tests in
 `tests/test_delivery_bidding_b11.py`
- the pricing kernel (`services/pricing_kernel.py`) is the single writer for
 premium decomposition: `price_policy()` returns a `PremiumComponents` block
 (annual, monthly, mortality PV, disability PV, savings, expense, profit,
 deterministic integrity hash) that the portfolio simulator, inline quote /
 billing pricer, financial reporting service, risk reference, reserve
 calculator, BI feed and the reconciler all call into. Product rules
 (`life_only`, `life+ADL`, `life_only_after_65` — disability cut-off, savings
 rate, life share) live in the kernel registry; age curves
 (`phins_internal_v2` tables-driven, `risk_reference_v1` the locked published
 block) and the claim model (`MUTUALLY_EXCLUSIVE` default, `INDEPENDENT`) are
 parameters. Sandbox, simulator, IFRS 17 waterfall and the actuary dashboard
 all reprice through it — never through a parallel path
- cash-flow integrity (`services/financial_unification_service.py`
 `resolve_premium_split`, read side `services/premium_flow_reconciliation.py`):
 kernel risk is filled first and is never credited as savings. Only a savings
 pin, `savings_addon` (light/balanced/growth), or `savings_rate` is savings;
 no election means the whole collected premium is risk. Savings destinations
 stay 30% health wallet / 65% investments / 5% algo. Paid claims stay on the
 claims book; `POST /api/admin/cashflow/post-claim-transfers` moves an
 unposted amount from the reserve to the health wallet and does not rewrite
 the claim or a broken NFT seal. `GET /api/admin/cashflow/monitoring`
 (admin, accountant, actuary, claims) is the roster on
 `/cashflow-integrity.html`: standing watch is Asaf Assurance
 (`CUST-ASAF-001`), Efrat PHINS (`CUST-EFRAT-001`), Asi PHINS
 (`CUST-ASI-001`), and Shosh PHINS (`CUST-SHOSH-001`), plus anyone else
 learned from policies, bills, claims, wallets, or NFT seals. Platform ids
 (`PHINS-CORPORATE`, `SYSTEM`) are not customers. A customer reads only their
 own picture at `GET /api/customer/premium-picture`. The page is a live
 dashboard (`data-phins-letterhead="off"`); the return bar stays. A policy
 is issued with the whole kernel stack pinned (risk, underwriting fee,
 expense loading, profit, savings), which adds up to the annual premium to
 the cent. With the database on, those pins are the checksummed
 `policies.kernel_pin` column (`POLICY_KERNEL_PIN_FIELDS` in
 `database/models.py`); add a new pin to that tuple or it is dropped on
 save. A pin whose checksum fails is not applied and is not overwritten.
 `GET /api/finance/reconcile` reports premium cash by stream
 (`premium_streams`), counts savings as landed per customer, and lists
 premium on a policy with no pin under `warnings`. It fails
 `accounting_book_split_vs_kernel_pins` when the accounting book's risk and
 savings split differs from the pins now on the policies; the pin restore
 and `POST /api/finance/repair` re-book that split with a reversal and a
 new posting (`resplit_accounting_book_premiums`), on the book only.
 `GET /api/admin/cashflow/kernel-pins` (admin, accountant, actuary) previews
 and `POST /api/admin/cashflow/restore-kernel-pins` restores a missing pin.
 The restore reprices the stored application and pins only when exactly one
 decomposition reproduces the billed premium to the cent; a discount, no
 match, or two matches is refused and listed. It writes the before/after
 journal first, does not change a premium, a bill, or a ledger row, and
 leaves crediting unlanded savings to the claim-transfer repair. The
 customer dashboard card "Where my premium goes" reads `cash_flow` on the
 premium picture and writes nothing
- ADL 3 premium release cost (`services/adl3_release_cost.py`,
  `GET /api/actuarial/adl3-release-cost` for admin and actuary, the ADL 3
  Release Cost section of `/actuary-dashboard.html`, `adl3-release-cost.js`):
  a read-only assumption test. Release cost is the remaining years on the
  `adl3_disabled_life_expectancy` table at the attained age (`male_years` or
  `female_years`; `average_years` when the sex is not recorded or the records
  disagree) times the policy's annual premium, rounded half-up to the cent.
  `premium_payment_years` (1–110, blank is the whole expectancy) releases
  only the years a premium is still due, counted from the policy start. The
  book covers policies in force (`active`, `in_force`, `issued`, `approved`),
  leaves out suspended accounts, and withholds a policy with no premium, no
  age, or no table row. Age is the customer's date of birth, else the issue
  or application age plus full years in force, else the recorded age. The
  projection uses the active q(x) and i(x) at each attained age with no ADL
  or demographic multiplier; a missing rate ends that policy's projection.
  Adjusted risk adds the expected release cost to the pinned
  `disability_premium_annual` / `risk_premium_annual`, and the release cost to
  a pinned `disability_sum_used`; a missing pin or a broken seal is not
  estimated. A customer reads only their own policies at
  `GET /api/customer/adl3-release-cost` (release cost only), shown on the
  dashboard card "Premium release cover (actuarial test)". Nothing is
  written: `post_disability_premium_factor` and every premium, bill, pin,
  and ledger row stay as they are. Each row and the result carry a SHA-256
  seal; the table fingerprint is the registry's
- unified cash flow statement (`services/cashflow_unified_report.py`,
 `GET /api/admin/cashflow/unified-report`, same four roles, shown on
 `/cashflow-integrity.html` by `cashflow-unified-report.js`): one read of
 premiums, claims, customer money, the marketplace, suppliers, agents, and
 the referral book. It writes nothing. Collected premium is split by the
 kernel pins on the policy (risk first, then the underwriting fee, expense
 loading, profit, and the elected savings add-on 30 / 65 / 5). A claim is
 counted once at the amount the claims book paid; a second line for the same
 claim on the ledger, wallet, or balance sheet is listed under
 `claims.repeated_by_book` and fails `claims_counted_once`, and is not added
 (`claim_cash_books` in `premium_flow_reconciliation.py`). Underwriting
 surplus is risk premium less those claims. The management fee is an accrual
 on investments and algo (`management_fee_pct`, default 1%, 0–10) and is not
 charged. A marketplace bid is the customer price: commission plus supplier
 payout. Agent commission omits `REF-` rows, which stay on the referral
 book. `integrity.checks` names every identity that does not tie. Premium
 on a policy with no kernel pin is held on the risk book, as the writer books
 it, and is not company income; `kernel_pins_present` still fails for it
- balance sheet and statement tie (`premium_cash_position` in
 `financial_unification_service.py`): every premium dollar sits on one
 balance line — claims reserve (kernel risk, premium with no pin included,
 less claims paid), operating reserve (underwriting fee, PHINS share of the
 expense loading, profit), and three held lines (customer savings, carrier
 share, reinsurance ceding reserve). Own funds plus held equals premium cash
 less claim cash. `GET /api/admin/balance-sheet` serves the operating
 reserve restated (stored counter, less the premium rows it took in whole,
 plus the company's part), `held_for_others`, `total_balance` as own funds,
 and `net_income` after the held amounts; `premium_position` carries the
 lines and `stored_operating_reserve` the counter as stored. The GET does
 not write the stored sheet, and `revenue_breakdown.premium_income` stays
 the ledger cash. The statement compares itself with those lines under
 `balance_sheet` and fails `balance_sheet_ties` on a difference (cash totals
 to the cent, split lines one cent per paid month). Both leave out the same
 suspended accounts (`is_suspended_account`). The tie-out sheet
 (`/api/admin/balance-sheet/reconcile`) keeps `net_position` as net cash
 and adds `own_funds` and `held_for_others` beside it.
 The same GET carries `accumulated_aum`: credits still in the live health
 wallet, other than claim postings, split by the written mix on the original
 application (`health_wallet.written_distribution` or
 `phins_allocation.distribution` on that application). The current
 `CUSTOMER_ALLOCATIONS` row is not a source, because a later application
 replaces it. Create copies a submitted triple onto that
 health-wallet field and does not replace `phins_allocation`, so approval
 still reads the protection and savings shares on `CUSTOMER_ALLOCATIONS`.
 Each percent must be in 0–100 and the three must sum to 100. A missing mix,
 an invalid mix, and a stored 30/65/5, 15/60/25, or 75/25 template stay
 unallocated and are named on the row.
 Retired allocation rows are not added. The block is not added to reserves,
 income, or Claims Paid, and the GET does not write a ledger row.
- health wallet withdrawal (`services/wallet_withdrawal_service.py`,
 `web_portal/api_wallet_withdrawal.py`, `/wallet-withdraw-chat.html`): the
 Withdraw tile on the customer dashboard opens a chat that starts from the
 customer record and asks for the amount, the reason, the bank account, an
 identity document, a portrait cut from it (`services/id_photo_crop.py`,
 Pillow only; the customer can move the frame), a bank document, and a drawn
 signature. Filing holds the amount on the wallet (`withdrawal_hold`),
 anchors the signature through `_legal_doc_sign` (`wallet_withdrawal`,
 `LGL-<id>`), and mints the wallet NFT `wallet_withdrawal_request` with the
 document SHA-256; a failed step returns the hold. The document is the
 letterhead render of that sealed record and is withheld when the seal or a
 picture checksum does not match. The bank account number is vaulted and
 shown as its last four; the national ID is the master's reference only. The
 hold waits `PHINS_WITHDRAWAL_RETENTION_DAYS` (default 3, 0–14). The
 customer-relations bar on `/customer-management.html`
 (`withdrawal-retention-bar.js`, `/api/admin/wallet-withdrawals`) lists each
 flagged customer with the retention methods (call, message, keep / withdraw
 less / move to savings / use for premiums offers, one extension of up to
 four days, escalation, note) on a checksummed trail. Only the customer
 reverses, by cancelling or accepting an offer. Staff do not move the money:
 admin or accountant release after the window or decline, and a decline
 returns the hold to the same wallet. Requests persist with the wallet
 snapshot (`WALLET_WITHDRAWALS`)
- chat intake (Phin) is a parallel surface to the classic forms.
  Any committed answer on `/apply-chat.html` and `/file-a-claim.html` can be
  edited until filing. Edits are an append-only checksum chain
  (`services/chat_answer_revisions.py`); card numbers and full national IDs
  are not stored. `POST .../edit` needs the resume code (a staff session
  cannot rewrite the answer).   `GET .../process-review` is the staff-only
  review (admin, underwriter, claims) of identity, health, billing last4,
  edit times, and prior files matched by email, name, or identity hash.
  `view` (`quick`, `full`, `both`), `sections`, `ask`, and `narrate=1`
  change only that response. Opening the page does not write the application,
  the seal, the ledger, the customer master, or the identity vault. A broken
  answer checksum is withheld and is not repaired. The AI note uses the
  assessment narrative prompt (provenance, schema check, deterministic
  fallback) and is dropped when it introduces a figure that is not on the
  seal. It does not decide underwriting, claims, billing, or rewards.
  Filing seals the chain on the ledger
  (`chat.process_sealed` / `claims_chat.process_sealed`; the seal sits on
  the ledger row) and refuses a broken chain. After the session is gone the
  same review is rebuilt from that seal, including the database row when the
  in-memory ledger does not have it. `/chat-process-review.html` searches
  and pages through live and archived chats. Full → Chat evidence shows
  redacted turns, current answers, file metadata, journey and the advisory
  assessment recorded at filing. New seals cover that evidence; older seals
  are not rewritten. A separately verified same-chat event can supplement
  the history, but missing words and file contents are never reconstructed.
  The adjuster’s Probability Report assesses the claim as it stands now;
  it does not replace the assessment at filing.
  `services/chat_application_service.py` (+ `chat_application_i18n.py`) runs
 the conversational state machine, `web_portal/api_chat_application.py`
 handles OTP + invitation attribution + ledger writes and finalises through
 a loopback `POST /api/policies/create`, and `services/claims_chat_service.py`
 + `web_portal/api_claims_chat.py` do the same for claim filing via a
 loopback into `POST /api/claims/create`. Both routes share the OTP service,
 enforce staff / owning-customer / resume-code authorization, and leave the
 policy, underwriting, billing, wallet and pipeline code paths unchanged. A
 public `/file-a-claim` page never asks the visitor to sign in. ADL-decline
 or ineligible-quote chats still open a durable
 `UNDERWRITING_APPLICATIONS` row (`source=chat_adl_referral`) so no lead is
 lost
- customer identity master (`services/customer_identity_service.py`,
 `web_portal/api_customer_identity.py`): the one writer for a customer's
 national ID + nationality. Public endpoints only expose
 `/api/identity/countries` and `/api/identity/rules`; customer and admin
 writes go through `set_identity` / `reconcile_pipeline_identity`, and
 `/api/admin/customers/identity/report` reports rollout counters. Responses
 never carry a plaintext ID (see the §10 identity contract)
- referral acquisition rewards (`services/referral_reward_service.py`,
 `web_portal/api_referral_rewards.py`, `database/repositories/referral_reward_repository.py`):
 a customer-acquisition fee shared across up to 3 invitation layers
 when a referred customer pays a premium. The default total is $650. Layer 1
 receives that whole fee when nobody stands above them. Layer 2 takes $100
 from the fee when that layer exists, and layer 3 takes $50; the rest stays
 with the direct affiliate. An admin or an actuary sets the total, those
 layer amounts, and whether the fee is fixed or a percent of the annual
 premium sold (`POST /api/admin/referral-rewards/plan`). One affiliated
 customer is one settlement (`CACSET-{referee}`): a single
 `customer_acquisition` expense for the allocated layers, booked at
 allocation and blocked from the referrer for `hold_months` (default 3,
 range 0–60). An admin or an actuary sets the hold
 (`POST /api/admin/referral-rewards/hold`). The reward is released only if
 that customer is still paying when the hold ends. If the paid balance
 lapses before acceptance, the expense is reversed and the settlement is
 not recreated. Acceptance then posts premium credit, the health wallet,
 savings, or cash when that layer allows cash, and does not book the
 expense again. Each affiliate's book shows layer counts, blocked versus
 ready, and the destination, with links to billing, the health wallet, and
 investments. Customer `REF-` codes use this
 rail; agent `AGI-` codes stay on the commission rail and are not paid
 twice. A customer can request an agent or supplier role
 (`PRO-{customer}-{role}`). The inquiry email
 (`professional_inquiry_chat`) and the identity code (`otp_email`) both go
 through `NotificationService.send` (`deliver_notification`), the same
 sender apply and claims chats use for `otp_email`, including that path's
 retry onto the next configured provider when the first send fails. Both
 are recorded in the disclosed Phin chat. The email link is
 `https://<origin>/professional-inquiry-chat.html?r=<id>&t=<token>` with
 no slash between `.html` and `?`. The origin is `BASE_URL`, then
 `WEBHOOK_BASE_URL` (`TEST_BASE_URL` under test). With neither set, the
 link is `https://www.phins.ai`. A request host is used only when it is
 exactly `phins.ai` or `www.phins.ai`; any other `Host` is ignored. The
 token is not logged. A customer record
 with no email uses the authenticated login for both the inquiry mail and
 the identity code when that login is an email address. That same address
 is shown on the classic form and in the Phin chat. The customer does not
 type it, a form or OTP body cannot replace it, and the customer master is
 not rewritten. The email opens one disclosed Phin chat
 (`/professional-inquiry-chat.html`, same request as the classic form):
 confirm details, identity through `set_identity` on the same customer
 store the other Phin chats use, including the database-backed store (a new
 ID needs the email code first; nationality and last four only on the
 request), optional company,
 optional document/voice/video sealed by SHA-256, then review. The page
 exchanges the email token for a short HttpOnly cookie named per request
 and drops it from the URL. The email also carries `r`, the request id,
 which is not the secret. A new link writes that id over the previous one
 before the exchange returns, and the chat/form cross-link uses only `r`.
 A tab names its own request, so a second open
 inquiry does not take the first. The access log redacts `t` on both inquiry
 pages. A new identity code is fresh only for the browser session that
 verified it. A filed link returns status only, and the 14-day expiry
 applies in every status. Filing stages one pending supplier for that
 customer, so Supplier Management lists the same `PRO-{customer}-{role}`
 request. An agent application is that same supplier plus a pending row on
 the agents dashboard whose code is the request id. Approving either desk
 continues that request. Declining that application withdraws the staged
 row so the same person can file again. A supplier that was already
 rejected or suspended is not reopened. Filing stays an open inquiry
 until that desk row exists.
 Declining a company clears that name before approval. Approval opens that profile and a role-switch
 token without rewriting `USERS.role`. An agent is a role on that one supplier. `/supplier-login.html` is the one
 supplier sign-in and opens `/supplier-portal.html`. That dashboard has two
 sections: affiliation-to-sales (referral `CACSET-{referee}` and, separately,
 agent commission) and the supplier desk (products, services, delivery,
 approval, billing, balance, and invoices). An approved delivery supplier
 also has the Delivery jobs tab (`?tab=delivery-jobs`). Both read the
 existing books.
 Opening the desk does not refresh, reverse, promote, or persist them. A
 customer or agent session opens that shell only when the account owns the
 supplier or an approved agent grant. A rejected, suspended, terminated, or
 closed supplier stays closed, and `portal_active` is not turned back on.
 National ID stays off the desk. Commission totals on the desk omit `REF-`
 rows. The balance is the supply-chain P&L for the same orders the invoice
 list shows, so an older completed payout is included. An unbooked referral
 row shows its estimate and is not counted as paid or settled. Offers,
 orders, settlements, and the profile still load for a supplier session
 when that read fails; edits stay closed unless writes are open. An approved agent invitation cap is
 100 (customer cap stays 10). `affiliated_cac_plan()` is the planning view
 (allocated, blocked, releasable, settled, reversed, projected release,
 layer schedule, and one row per reward). Those planning totals stay
 on the global settlement and reward loops. The referral tab reads the
 stored book and, for customers that person referred, shows the settlement
 figures beside that viewer's own layer share. Both reconcile to
 `CACSET-{referee}`. Opening the tab does not refresh or persist the book.
 The agent network shows acquisition only for customers that agent referred,
 and only that agent's layer. A customer they did not refer shows no
 acquisition dollars. Commission stays in accrued commission and is not
 added to acquisition.
 A referral invitation is one sealed record in that same book
 (`referral_invitations` when the database is on). The admin desk, the
 customer referral tab, and the agent portal read that record's code,
 status, and checksum. Opening a view does not refresh or persist it. The
 invitation cap counts those sealed codes for that creator, including a
 row reloaded from the database or the checksummed file. The same code
 counts once. A checksum mismatch still occupies its slot. A checksum
 mismatch is not served and is not paid. State is a checksummed
 JSON book (`PHINS_REFERRAL_REWARDS_PATH`) or the referral tables
 (including `referral_settlements`) when the database is on. A checksum
 mismatch is not paid. Customer and admin invitation links
 open `/join.html?code=` (an older `/register.html?code=` link still
 accepts the code). A customer, including one who has opened the agent or
 supplier desk, sends that same page (`affiliated_join_link`). The code is
 the only query value, so the sender stays layer 1 and the layers already
 above them stay on `chain_of`. When `BASE_URL` is set the link is that
 origin; otherwise the desk completes a relative path with the host the
 sender is using, so a customer on the public site copies
 `https://www.phins.ai/join.html?code=` the same way an admin does. The
 invitee chooses customer, agent, or supplier on the page. The page carries that code into `apply-chat.html`,
 into `claims-chat.html?start=1` (and `register.html?next=claims`), and
 into `register.html?next=` for the health wallet, investments, credit,
 and the agent or supplier request. `next` is an allowlisted token. A
 claim filing does not book a second acquisition expense. Media assigns
 one video per path (the claims film key is `claims_chat`, separate from the solutions claims walkthrough), one image thumbnail (`join_intro_{key}_poster_id`),
 and one page background (`join_background_id`) on the Customer relations
 tab; an empty slot stays blank. The generator reuses the solution
 blueprint seal with campaign ids `JOIN-{key}`. Engine order is a full
 permutation of `JOIN_INTRO_ENGINES` (`replicate-veo`, `replicate-seedance`,
 `kling`, `gemini-veo`) stored with `join_intro_engine_priority_checksum`.
 A missing record uses the catalog order and is not written. A bad
 checksum blocks that send. The send does not write the public slot or
 the stored priority
- durable document archive (`services/customer_document_vault_service.py`):
 every application-chat, claim-chat and uploaded policy file is sealed by
 SHA-256 and filed into a per-entity lane. `services/document_durability_agent.py`
 is the admin-only durability test — it fingerprints the archive, writes
 one fixed probe through the normal upload path into the reserved
 `durability_probe` lane (excluded from the customer vault), reads it back,
 deletes it, and re-fingerprints to prove nothing else moved. Any failure
 is reported; the agent never repairs a customer file
- document chrome (`services/phins_document.py`, `web_portal/static/phins-document.css`,
 `phins-document.js`, `phins-doc-return.js`): every present and future report
 uses `render_phins_document` (server) or `PhinsDocument.printReport` /
 `PhinsDocument.render` (browser), or includes `<script src="/phins-doc-return.js"></script>`.
 The letterhead is the navy/gold gradient, shield logo, Inter + Space Grotesk.
 The Go back / Close bar is chrome only (hidden in print and when framed);
 role homes live in `PIPELINE_DOCUMENT_HOMES` and must stay aligned with
 `PHINS_DOCUMENT_HOMES`. Same-origin PDF/Markdown opens in a new tab go
 through `/document-viewer.html` (`phins-doc-open.js`). Every PHINS
 wordmark (headers, login, letterheads) is set as `PHINS©` over an
 "All rights reserved" line tracked to the wordmark width by
 `phins-brand-mark.js` (loaded by `ui-clarity.js`, inlined into generated
 documents; `data-phins-mark="off"` opts a subtree out). Do not change
 figures, checksums, or stored records when adding chrome

Runtime defaults are important:

- `web_portal/server.py` defaults to `USE_DATABASE=true`
- pytest config in root `conftest.py` sets `USE_DATABASE=false`,
  `USE_SQLITE=true`, `PHINS_TEST_MODE=true`, and starts an embedded server on
  `127.0.0.1`; the port prefers `8000` but honors a `TEST_PORT` override and
  falls back to a free kernel-assigned port (read `TEST_BASE_URL`/`TEST_PORT`
  instead of hardcoding `http://localhost:8000`)
- a separate `tests/conftest.py` only adds `sys.path` and sets
  `PHINS_TEST_MODE`; the embedded server and env defaults live in the
  **root** `conftest.py`
- many features still have in-memory/demo behavior, so preserve compatibility
  with both database-backed and in-memory flows unless the task explicitly says
  otherwise

Preferred file-by-task:

| Task | Start here |
|---|---|
| API route/response change | `web_portal/server.py`, then `web_portal/api_extensions.py` |
| BI/analytics API | `web_portal/api_bi_analytics.py`, `services/bi_analytics_service.py` |
| Admin AI Mic data desk | `services/admin_ai_bi_service.py`, `web_portal/api_admin_ai_bi.py`, `/admin-ai-report.html` |
| Delivery/bidding API | `web_portal/api_delivery_bidding.py`, `services/delivery_bidding_service.py`; courier board `GET /api/delivery/my-jobs` on `/supplier-portal.html`; tests in `tests/test_delivery_bidding_b11.py` |
| Customer messaging / consent / escalation | `services/customer_agent/`, `web_portal/server.py` (`/api/admin/customers/{id}/contact`, `.../consent`, `.../interactions`) |
| Agent ecosystem API | `web_portal/api_agent_ecosystem.py`, `services/agent_ecosystem_service.py` |
| Assessment center API | `web_portal/api_assessment_center.py`, `services/assessment_center_service.py` |
| Chat intake (Phin, policy or claim) | `services/chat_application_service.py` or `services/claims_chat_service.py`, then `web_portal/api_chat_application.py` / `api_claims_chat.py` |
| Customer identity (ID + nationality) | `services/customer_identity_service.py` (one writer), `web_portal/api_customer_identity.py` |
| Admin desk (mailboxes, diary, letters, tables, pipeline shares) | `services/admin_desk_service.py`, `services/admin_desk_network.py` (pipeline map, share-to-desk, meeting next move), `services/admin_desk_mail.py`, `web_portal/api_admin_desk.py`, `/admin-desk.html` |
| Referral CAC / professional roles | `services/referral_reward_service.py`, `web_portal/api_referral_rewards.py`, `database/repositories/referral_reward_repository.py` |
| Supplier commission rate | `services/supply_chain_ecosystem_service.py` (`commission_rate_percent`, `commission_rate_for_storage`, `supplier_commission_terms`). The stored `commission_rate` has two units: a fraction below 1 (public registration form, column default) and percent points of 1 or more (supply-chain book, invitation override). Read it only through `commission_rate_percent`; pages print `commission_rate_pct` from the API and do not rescale. A lock under 1% is stored as its fraction. An invitation override must be above 0 and at most `maximum_fee_pct`. The portal binds `SupplierManagementService.commission_percent_for` to `supplier_commission_terms`, so both order paths charge the rate the pages show. Stored rows are not rewritten; tests in `tests/test_marketplace_fee_delivery_integrity.py` |
| Unified cash flow statement | `services/cashflow_unified_report.py`, `services/premium_flow_reconciliation.py` (`claim_cash_books`), `web_portal/static/cashflow-unified-report.js`; tests in `tests/test_cashflow_unified_report.py` |
| Health wallet withdrawal / retention bar | `services/wallet_withdrawal_service.py`, `services/id_photo_crop.py`, `web_portal/api_wallet_withdrawal.py`, `web_portal/static/wallet-withdraw-chat.{html,js}`, `web_portal/static/withdrawal-retention-bar.js`; tests in `tests/test_wallet_withdrawal.py` |
| Money Gate / books integrity (U4) | `services/erp/money_gate.py`, `services/jobs/books_integrity_job.py`; wired on withdrawal release, agent commission settle, `POST /api/claims/pay`; env `PHINS_MONEY_GATE`; goldens in `tests/golden/money_gate/`; tests in `tests/test_money_gate.py` |
| Durable accounting journal (U5) | `services/erp/accounting_journal.py`, `database/accounting_models.py`, `database/repositories/accounting_journal_repository.py`; `AccountingEngine._create_ledger_entry` posts through the journal; boot hydrates journal then ledger reconstruct; env `PHINS_ACCOUNTING_JOURNAL_MODE` (`off`/`dual`/`db`); tests in `tests/test_accounting_journal.py` |
| Books-tied daily certificate (U6) | `services/erp/books_tied.py`, `services/jobs/books_tied_job.py`; ledger event `finance.books_tied` (`BOOKS-TIED-{utc_day}`); Money Gate freshness on high-value ops; `GET`/`POST /api/admin/cashflow/books-tied`; badge on `/cashflow-integrity.html` (`books-tied-badge.js`); env `PHINS_BOOKS_TIED_REQUIRE`, `PHINS_BOOKS_TIED_MAX_AGE_HOURS`; tests in `tests/test_books_tied_certificate.py` |
| Agent commission clawback (U7) | `services/agent_ecosystem_service.py` (`apply_clawback`, `clawback_for_policies`, `clawback_coverage`); `services/jobs/commission_clawback_job.py`; Money Gate op `agent_commission.clawback`; `POST /api/admin/agents/commissions/clawback`; integrity AE6 coverage on `GET /api/admin/agents/integrity`; env `PHINS_COMMISSION_CLAWBACK_TICK_SECONDS`; tests in `tests/test_commission_clawback.py` |
| CoA + period close (U8) | `services/erp/coa.py`, `services/erp/period_close.py`, `services/jobs/period_close_job.py`; natural accounts under Risk/Savings/Reinsurance/Operating; open→soft→hard; hard-closed months refuse GL posts (AE4); `GET`/`POST /api/admin/cashflow/period-close`; badge on `/cashflow-integrity.html` (`period-close-badge.js`); tests in `tests/test_coa.py`, `tests/test_period_close.py` |
| Remittance + bordereaux (U9) | `services/mga/bordereaux.py`, `services/mga/remittance.py`, `services/jobs/bordereaux_job.py`; sealed binder/period bordereaux from kernel pins + ledger cash (AE5); remittance payable → settle via Money Gate `remittance.settle`; binder default `PHINS-DEFAULT`; a run is not opened on a bordereau the build did not store (409 `bordereau_not_stored`); never reads `_EXPENSE_WEIGHTS` as cash; `GET`/`POST /api/admin/cashflow/remittance`; badge on `/cashflow-integrity.html` (`remittance-badge.js`); tests in `tests/test_remittance_bordereaux.py` |
| Trust + RI cession (U10) | `services/mga/trust.py`, `services/mga/cession.py`, `services/jobs/trust_recon_job.py`; trust hold on remittance create / release on settle; Trust Recon flags deficit and never invents cash; treaty cession cash book + `analytical_divergence_report` vs `_EXPENSE_WEIGHTS` (KTD5); `GET /api/admin/cashflow/trust`; badge `trust-badge.js`; tests in `tests/test_trust_cession.py` |
| Premium tax (U11) | `services/mga/premium_tax.py`; jurisdiction rates; additive accrual on bordereau premium cash; never rewrites billed premium; remittance schedule; `GET /api/admin/cashflow/premium-tax`; tests in `tests/test_premium_tax.py` |
| MGA book storage (U9–U11 records) | `services/mga/book_store.py` (`SealedBook`), `AgentArtifactRepository.{iter_checked,put_checked,delete_checked}`; payable runs, bordereaux, trust movements, the bank import, treaties, cession entries and premium-tax accruals are one checksummed `agent_artifacts` row each (`agent_id` `mga_books`) when the database is on, and a plain dict otherwise. The table is read on every access, so there is no process copy to go stale. A write that cannot be stored raises and the operation stops. A row whose checksum fails is named in `BookIntegrityError`, is not returned, overwritten or deleted, and closes every listing of that book (409 `mga_book_seal_broken`; 503 `mga_book_unavailable` when the table cannot be reached). A record must be whole-record assigned (`book[key] = record`) and survive a JSON round trip unchanged; editing a fetched record in place stores nothing. `clear()` removes stored rows only under `PHINS_TEST_MODE`. Every change runs under `book_store.BOOK_LOCK` (the five modules' `_LOCK`): `with _LOCK:` for a section that writes, `with _LOCK.reading:` for one that only reads. With the database on, a writing section holds the lease row `mga:#lock` (kind `book_lock`), taken by compare-and-swap and shared by every instance, and each book write tests and renews it in the transaction that makes the write (`guard=` on `put_checked` / `delete_checked`). An operation that writes more than one record runs in `book_unit(label)` (the lock, then one transaction), so its records and its ledger seal are stored together. A holder that lost the lease has every later write in that section refused; a caller that cannot get it in time gets 503 `mga_book_busy` and nothing is written. Call `_LOCK.confirm()` before a step under the lock that is not a book write (the ledger mirror). A new `except Exception` around a book call must let `BOOK_ERRORS` through first. U10 stays `partial` on the scorecard until the first-class trust tables land; tests in `tests/test_mga_books_durable.py` |
| Algo order trail (read-only) | `services/unified_balance_service.py` (`algo_order_trail`, `algo_order_stamp`), `web_portal/api_finance.py`, `web_portal/static/algo-order-trail.js`; tests in `tests/test_savings_writer_alignment.py` |
| Savings accounts and algo orders that survive a restart | `services/investment_portfolio_service.py` (`seal_book_record`, `restore_book_records`, `writes_book`, `export_account_records`), `services/algo_trading_service.py` (`export_order_records`, `restore_order_records`), `web_portal/server.py` (`_export_trading_records`, `_apply_loaded_trading_records`, `_store_trading_records`); tests in `tests/test_savings_writer_alignment.py` |
| Algo balance row for an order (recorder) | `services/unified_balance_service.py` (`record_algo_trade`, `record_listed_algo_order`, `algo_trade_rows`), `POST /api/balance/record-algo-trade` in `web_portal/server.py`; tests in `tests/test_savings_writer_alignment.py` |
| Money APIs + UoW (U12) | `web_portal/api_finance.py`, `api_fiduciary.py`, `api_mga.py`; `services/erp/unit_of_work.py`, `database/ambient.py`; thin strangler dispatch from `server.py`. `with money_uow(label=...):` is one database transaction: with the database on, every `DatabaseManager()` / `get_db_session()` on that thread gets the unit's session (their commits become savepoints), so the rows the block writes are all stored or none is; with it off the block runs as before and yields `None`. Inside a unit `append_event` raises `LedgerPersistError` when the platform-ledger row cannot be written. The event is kept with the unit and joins `transaction_ledger` when the unit commits, so code on another thread never reads an event that may still be rolled back; read a unit's own event from the value `append_event` returned. `DatabaseDict` rows listed inside a unit (`keys()`, `values()`, `items()`, iteration) are read in the unit's transaction and kept with the unit; the shared cache is dropped again when the unit ends, and write listeners hear of a unit's write when it commits and not at all when it does not. Unit-only state goes in `unit.scratch`. A unit holds the ledger chain lock (`CHAIN_LOCK`) from start to end, so no other thread appends between its events and its commit. An exception, a repository write that failed and returned `None`, a base-repository read that failed and answered "not there", a failed inner unit, or a connection reset stops the commit (`UnitOfWorkError`, 503 `money_unit_failed`). Inside a unit `get()`, `in` and `len()` on a `DatabaseDict` raise when the read fails; they answer from the shared cache only outside a unit. A batch read that raises (`get_many_by_id`) does not stop the commit, because its caller reads again. A bulk refresh that was reading while a write was stored, or a unit ended, answers its own read and is not put in the shared cache (`_cache_epoch`, checked and stored under `_cache_guard`). It still moves `content_version()`, so a BI digest is read again. Register in-memory state with `unit.restore_on_rollback(mapping, key)` or `unit.on_rollback(hook)`; `unit.after_commit(hook)` runs once the rows are stored. Lock order: every other process lock first, the unit innermost. `BookLock` raises when it is entered inside a unit by a thread that does not already hold it; use `book_store.book_unit(label)` for the MGA books. Open the unit after the Money Gate, so a break-glass event is kept when the operation is not. In a unit today: remittance build, create, refresh and settle (bordereau, run, trust movement, cession entry and the ledger seal together), the period-close seal with the period state, and the books-tied certificate (`ledger_not_durable` when its row is not stored). The four payout operations are each one unit: a claim payment (`/api/claims/pay`, `/api/claim/{id}/pay`, `claim_payout`), a bill paid from the health wallet (`/api/billing/pay`, `billing.pay`), a withdrawal release (`wallet_withdrawal.release`) and a commission settle (`agent_commission.settle`). Inside a unit the five fiduciary books (`HEALTH_WALLETS`, `WALLET_WITHDRAWALS`, `NFT_LEDGER`, `INVESTMENT_ACCOUNTS`, `PHINS_BALANCE_SHEET`) are table-first (`services/fiduciary/unit_books.py`): the thread works on its own copy of each record it reads by key, the changed records are written to their sealed rows in the unit's transaction (compare-and-swap on the row checksum), and the process books take the change only after the commit. A record another process stored since this one last did is read from its sealed row (`_row_stored_elsewhere`), so a claim that process paid is marked paid and not posted again, and a withdrawal it released is refused as `not_held`; the process's own record changes only when the unit writes to it. A closed Money Gate does not stop that claim from being marked paid (`_claim_posted_on_stored_books`), and a refusal found inside a unit is answered after the unit is closed (`_MoneyUnitAnswer`). A payout that is not stored answers 503 `{error: 'money_unit_failed', reason, operation}`, moves no book, and can be sent again; `reason` is `busy` or `conflict` under contention. A commission settle that cannot store its run takes its `AGPAY-` anchor back with it. A claim whose cash was already posted is marked paid and is not paid again. Read a fiduciary record by key inside the unit before changing it: a reference taken before the unit opened, or from `values()` / `items()`, is the process's record and not the unit's copy. Numeric fields merge as counters and lists as appended rows when another thread moved the same record or another process moved the balance sheet; a number both sides moved to the same value is two movements. A field both sides set differently, or a balance that would go below zero, refuses the unit. A wallet, withdrawal, token or investment row another process stored after the unit read it also refuses the unit (`conflict`), so the same claim, bill or request sent to two processes at once is posted once. `save_ledger_data` inside a unit is put off to one save after the unit has committed and released its locks (none after a rollback); outside a unit it waits for the save gate and returns `False`, leaving the state dirty, when a unit holds it for longer than `PHINS_MONEY_UOW_WAIT_SECONDS`. Not in a unit: the JSON ledger file, the savings pipeline deposit and the premium accounting-book post that follow a bill payment, documents, audit rows, notifications, the kernel-pin restore (journal first), the durability guard, external calls, and writes made by another thread. With the database off the four operations run as before. Under `PHINS_TEST_MODE` the root `conftest.py` empties the fiduciary tables between tests (`clear_fiduciary_tables_for_tests`, after `wait_for_ledger_saves` for a save the previous test left running on its own thread), because a unit reads a record the process does not hold from its sealed row. Tests in `tests/test_money_unit_of_work.py`, `tests/test_money_api_uow.py`, `tests/test_fiduciary_unit_books.py`, `tests/test_payout_units.py` |
| Binder / entity tenancy (U13) | `services/mga/tenancy.py`; `binder_id` / `entity_id` on `database/models.py` Policy (default `PHINS-DEFAULT` / `PHINS-PLATFORM`); single ledger chain; tests in `tests/test_tenant_isolation.py` |
| Snapshot SLOs + Durability Guard (U14) | incremental shards in `services/ledger_snapshot_store.py`; `AgentJobQueue.slo_report` (pending age + DLQ); `services/jobs/durability_guard_job.py`; tests in `tests/test_ledger_snapshot_slos.py` |
| ERP/MGA integrity scorecard (58→100) | `services/erp/integrity_scorecard.py`, `scripts/run_erp_integrity_scorecard.py`; plan `docs/plans/2026-11-27-erp-mga-integrity-100.md`; tests in `tests/test_erp_integrity_scorecard.py` |
| Fiduciary durability (wallets / NFT / BS) | `services/fiduciary/` (`unit_books.py` is the table-first path inside a money unit, see U12), `database/fiduciary_models.py`, `database/repositories/fiduciary_repository.py`; tests in `tests/test_fiduciary_store.py`, `tests/test_fiduciary_unit_books.py` |
| Customer data vault / assessment pipeline (design, 1→9.5) | plan `docs/plans/2026-12-10-customer-data-vault-assessment-pipeline.md`; measured baseline `python3 scripts/run_data_assessment_baseline.py` (synthetic corpus through `AssessmentCenterService.upload_and_assess`, isolated temp dirs, `--self-check` for the scorer); the Mislaka file set listed in the plan is not edited |
| Medical portfolio from uploaded documents (first vault report) | `services/vault/{reading,medical_vocab,medical_extract,medical_report}.py`, `web_portal/api_customer_vault.py` (`GET /api/vault/customer/{id\|me}/reports/medical`: the customer's own, or the roles in `MEDICAL_STAFF_ROLES` (admin / underwriting / claims) with an audit row, refused with 503 when no audit service is bound or it raises; actuary and analyst refused), `/vault-report.html`. Assembled on request from the stored bytes and writes nothing. It lists what the document service lists: with the database on and `PHINS_VAULT_MODE` not `off`, that list is the durable vault store, so a restart still has the uploads (see Uploaded documents that survive a restart). `PHINS_VAULT_MODE=off`, or the database off, keeps the record in process memory and the report is empty after a restart (D1 in `docs/plans/2026-12-10-customer-data-vault-assessment-pipeline.md`). A file whose SHA-256 differs is withheld, a document is the customer's on the ID number, or on the name together with the date of birth (a name alone or a date of birth alone is not enough and its facts go to review), another person's document is held and adds nothing, a denied or a relative's condition is never the customer's, a value that fails its check goes to review as printed, and the report carries no risk score. The national ID is compared through `customer_identity_service.matches` and only its last four are shown: every fact name, key, quote and printed value, and the document heading, pass the document's mask (`_masker`: the patient ID as printed, then any run of seven or more digits), and a held document's heading is not shown. A condition row is one vocabulary concept, else one printed code in full, else one printed name (`_condition_key`); a code category is not a key. Every condition a diagnosis line names is a fact. A printed code goes to the vocabulary's most specific condition for it; when the line does not name that condition, the named row takes the vocabulary's code and the coded condition goes to review until a document names it. A laboratory row is refused only when its value is an identifier, not when an ID is elsewhere on the row. A PDF is read from its own text, else by OCR, never from strings in its raw bytes; pages past the reader's limit and the stored documents past `MAX_DOCUMENTS` are stated in the report, not passed over. The staff role list on the page equals `MEDICAL_STAFF_ROLES`. After an upload the page compares the SHA-256 of the bytes it sent with the checksum the report lists for the `document_id` the upload returned; it says a checksum matches only for a file it compared, names a stored copy that differs or is withheld, and writes nothing. Its header uses the pill navigation (`phins-nav-pills` in `phins-surface.css`) and carries the voice button (`<body data-phins-vqa="header">`, `placeVoiceBar` in `ui-clarity.js`; a page that does not ask keeps the floating button). Bump `READER_VERSION` / `EXTRACTOR_VERSION` / `VOCAB_VERSION` / `REPORT_VERSION` when output changes; tests in `tests/test_vault_medical.py` |
| Private model reader (court papers, credit reports, payslips, policy schedules) | `services/vault/model_reader.py` (what is sent, what is kept), `services/vault/model_reader_store.py` (sealed store, one-at-a-time queue, overview), `prompts/vault/model_reader_v1.py`, `schemas/vault_model_facts.json`, `web_portal/api_customer_vault.py` (`GET /api/vault/customer/{id\|me}/model-reader`, `GET .../model-reader/status`, `POST .../model-reader/read`), the Other documents tab of `/vault-report.html`. Off until `PHINS_VAULT_MODEL_ENDPOINT` and `PHINS_VAULT_MODEL_NAME` are set; the address is HTTP on this machine or HTTPS (`assert_safe_provider_url`), and the assessment AI's settings are never used. The model returns an item name, a value and a line. Document type, ownership, and the cautions (denied, alleged, family member, hidden number) are rules. Identity numbers and any run of seven or more digits are hidden before a line is sent, so a long policy or account number is kept as its last four. A number after an ID label, and any number of seven to nine digits written in groups with spaces, hyphens or dots, is hidden the same way; a date, a figure with decimals, an amount such as 1 200 000, a court case number (45871-03-26) and a range (300-1000) stay as written. A phone number or another grouped reference of that length is hidden too. The number is hidden whatever figure stands beside it (`5 123 456 789 2026`): every stretch of single-spaced groups that reads as such a number is hidden, so a row of whole figures written with single spaces can be hidden with it, and a group that belongs to a date, a court case number or an amount (`01/02/2026`, `2026-11-01`, `12.50`, `1,200`) ends the stretch. A check digit after a hyphen is hidden with the number (`123 456 78-2`), and another figure joined by a hyphen does not keep it shown (`03-123 456 789`), so the end of a range beside whole figures can be hidden with them. Nine spaced digits are a whole number: a hyphen or a slash joined to their end is what follows it (`123 456 789-03-26`, `123 456 789/03/2026`), unless the last group and what follows make a date; with seven or eight digits the last group is read as the start of the case number, date, or reading it is joined to. A digit after a spaced date or an amount in the millions is not their check digit, whatever stands before them on the line. After an ID label, space-separated groups are taken until they hold seven digits and then up to nine, with a check digit after a hyphen or a dot, and the figures after them are left. A labelled number of more than nine digits whose first groups already hold seven keeps its later groups as written. When the separator changes inside a labelled number (`987-654 324`, `987 654-324`), the groups after the change are part of it: up to a date or an amount, ending at nine digits, while it holds fewer than seven, and to nine digits at most once it holds seven (`98765-43 24`). Nine labelled digits are whole whatever a hyphen or a slash joins to their end (`987 654 324-03-26`), unless the last group and what follows make a date (`9876543 24/03/2026`). Groups joined by dots are part of a labelled number when they bring it to nine digits and are neither a date nor an amount with decimals (`987 654.324`); a part that reads as a decimal amount is left (`53124 12.50`, `12.50 300`), so a number written that way stays partly shown. A labelled number that would be left as written because it ends before five digits is hidden when the groups from the label hold exactly nine digits, whatever joins them (`123 45.67 89`, `12.34 56789`, `98 7.654.324`): a dot between two of them is then not read as a decimal point. A check digit after a hyphen is hidden with them, and a figure a hyphen or a slash joins to their end is left. It stays as written when a date or a court case number is among them or begins at the ninth digit (`123 45.67 89-03-26`), when one of them is part of another figure (`1,200`, `120/80`), or when a dot follows the ninth digit. Seven or eight labelled digits whose start reads as an amount with decimals (`123 45.67 8`), and a five-digit start before one (`98765 43.24`), are still read as a number and an amount. Under an ID label the rule leans to hiding, so a short figure straight after a number of seven or eight digits can be hidden with it. The customer's own number is compared with the identity on record, so it is hidden up to twenty digits and however its groups are spaced (`123  456  782`, `123 - 456 - 782`). A value is kept only when it is written on the cited line as a whole figure or whole words (a value of six or more characters that only one other line carries is kept there with a note). A Hebrew prefix letter before the word is not part of the kept value, and a figure written twice on a line is two items; what is not kept is recorded with the reason and shown to staff. Every kept item is `proposed` with `extractor=model:<name>`; nothing accepts it and it does not enter the medical portfolio. A medical document, a document of no listed type, and a document that carries another person's identity number are not sent. A reading is stored only when every part of the document was answered and at least one returned item was kept; otherwise it is a failed reading, nothing is stored, and staff can ask again. It is written once per customer, document bytes, reader version (`READER_VERSION`), model and prompt (`VMR-…`, `agent_artifacts` `vault_model_reader` / `model_reading` with the database on, process memory otherwise), encrypted through `security.vault` (not stored without a vault key) and sealed; a row, seal or content mismatch is withheld and never replaced, and a new model, prompt or reader version adds a reading beside the earlier one. When the current reading is withheld, the latest earlier reading that is intact is shown and named as earlier; a new read is still refused. Pages the text reader did not read are stated on the reading (`coverage.pages_not_read`). Bump `READER_VERSION` when what is sent or kept changes. Reads run one at a time on a thread in the web process, so a restart drops queued reads. The request is on the audit trail before the document is queued (503 otherwise); a customer cannot start one. Measure with `PHINS_VAULT_MODEL_ENDPOINT=… PHINS_VAULT_MODEL_NAME=… python3 scripts/run_vault_model_reader_eval.py`; tests in `tests/test_vault_model_reader.py` |
| Uploaded documents that survive a restart (vault bytes) | `services/vault/objects.py`, `database/vault_models.py` (`customer_vault_objects`, `customer_vault_object_chunks`, `customer_vault_record_seals`), `security/vault.py` (`encrypt_bytes` / `decrypt_bytes`), `services/document_processing_service.py` (`durable=True` on the `get_document_service()` singleton only; a service a test builds itself stays in memory). With the database on, an upload writes the encrypted bytes, the `documents` row, and that row's seal in one transaction and answers after the commit; a write that fails refuses the upload (`DocumentStorageError`) and removes the disk file. The record keeps the in-memory dict shape. One object per `(customer_id, sha256)`: the same file twice is one object, and another customer's copy is their own. The disk file is a cache: a read serves it when it matches the row's SHA-256, else the sealed copy, which is written back to disk only when the file is gone. No matching copy returns no bytes and `integrity_warning`; a damaged row or file is not rewritten. The seal (`customer_vault_record_seals`, `sealed_under`) names the object a record was uploaded with. A record that now names another customer than its seal serves nothing (`sealed_copy` `other_customer`). A record with no seal is from before the store and is served from its disk file when that matches; what another customer uploads does not change that. A sealed record whose object is gone is served from a matching disk file, and the integrity report says the sealed copy is missing. `_update_record` changes processing fields only, never owner, checksum, or size. A missing vault key is an error, not a mismatch. The store opens a session of its own for each call (`get_db_session()` is one session per thread, which a caller may have work open on) and uses the unit's session only inside a money unit of work. On PostgreSQL a row another transaction holds is waited on for `LOCK_WAIT_SECONDS` and then refused. An upload writes its record first and then holds the object row, and a hard delete holds that row before it removes the record, so the two take turns on the same file. The bytes are sealed before the transaction opens. `fitted()` cuts `original_file_name`, `mime_type`, and `document_type` to their column width (the file name keeps its extension) so a record reads the same on SQLite and PostgreSQL; an owner, uploader, or entity id that does not fit is refused. `conftest.py` clears the tables between tests (`clear_for_tests`). Tests in `tests/test_document_processing_service.py` |
| Customer intro / invitation landing | `web_portal/static/join.html`; films `join_intro_*` on the media Customer relations tab; briefs in `services/solution_video_blueprints.py` (`JOIN_INTRO_OUTLINES`, `JOIN-` campaigns) |
| Document archive / durability probe | `services/customer_document_vault_service.py`, `services/document_durability_agent.py` |
| Unified business plan / investor deck (`/business-plan.html`) | `services/business_plan_model.py` (factor register, `compute_plan`, `ROUND_SEED_ILS` / `ROUND_PRE_MONEY_ILS` — the one writer for seed / pre-money; `appraisal.sensitivity` grid), `services/business_plan_document.py` (narrative, placeholders, founder block, HTML/Markdown renderers), `services/business_plan_charts.py` (chart + Gantt specs read from the plan dict; one layout engine → inline SVG for HTML and `?charts=1`, reportlab Drawing for the PDF; Markdown carries `<!-- phins-chart {json} -->` directives plus a data table), `services/business_plan_sources.py` (figure lineage + research registry kept byte-equal with the pitch-dashboard `sourceRegistry`), `services/business_plan_portrait.py` (Pillow-processed founder portrait), `services/investor_deck_video.py` (Part II paragraph scenes; the plan is not written), `web_portal/server.py` (`GET /api/business-plan/model[?charts=1]`, `GET /api/business-plan/founder-portrait`); then `python3 scripts/build_business_plan.py` and `python3 scripts/generate_investor_pdfs.py --only unified-business-plan`; tests in `tests/test_business_plan.py` |
| ADL 3 premium release cost (hedge test) | `services/adl3_release_cost.py`, `web_portal/server.py` (`build_adl3_release_cost_book`), `web_portal/static/adl3-release-cost.js`; tests in `tests/test_adl3_release_cost.py` |
| Premium / reserve / simulator pricing | `services/pricing_kernel.py` (sole writer), then `services/actuarial_service.py` and callers; refresh `tests/test_pricing_kernel.py`, `tests/test_actuarial_reserves.py`, `tests/test_ifrs17_waterfall_identities.py` deliberately |
| Actuarial shadow pricing (dual-run) | `services/pricing_shadow_service.py`; flag `PHINS_PRICING_SHADOW_ENABLED` (default off); fail-open snapshot beside flat billed amounts on `/api/policies/create`; never rewrites billed premium; plan `docs/plans/2026-08-06-actuarial-shadow-pricing-plan.md`; tests in `tests/test_pricing_shadow_service.py`, `tests/test_pricing_shadow_create.py` |
| Business rule/workflow | `services/`, then the route or engine that calls it |
| Database/schema/repository | `database/models.py`, `database/manager.py`, `database/repositories/`, `database/config.py` |
| Billing/accounting behavior | `billing_engine.py`, `accounting_engine.py`, related tests |
| Billing credit book | `services/billing_credit_service.py`; sealed snapshot sections `billing_credits` and `billing_credit_transactions`; `GET /api/admin/billing/stamped-credits` and `POST /api/admin/billing/restore-stamped-credits`; tests in `tests/test_billing_credits.py` |
| Security/auth/tokens | `security/`, `web_portal/server.py` (session/login routes) |
| Scheduled jobs | `scheduler/runner.py`, `scripts/run_monthly_auto_pay.py` |
| Test harness/debugging | root `conftest.py`, affected `tests/test_*.py`, root `test_*.py` |
| Deployment/config | `DEPLOYMENT.md`, `RAILWAY_*.md`, `railway.json`, `render.yaml`, `Dockerfile` |
| Agent decision rules (quote/underwrite/fraud/claims/billing) | `services/automation/*.py`, then `ai_automation_controller.py`; refresh `tests/golden/ai_automation_controller/` deliberately |
| Agent thresholds / calibration | `services/agent_eval.py`, `services/ai_threshold_config.py`, `web_portal/api_extensions.py` (`/api/admin/ai-agents/eval`, `/thresholds/promote`) |
| LLM prompts / structured output | `prompts/`, `schemas/*.json`, `services/llm_providers.py`, `services/assessment_ai_service.py`; refresh `tests/golden/assessment_ai/` deliberately |
| Underwriting Bot / Claims Bot evidence | `services/evidence_facts.py`, `services/underwriting_bot/*.py`, `services/claims_bot_service.py`, `services/model_shadow.py`; tests in `tests/test_evidence_pipeline.py` |
| Storyboard / longer media | `services/storyboard_editor.py`, `web_portal/static/storyboard-editor.html`, `web_portal/api_extensions.py` (`/api/admin/media/storyboards`); tests in `tests/test_storyboard_editor.py` |
| Mislaka / pension parsing | `services/pension/{schema,parsers,cache,agent}.py` (facade `services/pension_data_agent.py`); tests in `tests/test_pension_agent.py` |
| Risk Reports intake / analysis / report text | `services/risk_reports/{parsers,analysis,render,charts,service}.py` (facade `services/ai_risk_reports_service.py`); tests in `tests/test_risk_reports_package.py`, `tests/test_ai_risk_reports.py` |

## 2) High-Value Paths

```text
/workspace
|- AGENTS.md
|- README.md
|- DEPLOYMENT.md
|- requirements.txt
|- conftest.py                          # pytest embedded server + env defaults
|- config.py                            # root config module
|- billing_engine.py
|- accounting_engine.py
|- validate_system.py
|- validate_external_services.py
|- check_database_connection.py
|- init_database.py                     # DB bootstrap / schema init
|- web_portal/
|  |- server.py
|  |- api_extensions.py
|  |- api_bi_analytics.py
|  |- api_delivery_bidding.py
|  |- api_agent_ecosystem.py
|  |- api_assessment_center.py
|  |- api_chat_application.py          # Phin chat-style policy intake (loopback into /api/policies/create)
|  |- api_claims_chat.py               # public claims chat (loopback into /api/claims/create)
|  |- api_customer_identity.py         # ID + nationality master surface
|  |- api_referral_rewards.py          # referral CAC, accept, professional role, role switch
|  |- api_wallet_withdrawal.py         # health wallet withdrawal chat + retention desk
|  |- api_customer_vault.py            # medical portfolio and private model reader
|  |- api_finance.py                   # cashflow, period close, books-tied, kernel pins
|  |- api_fiduciary.py                 # fiduciary durability probe and health
|  |- api_mga.py                       # remittance, trust, cession, premium tax
|  |- api_supplier_storyboards.py      # supplier-desk text storyboards
|  |- api_admin_ai_bi.py               # Admin AI Mic data desk (/admin-ai-report.html)
|  |- api_admin_desk.py                # admin desk / mailboxes / diary / letters / pipeline shares
|  |- static_delivery.py               # length, validator, and gzip for public static files
|  |- connectors.py
|  `- static/                           # HTML/JS/CSS dashboards and assets
|                                        # (includes `static/locales/he.json` Hebrew i18n)
|- ai_automation_controller.py          # orchestration only; rules in services/automation/
|- prompts/                             # versioned LLM prompt templates (sha256 provenance)
|  |- assessment/                       # narrative v1 (free text) + v2 (structured); onboarding/service/termination v1
|  `- vault/                            # private model reader v1
|- schemas/                             # JSON schemas for structured LLM output
|- services/                            # 167 top-level modules + ten packages
|  |- agent_eval.py                     # A6 replay / propose_thresholds / golden sets
|  |- automation/                       # B2 pure rules: quoting, underwriting_gate, fraud, claims_gate, billing_schedule
|  |- pricing_kernel.py                 # single writer for premium decomposition (PremiumComponents)
|  |- actuarial_service.py              # tables, reserves, portfolio simulator (reprices via pricing_kernel)
|  |- phinsafe_rider.py                 # child catastrophe-hedge rider product + projection
|  |- underwriting_bot/                 # B1 package: report (model+engine), features (analyzers), service
|  |- underwriting_bot_service.py       # facade re-exporting the package
|  |- evidence_facts.py                 # B1 shared evidence pipeline (facts_for, bundles, FeatureCache)
|  |- model_shadow.py                   # B1 shadow scoring + drift monitor (never decides)
|  |- pension/                          # B5 package: schema (mapping + CompiledFields), parsers (tree + iterparse), cache, profile, report, agent
|  |- pension_data_agent.py             # facade re-exporting the package
|  |- risk_reports/                     # B9 package: models, parsers, analysis, charts, render, service, pdf_export (Hebrew-ready)
|  |- ai_risk_reports_service.py        # facade (two-way forwarding of AI_REPORTS_DATA_FILE / singleton)
|  |- customer_agent/                   # B6 package: communication + service_desk facades, interaction_log, consent, escalation
|  |- erp/                             # money gate, journal, books-tied, CoA, unit of work
|  |- fiduciary/                       # table-first wallets, NFT, investments, balance sheet
|  |- mga/                             # bordereaux, remittance, trust, cession, premium tax, sealed books
|  |- vault/                           # medical portfolio, private model reader, durable upload bytes
|  |- customer_communication_agent.py   # shim -> customer_agent.communication
|  |- chat_application_service.py       # Phin chat state machine (+ chat_application_i18n.py)
|  |- claims_chat_service.py            # Phin claims chat (loopback into claims pipeline)
|  |- customer_identity_service.py      # sole writer for personal ID + nationality
|  |- customer_document_vault_service.py # SHA-256-sealed per-entity archive for chat/intake/claim files
|  |- document_durability_agent.py      # admin-only archive durability probe (reserved lane)
|  |- financial_reporting_service.py    # unified books / forecast feeds for accountant & regulator surfaces
|  |- regulator_outline.py              # read-only outline (admin+actuary readable, reconciles to financial books)
|  |- regulator_inquiries.py            # inquiry thread stored in agent_artifacts + Business Relations row
|  |- agent_job_queue.py                # generalized job queue (retry/DLQ/handlers)
|  |- document_job_worker.py            # document binding over the job queue
|  |- jobs/                             # agent job adapters (202 routes; worker_context)
|  |- hydrated_store.py                 # A4 read-through cache over durable agent tables
|  |- llm_providers.py                  # vendor-neutral LLM + schema validation
|  |- transcription_providers.py        # audio speech-to-text abstraction
|  |- external_call_gateway.py          # cache/budget/breaker/retry for provider HTTP
|  |- circuit_breaker.py                # shared breaker (gateway + SMTP)
|  `- ai_usage_service.py               # AI/parse cost metering (agent_id, blocked)
|- database/
|  |- config.py
|  |- manager.py
|  |- models.py
|  |- vault_models.py                  # customer_vault_objects, chunks, record seals
|  |- marketplace_models.py
|  |- notification_models.py
|  |- data_access.py
|  |- seeds.py
|  |- migrate_data.py
|  |- migrations/
|  |- repositories/                     # 23 *_repository.py + base.py
|- security/
|  |- vault.py
|  |- auth_tokens.py
|  |- headers.py
|  |- network.py
|  |- secrets_policy.py
|  |- firewall.py
|  |- intrusion_detector.py
|  |- request_sanitizer.py
|  |- file_scanner.py
|  |- confidential_access.py            # gate for /internal/ + /legal/ docs
|  `- migrate_passwords.py
|- scheduler/
|  `- runner.py
|- scripts/                             # operational utilities
|  |- run_agent_eval.py                 # golden sets + decision replay CLI
|  `- entrypoint.sh                     # container dispatcher (serve/cron/worker/db-init)
|- tests/                               # 327 test files
|  `- golden/<agent>/*.json             # frozen agent outputs ({name, input, expected})
|- docs/
|  |- platform_data_architecture.md
|  |- health_marketplace_architecture.md
|  |- health_marketplace_implementation_spec.md
|  |- agent_ecosystem_design.md
|  |- ai_surface_design_principles.md
|  |- INVESTOR_AI_BI_OPTIMIZATION_REVIEW.md
|  `- uml/
`- .github/workflows/                   # CI (visual_test, security_scan, agent_golden_sets, db_financial_ci)
```

Start with adjacent code before adding helpers, modules, or abstractions.
`web_portal/server.py` is large and multi-purpose; many patterns are still
implemented inline rather than behind controller-style boundaries.

## 3) Hard Rules

1. Keep route handlers thin where practical.
2. Reuse existing services, repositories, and helper functions first.
3. Preserve JSON error responses as `{ "error": "..." }`.
4. Preserve paginated responses shaped like
   `{ "items": [], "page": 1, "page_size": 50, "total": 0 }` where applicable.
5. Avoid touching unrelated files, even if they are already modified.
6. Add or update tests for behavior changes.
7. Never hardcode secrets, credentials, or environment-specific values.
8. Be careful about cross-customer or cross-tenant data leakage.

## 4) Existing Patterns Worth Reusing

Helpers already in `web_portal/server.py`:

```python
status_eq(item, "approved", "paid")
status_in(item, ["pending", "under_review"])
get_status_lower(item)
safe_float(value, default=0.0)
safe_int(value, default=0)
normalize_marketplace_category(value)
normalize_payment_method(value)
normalize_percentage_input(value, default_value)
get_customer_display_name(customer_id)
get_customer_with_fallback(customer_id)
```

Database patterns:

- Use `DatabaseManager` in `database/manager.py` for repository access.
- Prefer `DatabaseManager.session_scope()` for grouped transactional work.
- Repository writes may auto-commit; read surrounding code before composing
  multiple repository operations.
- `database/config.py` resolves `DATABASE_URL` first, then SQLite settings such
  as `USE_SQLITE` and `SQLITE_PATH`.
- A loop that looks up each row's customer or policy reads them first with
  `fetch_many(store, keys)` (`database/data_access.py`; one `IN` query on a
  `DatabaseDict` via `get_many`, a plain lookup on the in-memory dict). The
  rows are plain dicts read from the database at that moment, not the 5 s
  bulk cache, and assigning into one does not write it back; use `store[key]`
  for a record that is to be changed. A failed batch is read key by key.
  `store.get(key)` inside a loop over `store.items()` is one round trip per
  row. Tests in `tests/test_read_path_batching.py`.
- A sealed fiduciary flush (`replace_mapping`, `missing_ids`,
  `fill_missing_mapping`) reads its rows in one batch (`_preload`). That read
  is trusted only to say an intact row has nothing to write. Before any
  write, and on a broken seal, `upsert` reads the row again, so the seal
  check and the compare-and-swap decide on the row as it is at that moment.

`DatabaseManager` repositories (as properties):

- Core: `customers`, `policies`, `claims`, `underwriting`, `billing`
- Auth/audit: `users`, `sessions`, `audit`, `tokens`
- Platform: `platform_ledger`, `actuarial`
- Documents: `documents`, `processing_jobs`
- Supply chain: `suppliers`, `supplier_invitations`, `supplier_offers`,
  `supplier_orders`, `supplier_documents`, `supply_chain_ledger`
- Marketplace/payments: `wallet_accounts`, `wallet_holds`, `wallet_ledger`,
  `payment_intents`, `refunds`, `journal`, `supplier_settlement_runs`,
  `supplier_settlement_items`, `external_payers`, `marketplace_claims`,
  `remittances`, `payer_receivables`, `idempotency`, `outbox`
- Agent ecosystem: `agents`, `agent_invitations`, `agent_affiliations`,
  `agent_commissions`, `agent_payouts`
- Assessment loop / intake / AI cost: `assessment_records`,
  `business_inquiries`, `ai_usage`
- Durable agent state (A4): `agent_artifacts`, `video_jobs`
- Referral acquisition book: `referral_rewards`
- Fiduciary books: `health_wallets`, `wallet_withdrawals`, `nft_ledger`,
  `investment_accounts`, `balance_sheet`
- Accounting journal: `accounting_journal`

Common ID prefixes:

- Company: `COM`
- Customer: `CUST`
- Policy: `POL`
- Claim: `CLM`
- Bill: `BILL`
- Order: `ORD`
- Document: `DOC`
- Audit: `AUDIT` / `AUD`
- Ledger: `LEDGER`
- Credit: `CREDIT`
- Agent: `AGT` (invitation `AGI`, affiliation `AFF`, commission `COMM`,
  payout run `APAY`, agent ledger `AGLEDGER`, platform-ledger payout anchor
  `AGPAY-{payout_id}`)

## 5) API Task Playbook

When changing or adding an API endpoint:

1. Inspect the surrounding route in `web_portal/server.py` first.
2. Check whether the endpoint belongs in `server.py`,
   `web_portal/api_extensions.py`, `web_portal/api_bi_analytics.py`,
   `web_portal/api_delivery_bidding.py`, `web_portal/api_agent_ecosystem.py`,
   `web_portal/api_assessment_center.py`,
   `web_portal/api_chat_application.py` (Phin policy intake),
   `web_portal/api_claims_chat.py` (public claims chat),
   `web_portal/api_customer_identity.py` (ID + nationality),
   `web_portal/api_customer_vault.py` (medical portfolio and model reader),
   `web_portal/api_referral_rewards.py` (referral CAC and professional roles),
   `web_portal/api_admin_ai_bi.py` (Admin AI Mic data desk),
   `web_portal/api_admin_desk.py` (admin desk / mailboxes / diary),
   `web_portal/api_wallet_withdrawal.py` (health-wallet withdrawal chat and
   retention desk), `web_portal/api_finance.py`,
   `web_portal/api_fiduciary.py`, `web_portal/api_mga.py` (cashflow,
   fiduciary health, remittance, trust, and premium tax), or
   `web_portal/api_supplier_storyboards.py` (supplier-desk text storyboards).
3. Verify the extension is actually wired; `server.py` imports extension
   dispatchers conditionally and can run without them.
4. Reuse service-layer logic from `services/` instead of embedding new business
   rules directly in the handler.
5. Validate request payloads and preserve response shape conventions.
6. Confirm whether related dashboard, billing, underwriting, or ledger behavior
   depends on the same data.
7. Add success and failure-path tests.

Watch-outs:

- This is **not** Flask or FastAPI; it uses `BaseHTTPRequestHandler`.
- Changes to handler initialization, port assumptions, or shared module state can
  break many tests.
- Some routes have parallel in-memory and database-backed logic paths.
- `api_extensions.py` covers foundations, OTP/CAPTCHA, contribution payments,
  community messaging, wallet, admin foundation routes, backup/persistence,
  invitation handling, and media/video processing jobs and webhooks.

## 6) Database Task Playbook

When changing persistence or schema behavior:

1. Inspect `database/models.py`, `database/manager.py`, and the relevant
   repository in `database/repositories/`.
2. Update related models, repositories, and dict-compatibility code together if
   the schema affects both DB and in-memory flows.
3. Review `database/seeds.py`, initialization, and migration helpers
   (`database/migrate_data.py`, `database/migrations/`) when schema changes.
4. Check `database/notification_models.py` if notification-related tables are
   involved.
5. Preserve compatibility with the in-memory fallback unless the task explicitly
   removes it.
6. Run database-focused tests plus at least one broader workflow check.

Key facts:

- Storage modes include in-memory, SQLite, and PostgreSQL.
- `DatabaseManager` exposes 50 repository properties (see §4 for the full list).
- Repository modules (23 `*_repository.py` + `base.py`):
  `customer_repository.py`, `policy_repository.py`, `claim_repository.py`,
  `underwriting_repository.py`, `billing_repository.py`,
  `user_repository.py`, `session_repository.py`, `audit_repository.py`,
  `platform_ledger_repository.py`, `actuarial_repository.py`,
  `token_repository.py`, `document_repository.py`, `supplier_repository.py`
  (bundles supplier, invitation, offer, order, document, and supply-chain
  ledger repositories), `marketplace_repository.py` (bundles wallet,
  payment-intent, refund, journal, settlement, external-payer,
  marketplace-claim, remittance, receivable, idempotency, and outbox
  repositories), `agent_repository.py` (bundles agent, agent-invitation,
  agent-affiliation, agent-commission, and agent-payout repositories),
  `assessment_record_repository.py`, `business_inquiry_repository.py`,
  `ai_usage_repository.py`, `agent_artifact_repository.py` (generic durable
  agent state, sha256-checksummed payloads verified on load, DB-side prune)
  and `video_job_repository.py` (video job lifecycle; `mark_terminal` is a
  conditional UPDATE so exactly one racer wins),
  `referral_reward_repository.py` (program config, join edges, reward rows,
  professional-role requests),
  `accounting_journal_repository.py` (sealed GL posts), and
  `fiduciary_repository.py` (health wallets, withdrawals, NFT ledger,
  investment accounts, balance-sheet counters).
- Connection handling includes recovery logic; avoid bypassing existing session
  patterns without a clear reason.

## 7) Deployment Task Playbook

When working on deployment or environment configuration:

1. Read `DEPLOYMENT.md` and any relevant `RAILWAY_*.md` file first.
2. Verify the actual deployment files before editing assumptions:
   - `railway.json`
   - `render.yaml`
   - `Dockerfile`
   - `app.json`, `vercel.json`
3. Confirm how the app starts in production before changing commands or ports.
4. All manifests dispatch through `scripts/entrypoint.sh`
   (`serve` runs `python3 web_portal/server.py`; other modes: `cron`,
   `worker` (standalone async document worker, requires `USE_DATABASE=true`),
   `bi-snapshot` (KPI snapshot + materialized `/api/bi/*` views;
   `--snapshot-only` / `--materialize-only`), `db-init`, `shell`, `exec`).
   Keep startup behavior compatible with it unless the task explicitly
   changes the entrypoint.
5. Document any environment-variable or operator-facing changes.

Railway-specific docs (6 files):
`RAILWAY_DEPLOYMENT.md`, `RAILWAY_QUICKSTART.md`,
`RAILWAY_POSTGRES_SETUP.md`, `RAILWAY_POSTGRES_FIX.md`,
`RAILWAY_DEPLOYMENT_COMPLETE.md`, `RAILWAY_REDEPLOY_REQUIRED.md`

Additional deployment docs:
`DEPLOYMENT_CHECKLIST.md`, `DEPLOYMENT_VALIDATION.md`,
`DEPLOYMENT_READY_REPORT.md`

Environment variables commonly used:

- **Database:** `USE_DATABASE`, `DATABASE_URL`, `DATABASE_PUBLIC_URL`,
  `USE_SQLITE`, `SQLITE_PATH`, `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`,
  `DB_PASSWORD`, `PHINS_REQUIRE_DATABASE` (defaults **on** in real
  production via `security/boot_integrity.py` — entrypoint does not
  export it; unrecognized values fail closed; explicit `false` is the
  escape hatch; `PHINS_TEST_MODE` and Railway PR previews stay soft;
  refuse runs in `run_server` / auto-pay CLI / bi-snapshot, not at
  import, so empty in-memory books are never served or charged as prod)
- **Server:** `PORT`, `HOST`, `BASE_URL`, `PHINS_ENVIRONMENT`,
  `POPULATE_DEMO_DATA`
- **Test:** `PHINS_TEST_MODE`, `TEST_BASE_URL`, `TEST_PORT`,
  `PHINS_ACTUARIAL_STATE_PATH`, `PHINS_INVITATION_CODES_PATH`,
  `PHINS_BI_SNAPSHOT_DIR`
- **Ledger:** `ENABLE_LEDGER_PERSISTENCE`, `LEDGER_PERSISTENCE_VERBOSE`,
  `LEDGER_PERSISTENCE_LOG_INTERVAL`, `PHINS_LEDGER_DB_AUTOREPAIR`,
  `LEDGER_PERSISTENCE_FILE`, `PHINS_LEDGER_SNAPSHOT_DB_INTERVAL` (default 60),
  `PHINS_LEDGER_SNAPSHOT_DB_MAX_BYTES` (default 64 MiB),
  `PHINS_FIDUCIARY_MODE` (`off` / `dual` default when DB is up / `db`).
  With the database on, health wallets, wallet withdrawals, NFT ledger
  rows, investment accounts and the PHINS balance-sheet counters are
  sealed into fiduciary tables (`database/fiduciary_models.py`,
  `services/fiduciary/`); dual mode writes tables on every
  `save_ledger_data` and hydrates gaps on boot; `db` omits those keys
  from the JSON / agent_artifacts snapshot and treats a failed table
  flush as a durability failure on `save_ledger_data`. Fiduciary flush
  follows the same dirty gate as the ledger file — a clean periodic
  tick does not republish process-local dicts over shared Postgres.
  A checksum mismatch withholds the row and never overwrites it.
  Migration from a snapshot is journal-first on the platform ledger
  (`fiduciary.tables_migrated`) and inserts only missing record ids
  (plus an empty balance-sheet row) so a half-finished boot can resume.
  The image creates `/data`, so `phins_ledger_data.json` (algo balances,
  savings accounts, the algo order list, policy documents, and fiduciary
  keys while dual) is lost on redeploy
  unless a volume is mounted there; HTTP serve **refuses to start** in
  real production when the resolved path is under the process tempdir
  (checked in `run_server`, not at import, so cron/worker/bi-snapshot
  stay alive; `PHINS_ALLOW_EPHEMERAL_LEDGER=true` is the explicit escape
  hatch) and still warns when `/data` exists but is not a mount point.
  With the database on, the server (never a one-shot command) also keeps
  that snapshot as one checksummed `agent_artifacts` row
  (`services/ledger_snapshot_store.py`, id `platform-ledger-snapshot`;
  DB-authoritative stores such as the platform ledger, media, and — when
  `PHINS_FIDUCIARY_MODE=db` — the fiduciary tables are left out) and
  restores it when the file is missing, unreadable, or saved earlier
  than the copy. A checksum mismatch, unknown
  format, or failed read is not applied and blocks writes for that process,
  so the row is never overwritten with a fresh state; a snapshot that was
  only partly applied at boot blocks them too. A snapshot over the cap is
  not written and leaves the marker row `platform-ledger-snapshot-stale`:
  a later boot does not apply or overwrite a marked copy unless it restored
  a whole file that is not older. The marker names the copy it was set
  against, so one left behind after a newer copy is ignored. `/api/health` `persistence` shows
  `file_on_volume` and the copy's state
- **Media:** `MEDIA_PROVIDER_WEBHOOK_SECRET`, `DEFAULT_MEDIA_SUBTITLE_PROVIDER`,
 `DEFAULT_MEDIA_VIDEO_PROVIDER`, `PHINS_MEDIA_INLINE_MAX_BYTES`,
 `PHINS_MAX_MEDIA_UPLOAD_SIZE` (0 = no HTTP cap),
 `PHINS_DEFAULT_MEDIA_ASSET_MAX_BYTES` (scanner/disk cap, default 2GB),
 `PHINS_MEDIA_STORAGE_DIR` (disk cache; default is
 `RAILWAY_VOLUME_MOUNT_PATH/phins_media_assets` or `/data/phins_media_assets`
 when that directory is writable, otherwise the temp dir),
 `PHINS_MEDIA_DB_MAX_BYTES` (database copy cap, default 256 MiB, `0` disables
 the byte copy). With the database on, video and image bytes (and other
 media-library files) are stored in `media_library_blobs` with SHA-256
 checked on read. A checksum clash is not overwritten. `DELETE /api/media/{id}`
 (admin or media) and supplier-offer media delete remove that blob and the
 cache file. `/media-files/{asset_id}/...` resolves the asset's real file,
 restoring it from the database when the cache is gone. Playback stays
 public; the authenticated download is `GET /api/media/{id}/download`.
 Design placements (hero, poster, background, thumbnail, login, solutions,
 solution theaters) are a checksummed singleton in `media_design_documents`.
 A restart loads that row after the media library; a checksum mismatch is
 not applied. The login page reads `login_hero_video_url`,
 `login_background_url`, and `login_thumbnail_url` from
 `GET /api/design/settings`. When a video and a still are both assigned,
 the visitor switches the full-bleed layer between the video and the
 background (thumbnail is the video poster, and the still if no background
 is assigned). The login film is inline on iPhone and Android
 (`playsinline`, `webkit-playsinline`, `x5-video-player-type=h5`) and is
 attached only after its frame is visible, so a phone does not drop it.
 Stored placements are not rewritten for playback. The `founder_portrait_id`
 image slot (admin-media "Business plan founder portrait") feeds
 `GET /api/business-plan/founder-portrait`: the original asset is never
 rewritten; the route serves a square, EXIF-corrected, 720 px progressive
 JPEG (ETag / 304, checksum verified first) and the public settings expose
 only `founder_portrait_url`. The PDF build embeds it when
 `PHINS_BUSINESS_PLAN_PORTRAIT` (local file) or
 `PHINS_PDF_PORTRAIT_BASE_URL` (origin that serves the route) is set,
 otherwise it prints "founder portrait omitted" and draws nothing.
- **Customer cover open links:** `/phins-customer-150k-one-pager.html` and
 `/phins-customer-150k-one-pager.he.html` are one confidential share scope
 with `customer-cover-forecast.js`, `customer-cover-copy.js` and
 `customer-cover-page.js`. Staff mint them from the pitch-dashboard
 **Staff · Share links** list (English and Hebrew). NDA stays optional.
 The published rate table stays public. A share of either language opens
 the other through the page's language switch.
- **Platform one-pager (prospective investors):**
 `investor-docs/phins-platform-one-pager[.he].{md,html,pdf}`, listed on the
 pitch dashboard Investor Documents card `#platform-one-pager-card`. The
 Markdown is the source; `python3 scripts/generate_investor_pdfs.py --only
 phins-platform-one-pager` writes the letterhead HTML and the PDF. Each PDF
 is one page. The body, title, and letterhead lines carry no digit, no
 currency or percent sign, no round or valuation term, and no counterparty
 or internal name, and the two languages keep the same lines
 (`tests/test_phins_document.py`). The page closes with the founder's
 sign-off and one line of contact links (web, email, WhatsApp on the
 mobile number, a call on the office number); those two phone numbers are
 the only digits on the page. A Markdown link to an `https`, `mailto:`, or
 `tel:` address is clickable in the PDF and the HTML, and any other link
 still prints as its text followed by the address. In the Hebrew source a
 left-to-right mark stands before each phone link so the plus sign stays in
 front of the number. Every edition is confidential
 (`PLATFORM_ONE_PAGER_FILES`): staff download the PDF and Markdown, and a
 share link opens one HTML edition, one language per link, NDA optional.
- **Legal & Funding Center link (legal advisers):**
  `/corporate-legal-dashboard.html` is confidential. A share minted for it
  (pitch-dashboard **Staff · Share links**, label = the adviser or firm,
  required) opens the hub and the fifteen `/legal/*.html` pages it lists
  (`LEGAL_CENTER_DOCUMENTS`, kept equal to the hub's cards) as a reading
  copy. The cover is one-way (`confidential_access.share_covers`): a share
  minted for one `/legal/` page still opens only that page. The server marks
  the page `data-phins-share-view="legal-center"` and removes
  `data-phins-staff-only` elements (`legal_center_share_html`; a staff link
  that survives, or a staff-only element it cannot remove whole, closes the
  page). Only a link that opens the hub is marked
  `data-phins-share-home`; a reader holding one instrument is not linked or
  returned to the hub. `legal-docs.js` then shows no signing
  controls, and `/api/legal-docs/{sign,verify,registry}`, downloads, and
  every other confidential page stay closed to that link. The link is not a
  session and adds nothing outside that scope. The NBA Law request for
  legal services (`investor-docs/nba-law-legal-services-request-22nov2026`)
  has an English and a Hebrew edition (`.he.md`, right-to-left PDF); each
  HTML edition is its own share and the PDF and Markdown stay staff-only.
- **Hebrew PDFs (`scripts/generate_investor_pdfs.py`):** a right-to-left
  line is wrapped by the script and then reordered, so it must fit the
  width reportlab lays it in (`_rtl_width_for` allows for the frame's
  padding). A line that does not fit is wrapped again in visual order and
  its first words drop to the next row. In Hebrew copy, do not follow a
  Latin word with a number or a closing bracket (`(NBA Law) · 22 …`): the
  number joins the Latin run. `tests/test_nba_law_legal_services_request.py`
  checks both for that document.
- **Business-plan open links (NDA, protected view, saved factors):**
 `/business-plan.html`, `/business-plan.he.html` and `/api/business-plan/*`
 are one confidential share scope (`confidential_access.share_scope_root`);
 the `investor-docs/phins-unified-business-plan[.he].{pdf,md}` downloads
 stay staff-only and are never share-unlockable. A share on a plan path is
 always `nda_required` and needs a `label` (the Receiving Party). The NDA is
 **the platform NDA** (`/legal/nda.html`, investor context, one-way) rendered
 by `services/business_plan_nda.py` for that label and effective date plus a
 protected-view rider; `nda_sha256` is fixed at link creation. A signed
 unlock (`POST /api/confidential/share-unlock` with `signer_name`,
 `nda_accepted`, optional `signature_png`) is anchored through
 `_legal_doc_sign` (`docType=nda`, role `Receiving Party[ #n]`, instance
 `LGL-NDA-<share>`) — no ledger anchor, no opening (the use is rolled back,
 503). Receipts are visible in `GET /api/confidential/shares`
 (`nda_acceptances[].ledger`), `GET /api/legal-docs/registry?doc_id=LGL-NDA-…`
 and `/api/legal-docs/verify`. Each opening is a session (`access_window_seconds`,
 ≤ 3 h for single use, `idle_timeout_seconds`) bound into the share cookie
 (`sk`). The pitch dashboard header (`#pitch-top`) signs the viewer out
 with Logout or after 30 minutes without activity
 (`POST /api/pitch-dashboard/logout`, `POST /api/pitch-dashboard/session`,
 `web_portal/static/pitch-session.js`). That revokes only the presented
 session and expires the staff, share, and access cookies. Share records,
 the ledger, and browser meeting notes are not rewritten. A shorter share
 idle still applies. The cookie unlocks only the link it was minted for: a different
 `?share=` is `share_password_required` even when an earlier opening's cookie
 is still valid, and an NDA share with no matching `nda_acceptances` row for
 that session key is closed in every use mode (single, multi, unlimited) —
 the refusal consumes no use. `GET /api/business-plan/access` drives
 `static/business-plan-access.js` (watermark, no print/download/copy/capture,
 whitelisted factors only, +/− folds). Admin tools on the plan page include
 a document-structure allow-list (`services/business_plan_parts.py`: banner,
 chapters, founder photo, investor deck, appendices, factor panel).
 `GET`/`POST /api/business-plan/factors` (admin) persists the saved factor
 set, `viewer_adjustable` and `visible_parts` via
 `services/business_plan_settings.py` (`agent_artifacts` in DB mode, else
 `PHINS_BUSINESS_PLAN_SETTINGS_PATH` / `database/business_plan_settings.json`);
 the saved set is always a scenario, never `canonical`. Creating a plan
 share freezes that composition (`visible_parts`, `viewer_adjustable`,
 `saved_factors`) onto the link. The HTML served to the share viewer is
 filtered before it leaves the server (`filter_share_html`): an unchosen
 chapter element and an unchosen factor control are not in the response, a
 later admin edit does not reopen them, and a share viewer whose frozen
 record cannot be read gets a short error page rather than the full plan.
 The founder portrait route 404s when `founder-photo` is not in that
 snapshot. Each anchored NDA is sealed into the signed-documents folder
 (`PHINS_SIGNED_DOCUMENTS_DIR` or `database/signed_documents/`, created on
 first signature, gitignored): `record_sha256` over the canonical JSON and
 `sha256(nda_text)` must equal `nda_sha256`. Staff read it from the IL pitch
 dashboard and `GET /api/confidential/signed-documents` (anonymous 401); a
 tampered file lists `intact: false` and `get()` refuses it. Any anchored
 signature (`_legal_doc_sign`, not a void) is sealed the same way
 (`store_signature`); the open-link NDA may later promote that attestation
 to the full text only when the digest matches. With `USE_DATABASE=true`
 the bytes also live in `signed_document_blobs` (SHA-256 checked on read;
 a different checksum is not written over the row). `document_use_ledger`
 appends `sent` / `signed` / `opened` / `used` / `revoked` / `deleted`
 (`PHINS_DOCUMENT_USE_LEDGER_PATH` or `database/document_use_ledger.json`,
 hash-chained, idempotent). Staff read both from the pitch dashboard
 **Signed documents** desk (plus/minus fold). The address book lists each
 link's recipient, URL, vaulted open password, status, and use count.
 `GET /api/confidential/shares` (staff) returns that password; the PBKDF2
 hash stays the verifier, and the password is absent from unlock responses
 and the public gate. With `USE_DATABASE=true` each link is a row in
 `addressed_links` (the JSON file is a cache). `sha256` is the canonical
 record; a mismatch is not served and is not overwritten. A use, revoke, or
 delete replaces that row only when the caller presents the digest it read.
 A link that exists only in the file is inserted once; a durable row is never
 replaced from the file, and rows are not deleted. `DELETE /api/confidential/shares/{id}` revokes.
 `POST /api/confidential/shares/{id}/delete` marks the row deleted. Neither
 call removes the share record, a sealed signature, or a ledger row, and a
 revoked or deleted link no longer opens. A broken chain
 is reported and blocks the next append. `GET /api/confidential/document-ledger`
 is staff-only (anonymous 401). Share viewers of a confidential
 page other than the business plan (which already has its own protected
 view) and the signed-copy HTML get `phins-capture-guard.js`.
- **Frishman meeting:** On the pitch dashboard, **Staff · Share links** lists
 the plan-filled `/frishman-deck.html` and `/frishman-deck.he.html` (NDA,
 reading copy; figures from `compute_plan`, nothing written), the six-slide
 `/internal/frishman-presentation.html` discussion prompts, and
 `/internal/frishman-meeting.html` (the written brief). Each opens only its
 own HTML. The media lab films the deck at `/admin-media.html#frishman-deck`:
 scene keys `uf-sNNpNN` / `uf-he-sNNpNN`, stores `frishman_deck_scenes` and
 `frishman_deck_scenes_he`, one 15-second spoken paragraph, seals separate
 from the investor and Swiss Re decks. Staff PDFs for the brief and the
 discussion prompts are rebuilt with
 `python3 scripts/build_frishman_meeting_pdfs.py` (Playwright + Chromium).
- **Link previews:** `GET /link-preview/<file>.png` (and
  `GET /link-preview.png?path=`) is a public 1200×630 card (navy/gold
  gradient, shield logo, document name) from `services/link_preview.py`.
  Served HTML and the confidential gate carry the same Open Graph tags.
  Preview crawlers (WhatsApp, `facebookexternalhit`, and the other unfurl
  bots) receive HTTP 200 with that card and the file name only — never the
  document — and the fetch does not open a share or set a cookie. That
  response is `public, max-age=300, s-maxage=0` with no `noindex` and no
  `Vary: User-Agent` (those three are what make WhatsApp drop the card).
  A browser that is handed the shell continues to the unlock page. The
  title is a known name or the name of a file that exists; an unknown path
  stays `PHINS`. `robots.txt` allows `/link-preview.png` and
  `/link-preview/`. The pitch-dashboard **Staff · Share links** card shows
  that card as the banner of a new link, and the new link and each
  address-book row have **Copy link with banner** (rich text for email:
  the card image and the link, never the password). The card address is
  built in the page as `/link-preview` + path + `.png`, the same as
  `image_path_for`. The Legal & Funding Center hub carries the letterhead
  banner (`.lc-banner`): its gradient and gold rule are the ones in
  `phins-document.css`, and the gradient stops are the card's palette
  (`tests/test_document_branding.py`).
- **Video agents (B8):** `REPLICATE_API_TOKEN` enables Replicate beside
 Gemini and Kling (Growth Agent and Video Agents). Optional
 `REPLICATE_VIDEO_MODELS` (comma-separated `owner/name`) and
 `REPLICATE_WEBHOOK_SIGNING_SECRET` (`whsec_…`; when unset the per-job
 callback token authenticates the webhook). Completed files are downloaded
 immediately and SHA-256 checksummed. `VIDEO_AGENTS_COMPLETION_MODE` (`webhook` default,
 `poll`; webhook resolves to poll without a `WEBHOOK_BASE_URL`),
 `VIDEO_AGENTS_POLL_TIMEOUT` (fail a job still in flight after this many
 seconds, default 1800), `MEDIA_WEBHOOK_REPLAY_WINDOW_SECONDS` (callback
 timestamp tolerance, default 300); polls ride the agent queue when
 `PHINS_AGENT_ASYNC` is on, and `rearm_media_video_jobs()` resumes
 in-flight jobs at boot. The storyboard editor
 (`services/storyboard_editor.py`, `/storyboard-editor.html`) is embedded on
 the media, growth, solutions, and video-agents surfaces. Each scene uses
 the selected engine's own duration (Veo 4/6/8, Kling 5/10, Kling v3 on
 EvoLink 3–15, Seedance up to 15). A photo-to-photo script starts on one
 sealed library photo and ends on the next; Kling and Seedance receive that
 next photo as the end frame. Solution outlines and Growth Agent storyboard
 lines are the narration. Scene 1 can still open on a chosen reference or a
 provider-generated picture; a chained scene opens on the previous ending
 screenshot. Rendering uses the growth-agent media job (Replicate by default;
 Kling, Gemini, or a later affiliated provider when that provider is selected
 and connected, and it is not swapped for another engine). A solution
 walkthrough send on the Growth Agent uses the selected video provider,
 provider model, library reference image, and completion mode. The prompt
 is that solution's sealed narration in full and does not name an
 eight-second length. The send asks the engine for its longest legal clip
 (Veo 8, official Kling 10, Kling v3/o1/o3 on EvoLink 15, Seedance 15).
 A different prompt is refused and the blueprint checksum is left as stored.
 Fresh defaults use every public bullet; a saved narration is not rewritten.
 Solution theaters play an assigned film to its own length.
 Sealed scene files join into one checksummed film that can be assigned to
 login, solutions, and disclaimer slots. A checksum mismatch is reported;
 library bytes are never rewritten to force a chain.
- **Investor deck lab:** Part II of the unified plan is filmed one paragraph
 at a time (`services/investor_deck_video.py`,
 `GET`/`POST /api/admin/media/investor-deck`). The spoken line is that
 bullet filled from the saved factor set (canonical when nothing is saved).
 A client prompt that differs is refused. Each scene is 15 seconds, so an
 engine whose clip is shorter is refused. Presenters are chosen from a
 fixed roster that spreads sex, age, and appearance. Charts and the founder
 portrait are the plan's own and are shown beside the clip; the generator
 is not asked to draw them. The film on `/pitch-dashboard.html` (unified
 plan card) and the Investor Deck Lab tab on `/admin-media.html` plays only
 scenes whose library video checksum matches and whose sealed line is still
 the current paragraph. A missing or stale scene is omitted and the next
 stored scene follows. The plan, its factors, and public placements are
 not written. `/investor-deck.html` presents the same Part II (13 slides)
 in the navy/gold letterhead. A library video combines with a slide only as
 a checksummed pointer in `investor_deck_slide_media`
 (`GET`/`POST /api/admin/media/investor-deck/presentation`); a mismatch is
 omitted and the library file is not rewritten. Playback in that response
 is the stored `/…` or http(s) address, or `/deck-media/{id}` when the only
 address is a `data:` URL. `GET /deck-media/{id}` is `Cache-Control: private, no-store`.
 A staff reader may stream a clip either deck already points at. An investor-deck
 share streams only that deck's clips, and a Swiss Re share streams only the
 Swiss Re scenes. The library record is not rewritten and
 the data URL is not copied into the JSON. The media dashboard loads the
 deck document with the staff bearer (`srcdoc`) because an iframe
 navigation does not send it; a failed plan read replaces “Loading the
 plan…”. A staff-unlock cookie may read the presentation when the bearer
 is absent. It cannot write. Slide video, watermark, and
 chrome seals share `_INVESTOR_DECK_LOCK` with scene seals, because a failed
 seal restores the whole design snapshot. The spoken line is the paragraph filled from the plan (`short_script`),
 including its figures. Nothing is added around that paragraph. The
 generator is not asked to draw charts or numerals. A sealed clip stays in
 the film only while that spoken line is still the current paragraph; a
 moved figure leaves the clip out and the library file is not rewritten.
 Both presentation pages choose which filmed scenes play (`hide` on the
 page URL, a scene key list). An absent list plays every scene whose seal
 still matches. The choice is not stored and does not rewrite a seal.
 On both pages a slide is one column: heading, then the chart, portrait,
 still, and film as `figure.deck-media` in `#deck-side`, then the
 paragraphs. Present shows `#deck-canvas` as a 1280×720 sheet scaled to the
 screen (`fitPresent` sizes the type and the media band until the slide
 fits; a refused fullscreen fills the window). It moves Previous, Next, and
 Present into the sheet footer and adds no control. `#deck-warn` is on the
 sheet. Chart SVG is `direction:ltr` (`render_svg`), so a Hebrew page does
 not move its labels.
 Hebrew is a second
 catalog (`?lang=he`, scene keys `he-sNNpNN`, store `investor_deck_scenes_he`).
 The spoken line is the Hebrew deck paragraph filled the same way. The prompt says to
 speak that line in Hebrew and not to translate it. English seals, campaign
 ids, and checksums are not rewritten. `/investor-deck.html` and
 `/investor-deck.he.html` are one confidential share scope with the read-only
 presentation API and `/api/investor-deck/founder-portrait` (the same processed
 portrait; the library file is not rewritten). Staff mint them from the pitch
 dashboard **Staff · Share links**. A deck link is always `nda_required` and
 freezes the saved factor set the way a plan link does. A share viewer gets
 `can_assign: false`. The lab and the write routes stay admin or media.
 An addressed deck link opens a reading copy in both languages
 (`confidential_access.investor_deck_share_html`,
 `data-phins-share-view="investor-deck"`): the language switch, Previous,
 Next, and Present (`INVESTOR_DECK_READER_CONTROLS`). The server removes
 the `data-phins-staff-only` blocks (combine-video selector, media,
 watermark and slide-look editor, filmed-scene picker, editing note) and
 the pitch-dashboard address before the page leaves. Any other control in
 the page markup closes the link with the error page. Staff who open the
 `?share=` address get that same page; the deck without it keeps the
 editor. Mark a new editing control on that page `data-phins-staff-only`.
 The Swiss Re Israel script sheet (`/reinsurer-deck.html?sheet=1`, Hebrew
 on `/reinsurer-deck.he.html`) films each open scene, or the whole sheet,
 through that same 15-second send (`POST /api/admin/media/reinsurer-deck/send`)
 and the same connected engines. The engine receives the filled paragraph
 only. A client prompt is not sent, a stored theme
 or library photo is left as sealed, and a viewer scenario is not filmed.
 Moving a reinsurance factor recomputes the slides and the spoken lines
 from `compute_plan` under that scenario's own hash; the saved plan factors
 are not written. The factor panel folds with −/+ and prints open. A filmed
 scene plays only while its sealed line is still the paragraph on screen, so
 a scenario whose figures have moved does not play a clip sealed to the plan.
 A reader who cannot assign sees the sheet as a script. A broken seal is
 reset on `POST /api/admin/media/reinsurer-deck` before the next send.
 The meeting deck is sent from the pitch dashboard **Staff · Share links**
 list in English and Hebrew (always `nda_required`, label required), so the
 link, its signature, and its uses are on the **Signed documents** desk
 under the deck's name (`link_preview._KNOWN_TITLES`; the Hebrew page is an
 alias with no file). An addressed meeting-deck link is the same reading
 copy as the investor deck (`confidential_access.reinsurer_deck_share_html`,
 `data-phins-share-view="reinsurer-deck"`, `deck_share_html` for either
 deck): the language switch, Previous, Next, and Present. The film
 selector, the script sheet and its toggle, the per-slide film script, the
 reinsurance factor panel, the lab, and the editing note are
 `data-phins-staff-only` and are removed before the page leaves; the lab
 script is loaded only for a reader who may film. A block named in
 `REINSURER_DECK_STAFF_BLOCKS` that is still on the page closes the link.
 The reading copy ignores factors and `sheet=1` in its address and shows
 the plan the link froze. The presentation API still computes a scenario
 for a share viewer who asks for a factor the link left adjustable; it
 writes nothing.
 Presenters are 35 or
 older, with red, blonde, brunette, and black hair in varied styles.
 Slideshow chrome is a separate service (`services/investor_deck_slideshow.py`):
 per-slide theme, gradient, transparency, and one embedded library image in
 `investor_deck_slide_chrome`, same pointer rule as landing, solutions, and
 login placements. A watermark background is a checksummed list of up to six
 library images in `investor_deck_watermark` on the same route; each image is
 shown only while its checksum matches, and a mismatch omits that image
 without rewriting the file. The deck page lists the library with
 `GET /api/media?brief=1` and can upload an image or video; the media
 dashboard tells that frame when the library changes. The media dashboard
 Investor Deck Lab embeds that page, and the pitch investor bar links it.
 Read access is staff plus media; only admin or media can attach a video,
 change the watermark, or edit a slide's look.
- **Admin AI Mic data desk:** `POST /api/admin/ai-bi/query` (admin or manager only) answers from the actuarial tables, `SimulationParams`, the ADL 3 remaining-life rows, the live books, and simulations already stored on the process. A missing rate is withheld. The desk does not draw a new portfolio or write a store. A question that needs a new run returns `planning` and names the existing tool (portfolio simulator, Monte Carlo evaluation, or the assessment center). The report window is `/admin-ai-report.html` (variants, JSON/Markdown/HTML download, English/Hebrew). Optional narration uses the assessment LLM and is dropped when it introduces a number.
- **BI analytics (B10):** `PHINS_BI_SNAPSHOT_DIR` also holds
 `materialized_views.json` (served by `/api/bi/*` when fingerprint, checksum
 and age < cache TTL all match); `PHINS_BI_REMATERIALIZE_DELAY_SECONDS`
 (debounce for the write-triggered `bi_materialize` queue job, default 5).
 `DatabaseDict.content_version()` / `add_write_listener` in
 `database/data_access.py` are the DB-mode write hooks; `mark_ledger_dirty()`
 is the in-memory one
- **Job queue:** `PHINS_DOC_ASYNC` (documents enqueue enrichment instead of
 inline processing; default off), `PHINS_AGENT_ASYNC` (agent routes answer
 202 + `poll_url`; default off), `PHINS_DOC_WORKER_CONCURRENCY` (base
 threads), `PHINS_JOB_WORKER_MAX_CONCURRENCY` (burst ceiling),
 `PHINS_JOB_WORKER_IDLE_POLLS`, `PHINS_DOC_WORKER_POLL_INTERVAL`,
 `PHINS_DOC_RETRY_SCHEDULE`, `PHINS_DOC_CLAIM_TIMEOUT`,
 `PHINS_WORKER_AGENT_JOBS` (standalone worker also drains agent jobs;
 default true)
- **Durable agent state:** `PHINS_AGENT_HYDRATE_TTL` (read-path refresh
 coalescing, default 1.5s; shared with AgentOS),
 `PHINS_AGENT_FULL_RESYNC_SECONDS` (full re-pull that reflects peer
 deletions, default 60)
- **OCR / evidence (B4, B1):** `PHINS_OCR_POOL_SIZE` (page fan-out, default
 2), `PHINS_OCR_CACHE_MAX_ENTRIES` (default 2000),
 `PHINS_EVIDENCE_FEATURE_CACHE_MAX` (default 4096)
- **Model shadow (B1):** `PHINS_AI_DRIFT_THRESHOLD` (p95 divergence, default
 0.25), `PHINS_AI_DRIFT_WINDOW` (200), `PHINS_AI_DRIFT_MIN_SAMPLES` (20),
 `PHINS_MODEL_DIR` (registry artifacts; none by default)
- **Pension parsing (B5):** `PHINS_PENSION_STREAM_MIN_BYTES` (iterparse
 threshold, default 8 MiB; `0` streams everything),
 `PHINS_PENSION_PARSE_CACHE` (default true), `PHINS_PENSION_PARSE_CACHE_MAX`
 (process LRU and durable row bound, default 128)
- **Customer messaging (B6):** `PHINS_CUSTOMER_DAILY_MESSAGE_CAP` (WhatsApp +
 SMS per customer per UTC day, default 5, `0` disables),
 `PHINS_CUSTOMER_MESSAGING_CONSENT_ENFORCED` (default on; off skips only the
 consent check for relational copy — an explicit opt-out and the cap still
 apply)
- **MGA book lock:** `PHINS_MGA_BOOK_LOCK_WAIT_SECONDS` (how long a
  remittance, trust, cession or premium-tax change waits for the lease
  before 503 `mga_book_busy`, default 10, 0–120),
  `PHINS_MGA_BOOK_LOCK_TTL_SECONDS` (how long a lease lasts without a book
  write or renewal before another instance may take it, default 30, 1–600)
- **Money unit of work (U12):** `PHINS_MONEY_UOW_WAIT_SECONDS` (how long a
  unit waits for the platform-ledger chain, and on PostgreSQL for a locked
  row, before 503 `money_unit_failed`; default 10, 1–120)
- **Wallet withdrawal:** `PHINS_WITHDRAWAL_RETENTION_DAYS` (days a filed
  health wallet withdrawal is held for customer relations before payout,
  default 3, range 0–14)
- **Money Gate (U4):** `PHINS_MONEY_GATE` (`1`/`0`; default on outside
  `PHINS_TEST_MODE`). Withdrawal release, agent commission settle, and
  `POST /api/claims/pay` refuse with 409 `{error, failed_checks[]}` when
  critical unified/reconcile checks are red. Admin break-glass needs a
  reason and a forensic `finance.money_gate_break_glass` ledger event first
- **Accounting journal (U5):** `PHINS_ACCOUNTING_JOURNAL_MODE`
  (`off` / `dual` default when DB is up / `db`). Every
  `AccountingEngine` ledger post inserts a sealed
  `accounting_journal_entries` row keyed by bill (+ optional `ledger_tx`)
  with a `:gN` suffix after each reverse so resplit can rebook; allocation
  ids are content-addressed (engine + cash subject + generation). Sealed
  payloads omit process-local fields (`entry_no`, running `balance`,
  timestamps). `post_allocation` rolls back `POSTED` when the journal
  refuses mid-post. Boot hydrates the journal before ledger-cash
  reconstruct. `db` mode refuses the memory post when the durable write
  fails; dual still fails closed on idempotency/checksum clashes
  (transient `journal_unavailable` only keeps the memory post)
- **Books-tied certificate (U6):** once per UTC day after Money Gate
  critical checks are green, append sealed `finance.books_tied`
  (`BOOKS-TIED-{day}`) via `services/erp/books_tied.py`. Serve boot always
  issues today's cert (when green) and arms an in-process daily timer
  (`start_inprocess_daily_clock`); when the agent queue is on,
  `ensure_daily_clock` also enqueues the durable `books_tied_daily` row.
  Evidence only — never rewrites books. `PHINS_BOOKS_TIED_REQUIRE`
  (default on outside `PHINS_TEST_MODE`) folds cert freshness into
  high-value authorize (`wallet_withdrawal.release`,
  `agent_commission.settle`, `claim_payout`); a freshness-check crash
  fails closed like a missing cert. Prefer today's seal; a prior-day
  seal still counts within `PHINS_BOOKS_TIED_MAX_AGE_HOURS` (default 36)
  so the UTC midnight→clock gap does not refuse payouts. A failed daily
  issue retries after `PHINS_BOOKS_TIED_RETRY_SECONDS` (default 300).
  Accountant badge: `GET`/`POST /api/admin/cashflow/books-tied` on
  `/cashflow-integrity.html`
- **Delivery bidding (B11):** `PHINS_DELIVERY_SLA_TICK_SECONDS` (SLA clock
 interval for closing elapsed bidding windows, default 60)
- **Admin desk:** an admin saves a mailbox password once on
  `/admin-desk.html`. The value is Fernet-encrypted in
  `PHINS_ADMIN_DESK_MAIL_VAULT_PATH` (else the Railway volume, `/data`, or the
  temp dir) and is not written on the mailbox record. A vault that cannot
  encrypt refuses the save. `PHINS_ADMIN_DESK_MAIL_ASAF` (and
  `PHINS_ADMIN_DESK_MAIL_ACTUARY`, `_UNDERWRITING`, `_CLAIMS`, `_ACCOUNTANT`,
  `_COMPLIANCE`) remain an optional env credential; the name is stored on the
  binding, the value is not. A mailbox stays disabled until one of those is
  set and an admin enables it. `GODADDY_API_TOKEN` (or `GODADDY_PAT`, or
  `GODADDY_API_KEY` + `GODADDY_API_SECRET`) is read-only: domain ownership,
  `GET /v1/email/mailboxes`, and eligibility. The desk does not create a
  mailbox. Microsoft 365 mail keeps the saved password in the vault and does
  not send it to IMAP. GoDaddy Email / Titan logs in once at
  `imap.secureserver.net:993`. Send stays refused until a provider adapter
  is connected. Share-to-desk is a direct channel among associate desks
  (admin, development, actuary, underwriting, claims, accountant, compliance).
  A share is checksummed and immutable; an acknowledgement is a second record.
  The next move is read from intact diary rows and unanswered shares and does
  not write the ledger. Customers and the regulator stay on the pipeline map
  and do not receive those shares. `/cyber-security.html` reads
  `unauthorized_use` on `GET /api/security/dashboard` (denial ring, login
  bursts, malicious-attempt count) and `books_posture` from
  `services/cyber_books_posture.py` (Money Gate, books-tied, period close,
  trust, kernel pins, ledger chain). A stage that cannot be read is `down`.
  That read writes nothing. The desk page is `/admin-desk.html`.
- **Vault documents:** `PHINS_VAULT_MODE` (`off` keeps upload records in
  process memory and the bytes on disk only; any other value, or unset, keeps
  them in the database whenever it is on). `PHINS_DOCUMENT_STORAGE` is then
  a cache that is refilled from the database. The database copy is
  encrypted with the vault key (`PHINS_ENCRYPTION_KEY` or the platform
  keyring); with no key an upload is refused. The cache file is plaintext. When the server has fallen back to memory after a
  database failure, uploads are not durable until it is restarted
- **Vault model reader:** `PHINS_VAULT_MODEL_ENDPOINT` (OpenAI-compatible
  chat-completions address; `http://` only for `127.0.0.1`, `localhost` or
  `::1`, otherwise `https://`), `PHINS_VAULT_MODEL_NAME`. The reader is off
  unless both are set. `PHINS_VAULT_MODEL_API_KEY` (optional; no
  `Authorization` header when empty), `PHINS_VAULT_MODEL_TIMEOUT` (seconds
  per request, default 300, 5–3600), `PHINS_VAULT_MODEL_MAX_TOKENS` (reply
  cap, default 4000), `PHINS_VAULT_MODEL_BATCH_LINES` (lines per request,
  default 60, 5–400). The runtime must honour `response_format` of type
  `json_schema`. Calls go through the external-call gateway (budget,
  breaker, retry) as agent `vault_model_reader`; they are kept out of its
  response cache, so document lines are not held there and a second try
  asks the model again
- **Transcription:** `PHINS_TRANSCRIPTION_PROVIDER`
 (`openai_compatible`|`disabled`), `PHINS_TRANSCRIPTION_ENDPOINT`,
 `PHINS_TRANSCRIPTION_API_KEY`, `PHINS_TRANSCRIPTION_MODEL`
- **Advisory LLM:** `PHINS_ASSESSMENT_AI_ENABLED`, `PHINS_ASSESSMENT_AI_ENDPOINT`,
 `PHINS_ASSESSMENT_AI_API_KEY`, `PHINS_ASSESSMENT_AI_MODEL`,
 `PHINS_LLM_ESCALATION_MODEL`, `PHINS_AI_ACCEPT_THRESHOLD`,
 `PHINS_AI_REVIEW_THRESHOLD`, `PHINS_LLM_VALIDATION_RETRIES` (schema-invalid
 structured replies re-asked with the errors appended, default `2`, then
 deterministic fallback), `PHINS_ASSESSMENT_NARRATIVE_PROMPT_VERSION` (pin
 the narrative prompt, e.g. `1` for free-text v1; default = latest v2)
- **AI cost prices:** `PHINS_AI_PRICE_INPUT_PER_MTOK`,
 `PHINS_AI_PRICE_OUTPUT_PER_MTOK`, `PHINS_AI_PRICE_PARSE_PER_PAGE`,
 `PHINS_AI_PRICE_TRANSCRIPTION_PER_MIN`
- **External-call gateway** (`services/external_call_gateway.py`; every LLM,
  transcription and video-provider HTTP call goes through it):
  `PHINS_AI_DAILY_CALL_BUDGET`, `PHINS_AI_DAILY_TOKEN_BUDGET` (per
  customer/agent/UTC day, `0` = unlimited; over budget raises
  `BudgetExceeded` before the provider is contacted and records a
  `blocked=true` usage row), `PHINS_GATEWAY_CACHE_TTL` (seconds, default
  `3600`, `0` disables the response cache), `PHINS_GATEWAY_MAX_RETRIES`
  (default `2`; media `submit` is never retried),
  `PHINS_GATEWAY_RETRY_BASE_SECS`, `PHINS_GATEWAY_RETRY_CAP_SECS`,
  `PHINS_GATEWAY_CB_FAILURE_THRESHOLD`,
  `PHINS_GATEWAY_CB_RECOVERY_TIMEOUT_SECS`; state is visible under
  `gateway` in `GET /api/admin/ai-agents/health`
- **Auto-pay:** `PHINS_DEFAULT_AUTO_PAY_CARD_NUMBER`,
  `MONTHLY_AUTO_PAY_COMMAND_TOKEN`
- **AutoPilot trading safety:** `PHINS_TRADING_HALT` (operator kill switch;
  read on every execution, cannot be lifted via the API),
  `PHINS_TRADING_AUDIT_REQUIRED` (`auto`|`true`|`false`; `auto` fails closed
  whenever the broker reports a live connection),
  `PHINS_TRADING_GLOBAL_DAILY_LOSS_PCT` (default `0.05` of portfolio),
  `PHINS_TRADING_GLOBAL_DAILY_LOSS_ABS` (currency amount, `0` = off);
  runtime halt/resume/promote via `/api/terminal/autopilot/{halt,resume,promote}`
- **Trading terminal access:** `TERMINAL_ACCESS_KEY` (legacy
  `INVESTMENT_AI_ACCESS_KEY`) opens the `/api/terminal/*` read routes, the
  backtest, and the AutoPilot halt. Every POST that sends an order or a
  money instruction to the broker, creates, runs or controls a bot, lifts a
  halt, or promotes a strategy version is in `ADMIN_SESSION_POST_ROUTES`
  (`services/terminal_access_service.py`) and needs an admin session as
  well; it is refused (401 no session, 403 not admin) before the key is
  read. Add a new order route to that set
  (`tests/test_autopilot_safety_routes.py` compares it with the handlers)
- **Market data (Alpaca and the public sources):** `ALPACA_API_KEY`,
  `ALPACA_SECRET_KEY` (or `ALPACA_API_SECRET`), and `ALPACA_PAPER` are the
  whole broker configuration; `ALPACA_ENABLED` and `ALPACA_BASE_URL` are not
  read by the client. `TradingPlatformService.get_bars`, `get_crypto_bars`,
  and `get_historical_bars` with no `start` return the latest `limit` bars,
  oldest first. They ask Alpaca newest first (`sort=desc`), because a page is
  filled from the start of the window in the order asked for; a new bars call
  must do the same or `bars[-1]` is weeks old. A crypto pair is sent as
  written (`BTC/USD`), never pre-encoded. `get_connection_status` reports
  keys (`connected`), the trading API (`alive`), and the market-data API
  (`data_alive`, `data.stocks`, `data.crypto`) apart. `MarketDataService`
  (`services/market_data_service.py`) is the quote source for the savings,
  algo, and investor pages: crypto from CoinGecko, currencies from the ECB
  fixing, securities from Alpaca, then Alpha Vantage, then Stooq. A quote
  dated more than `MAX_QUOTE_AGE_DAYS_BY_CLASS` back is `status: "stale"`,
  is not in `prices`, and does not become the last good price. Pages and the
  portfolio price book read `prices`; a new consumer of `quotes` must check
  `status`. Stooq's keyless quote address answered 404 on 13 Dec 2026, so
  a true index (`^SPX`, `^DJI`, `^NDX`) has no source and is listed under
  `unknown`. A Stooq failure pauses that source for `STOOQ_PAUSE_SECONDS`
  (`integrity.providers_paused`), so a page is not held for one timeout per
  symbol. An account Alpaca does not return (`connected: false` from
  `get_account`) is not an empty account: `reconcile_integrity` answers
  `not_checked`, `get_pretax_balance_sheet` answers
  `{error, connected: false}` with no asset lines, and `get_bi_analytics` /
  `ai_optimize_portfolio` answer `{error}`. The terminal integrity tab draws
  the balance-sheet cards only when that response read the account. The
  scanner footer names the bars those reads used (`Alpaca bars` for
  `alpaca_live`, `Alpha Vantage bars` when the copilot used that fallback)
  and counts symbols that returned an analysis. Tests in
  `tests/test_market_data_service.py`,
  `tests/test_trading_platform_service.py`, and
  `tests/test_trading_terminal_static_integrity.py`.
- **Customer trade price:** a customer's own buy or sell
  (`POST /api/savings/invest`, `/api/savings/sell`, `/api/portfolio/trade`,
  `/buy`, `/sell`, and the manual `/api/algo/trade`) is priced from
  `MarketDataService.trade_quote` and from nothing else. That is a quote
  with `status: "ok"` and a positive price that the market made now: a
  security or a currency quote dated today (UTC), a crypto quote at most
  `MAX_TRADE_QUOTE_AGE_SECONDS` (900) old. The close of an earlier
  session is still shown on the dashboards and does not fill a trade
  (`earlier_session`), so a security is not traded on a weekend or before
  its first quote of the day. Anything else, a failed read included, is
  refused with 503
  `{success: false, error, code: "no_live_price", symbol, reason}`
  (`no_live_price`; `last_price_date` when there is an older price), and no
  cash, holding, order, or ledger row is written.
  The tracker refuses a buy the balance cannot cover and a sale with no
  position before a quote is read, and checks both again under the
  customer's locks once it is read; the savings routes do the same for an
  asset that is not offered and a sale the holding cannot cover. The trade
  row keeps what it
  was priced from (`quote_stamp`: `price_source`, `price_date`,
  `price_time`, `price_read_at`). `GET /api/portfolio/price` answers 503
  for a symbol with no live quote, and tracker positions are marked to live
  quotes or keep their last price (`price_status: "held"`). Bots and
  `/api/algo/rebalance` pass no quote and still read the price book. Route
  a new customer trade through `customer_trade_quote` in
  `web_portal/server.py`; do not price one from `MARKET_DATA`. A read that
  finds no quote is held in the 30-second quote cache, so a retry inside
  that window is refused as well. Tests in
  `tests/test_market_data_service.py`, `tests/test_savings_writer_alignment.py`,
  and `tests/test_algo_trading.py`.
- **Algo order that was not executed:** `POST /api/algo/trade` answers an
  order the savings account did not take (no such account, not enough
  cash, nothing held to sell) with 400 `{success: false, error, order}`
  and writes nothing for it: no profit-history row, investment row,
  unified ledger row, NFT seal, or algo balance move. The order stays on
  the order list as `failed` with `failure_reason`, and the algo page shows
  it as "Not executed". `UnifiedBalanceService.record_algo_trade` refuses
  an order whose `status` is anything but `executed`, and an order id the
  order list (`algo_trading_service.orders`) holds with any other status
  or for an order with a different side, symbol, or quantity, whatever the
  caller sent, so the bot cycle route and `/api/balance/record-algo-trade`
  do not record one either. An order with no status that is not on the
  list is recorded as before. Rows written
  for failed orders before this rule are on the append-only ledger and are
  not rewritten.
- **Algo balance row, one per order:** `record_algo_trade` refuses an order
  id that already has an `algo_trade_{side}` row on the ledger
  (`AlgoOrderAlreadyRecorded`); the check and the write are one locked
  step, under the customer's algo lock (`algo_credit_lock`, the one a
  transfer to the algo balance holds). The row is written first and the
  balance moves after it, onto the record the balances hold at that
  moment, so a row that cannot be written leaves nothing to take back and
  a balance moves only when the row that records the move exists. A
  balance record with a missing or non-numeric field is refused before the
  row. `create_order` does not give out an id the order list already
  holds: a second order with the same second and draw gets `-2`, `-3`.
  `POST /api/balance/record-algo-trade` writes that row for an executed
  order that does not have one (for example after `ledger_recorded: false`
  on a trade). It needs the owning customer's session
  (`_enforce_customer_write`, no staff; 401 signed out). The body names
  `customer_id` and `order_id` (or `order_data.order_id`); the symbol,
  side, quantity, price, status, and P&L are read from the order list
  (`record_listed_algo_order`) and never from the body. The session is
  checked before the order is looked at. 400 with no order
  id or for an order that was not executed, 404 when the order is not on
  the list or was placed on an account the caller does not hold (one
  answer for both), 409 when the order already has its row, 503 with no
  order list. The order list is stored with the ledger snapshot (see
  "Savings accounts and the algo order list are stored"), so the route
  still finds the order after a restart.
- **Savings accounts and the algo order list are stored:** the ledger
  snapshot (`phins_ledger_data.json` and its database copy) carries
  `savings_accounts` and `algo_orders`, one sealed record each:
  `{format, record, sha256}`, where `record` is the dataclass as JSON
  (`seal_book_record` in `services/investment_portfolio_service.py`,
  formats `phins-savings-account/1` and `phins-algo-order/1`). Boot puts
  them back into `portfolio_service.accounts` and
  `algo_trading_service.orders` (`_apply_loaded_trading_records` in
  `load_ledger_data` and again in `sync_loaded_algo_data`). A record
  already in the service is kept. A record that is not a sealed record,
  has another format, fails its checksum, sits under another id, does
  not decode to the same values (a field this version would drop counts),
  or holds another type than the dataclass declares (`matches_type`:
  text, a flag, or nothing where a number is kept; a whole number is a
  number) is not applied: it is kept as read in `withheld_accounts` /
  `withheld_orders` and every save writes it back unchanged. A withheld
  account id is not opened again (`SavingsAccountWithheld`, 409 on
  `POST /api/savings/create-account`) and a new order never takes a
  listed or withheld id. A section read while its service is missing
  stays in `_unapplied_trading_records` and is written back as read.
  `/api/health` `persistence.trading_records` gives counts only
  (`state` `intact` / `withheld` / `unapplied`). Writers
  (`create_savings_account`, `deposit`, `withdraw`, `invest`,
  `sell_asset`, `create_order`, `execute_order`) run under one
  `book_lock` (`@writes_book`); the export takes the same lock, so an
  order is stored with the position it moved. The savings and algo trade
  routes save before they answer (`_store_trading_records`). The
  periodic save and the shutdown flush compare the records with the
  snapshot last loaded or saved (`_trading_records_changed`, a digest of
  the two sections), so a change no request saved is stored whoever made
  it: a bot, or a route that sets an account field directly. The price
  mark a portfolio read refreshes on a held asset (`current_price`) is
  left out of that comparison (`savings_account_mark`), so a read alone
  does not make an idle process save; it is stored with the record the
  next time anything else changes. Mark a new
  writer `@writes_book`, and take `book_lock` around a change of more
  than one field. A route that changes an account itself holds
  `_trading_book_lock()` for the whole change (cash taken across a
  customer's accounts and its return, a deposit taken back with its
  transaction row, a position booked with the cash the route takes for
  it), so a snapshot does not store half of it. Do not save while
  holding it: the save takes the persistence lock first and the book
  lock second. A change that spans this book and another store (the
  investment row, the health wallet, the algo balance) is still more
  than one stored step. Trading bots and the
  profit engine's history are still memory only. The sections are this
  process's books: two server instances do not share them. Tests in
  `tests/test_savings_writer_alignment.py`.
- **Invested deposit:** `POST /api/unified-payment/deposit` with
  destination `investment` and `POST /api/customer/investment/deposit`
  invest the amount by the customer's index, bonds, and crypto mix through
  `credit_invested_deposit` in `services/savings_pipeline_service.py`. The
  position grows by the amount and the unallocated cash does not move. A
  row with `balance_is_unallocated_cash` takes the amount on the three
  holdings only; an older row, whose `balance` is the position, takes it
  there with the parts inside. The parts are whole cents that add up to
  the amount (`split_invested_amount`); a mix that is not three percents
  from 0 to 100 summing to 100 is divided 60/30/10. The reply's
  `destination_new_balance` / `account_balance` is the position. On a
  flagged row the money invested this way is not cash, so a transfer out
  of `investment`, which debits `balance`, does not take it. Use the
  helper for a new writer that invests a deposit; do not add the amount
  to `balance` and to the holdings yourself. The added deposit records
  the amount that was credited, in whole cents, and refuses (400) one
  that credits nothing. `POST /api/unified-payment/deposit` refuses (400)
  an amount that is not from 1 to 1,000,000 before it debits a source;
  the test is `1 <= amount <= 1000000`, because a NaN is neither below 1
  nor above the cap.
- **Algo order side:** an order is a `buy` or a `sell`. `create_order`,
  `POST /api/algo/trade` (400 `side must be buy or sell`), and
  `record_algo_trade` settle the side to lowercase and refuse anything
  else, because `execute_order` sells whatever is not exactly `buy`.
- **Algo row keeps its order:** the `algo_trade_{side}` and
  `algo_manual_trade` rows of a new order carry `order_status`,
  `account_id` (the savings account), `order_executed_at`, and
  `order_status_source: order_list` (`algo_order_stamp`). The values are
  read from the order list when the row is written, never from the caller,
  and the row's NFT seal covers them. A row for an order that is not on
  the list carries none of them. The trade row also carries
  `balance_updated` (whether the customer had an algo balance to move).
- **Algo order trail:** `GET /api/admin/cashflow/algo-order-trail` (admin,
  accountant, actuary; `customer_id`, `class`, `page`, `page_size`) lists
  each algo order with the ledger rows it left (`algo_trade_buy`,
  `algo_trade_sell`, `algo_manual_trade`), their NFT seals, and what those
  rows moved on the algo balance (`algo_order_trail` in
  `services/unified_balance_service.py`, route in `web_portal/api_finance.py`,
  panel `algo-order-trail.js` on `/cashflow-integrity.html`). It writes
  nothing: a row, a seal that does not verify, and the stored balance are
  reported as they are. `class` is `failed_order`, `filled`, or
  `unconfirmed`. The order list on this process decides when it holds the
  order (`evidence.reason` `order_on_hand`). For an order the list does not
  hold (one placed before the list was stored, or a stored record that was
  withheld) the status the row kept decides (`row_status`), and only
  when it came from the order list, the seal is the current kind and
  verifies, and the seal's metadata equals the row's; otherwise the order
  is `unconfirmed` (`status_not_sealed`, `status_not_from_order_list`,
  `row_statuses_differ`). A row from before rows kept a status stays
  `unconfirmed` and nothing is inferred for it. A balance move is counted
  only when the row records it (`balance_updated: true`). A row that does
  not record it is totalled apart under `move_not_recorded`, as the move
  the writer of the time made for that side (a side that was not lowercase
  was booked as a sale). `without_failed_orders` is the stored balance
  less the recorded moves of the `failed_order` rows, and is absent while
  one of those rows leaves its move open
  (`without_failed_orders_if_rows_moved` is then the conditional figure);
  both are figures only. Do not use `executed` as a query value on this
  route (see `detect_sql_injection`).
- **Regulation viewer:** username `regulator`, role `regulator`. Demo
  password `regulator123` works until `PHINS_REGULATOR_PASSWORD` is set or
  the password is changed in the regulation view. `GET /api/regulator/outline`
  is the sealed book; admin and actuary may read it from their dashboard
  headers. The regulator role cannot call other APIs or write, except its
  own credential change and `GET`/`POST /api/regulator/inquiries` (one open
  inquiry per outlined subject). The thread is stored in `agent_artifacts`
  as `regulator_inquiry` / `inquiry`, and the same write files a Business
  Relations row (`audience` `regulations contact`, organization
  `capital markets authority`, interest `regulator:<subject>`). Full name
  and email are required; those two stamps cannot be overridden. Staff mail
  and the acknowledgement to the contact email use the Business Relations
  notification path. The public form cannot submit that audience. Outline
  totals reconcile to
  `compute_unified_financial_metrics` and are refused if an identifier
  survives redaction (`services/regulator_outline.py`,
  `services/regulator_inquiries.py`, `docs/regulator_view.md`).
- **Security:** `SESSION_SECRET_KEY`, `PHINS_ENCRYPTION_KEY`,
  `PHINS_ENFORCE_SECRET_POLICY`, `PHINS_EMERGENCY_UNLOCK_KEY`,
  `ALLOW_LEGACY_DEMO_PASSWORDS`
- **Cyber crisis drop / autopilot:** admin Login Activity on
  `/cyber-security.html`. `POST /api/security/crisis/drop-all/request` then
  `.../confirm` with the OTP service (`crisis_lockdown`, one use). The drop
  advances a checksummed session generation and closes every open session,
  including the admin who confirmed it. Customer, policy, claim, and billing
  records are only fingerprinted. A broken crisis journal refuses the drop
  until an admin reseals it. `PHINS_CRISIS_OTP_EMAIL` is the code address
  when the admin username is not an email. `PHINS_CYBER_CRISIS_DIR` holds
  the generation file, journal, and autopilot chain. Autopilot
  (`GET`/`POST /api/security/autopilot`, mode `assess` or `off`,
  `PHINS_CYBER_AUTOPILOT_CADENCE_SECONDS`, `PHINS_CYBER_AUTOPILOT_THREAD`)
  is a read-only 24/7 pipeline assessment and does not close sessions.
  With the database on, the generation is also an `agent_artifacts` row
  (`cyber-crisis-session-generation`) so other instances see the drop.
- **Customer identity (personal ID + nationality):**
  `PHINS_IDENTITY_REQUIRED` (strict gate on applications/claims; defaults
  on except under `PHINS_TEST_MODE`), `PHINS_IDENTITY_HASH_KEY` (explicit
  lookup-hash key; otherwise the platform keyring mints one),
  `PHINS_KEYRING_PATH` (key file for no-database deployments),
  `PHINS_IDENTITY_ALLOW_PLAINTEXT_VAULT` (dev-only; when no vault key can be
  resolved at all the service refuses to store an ID, 503
  `identity_vault_unavailable`)
- **Integrations:** `PLAID_*`, `STRIPE_*`, `ACH_*`, `ALPACA_*`, `COINBASE_*`,
  `IB_*`, `WEBHOOK_BASE_URL`, `ALPHA_VANTAGE_API_KEY`

Operational notes:

- `web_portal/server.py` defaults `PORT` to `8000`
- when `PORT` is provided, `HOST` is set to `0.0.0.0`; otherwise local runs use
  `127.0.0.1`
- `Dockerfile` is multi-stage on `python:3.12-slim`, healthcheck hits
  `/api/health`, entrypoint is `./scripts/entrypoint.sh serve`
- `render.yaml` includes a cron service `phins-monthly-auto-pay`
  (`./scripts/entrypoint.sh cron`, daily `15 6 * * *` catch-up; due day is
  the 1st and a missed 1st still collects without a second cash posting).
  Statement bills are the quoted installment (monthly, quarterly at 3% off,
  or annual on the policy anniversary); auto-pay and outstanding-bill
  repair settle each cycle exactly once, and `payment_setup.auto_pay=false`
  (or `billing.auto_pay=false`) is honored before any charge or notification
- `entrypoint.sh db-init` refuses to seed demo data when
  `PHINS_ENVIRONMENT=production` (forces `POPULATE_DEMO_DATA=false`)

## 8) Testing Playbook

Run the smallest useful test set first, then broaden if risk is moderate/high.

Useful commands:

```bash
python3 web_portal/server.py --test
python3 validate_system.py
python3 check_database_connection.py
bash quick_smoke_test.sh
pytest tests/test_api_integration.py
pytest tests/test_database.py
pytest tests/test_billing_engine.py
pytest tests/test_accounting_engine.py
pytest tests/ -q --tb=line
bash RUN_ALL_TESTS.sh
python3 scripts/run_agent_eval.py golden            # agent golden sets (CI gate)
python3 scripts/run_agent_eval.py golden --update   # deliberate fixture refresh; review the diff
python3 scripts/run_agent_eval.py replay ai_automation_controller --decisions log.json
python3 scripts/build_business_plan.py --check   # unified business plan HTML/Markdown up to date?

# U3 DB financial CI (Postgres in GitHub Actions; SQLite locally is an OK proxy)
USE_DATABASE=true USE_SQLITE=true PHINS_FIDUCIARY_MODE=dual pytest \
  tests/test_financial_unification.py tests/test_cashflow_unified_report.py \
  tests/test_balance_sheet_integrity.py tests/test_money_flow_integrity.py \
  tests/test_wallet_withdrawal.py \
  tests/test_accounting_engine.py tests/test_premium_flow_reconciliation.py \
  tests/test_mga_books_durable.py tests/test_money_unit_of_work.py \
  tests/test_money_api_uow.py -q
```

Important test harness facts:

- **DB financial CI (U3):** `.github/workflows/db_financial_ci.yml` runs the
  money suites above with `USE_DATABASE=true` against a Postgres service and
  `PHINS_FIDUCIARY_MODE=dual` (installs `requirements-dev.txt` so pytest is
  present). Root pytest still defaults to in-memory; both paths must stay
  green. `DatabaseDict` fills required create defaults only under
  `PHINS_TEST_MODE`, seeds missing FK parents in that mode so Postgres
  matches in-memory fixture order, seals non-column keys in `extra` (also
  listed in `_UPGRADE_NEW_COLUMNS`), write-throughs `store[id][k]=v` (and
  one nested dict level; rolls nested+parent proxies back if persist
  fails), and fails closed when a create cannot land. Fiduciary unit
  tests stay in `tests/test_fiduciary_store.py` (U2), not this job.
- **Root `conftest.py`** starts an embedded `ThreadingHTTPServer` on
  `127.0.0.1` with `PortalHandler`; sets env defaults
  (`USE_DATABASE=false`, `USE_SQLITE=true`, `PHINS_TEST_MODE=true`). Under
  `USE_DATABASE=true` it also clears `DatabaseDict` portal stores between
  tests (claims/billing before policies/customers) so fixed ids do not collide.
- Port selection: honors a `TEST_PORT` env override, prefers `8000`, and
  falls back to a free kernel-assigned port if `8000` is busy; the bound
  port is published via `TEST_PORT` and `TEST_BASE_URL`, so tests should
  read `TEST_BASE_URL` rather than hardcoding `http://localhost:8000`
- Tests that mark a port as initialised (`_TEST_PORTS_INITIALIZED.add(...)`)
  or open raw sockets must derive the port from `TEST_PORT`, never `8000`
- Self-hosted `ServerThread`/`HTTPServer` helpers inside tests bind port `0`
  and read the kernel-assigned port from `server_address`; do not add fixed
  `80xx` ports
- Persisted state is redirected per session so runs never dirty the checkout:
  `PHINS_ACTUARIAL_STATE_PATH` (central pricing snapshot) and
  `PHINS_INVITATION_CODES_PATH` (temp copy of
  `database/invitation_codes.json`) point at `/tmp` files removed at
  session end; `PHINS_BI_SNAPSHOT_DIR` likewise
- The actuarial store is a process-wide singleton; a test that promotes a
  rate table or config must restore it (`reset_tables_to_default`,
  `update_config` back) or use an isolated `ActuarialTablesStore()`
- **`tests/conftest.py`** only adds `sys.path` and sets `PHINS_TEST_MODE`; it
  does **not** start the server
- Tests reset in-memory portal state between cases (clears `POLICIES`,
  `CLAIMS`, `CUSTOMERS`, `SESSIONS`, `BILLING`, etc.)
- Options wheel service and document processing service are also reset per test
- `ThresholdConfig` (`services/ai_threshold_config.py`) and `AIDecisionLog`
  are process-wide singletons; a test that promotes a segment must restore
  the snapshot (`cfg.export()` before, `cfg.import_(snap)` after) or clear
  the log it appended to
- Golden fixtures only freeze the keys listed under `expected`; adding output
  keys never breaks one, changing a frozen value does — update the fixture
  in the same PR as the behaviour change and say why
- `web_portal/static/business-plan.html` and
  `investor-docs/phins-unified-business-plan.{md,pdf}` are generated, never
  hand-edited: `tests/test_business_plan.py` compares the committed files to
  a fresh `render_html` / `render_markdown`. Because the technology section
  is a live repository census, adding a `services/*.py` module or a
  `tests/test_*.py` file (as well as any factor or narrative change) requires
  `python3 scripts/build_business_plan.py` followed by
  `python3 scripts/generate_investor_pdfs.py --only unified-business-plan`
  in the same PR. Charts never carry their own numbers: every series in
  `business_plan_charts.chart_specs` is read from the plan dict, so a factor
  change re-renders them (the page fetches `?charts=1` and swaps the SVG).
  `RESEARCH_SOURCES` must stay identical to the pitch-dashboard
  `sourceRegistry`; the test parses both
- 327 test files under `tests/`, 11 root-level `test_*.py` files

Docs-only changes usually do not need tests, but they do require verifying that
referenced files, commands, paths, and ports still exist.

## 9) Common Pitfalls

- Fixing only the database path can leave in-memory HTTP flows inconsistent; if
  a feature exists in both modes, check both code paths before finishing.
- Repository or schema changes can require matching updates in seeds,
  initialization, or migration helpers.
- Route changes may need updates in `web_portal/server.py` **and** one or more
  of the API extension modules; verify actual wiring rather than assuming.
- Handler initialization, port assumptions, or shared module state can break many
  tests because pytest starts a real embedded `PortalHandler` server.
- `supplier_repository.py` and `marketplace_repository.py` each bundle many
  repository classes (suppliers/invitations/offers/orders/documents/ledger,
  and wallet/payments/journal/settlements/claims/outbox respectively);
  changes there can have a wide blast radius.
- Hardcoding `http://localhost:8000` in tests breaks parallel or busy-port
  runs; read `TEST_BASE_URL` instead.
- The two `conftest.py` files (root vs `tests/`) serve different purposes;
  putting server setup in `tests/conftest.py` will not apply to root-level
  test files.
- `detect_sql_injection` in `web_portal/server.py` matches substrings such as
  `EXECUTE`, `UPDATE `, `DROP TABLE`, `--` in query-string values and logs a
  "SQL Injection Attempt" (which can trip the client-IP block and fail every
  later test in the session). Do not name a status/enum value or query
  parameter after one (AgentOS payouts use `settled`, not `executed`).

## 10) Security and Reliability

- Avoid exposing PII, tokens, secrets, or sensitive logs.
- Use defensive numeric conversion and status normalization helpers where
  appropriate.
- Preserve graceful fallback behavior for external dependencies.
- A request amount is a finite number. Python reads `NaN`, `Infinity` and
  `1e999` in a JSON body, and the text `"nan"` / `"inf"` through `float()`,
  as numbers; a NaN passes `amount <= 0`, `amount > balance`, and a
  `min`/`max` clamp, and the balance it touches is no longer a number. Three
  layers refuse one, and a new money route uses all three. The handler
  calls `self._refuse_non_finite_number(body)` where the body is read (400
  `A number in the request is not a finite number`); a section that reads
  the body itself calls it too. A figure is read with `finite_float`
  (`security/request_sanitizer.py`, raises `ValueError` as `"abc"` does),
  `self._request_number(data, key)` / `_finite_number` (400
  `<key> must be a number`), `_order_numbers` for a broker order, or
  `safe_float(..., finite_only=True)` where text has always meant the
  default. Never `float(data[...])` on a request. The movers refuse it
  again whoever calls them (`services.agent_helpers.is_finite_number`):
  the shared debit and credit, the savings pipeline, unified balance,
  portfolio tracker, investment accounts, marketplace wallet, billing
  payments and refunds, the premium adjustment, and the foundation book.
  `safe_float` without `finite_only` is the reader of a stored figure and
  is left as it is, so a report does not rewrite a book. Sections that
  read their body before the shared reader and are not gated: regulator,
  confidential shares, meeting notes, IDS acknowledge, business inquiries,
  assessment center, customer identity, design settings, marketing
  publish, media, invitations, reports, and Mislaka; gate a new amount
  there. Tests: the "not a finite number" section of
  `tests/test_savings_writer_alignment.py` and `TestFiniteRequestNumbers`
  in `tests/test_security_firewall.py`.
- Use audit-oriented patterns for sensitive operations if the surrounding code
  already does so.
- Security utilities live in `security/` (`vault.py`, `auth_tokens.py`,
  `headers.py`, `network.py`, `secrets_policy.py`, `firewall.py`,
  `intrusion_detector.py`, `request_sanitizer.py`, `file_scanner.py`,
  `confidential_access.py`); reuse them rather than rolling custom auth/crypto.
- Data-at-rest keys come from `security/keyring.py`: `PHINS_ENCRYPTION_KEY` /
  `PHINS_IDENTITY_HASH_KEY` when set, otherwise one durable key per purpose
  minted on first use into `platform_keys` (DB mode) or `PHINS_KEYRING_PATH`.
  Never replace an existing ring key, never log material (fingerprints only),
  and route new encryption through `security.vault` so every vaulted dataset
  shares the same key ring.
- Public static files are sent through `_send_static_body`
  (`web_portal/static_delivery.py`): `Content-Length`, an `ETag` taken from
  the bytes (`If-None-Match` answers 304), and gzip for text when the client
  accepts it. Scripts, styles and JSON are `no-cache` (revalidated on every
  load); pictures and fonts are `public, max-age=3600`; HTML keeps the
  directives it had. A confidential path, a share viewer's page and
  `/media-files/` get `Content-Length` only: no validator, no compression,
  no new cache directive. The body is never altered. Tests in
  `tests/test_static_delivery.py`.
- Static files under `web_portal/static/` are served with path-traversal
  protection only — they are **public** unless gated. Confidential material
  (`/internal/` investor plans, `/legal/` corporate instruments) goes through
  `security/confidential_access.py`; add new confidential paths there (or via
  `PHINS_CONFIDENTIAL_PATHS`) rather than relying on an obscure filename.
  The gate reads a path the way the file is named
  (`normalize_request_path`: a trailing slash, a repeated slash and dot
  segments are resolved first), and the static handler serves a confidential
  file only at its own URL, so another spelling is refused (401 or 404). Keep
  any new path check on `normalize_request_path`, never on the raw path.
- Never return a live OTP to a caller. `PHINS_EXPOSE_DEMO_OTP` is a
  non-production aid and is refused in production; route any new OTP surface
  through `_demo_otp_exposure_allowed()`.
- Never commit backups. `backups/` is gitignored and
 `scripts/backup_platform.sh` refuses to write into a tracked path; a snapshot
 can contain a full database dump. The run also writes
 `repositories/phins.bundle` (every ref; round-tripped against refs, `HEAD`,
 and the reachable object set) and checksum-matched copies of ledger, keyring,
 and media files under `db/runtime/` when those paths exist. A configured dump
 that fails, or a SQLite snapshot that fails `PRAGMA integrity_check`, deletes
 the snapshot. Each successful run writes `restore_record.json` and
 `backups/RESTORE_INDEX.json`. A metadata-only catalog (git SHA + checksums)
 may be written to `PHINS_BACKUP_RECORD_CATALOG` (typically
 `docs/platform_restore_catalog.json`) and listed with
 `scripts/restore_from_backup.sh --list`.
- Repairs that rewrite ledger/audit rows must write their forensic before/after
  journal first (fail closed) and verify the result after commit — see
  `PlatformEventLedgerService.persist_chain_to_db`.
- AI decision thresholds are never edited in code or by an evaluator. The
  harness (`services/agent_eval.py`) is read-only and only recommends;
  the only mutating path is the admin promotion route, which records the
  before/after snapshot in `ai_decision_log` before it takes effect and
  rolls back if that row cannot be written.
- Structured LLM output is validated twice (provider against the schema,
  service against its own evidence); a reply that fails is replaced by the
  deterministic result with `fallback_reason` recorded, never used as-is.
- Dashboard hierarchy (`security/access_hierarchy.py`): a customer session
  cannot call `/api/admin/` or open a staff dashboard, and a staff session
  cannot open the customer dashboard (`/dashboard.html`,
  `/savings-portfolio.html`, `/algo-trading.html`) or move that customer's
  private money (health wallet, savings trades, pipeline deposit/settings).
  `GET` and `POST /api/health-wallet` are customer-private: a customer reads
  only their own wallet, and a staff, agent, or unsigned caller is refused.
  Assessments, reports, billing, documents, and claims review stay shared;
  row scope is still the caller's own customer id unless the role is
  operational staff. `/api/access/surface` is what the injected
  `ui-clarity.js` consults before it renders a dashboard. The one exception
  is `/trading-terminal.html` (`ADMIN_OPEN_CUSTOMER_PAGES`): it trades the
  platform's broker account and its order routes need an admin session, so
  admin opens it too. Other staff roles do not.
  The `/api/admin/` prefix check is not a role check: it lets every staff
  role through and leaves a caller with no session to the route. A route
  under that prefix names its own roles (`require_role`), the way
  `POST /api/admin/cleanup-customer-pipeline` and
  `POST /api/admin/reset-customer-account` answer only an admin
  (`scripts/reset_customer_asaf.py` and `cleanup_and_push_pipeline.py` send
  the admin session in `PHINS_ADMIN_TOKEN`).
  `POST /api/billing/credits/apply-to-bill` calls `_enforce_customer_write`
  with staff allowed: the customer applies their own credit, billing staff
  apply it for them, and the bill must be that customer's.
  `POST /api/billing/validate` makes the same call, because the check
  issues credit. `POST /api/billing/ledger-report` makes the same call
  when a customer is named: the default refresh can issue credit.
  `POST /api/billing/notify-outstanding` makes it for a named customer.
  A call with no customer stays admin or accountant. `POST /api/billing/credits`
  calls `_enforce_customer_read`.
  Named billing reads (`POST /api/billing/history`, `/statement`,
  `/payment-methods`, `GET /api/billing/refundable`,
  `POST /api/billing/auto-pay/settings`) call `_enforce_customer_read`.
  Named billing writes (`POST /api/billing/charge`, `/payment-method`,
  `/customer-refund`, `/auto-pay/configure`) call `_enforce_customer_write`
  with staff allowed. `POST /api/billing/refund` looks up the transaction
  and writes only for that customer or billing staff. A missing id is not
  refunded: staff see not found, and any other signed-in caller is refused.
  Platform
  `GET`/`POST /api/billing/stats` and `POST /api/billing/fraud-alerts` stay
  admin or accountant. `GET`/`POST /api/billing/transactions` require a
  session outside test mode; a customer sees only their own rows.
  `GET`/`POST /api/billing/projections`, `GET /api/billing/projections/summary`,
  named `GET`/`POST /api/billing/projections/integrity`, and
  `POST /api/billing/projections/prepaid-discount` call
  `_enforce_customer_read` after a customer, agent, or supplier is forced
  onto their own row. A system-wide integrity check stays admin or
  accountant. `GET /api/billing/next-due` still requires a session; a
  customer, agent, or supplier sees only their own unpaid bills, and staff
  who read a customer's book see the next unpaid bill on the book.
  `GET /api/billing` and `GET /api/billing/auto-pay/reports` use
  `_billing_list_scope`: a customer, agent, or supplier reads only their
  own row, staff who read a customer's book may name any customer, and an
  unnamed list stays admin, accountant, or underwriter. Auto-pay reports
  still require a session in test mode.
  `POST /api/billing/validate-card` requires a session outside test mode
  and returns the `SecurityValidator` result with the masked number only.
  `do_POST` uses the module-level `SecurityValidator`; a nested import of
  that name makes it local to the whole handler and the route 500s.
  `POST /api/billing/pay` collects the amount paid and books premium cash,
  revenue, and savings only for the portion that settles the bill. The
  excess stays on `amount_paid` and is issued as overpayment credit.
  `POST /api/billing/create` is for operational staff
  (`_enforce_staff_billing_write`): a customer or an agent is refused, and a
  caller with no session is served only in test mode. The new bill is saved
  with the ledger before the route answers.
  A bill is credited once for an overpayment or a future-period charge
  (`validate_customer_billing`): the amount issued is recorded on the bill
  as `credit_issued` by credit type, a later check counts the larger of
  that stamp and the credits already on the book for that bill and issues
  only what is above it, and a record that cannot be read issues nothing.
  A credit the book already holds and the bill does not stamp is stamped
  on that check, and a deleted bill is not put back. The credit
  book (`services/billing_credit_service.py`) is two sections of the ledger
  snapshot, `billing_credits` and `billing_credit_transactions`, one sealed
  record each (`seal_book_record`, the savings-account pattern). The
  service stores it after every issue and every spend
  (`store_book` = `_store_credit_book`, a forced save) and reads it back at
  boot. A record that fails its check is withheld: it is not a balance, it
  is written back as it was read, and no bill is credited while one is held
  (`/api/health` `persistence.credit_records`). A bill is marked only after
  its credit is stored where a restart reads it; off a volume that is the
  database copy, and a copy that is not `ok` leaves the bill unmarked for a
  later check. With `ENABLE_LEDGER_PERSISTENCE` off the book stays in
  memory. Lock order: the bill lock (`named_row_lock("bill:<id>")`), then
  the wallet row, then the money unit, then the credit `_lock`; the save
  takes its own lock and then `_lock`. Issuance stores the book, marks the
  bill, and notifies only after those locks are released. A spend releases
  the credit lock before the store and keeps the bill or wallet lock until
  the store finishes. Do not call `on_bill_credited` or notify while
  holding any of them. A bill is deleted only through
  `_remove_bill` (the bill lock), so a writer that read it does not put it
  back. A spend is refused unless the amount is a positive, finite number;
  a transfer goes to the health wallet only and takes no credit when the
  wallet is not credited. A spend stores the credit book with the bill or
  the wallet it moves: with the database on, both are one transaction, and
  a store that fails puts the credit back and leaves the bill or wallet as
  it was. Inside that unit the snapshot file is not written until the unit
  commits, including when there is no database copy, so a rollback leaves
  the file showing the credit as it was. The bill records `credit_applied`
  in that same unit, and a wallet transfer leaves a `credit_transfer` row
  on the wallet. Boot takes any such spend the restored book does not hold,
  so a crash after commit and before the file save does not put the credit
  back. A bill with no stamp is left as it is. A withdrawal is refused the
  same way when the book is not stored.
  `POST /api/admin/reset-customer-account` removes that customer's credits
  and credit transactions, including a withheld or not-yet-applied record
  that names them, and stores the book before the bills are removed. A
  store that fails puts those records back, leaves the account as it was,
  and answers 503. Another customer's credits stay. The platform ledger is
  a separate book and is kept unless the reset is asked to clear it.
  A bill stamped `credit_issued` while the credit book was not yet stored
  can still say the credit was issued after that credit is gone, and the
  check then issues nothing. `GET /api/admin/billing/stamped-credits` and
  `POST /api/admin/billing/restore-stamped-credits` (admin or accountant)
  list and restore each stamped amount the book does not hold. A customer
  whose ledger shows a credit spend the book does not hold is left blocked.
  The stamp stays. A book that is withheld or not yet applied is refused.
  A store that fails removes the credits just added and answers 503.
  The unified-payment routes take the customer from the request body.
  `POST /api/unified-payment/deposit` calls
  `_enforce_customer_write(..., allow_staff=False)` before any money moves,
  and a `bill_id` it names must be that customer's bill (403).
  `POST /api/unified-payment/balances`, `/validate`, and `/history` call
  `_enforce_customer_read`: 401 with no session outside test mode, then
  `authorize_customer_data`, so the customer reads their own and the
  `CUSTOMER_BOOK_READ_ROLES` read any. `GET /api/balance/nft-tokens` makes
  the `authorize_customer_data` check the other `/api/balance/` reads make.
  The algo desk trade routes (`POST /api/portfolio/trade`, `/buy`, `/sell`,
  and the manual `POST /api/algo/trade`) take the book from the request
  body, so each one calls `_enforce_customer_write(..., allow_staff=False)`
  before a quote is read: 401 with no session outside test mode, 403 for
  another customer and for staff. `/api/algo/trade` also refuses an
  `account_id` that is neither the caller's customer id nor a savings
  account they hold; with no `customer_id` in the body the trade is for the
  holder of that account. A new route that trades a customer's book does
  the same. `POST /api/savings/update-risk-profile` and
  `POST /api/savings/update-contribution` make the same call for the
  holder of the savings account, before the account is looked up, so the
  answer does not say whether an account exists.
  The bot routes that change a bot (`/api/algo/bots/{start,stop,delete,
  update,simulate,run-cycle}`) make it for the holder of the bot's account
  (`_trading_bot_holder`: the savings account's customer, else the account
  id itself), never for the `customer_id` the bot was created with. The
  routes that put a bot on an account (`/api/algo/bots/create`,
  `/api/algo/smart-bots/create`) and `POST /api/algo/rebalance` make it for
  the holder of the named account (`_trading_account_holder`);
  `/api/algo/activate-demo`, `/api/algo/activate-profits`, and
  `/api/algo/run-profit-cycle` make it for the named customer, and the
  profit cycle also refuses an `account_id` that customer does not hold,
  because the result is credited to them.
  Reads go through `_authorize_trading_read`: 401 with no session outside
  test mode, a customer (or a role-switched agent or supplier) reads their
  own customer id and their own savings accounts, and
  `CUSTOMER_BOOK_READ_ROLES` read any account (`authorize_customer_data`).
  That covers `GET /api/algo/orders`, `/api/algo/bots`,
  `/api/algo/bots/stats`, `/api/algo/bots/performance`,
  `/api/savings/{transactions,projections,recommendations}`, and the two
  POST reads `/api/algo/profits/{realtime,summary}`. With no `account_id` a
  customer gets their own accounts' orders or bots, not the whole list,
  and `/api/algo/dashboard` shows the same set. `GET /api/savings/portfolio`
  by `account_id` is for the customer who holds the account and for
  operational staff. A bot or account that is not there answers a customer
  the same as someone else's. A new route keyed by an account, a bot, or a
  customer id does the same.
- A customer's personal ID number has exactly one writer:
  `services/customer_identity_service.py` (`set_identity` /
  `reconcile_pipeline_identity`). Records, responses, audit rows and ledger
  anchors carry only `nationality` + `national_id_hash` + `national_id_last4`
  (`identity_reference()`); the number lives in the vault and
  `reveal_national_id()` is server-side only (Mislaka). Nationality is an ISO
  alpha-2 code via `services/countries.py`. Never add a plaintext `id_number`
  field to a pipeline record — stamp `customer_identity` and, on a conflicting
  payload, `identity_mismatch=True` for review instead of overwriting. External
  lookups that need the number (Mislaka) go through `resolve_lookup_id()`;
  IDs read out of documents (assessment facts, risk reports) are only
  compared with the master (`matches()`), never written to it.

## 11) Minimal Task Workflow

1. Identify the touched layer: API, service, engine, repository, or deployment.
2. Inspect nearby code for the existing pattern.
3. Implement the smallest viable change.
4. Add or update tests if behavior changed.
5. Run targeted validation.
6. Update docs if operator behavior changed.
7. Stage only intended files.
8. Commit with a clear message.

## 12) AGENTS.md Maintenance

If you update this file again:

1. Prefer corrections and targeted restructuring over generic policy text.
2. Validate claims about files, commands, ports, and env vars against the repo.
3. Keep it short and operational.
4. Remove stale guidance instead of preserving it for completeness.

---

Last updated: December 28, 2026
