#!/usr/bin/env python3
"""Measure the private model reader on the baseline corpus.

Reads the corpus documents the vault's rules do not cover (credit report,
statement of claim, payslip, policy schedule) through the same path the
platform uses: the documents are stored, typed and checked for ownership, the
eligible ones go to the model named by ``PHINS_VAULT_MODEL_ENDPOINT`` and
``PHINS_VAULT_MODEL_NAME``, and every returned value is checked against its
line. The discharge summary and the bank statement are stored too, to show
they are not sent.

Scoring uses the corpus ground truth (`run_data_assessment_baseline`): an
expected data point is recovered when one kept proposal's item name, value and
notes carry it. Nothing is written outside a temporary folder.

    PHINS_VAULT_MODEL_ENDPOINT=http://127.0.0.1:11434/v1/chat/completions \\
    PHINS_VAULT_MODEL_NAME=<model> python3 scripts/run_vault_model_reader_eval.py [--json out.json]
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import tempfile
import time
from typing import Any, Dict, List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

os.environ.setdefault("USE_DATABASE", "false")
os.environ.setdefault("PHINS_TEST_MODE", "true")

FILES = ("credit_report.pdf", "statement_of_claim.docx", "tlush_sachar.txt", "policy_schedule.pdf",
         "discharge_summary.pdf", "bank_statement.xlsx")
READ_WITH_CARE = (
    ("credit_report.pdf", "bankrupt"),
    ("statement_of_claim.docx", "non-disclosure"),
    ("statement_of_claim.docx", "pre-existing"),
)


def _as_scored_facts(reading: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [{"fact_type": "model_proposal", "label": fact["label"], "value": fact["value"],
             "metadata": {"notes": fact.get("cautions") or []}, "confidence": None}
            for fact in reading.get("facts") or []]


def run() -> Dict[str, Any]:
    import run_data_assessment_baseline as corpus
    from services import customer_identity_service as identity
    from services.document_processing_service import DocumentProcessingService
    from services.vault import model_reader, model_reader_store

    settings = model_reader.config()
    if not settings.enabled:
        raise SystemExit("The private model reader is off: " + settings.reason)

    with tempfile.TemporaryDirectory(prefix="vault-model-eval-") as folder:
        os.environ.setdefault("PHINS_KEYRING_PATH", os.path.join(folder, "keyring.json"))
        documents = DocumentProcessingService(storage_root=os.path.join(folder, "documents"))
        customer_id = corpus.CUSTOMER_ID
        customers = {customer_id: {"id": customer_id, "name": "Daniel Levi", "dob": "1968-03-14"}}
        identity.set_identity(customers, customer_id, corpus.NATIONAL_ID, "IL", source="admin", actor="evaluation")
        customer = customers[customer_id]

        items = {item["file"]: item for item in corpus.build_corpus() if item["file"] in FILES}
        for name in FILES:
            documents.upload_document(
                file_name=name, file_data_b64=base64.b64encode(items[name]["bytes"]).decode("ascii"),
                customer_id=customer_id, uploaded_by="evaluation", uploaded_by_role="admin", skip_processing=True)

        service = model_reader_store.ModelReaderService()
        found, _not_looked_at = model_reader_store.candidates(customer_id, customer, documents)
        rows: List[Dict[str, Any]] = []
        for candidate in found:
            name = candidate.assessed.file_name
            row: Dict[str, Any] = {"file": name, "type": candidate.kind.get("type", ""),
                                   "owner": (candidate.owner or {}).get("status", ""), "sent": candidate.eligible}
            if not candidate.eligible:
                row["reason"] = candidate.reason
                rows.append(row)
                continue
            started = time.monotonic()
            record = service.read_now(customer_id, customer, candidate, settings)
            row["seconds"] = round(time.monotonic() - started, 1)
            if isinstance(record, str):
                row["failed"] = record
                rows.append(row)
                continue
            intact, reading = model_reader_store.open_record(record)
            assert intact, reading
            scored = corpus.score_document(items[name], _as_scored_facts(reading))
            everything = json.dumps(reading, ensure_ascii=False)
            row.update({
                "expected": scored["expected"], "recovered": scored["recovered"],
                "missed": [r["item"] for r in scored["rows"] if r["status"] != "recovered"],
                "proposals": len(reading["facts"]), "not_kept": len(reading["dropped"]),
                "not_kept_reasons": sorted({d.get("reason", "") for d in reading["dropped"]}),
                "coverage": reading["coverage"],
                "kept": [{"label": f["label"], "value": f["value"], "line": f["line"], "notes": f.get("cautions") or []}
                         for f in reading["facts"]],
                "dropped": reading["dropped"],
                "full_national_id_in_reading": corpus.NATIONAL_ID in everything,
                "reading_id": record["id"],
                "read_with_care": [
                    {"about": needle,
                     "proposals": [{"label": f["label"], "value": f["value"], "notes": f.get("cautions") or []}
                                   for f in reading["facts"]
                                   if needle in (f["label"] + " " + f["value"]).lower()]}
                    for file_name, needle in READ_WITH_CARE if file_name == name],
            })
            rows.append(row)

        stored = service.store.for_customer(customer_id)
        return {
            "model": settings.model, "where": settings.where, "method": model_reader.method(settings),
            "documents": rows,
            "expected": sum(r.get("expected", 0) for r in rows),
            "recovered": sum(r.get("recovered", 0) for r in rows),
            "proposals": sum(r.get("proposals", 0) for r in rows),
            "not_kept": sum(r.get("not_kept", 0) for r in rows),
            "seconds": round(sum(r.get("seconds", 0) for r in rows), 1),
            "readings_stored": len(stored),
            "readings_intact": sum(1 for _key, state, _record in stored if state == "ok"),
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--json", help="write the full result to this file")
    args = parser.parse_args()
    result = run()
    print(f"model: {result['model']} ({result['where']})")
    print(f"prompt: {result['method']['prompt_id']} {result['method']['prompt_sha256'][:12]}")
    for row in result["documents"]:
        if not row["sent"]:
            print(f"  {row['file']:<26} not sent: {row['reason']}")
        elif row.get("failed"):
            print(f"  {row['file']:<26} FAILED after {row['seconds']} s: {row['failed']}")
        else:
            print(f"  {row['file']:<26} {row['type']:<16} owner {row['owner']:<12} "
                  f"{row['recovered']:>2}/{row['expected']:<2} recovered, {row['proposals']:>2} proposals, "
                  f"{row['not_kept']:>2} not kept, {row['seconds']} s")
            for missed in row["missed"]:
                print(f"      missed: {missed}")
            for care in row["read_with_care"]:
                for proposal in care["proposals"]:
                    print(f"      {care['about']}: {proposal['label']} = {proposal['value']} | notes: "
                          f"{'; '.join(proposal['notes']) or 'none'}")
            if row["full_national_id_in_reading"]:
                print("      THE FULL NATIONAL ID IS IN THE READING")
    print(f"total: {result['recovered']}/{result['expected']} recovered, {result['proposals']} proposals, "
          f"{result['not_kept']} not kept, {result['seconds']} s; "
          f"{result['readings_intact']}/{result['readings_stored']} stored readings intact")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
