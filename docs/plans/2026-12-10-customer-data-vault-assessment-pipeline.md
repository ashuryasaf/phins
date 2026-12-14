---
artifact_contract: ce-unified-plan/v1
title: PHINS Customer Data Vault and Assessment Pipeline (1 → 9.5)
date: 2026-12-10
product_contract_source: owner request, 10 December 2026 (assessment-center, unified-workbench, customer-ai-report, mislaka-report, documents#durable-objects)
execution: design (this document and the baseline harness); code starts at U1
authority: AGENTS.md + docs/multimodal_assessment_pipeline_plan.md + docs/plans/2026-12-03-health-marketplace-clinical-ops-reinvention.md
origin: owner grade — data analysis 1/10, Mislaka 9.5/10
---

# PHINS Customer Data Vault and Assessment Pipeline (1 → 9.5)

## Goal Capsule

**Objective.** Replace the five assessment surfaces' separate keyword engines with one pipeline that reads any customer file, turns it into typed facts that point back to the page they came from, keeps the bytes and every assessment durably, and assembles the customer's medical, financial, credit, legal, employment, insurance and personal picture from those facts. The customer sees their own vault. Staff see only the part a stated purpose allows, and every look is recorded.

**Means.** One intake rail, one encrypted content-addressed byte store in the database, one versioned reading per file, typed extraction with assertion status (affirmed, negated, family, alleged), deterministic validators, one customer record, deterministic report assemblers. The Mislaka code is the model for how to do this and is not edited.

**Authority hierarchy.**
1. Data integrity and fail-closed rules in `AGENTS.md` §3 and §10 (a checksum mismatch is withheld and never overwritten; one writer for the national ID; no plaintext ID on a record).
2. The owner's constraints: Mislaka without code changes; all uploads and assessments durable; flawless integrity.
3. This plan's Implementation Units.
4. `docs/multimodal_assessment_pipeline_plan.md` (August 2026, implemented) for the queue, provenance fields, transcription and LLM plumbing this plan builds on.
5. Page layout and convenience refactors.

**Stop conditions.**
- Do **not** edit the Mislaka file set: `services/pension/**`, `services/pension_data_agent.py`, `services/mislaka_api_service.py`, `services/mislaka_report_generator.py`, `services/mislaka_affiliations.py`, `services/jobs/pension_import_job.py`, `web_portal/static/mislaka-report.html`, the `/api/mislaka/*` handlers in `web_portal/server.py`, the `mislaka/*` handlers in `web_portal/api_assessment_center.py`, and their tests. The new pipeline calls the facade read-only.
- Do **not** delete, trim, prune or rewrite an uploaded file, a stored fact or a stored assessment. A correction is a new row.
- Do **not** accept a fact that has no locator in its source, and do not accept a model's value that cannot be found at the place the model says it read it.
- Do **not** write to the identity vault from a document. A document's ID is compared with the master (`matches()`), as today.
- Do **not** send a customer's file to an external engine unless the owner has enabled that engine and the send is recorded.
- Stop a unit if the baseline score in §1 goes down.

---

## 1. Measured baseline

`scripts/run_data_assessment_baseline.py` uploads a fixed synthetic corpus for one fictional customer through the call the Assessment Center upload route makes (`AssessmentCenterService.upload_and_assess`) and compares every stored fact with a hand-written list of 142 data points. Eleven files: an English discharge summary (PDF and scan), a Hebrew clinic visit summary (text and scan), a bank statement (xlsx), a credit report (PDF), a statement of claim (docx), a Hebrew payslip (text and scan), a policy schedule (PDF), and a WAV file. The run uses a temporary directory, opens no database and calls no provider. Two runs give identical output.

| Measure | Result |
|---|---:|
| Expected data points | 142 |
| Present in the text the pipeline read from the files | **136 (96%)** |
| Recovered as a stored fact | **29 (20.4%)** |
| Mentioned without their figure | 15 |
| Stored with a figure that is not theirs | 6 |
| Content facts stored | 103 |
| Stored facts that match nothing expected | 37 |
| Stored facts that assert what the document denies or says about someone else | 17 |
| Assessment Center risk score for this customer | 1.0 (very_high) |

| Domain | Expected | Recovered |
|---|---:|---:|
| personal | 12 | 8 (67%) |
| medical | 68 | 18 (26%) |
| insurance | 10 | 1 (10%) |
| legal | 12 | 1 (8%) |
| financial | 14 | 1 (7%) |
| employment | 16 | 0 |
| credit | 10 | 0 |

**The page is read. It is not understood.** OCR is not the bottleneck on this corpus: the three scans delivered 45 of their 48 data points as text, against 47 of 48 for the same documents as typed text, in English and in Hebrew. The loss is between the text and the facts.

Limits of this measurement. The corpus is clean and typed, so the 96% is an upper bound for reading; skewed, stamped and handwritten pages will read worse and are not measured yet (U1 adds them). The corpus is synthetic and small. The scorer matches needles, so "recovered" is generous: a fact counts when its value, label or metadata carries the expected name and figure.

What the stored facts say (all from the run; the full list is in the harness output):

- Every document has an identifier stored as a phone number (`contact`, confidence 0.55): the national ID in eight of the ten, and elsewhere the bank account number, IBAN digits, a policy number and the employer's company number.
- The employer's company number on the payslip (ח.פ. 520043027) is stored as the customer's identity number at confidence 0.95.
- The father's stroke is stored as the customer's condition, in English and in Hebrew. "לא ידוע על מחלת סרטן" (no known cancer) is stored as cancer. A customer who stopped smoking in 2015 is stored as `smoker`.
- Non-disclosure, which the insurer alleges in a lawsuit and the customer denies, is stored as a risk indicator.
- The policy schedule's premium is stored as 14,000 (the monthly disability benefit; the premium is 612). The payslip's pension and study-fund contributions are both stored as 19,193.50 (the net pay). The bank statement's closing balance is stored as 37,643 (a running balance from the first row).
- The spreadsheet text drops empty cells, so a debit and a credit are the same column to the miner.
- Nothing is extracted from the credit report: no score, no facility, no late payment.
- No lab value, dose, ICD code or procedure is extracted. The patient's name is not extracted from either medical document.
- The WAV file yields nothing. No speech-to-text is configured by default.
- The risk score is saturated at 1.0 by those facts: stroke +0.25 and cancer +0.30 are not the customer's, non-disclosure +0.10 is an allegation, and one kidney disease named in an English and a Hebrew document is counted twice.

The same eleven files given to the second engine, AI Risk Reports (`parse_file` then `analyze`), all score 35 to 55 of 100 "Medium". It classifies the discharge summary and the credit report as `unknown`, the payslip as `insurance`, and the silent WAV file as `insurance` at confidence 0.80. Most of its extracted factors are column distributions of the file's own metadata (file name, type, size). The two engines use different scales (0–1 and 0–100) and reach opposite conclusions about the same customer.

Reproduce:

```bash
python3 scripts/run_data_assessment_baseline.py                 # report on stdout
python3 scripts/run_data_assessment_baseline.py --dump-facts --json /tmp/baseline.json
python3 scripts/run_data_assessment_baseline.py --self-check    # scorer against a perfect and an empty extraction
```

Scanned variants need `tesseract` with `heb` and `eng`; without it they are reported as skipped.

### Why the August plan did not move the grade

`docs/multimodal_assessment_pipeline_plan.md` delivered the plumbing: the job queue, provenance fields on a fact, the OCR page cache, a transcription provider, an advisory LLM, usage metering. It kept the extraction step as it was. That step (`services/assessment_center_service.py`, 3,346 lines) is a list search: 29 English conditions, 23 medications, 13 insurance words, a Hebrew lexicon, the first `.find()` hit of each, and the nearest number within 40 to 80 characters taken as its amount. It has no notion of a table, a section, a negation, or who a sentence is about. The 17 fact types have no credit or legal type. The upload category does not change what is extracted.

### Durability and integrity defects found in the code

| # | Defect | Where |
|---|---|---|
| D1 | The record of an upload does not survive a restart of the web server. Every call to `get_document_service()` under `web_portal/` passes no database, so the record (file name, checksums, customer, path) is kept in process memory and the `documents` table stays empty; only `scripts/run_document_worker.py` passes one. The bytes are on disk only, with no copy in the database, so a redeploy without a volume loses the files as well. Measured on 10 December 2026 with `USE_DATABASE=true` (SQLite): six uploads through `POST /api/assessment-center/upload`, 0 rows in `documents`; after a restart the customer's document list is empty, the six files are still on disk, and the profile still carries 42 facts that cite documents the service can no longer find. Media already has the fix for bytes (`media_library_blobs`). | `services/document_processing_service.py` (`_persist_record`, `get_document_service`), `web_portal/server.py`, `web_portal/api_assessment_center.py`, `database/models.py` `Document` |
| D2 | A document whose bytes fail their checksum is still returned, with `integrity_warning`. | `DocumentProcessingService.get_document` |
| D3 | A fact file whose checksum fails is loaded ("Loading anyway"). | `services/assessment_center_service.py` (fact store load) |
| D4 | Facts are capped at 5,000 per customer and the oldest are trimmed. A cold start loads at most 10,000 fact files. | `MAX_FACTS_PER_CUSTOMER`, `MAX_FACTS_LOAD_FILES` |
| D5 | A failed fact write is a log warning. The upload still answers success. | fact store persist |
| D6 | Assessments and reports in `agent_artifacts` are pruned to the newest 5,000 (`prune_durable`). | `services/hydrated_store.py`, `MAX_RETAINED_ASSESSMENTS`, `MAX_RETAINED_REPORTS` |
| D7 | Document bytes are not encrypted at rest. Facts are (Fernet envelope). | document storage |
| D8 | Two upload rails with different size caps; `POST /api/documents/upload` and `POST /api/doc-service/upload` do not call `security/file_scanner.py`. The Assessment Center route does. | `web_portal/server.py` |
| D9 | Text is cut: 200,000 characters mined, 50 PDF pages of text, 15 OCR pages. A long medical file is assessed on its beginning. | `MAX_TEXT_SCAN`, `_OCR_MAX_PDF_PAGES` |
| D10 | Three risk engines, three scales, different band cut-offs, no shared result. The identity score on the risk viewer is a constant (0.95 or 0.50). | `assessment_center_service`, `underwriting_risk_scoring`, `risk_reports/analysis.py`, `server.py` |
| D11 | The workbench fuses three APIs in the browser. `/api/reports/list` is not filtered by the selected customer. | `unified-workbench.html` |
| D12 | `/customer-ai-report.html` reads no document. Its "AI insights" are threshold rules on ledger totals. | `GET /api/customer/ai-report` |
| D13 | The customer profile returns ID numbers read from documents in full (`identity.id_numbers[].value`, and again under `contact.phones`), including the number on a document that names another person (`matches_master: false`). Measured on the same run with the customer's own session. | `GET /api/assessment-center/customer/{id}/profile` |

---

## 2. Why Mislaka is 9.5 and the rest is 1

Mislaka is not better because pension XML is easier. It is better because of how it is built, and each property below has a counterpart missing on the other side.

| Mislaka (`services/pension/`) | The other surfaces today | In the new pipeline |
|---|---|---|
| A schema says where every field is (`MislakaSchemaMapping`, `CompiledFields`) | A word list and the nearest number | A typed schema per document type; a field is read from its cell, label or section |
| A typed canonical model (`ClientProfile`) | A flat list of `Fact` rows, 17 types | Typed domain models with units, codes, dates and who the fact is about |
| Totals are computed and checked (`portfolio_totals`, `accumulation_reconciles`) | No arithmetic check | Validators: balances add up, gross less deductions is net, ID and IBAN check digits |
| Parser output is cached by `sha256 + PARSER_VERSION` | Recomputed; no version on a fact | Every reading and fact carries the content hash and the reader and extractor version |
| Malformed input is rejected and a failure is never cached | A failed read returns an empty string | A failed step is a recorded state, never an empty success |
| Never invents a score | Risk 1.0 from a relative's stroke | Only affirmed facts about the customer are scored |
| Output pinned by fixture tests | No measurement of extraction quality | A golden corpus gates CI |

The new pipeline is the same discipline applied to documents that do not come with a schema. Where the schema is not given, the pipeline has to establish it per document type, and has to say when it could not.

---

## Product Contract

### Actors

- Customer: uploads, sees their vault, sees what was read and from where, disputes a fact, sees who looked.
- Underwriter, claims adjuster, medical reviewer, financial reviewer: open a customer's file for a stated purpose and see the domains that purpose allows.
- Reviewer (any of the above): accepts, rejects or corrects a proposed fact.
- Admin: promotes a learned template, vocabulary entry or threshold; reads integrity reports.
- Privacy officer / compliance: reads the access log and the engine-send log.
- Actuary, BI: read de-identified aggregates only.

### Requirements

- R1. One intake rail. Every upload path (Assessment Center, document service, policy documents, apply chat, claims chat, wallet withdrawal, risk-report studio) stores bytes through the same function and enters the same pipeline.
- R2. Bytes are durable in the database, encrypted, addressed by SHA-256, verified on every read. A mismatch is withheld and reported, and is never overwritten.
- R3. Every file type is read or is recorded as not readable with the reason: PDF with and without a text layer, images, Office files old and new, spreadsheets with their cell positions, email, archives, audio, video, DICOM headers, Mislaka XML and ZIP.
- R4. A fact is typed, carries who it is about and whether it is affirmed, negated, historical, hypothetical, alleged or a relative's, and points to its source: document, page and box, cell, character span or time range.
- R5. Facts are append-only. Nothing is trimmed. A correction supersedes and the superseded row stays.
- R6. A domain validator runs on every extraction. A statement whose balances do not add up, or a payslip whose net is not gross less deductions, is flagged, and its figures are not accepted.
- R7. One customer record per customer, built deterministically from accepted facts, versioned, with contradictions listed and never resolved by the pipeline.
- R8. Reports (medical portfolio, financial review, credit review, legal claims file, employment and income, insurance and coverage, personal profile, underwriting file, claims file) are assembled from a record version by a versioned assembler. The same inputs give the same report and the same hash.
- R9. Every assessment and report ever produced stays readable.
- R10. Staff access is by purpose. Each read of a domain view or of file bytes is logged with who, why and what. The customer can read that log.
- R11. The pipeline improves from review decisions through proposals a human promotes. Nothing changes its own rules.
- R12. Mislaka is unchanged. Its output appears in the financial domain through a read-only adapter.
- R13. Old and new run side by side until the measured score passes the gate. Existing documents, facts and assessments are imported, not discarded.

### Acceptance examples

- AE1. The Hebrew visit summary yields diabetes type 2 (affirmed, customer), stroke (family: father) and cancer (negated). The risk score counts only the first.
- AE2. The payslip's company number is stored as the employer's identifier. The customer's identity is compared with the master and is not written.
- AE3. The bank statement yields 9 transactions with debit and credit in separate fields; opening balance plus credits less debits equals the closing balance, and the check is recorded as passed.
- AE4. The policy schedule yields premium 612.00 monthly and disability benefit 14,000 monthly as two facts of different types.
- AE5. The statement of claim yields an allegation by the insurer of non-disclosure, with the customer as the party who denies it. It is not a risk indicator.
- AE6. A file whose stored bytes no longer match their hash is not served and not re-read; the customer's vault shows it as withheld; an integrity row is written. The row is not replaced.
- AE7. The same file uploaded twice is one object and two upload events.
- AE8. An underwriter opening the customer for application `UW-123` sees medical, personal and insurance. They do not see the bank statement. The customer's vault shows that the underwriter looked, when, and for which application.
- AE9. After a redeploy with no volume, every file opens and every report renders with the same hash.
- AE10. A model returns a lab value that is not on the page it cites. The value is dropped and the drop is recorded.
- AE11. `git diff --stat main -- <Mislaka file set>` is empty for every unit, and `tests/test_pension_agent.py` passes.

### Out of scope

- Underwriting, claims and pricing decision rules (`services/automation/`, the pricing kernel). They receive a better record; their rules do not change here.
- Fetching data from outside sources (credit bureau, HMO, bank APIs). This plan reads what the customer uploads and what Mislaka already returns.
- Diagnosis. The pipeline records what a document says.
- Retiring the three risk engines. U9 makes them read the same accepted facts; converging them is a later decision.

---

## Planning Contract

### Score model

A proposed rubric. The weights are the owner's to change.

| Dimension | Weight | Today | Basis for today's figure | Gate for 9.5 |
|---|---:|---:|---|---|
| Recall on the golden corpus | 25 | 5 | 20.4% recovered | ≥ 95% typed and clean scans; hard-scan tier reported separately |
| Correctness of accepted facts | 20 | 0 | 6 wrong figures and 17 false or misattributed of 103 | 0 wrong, 0 misattributed among accepted facts |
| File types and modalities read | 10 | 4 | text, PDF, images, xlsx, docx read; audio, video, .doc, email, DICOM not | every type read or recorded as unreadable with a reason |
| Durability of bytes and assessments | 15 | 3 | D1, D4, D5, D6 | bytes and every assessment survive a redeploy; nothing trimmed |
| Integrity and lineage | 10 | 2 | D2, D3; no reader or extractor version | mismatch withheld everywhere; every fact reproducible from hash and versions |
| Privacy and discreet use | 10 | 3 | facts encrypted, documents not; role checks, no purpose, no access log | bytes encrypted; purpose grants; access log the customer can read |
| Customer view and assembled reports | 10 | 1 | D11, D12, D13 | one customer record; reports per domain from it |
| **Total** | **100** | **18** | | **≥ 95** |

The owner's grade is 1/10; this rubric puts today at 18/100. The 9.5 for Mislaka is the owner's grade and was not measured with this rubric.

The recall and correctness gates are targets. U3 and U4 are ordered so that the first evidence for or against them arrives before the vault, the views and the migration are built on top.

### Target picture

```mermaid
flowchart TD
  subgraph Intake
    A1[Assessment Center upload] --> I
    A2[Document service] --> I
    A3[Apply chat / claims chat / withdrawal] --> I
    A4[Risk-report studio] --> I
    I[intake: scan, hash, classify]
  end
  I --> V[(Vault objects<br/>encrypted bytes, sha256)]
  V --> R[Reading<br/>pages, boxes, tables, cells, segments<br/>keyed by sha256 + reader version]
  R --> X[Understanding<br/>typed extractors per document type<br/>assertion + subject + validators]
  M[Mislaka facade<br/>unchanged] -. read-only adapter .-> X
  X --> F[(Facts<br/>append-only, chained)]
  F --> Q{accepted?}
  Q -- agreement + validators pass --> C
  Q -- otherwise --> RV[Review queue]
  RV --> F
  F --> C[(Customer record<br/>versioned, contradictions listed)]
  C --> AS[Report assemblers<br/>medical / financial / credit / legal / ...]
  AS --> RP[(Reports<br/>sealed, never pruned)]
  C --> CV[Customer vault view]
  C --> SV[Staff view by purpose]
  SV --> AL[(Access log)]
  AL --> CV
  RV --> L[Learning: proposals<br/>templates, vocabulary, thresholds]
  L -- audited promotion --> X
```

### Layer 1 — Intake

One function, `vault.intake.receive(...)`, called by every upload rail. It scans the bytes (`security/file_scanner.py`), computes SHA-256, detects the real type from the content, stores the object (Layer 2), writes the upload event, and enqueues the reading job on the existing queue (`services/agent_job_queue.py`, idempotency key `sha256 + reader version`). The declared category is kept as the uploader's claim and is not trusted as the document type.

The existing routes keep their URLs and response shapes. `DocumentProcessingService.upload_document` keeps its signature and calls intake.

### Layer 2 — Vault (bytes)

New tables, additive, in the pattern of `media_library_blobs` and `database/fiduciary_models.py`:

| Table | Row | Notes |
|---|---|---|
| `customer_vault_objects` | one per `(customer_id, sha256)` | `sha256` of the plaintext, size, detected MIME, cipher key id, `cipher_sha256`, chunk count. No global dedup: the same file from two customers is two objects, so one customer's upload cannot reveal another's. |
| `customer_vault_object_chunks` | `(object_id, seq)` | encrypted chunk (8 MiB), `chunk_sha256`. Video and long audio do not fit one row comfortably. |
| `customer_vault_events` | one per upload, per rail | who, when, rail, file name, declared category, scanner verdict; sealed JSON + checksum. `documents` stays the register the existing code reads; its row gains the object id. |

Encryption is Fernet through `security/vault.py` with a keyring purpose of its own (`customer_vault`), so the key is minted once and never replaced (`security/keyring.py`). Disk becomes a cache. `PHINS_VAULT_MODE` is `off`, `dual` (write both, read old) or `db` (the table is authoritative), as the fiduciary tables did.

Read path: decrypt, hash, compare. A mismatch returns no bytes, writes one integrity row and shows the document as withheld (D2). Nothing writes over a mismatched row.

Open decision O2 covers very large media (object storage behind the same interface).

**Status, 14 December 2026.** Built: `customer_vault_objects` and `customer_vault_object_chunks` (4 MiB chunks), `customer_vault_record_seals` (the object each `documents` row was uploaded with; the row itself gains no column), the `documents` row written in the same transaction before the upload answers, the fail-closed read, the disk cache, and the restart test (D1, AE6, AE7, AE9; D2 with the database on; D7 for the database copy only, because the disk cache file is still plaintext). It differs from the text above in three places: the bytes use the shared vault key through `security/vault.py` rather than a keyring purpose of their own, no cipher key id is stored, and `PHINS_VAULT_MODE` is `off` or on (there is no `dual`, because the disk file is still written as a cache). Not built: `customer_vault_events`, the scanner on every rail (D8), and the import of files whose record was already lost. In memory mode a mismatched file is still returned with `integrity_warning` (D2).

### Layer 3 — Reading

A reader turns bytes into a `DocumentReading`: pages; for each page, words with boxes and confidence, lines, blocks in reading order, tables as cells with row and column, key and value pairs where the layout gives them; for audio and video, segments with start and end times and speaker; the language of each block; the reader's id and version. The reading is stored encrypted, keyed by `sha256 + reader id + reader version + options`, the way `ParseResultCache` keys Mislaka output. A failed reading is a stored failure with its reason and is not cached as a result.

Readings are kept. A managed engine's output cannot be regenerated identically later, and the reading is the evidence a fact points to.

| Input | Reader today | Reader in the pipeline | Why |
|---|---|---|---|
| PDF with text | `pypdf`, text only, 50 pages | `pdfplumber` (MIT): words with coordinates, tables | layout is where the meaning of a number is |
| Scan, photo | Tesseract `heb+eng+ara`, text only, 15 pages | Tesseract TSV (boxes, confidence) after deskew and orientation; all pages | measured: 45 of 48 values read on clean scans |
| Scan with complex tables | none | optional layout engine (see engines) | TSV alone does not give table structure |
| xlsx, xls, csv | `openpyxl`, cells flattened to text | cells with sheet, row, column, type | debit and credit are columns |
| docx | text | paragraphs, tables, headings | |
| doc, rtf, odt | not read | converted with LibreOffice headless in the worker image, then as docx | |
| eml, msg | not read | stdlib `email`; attachments re-enter intake as their own objects | |
| zip and other archives | partly | members re-enter intake; bomb and depth limits | |
| Audio | provider, default disabled | speech-to-text with segments (see engines) | |
| Video | none | `ffmpeg`: audio track to speech-to-text; key frames to the image reader | |
| DICOM | not read | header fields only (`pydicom`); pixels are stored, not interpreted | |
| Mislaka XML, ZIP | `services/pension` | unchanged. The adapter calls `get_pension_agent().parse_xml_cached` / `process_zip_content` and maps the returned profile to financial facts with provenance `pension_data_agent` + `PARSER_VERSION` | R12 |
| Anything else | empty string | recorded as `unreadable` with the detected type | no silent empty success |

The page caps (D9) go: a long file is read in page batches on the queue.

### Layer 4 — Understanding

The step that is missing today. It has four parts, in this order.

**1. Document typing.** A classifier names the document type from the reading (discharge summary, visit summary, lab report, prescription, bank statement, payslip, credit report, policy schedule, statement of claim, court decision, ID document, tax assessment, and `other`). It starts as rules over headings, issuer names and table headers in Hebrew and English, and reports its evidence. `other` is a valid answer; such a document goes to the generic extractor and the review queue.

**2. Typed extraction, by type.** Each document type has a schema (`schemas/vault/<type>.json`) and an extractor that fills it from the reading's structure:

- Structural extractors read tables and labelled fields: a field dictionary maps label variants in Hebrew and English to a schema field ("שכר ברוטו", "Gross pay" → `gross_pay`), and the value is the cell or the text beside that label, not the nearest number. This is `CompiledFields` for documents. It covers statements, payslips, schedules, credit reports and lab tables.
- Language extractors read prose: the text is split into sections (history, family history, medications, findings, plan; claims, defences, relief), entities are matched against coded vocabularies (ICD-10 for conditions, ATC for medications, LOINC for labs), and each entity gets an assertion from trigger rules in the manner of the ConText algorithm: negated, historical, hypothetical, and experiencer (the patient or someone else). Hebrew needs its own trigger list ("שולל", "לא ידוע על", "אב", "אם", "במשפחה"); no managed medical language service reads Hebrew (see engines).
- A model extractor (Layer 4b) is the third source, off by default.

Every extractor emits the same fact shape:

| Field | Meaning |
|---|---|
| `domain`, `kind` | e.g. `medical.condition`, `medical.lab_result`, `financial.transaction`, `employment.pay_component`, `credit.facility`, `legal.allegation`, `insurance.benefit` |
| `value` | typed per kind: amount with currency and period; quantity with unit and reference range; code with system; date |
| `subject` | `customer`, `relative:<relation>`, `employer`, `insurer`, `counterparty`, `provider` |
| `assertion` | `affirmed`, `negated`, `historical`, `hypothetical`, `alleged`, `uncertain` |
| `source` | document id, object sha256, reading id, page and box, or sheet and cell, or character span, or time range; the snippet |
| `extractor`, `version` | which code produced it |
| `confidence` | with its basis: reader confidence of the words used, which sources agree, which validators passed |
| `status` | `proposed`, `accepted`, `rejected`, `superseded` |

**3. Validation.** Deterministic checks per type: opening plus credits less debits equals closing; gross less deductions equals net; the sum of facility balances equals the stated total; systolic above diastolic; a lab value within a plausible physical range for its unit; Israeli ID and IBAN check digits; dates in order. A failed check marks the facts it covers and blocks their acceptance. This is `accumulation_reconciles` for documents.

**4. Acceptance.** A fact is accepted without a person when it has a locator, its validators passed, and either the structural extractor read it from a labelled cell or two independent sources agree. Everything else is `proposed` and goes to the review queue. The thresholds are in `ThresholdConfig` and are changed only by the audited promotion route that exists for agent thresholds.

**Whose document is it.** Before any fact is attached, the names and identifiers on the document are compared with the customer master (`customer_identity_service.matches()`, name similarity). A document that names someone else is held for review with its facts proposed, not accepted. The master is not written.

#### Layer 4b — Model-assisted extraction (off by default)

For prose the rules do not cover and for poor scans, a model can fill the same schema through `services/llm_providers.py` and the gateway (budgets, breaker, usage rows). Its output is treated as a claim:

- It must validate against the schema (already enforced by the provider layer).
- Every value must cite a locator, and the value must be found there after normalisation. A number that is not on the cited page is dropped (AE10). This is the rule the chat process review already applies to an AI note.
- It never overrides a structural or rule-based fact; a disagreement is a contradiction for review.
- It runs in shadow first: its facts are stored as `proposed` with `extractor=model:<id>` and scored by the harness beside the deterministic extractors before any of them can be accepted.

Whether to enable it, and with which provider, is O1.

### Layer 5 — Customer record

Facts are append-only in `customer_vault_facts`, one hash chain per customer (each row carries the previous row's checksum, as `chat_answer_revisions` does). The chain head is anchored on the platform ledger as a hash with no personal data (`vault.record_sealed`). No cap.

The customer record is a deterministic reduction of accepted facts into domain views:

| Domain | Contents |
|---|---|
| Personal | names, date of birth, contact, family members; identity as the master's reference only |
| Medical | problem list (coded, with status and first and last evidence), medications with dose, allergies, procedures and admissions, labs and vitals as time series, lifestyle, family history, negative findings |
| Financial | accounts, income and outgoings by month, standing obligations, savings and pension (Mislaka), assets and liabilities |
| Employment | employer, role, tenure, pay components by month |
| Credit | facilities, balances, limits, payment history, adverse events; purpose-gated (see O4) |
| Legal | proceedings, parties, claims and defences as allegations, amounts claimed, decisions, deadlines |
| Insurance | policies held elsewhere, benefits, premiums, exclusions, claims history |

Each record version stores its `input_hash` (the ordered fact ids and checksums plus the reducer version), as marketing plans do. Two facts that disagree (two dates of birth, two HbA1c values for one date) are both kept and listed as a contradiction with both sources. The pipeline does not choose.

### Layer 6 — Assessments and reports

An assembler is a pure function of a record version: `assemble(record_version, audience, language) → report`. One per report in R8. It computes its totals and indicators from typed facts, names every fact it used, and renders through `render_phins_document`. The report row stores the assembler id and version, the record `input_hash`, the output and its SHA-256. Reports are not pruned (D6): they live in their own table, not under the `agent_artifacts` retention caps.

A narrative paragraph is optional and uses the existing prompt provenance path (B3): schema-checked, dropped when it introduces a figure that is not in the report, deterministic fallback.

Risk indicators become named, versioned assessors over the record, each stating its scale. They read affirmed facts about the customer; family history is its own input; a negated finding is never a positive.

### Layer 7 — Views and discreet use

**Customer.** `/customer-ai-report.html` becomes the customer's vault: every file with its integrity state; per file, what was read and where on the page; facts by domain with their sources; a dispute button on a fact (a new row, reviewed by staff); reports; and the access log for their record.

**Staff.** A staff read needs a purpose: an open underwriting application, a claim, a withdrawal request, a customer service ticket, or an admin integrity task. `security/access_hierarchy.py` keeps the role check; a purpose-to-domain table narrows it:

| Purpose | Domains |
|---|---|
| Underwriting application | personal, medical, insurance, employment (income only) |
| Claim | personal, the claim's own documents, medical facts dated within the claim's window, insurance |
| Financial review / withdrawal | personal, financial, employment |
| Legal file | personal, legal, the documents the file names |
| Actuary, BI | aggregates without identifiers |

Each read of a domain view or of file bytes appends to `customer_vault_access_log`: who, role, purpose and its reference, which domains or documents, when. The log is chained and append-only. Sends to an external engine are logged in the same table with the engine and region.

**Pages.**

| Page | Becomes |
|---|---|
| `/assessment-center.html` | the pipeline console: intake, reading state per file, review queue, contradictions, integrity |
| `/unified-workbench.html` | the customer file for staff: one server response from the customer record, domain tabs, purpose banner; no browser-side fusion (D11) |
| `/customer-ai-report.html` | the customer's vault (above); the ledger insights stay as a section |
| `/documents.html#durable-objects` | objects and lineage: file → readings → facts → record versions → reports, with integrity state |
| `/mislaka-report.html` | unchanged |

### Layer 8 — Learning

"Learn automatically" is built as propose automatically, promote deliberately. Nothing edits its own rules, which is the standing rule for agent thresholds.

- **Review decisions are labels.** Accept, reject and correct are stored with the reviewer. They are the training and evaluation data.
- **Layout templates.** When a reviewer confirms an extraction for a document whose issuer and layout fingerprint are new (a bank's statement, an HMO's visit summary), the pipeline proposes a template: the label positions and table columns that produced the confirmed fields. After promotion, the next file with that fingerprint is read by the template. This is how a schema is learned for documents that do not ship one.
- **Vocabulary.** A term a reviewer accepts that is not in the coded vocabulary (a drug brand, a Hebrew spelling) is proposed with its code.
- **Calibration.** `services/agent_eval.py` replays extractor confidence against review outcomes per document type and recommends acceptance thresholds (`propose_thresholds`); promotion is the existing audited route.
- **Regression.** Each promoted template or vocabulary entry adds a synthetic case to the golden corpus. Customer documents do not enter the repository; a labelled evaluation set of real documents stays encrypted in the vault and is scored by the same harness on the server.

### Engines

Researched 10 December 2026. Vendor statements are from the vendors' documentation; benchmark figures are the publishers' own and were not reproduced here.

| Engine | Kind | Hebrew | Tables / layout | Notes |
|---|---|---|---|---|
| Tesseract 5 (`heb`, `eng`, `ara`), installed | local OCR | printed: yes. Measured here: 45 of 48 values on clean typed scans | no table structure; word boxes via TSV | Apache-2.0. Handwriting: no |
| `pdfplumber` | local PDF text and tables | n/a (text layer) | yes, for PDFs with a text layer | MIT. PyMuPDF is AGPL and is avoided |
| Docling | local layout + table model, many formats, audio via ASR | through Tesseract only; right-to-left reading order is an open issue in the project and a third party reports mirrored table columns | yes | MIT; heavy (PyTorch); worker image only |
| Surya | local OCR + layout | listed | yes | weights licensed for companies under $5M revenue and funding; a licence is needed above that |
| PaddleOCR PP-OCRv5 | local OCR | not in its language list | yes | Apache-2.0 |
| Azure Document Intelligence (Read, Layout) | managed | printed: listed. Handwritten: not listed | yes | data leaves the platform |
| Google Document AI Enterprise OCR | managed | listed (`iw`) | with the layout and form processors | data leaves the platform |
| AWS Textract | managed | docs list Hebrew for text, tables and layout; forms, queries and handwriting are English only. A user report of November 2026 says Hebrew came back as Latin look-alikes in `us-east-1` | yes | verify before relying on it |
| Amazon Comprehend Medical | managed medical language | US English only | n/a | no managed medical language service for Hebrew was found |
| ivrit.ai Whisper (large-v3, turbo) on `faster-whisper` | local speech-to-text | fine-tuned for Hebrew. The ivrit.ai leaderboard reports 17.4% word error rate on FLEURS Hebrew against 26.2% for stock Whisper large-v3, and 5–8% on its other sets | n/a | Apache-2.0 model, MIT runtime; a GPU makes it practical |
| Vision language models | managed or self-hosted | varies; on one public benchmark of historical handwritten and printed Hebrew pages every engine tested had a character error rate above 50% | read as text or direct to schema | Layer 4b rules apply; Hebrew handwriting is not solved by any engine found |

**Recommendation.**

1. Default stack, all local: Tesseract TSV, `pdfplumber`, `openpyxl` with cell positions, LibreOffice for legacy formats, ivrit.ai Whisper for speech. Reason: on the measured corpus reading is already at 96% and the loss is in understanding, and medical, salary and financial data are "information of special sensitivity" under Amendment 13 to the Protection of Privacy Law (in force 14 August 2025).
2. One managed layout engine as an optional adapter for pages the local reader scores low on (confidence below a threshold, or a table the validators reject). Off until the owner enables it (O1). Choose between Azure and Google by running both on the hard-scan tier of the golden corpus; do not choose from documentation.
3. Hebrew handwriting goes to a person. The reading is recorded as low confidence, the page is shown beside an entry form, and the transcription is a reviewed fact.
4. Docling is the candidate if local table structure on scans proves necessary; decide after U3 measures how many documents need it.

The measurement decides. Every engine is an adapter behind the reader interface, scored by the same harness, and its id and version are on every reading.

### Legal points to settle with counsel

These are flags, not advice.

- Amendment 13 lists health information and salary and financial activity as especially sensitive. The Data Security Regulations 2017 put a database holding medical or financial information at the medium security level, and at the high level from 100,000 data subjects or more than 100 authorised users. The vault is such a database.
- Section 25 of the Credit Data Law 5776-2016 limits the use of credit data received under the law to the purpose it was requested for. Whether PHINS may use a credit report a customer uploads for an insurance assessment is a question for counsel (O4). Until answered, the credit domain is stored and shown to the customer, and is closed to underwriting and claims purposes.
- A send of customer files to a managed engine is a transfer to a processor and, depending on region, abroad.

### Rollout

`PHINS_VAULT_MODE=off` (today), `dual`, `db`. `PHINS_VAULT_PIPELINE=off`, `shadow` (the new pipeline runs on every upload; pages unchanged; the harness and the review queue compare), `on` (pages read the customer record).

Import of what exists is journal-first and resumable, as the fiduciary migration was: `documents` rows and their disk bytes, `POLICY_DOCUMENTS` base64, `CLAIM_FILES`, `UNDERWRITING_FILES`, the fact files, and the `agent_artifacts` assessments and reports. Bytes that fail their checksum are recorded and withheld, not imported as good. Existing facts are imported as `extractor=legacy`, status `proposed`: they are kept and are not trusted. Every imported document is then re-read by the new pipeline on the queue.

### Key technical decisions

- **KTD1. Fix understanding first.** The baseline says reading is at 96% and facts at 20%. A better OCR engine alone would not move the grade.
- **KTD2. Deterministic before model.** Structural and rule extractors are explainable, reproducible and local. A model is a third source under an evidence check, never the only source of an accepted fact.
- **KTD3. Assertion and subject are part of the fact.** Negated and family findings are stored as what they are; they are useful (a recorded "no known cancer") and can no longer be misread.
- **KTD4. Bytes in the database, encrypted, per customer.** Same pattern as media and signed documents; no global dedup.
- **KTD5. Append-only facts and reports.** No cap, no prune. Storage grows; that is the requirement.
- **KTD6. Mislaka is consumed, not touched.** An adapter in the new package imports the facade. If the facade's return shape changes, the adapter's own tests fail, not Mislaka's.
- **KTD7. The existing `documents` register stays.** One register, one new byte table beside it; no second document id space.
- **KTD8. Learning proposes; a person promotes.**
- **KTD9. Shadow before cutover.** The old engines keep serving until the gate is met.
- **KTD10. A new package, `services/vault/`.** `assessment_center_service.py` is not grown further; it becomes a caller.

### Open decisions for the owner

- **O1. External engines.** May customer files be sent to a managed OCR or a hosted model, and to which region? Recommended: no by default; allow a managed layout engine for low-confidence pages only after a processor agreement, per-send logging, and a measured gain on the hard-scan tier.
- **O2. Large media.** Keep video in the database in chunks, or put objects over a size threshold in object storage behind the same interface? Recommended: database first; revisit with real volumes.
- **O3. Speech-to-text hosting.** Local Whisper needs a GPU worker to be practical. Recommended: a worker with a GPU, so recordings do not leave.
- **O4. Credit reports.** Counsel's answer on section 25 decides whether the credit domain can inform underwriting.
- **O5. Review staffing.** Flawless accepted facts means uncertain facts wait for a person. Who reviews, and within what time?
- **O6. Retention.** "Keep everything" meets a customer's right to deletion. The design supports a recorded erasure (bytes removed, the hash and the erasure event kept); the policy is the owner's and counsel's.

### Assumptions

- PostgreSQL is the production database and can hold the byte volume; a volume estimate is part of U2.
- Tesseract with `heb` stays in the image.
- A queue worker (`entrypoint.sh worker`) is running in production; reading is asynchronous.

---

## Implementation Units

Each unit lands with its tests, keeps both the in-memory and the database flows working, and leaves the Mislaka file set untouched (AE11). A new `services/*.py` or `tests/test_*.py` file needs the business-plan rebuild in the same pull request.

| Unit | Scope | Main files | Gate |
|---|---|---|---|
| **U0** | Baseline harness and this plan | `scripts/run_data_assessment_baseline.py`, this file | done in this pull request |
| **U1** | Golden corpus and CI gate | `tests/golden/data_assessment/` (the corpus and truth as fixtures, plus a hard tier: skewed and noisy scans, multi-page PDF, a two-column Hebrew page, synthetic speech, a handwritten sample), `services/agent_eval.py` (agent `data_assessment`), `.github/workflows/agent_golden_sets.yml` | the score is recorded in CI and cannot go down |
| **U2** | Vault bytes | `database/vault_models.py`, `database/repositories/vault_repository.py`, `services/vault/objects.py`, `services/vault/intake.py`; `DocumentProcessingService` calls intake; scanner on every rail; fail-closed read; the upload record is written to the database before the upload answers; import of existing bytes, with records rebuilt from the files on disk and the stored facts where the record is gone | AE6, AE7, AE9; D1, D2, D7, D8 closed; a restart test (upload, new process, same list and same checksums) |
| **U3** | Reading | `services/vault/reading/{model,pdf,image,sheet,office,email,archive,media,dicom,mislaka}.py`, reading cache | every corpus file has a reading with locators, or a recorded reason; D9 closed |
| **U4** | Understanding (deterministic) | `schemas/vault/*.json`, `services/vault/understanding/{typing,structural,language,assertion,validators,accept}.py`, vocabularies under `services/vault/vocab/`, `customer_vault_facts` | AE1–AE5; recall ≥ 95% on typed and clean-scan tiers; 0 wrong, 0 misattributed among accepted; hard tier reported |
| **U5** | Customer record | `services/vault/record.py`, contradiction listing, whose-document check, ledger anchor | same facts give the same `input_hash`; a contradiction is listed with both sources; D3, D4, D5 closed |
| **U6** | Reports | `services/vault/reports/{medical,financial,credit,legal,employment,insurance,personal,underwriting_file,claims_file}.py`, `customer_vault_reports` | same record version gives the same report hash; D6 closed |
| **U7** | Access | `services/vault/access.py`, purpose table, `customer_vault_access_log`, API in `web_portal/api_customer_vault.py` | AE8; a staff read with no purpose is refused; the customer reads their log |
| **U8** | Pages | the four pages in Layer 7; `web_portal/api_assessment_center.py` reads the record in `on` mode | D10 (one source), D11, D12, D13 closed |
| **U9** | Risk engines read the record | `assessment_center_service.compute_risk_indicators`, `underwriting_risk_scoring`, `risk_reports/analysis.py` take accepted affirmed facts about the customer | the corpus customer no longer scores 1.0 from a relative's stroke; each score states its scale |
| **U10** | Learning | review queue UI and API, template and vocabulary proposals, calibration replay, promotion route | a promoted template reads the next file of that layout; every promotion is in `ai_decision_log` |
| **U11** | Model-assisted extraction (if O1 allows) | `services/vault/understanding/model.py`, prompts under `prompts/vault/` | AE10; shadow scores published before any acceptance |
| **U12** | Backfill and cutover | import jobs, re-read of all documents, `PHINS_VAULT_PIPELINE=on` | every existing document has a reading or a recorded reason; old stores read-only |

Order: U1 → U3 → U4 first (the evidence for the recall and correctness gates), with U2 in parallel; then U5, U6, U7; then U8, U9; then U10, U11; U12 last. U4 is the unit that can fail the plan: if deterministic extraction cannot reach the gate on the hard tier, O1 and U11 move up and the gate for auto-acceptance stays where it is while more goes to review.

---

## Verification Contract

```bash
# Baseline and scorer
python3 scripts/run_data_assessment_baseline.py --self-check
python3 scripts/run_data_assessment_baseline.py --json /tmp/baseline.json

# From U1: the gate
python3 scripts/run_agent_eval.py golden

# Mislaka untouched
git diff --stat main -- services/pension services/pension_data_agent.py \
  services/mislaka_api_service.py services/mislaka_report_generator.py \
  services/mislaka_affiliations.py services/jobs/pension_import_job.py \
  web_portal/static/mislaka-report.html
pytest tests/test_pension_agent.py -q

# Existing behaviour
pytest tests/test_evidence_pipeline.py tests/test_risk_reports_package.py tests/test_ai_risk_reports.py -q

# Both storage modes, from U2
pytest tests/test_customer_vault_*.py -q
USE_DATABASE=true USE_SQLITE=true pytest tests/test_customer_vault_*.py -q
```

Per unit: a success and a failure-path test; a tamper test (flip one byte, expect withheld and not overwritten); a restart test (new process, same hashes); a cross-customer test (customer A cannot read B's object, fact, report or log).

## Definition of Done

- The golden corpus gate holds in CI: recall ≥ 95% on typed and clean-scan tiers, no wrong figure and no misattributed fact among accepted facts, hard tier published.
- Every file type in R3 is read or recorded as unreadable.
- A redeploy without a volume loses no file, fact or report.
- A checksum mismatch is withheld on every read path and nothing overwrites it.
- Every staff read has a purpose and a log row the customer can see.
- The five pages show one customer record; the Mislaka page and code are unchanged.
- The rubric scores ≥ 95 with each figure traced to a test or a harness number.

---

## Appendix A — Sources

- Baseline: `scripts/run_data_assessment_baseline.py`, run on 10 December 2026 at `main` 52ea4ab3.
- Azure Document Intelligence language support (Read, Layout): https://learn.microsoft.com/en-us/azure/ai-services/document-intelligence/language-support/ocr
- Google Document AI processor list: https://docs.cloud.google.com/document-ai/docs/processors-list
- Amazon Textract supported languages: https://docs.aws.amazon.com/textract/latest/dg/supported-languages.html ; user report: https://repost.aws/questions/QU5wByD7bVRGatXZgyF-LSvw/textract-returns-no-hebrew-text-in-us-east-1
- Amazon Comprehend Medical: https://docs.aws.amazon.com/comprehend-medical/latest/dev/comprehendmedical-welcome.html
- Docling formats and model catalog: https://docling-project.github.io/docling/usage/supported_formats/ ; Hebrew and right-to-left limits as reported by a third-party plugin: https://github.com/RivoksLab/docling-hebrew-ocr
- Surya licence: https://github.com/datalab-to/surya/blob/master/MODEL_LICENSE
- PaddleOCR PP-OCRv5 languages: https://github.com/PaddlePaddle/PaddleOCR/blob/main/docs/version3.x/algorithm/PP-OCRv5/PP-OCRv5_multi_languages.en.md
- ivrit.ai models and leaderboard: https://huggingface.co/ivrit-ai ; https://huggingface.co/spaces/ivrit-ai/hebrew-transcription-leaderboard
- METATR benchmark (historical pages, Hebrew row): https://arxiv.org/html/2605.26712
- ConText algorithm (negation, experiencer, temporality): https://pmc.ncbi.nlm.nih.gov/articles/PMC2757457/
- FHIR Condition, assertions of absence: http://hl7.org/fhir/R5/condition.html
- Amendment 13, Privacy Protection Authority Q&A: http://www.gov.il/he/pages/tikun13_qa
- Protection of Privacy (Data Security) Regulations 5777-2017 (English translation): https://www.gov.il/BlobFolder/legalinfo/data_security_regulation/en/5777%E2%80%932017.pdf
- Credit Data Law 5776-2016 (Bank of Israel translation): https://creditdata.org.il/media/zf4pcghd/credit-data-law-5776-2016.pdf

## Appendix B — What already exists and is reused

| Need | Existing piece |
|---|---|
| Queue, retries, dead letter, idempotency | `services/agent_job_queue.py` |
| Checksummed durable rows, withhold on mismatch | `services/hydrated_store.py`, `database/fiduciary_models.py`, `services/fiduciary/` |
| Bytes in the database with SHA-256 on read | `media_library_blobs`, `signed_document_blobs` |
| Encryption and keys | `security/vault.py`, `security/keyring.py` |
| Upload scanning | `security/file_scanner.py` |
| Identity comparison without a write | `services/customer_identity_service.py` (`matches`, `identity_reference`) |
| Content-addressed versioned cache | `services/pension/cache.py` (`ParseResultCache`) as the model |
| Append-only checksum chain | `services/chat_answer_revisions.py` as the model |
| Input hash for reproducible output | `compute_input_hash` (marketing plans) as the model |
| Model calls with schema validation, budgets, breaker | `services/llm_providers.py`, `services/external_call_gateway.py` |
| Speech-to-text interface | `services/transcription_providers.py` |
| Golden sets, replay, threshold recommendation | `services/agent_eval.py`, `services/ai_threshold_config.py` |
| Role hierarchy | `security/access_hierarchy.py` |
| Letterhead documents | `services/phins_document.py` |
| Evidence read side for the bots | `services/evidence_facts.py` (keeps its interface; reads accepted facts in `on` mode) |
