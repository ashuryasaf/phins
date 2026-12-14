"""
Tests for the Document Processing Service.

Covers:
- Upload with disk persistence and integrity verification
- Batch upload
- Metadata extraction for various file types (CSV, JSON, images, PDF)
- Processing pipeline (tagging, summarisation, table extraction)
- Duplicate detection
- Document retrieval and listing
- Soft and hard deletion
- In-memory fallback when DB is unavailable
- API endpoint integration via HTTP
"""

import base64
import hashlib
import json
import os
import shutil
import struct
import tempfile
import time
import uuid

import pytest
import requests

from services.document_processing_service import (
    DocumentProcessingService,
    ProcessingJobType,
    get_document_service,
    reset_document_service,
)

BASE_URL = os.environ.get("TEST_BASE_URL", "http://localhost:8000")


def test_ffmpeg_argv_whitelists_file_and_crypto_only():
    argv = DocumentProcessingService._ffmpeg_argv("-i", "src.mp4", "dst.mp3")
    assert argv[0] == "ffmpeg"
    assert "-protocol_whitelist" in argv
    assert argv[argv.index("-protocol_whitelist") + 1] == "file,crypto"
    assert "-nostdin" in argv
    assert "-hide_banner" in argv


# ── Helpers ──────────────────────────────────────────────────────────────────

def _admin_session():
    """Login as admin and return auth headers."""
    resp = requests.post(f"{BASE_URL}/api/login", json={
        "username": "admin",
        "password": "admin123"
    })
    if resp.status_code != 200:
        pytest.skip("Admin login failed — test server may not have users seeded")
    token = resp.json().get("token")
    return {"Authorization": f"Bearer {token}"}


def _b64(content: str = "hello world") -> str:
    return base64.b64encode(content.encode("utf-8")).decode("ascii")


def _b64_bytes(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _make_csv():
    content = "name,age,policy_type\nAlice,30,health\nBob,45,life\nCarol,55,auto\n"
    return _b64(content)


def _make_json_data():
    content = json.dumps([
        {"id": 1, "type": "claim", "amount": 1500},
        {"id": 2, "type": "policy", "amount": 3200},
    ])
    return _b64(content)


def _make_minimal_png():
    """Produce a valid 1x1 white PNG."""
    import zlib
    signature = b'\x89PNG\r\n\x1a\n'
    ihdr_data = struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0)
    ihdr_crc = zlib.crc32(b'IHDR' + ihdr_data) & 0xffffffff
    ihdr = struct.pack('>I', 13) + b'IHDR' + ihdr_data + struct.pack('>I', ihdr_crc)
    raw_row = b'\x00\xff\xff\xff'
    compressed = zlib.compress(raw_row)
    idat_crc = zlib.crc32(b'IDAT' + compressed) & 0xffffffff
    idat = struct.pack('>I', len(compressed)) + b'IDAT' + compressed + struct.pack('>I', idat_crc)
    iend_crc = zlib.crc32(b'IEND') & 0xffffffff
    iend = struct.pack('>I', 0) + b'IEND' + struct.pack('>I', iend_crc)
    return signature + ihdr + idat + iend


# ── Unit Tests: Service Layer ────────────────────────────────────────────────

class TestDocumentProcessingServiceUnit:
    """Tests that exercise the service directly (no HTTP)."""

    def setup_method(self):
        reset_document_service()
        self.tmp_dir = tempfile.mkdtemp(prefix="phins_test_docs_")
        self.svc = DocumentProcessingService(storage_root=self.tmp_dir)

    def teardown_method(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        reset_document_service()

    def test_upload_simple_text_file(self):
        result = self.svc.upload_document(
            file_name="readme.txt",
            file_data_b64=_b64("Hello PHINS"),
        )
        assert result.document_id.startswith("DOC-")
        assert result.file_size == len(b"Hello PHINS")
        assert result.sha256 == hashlib.sha256(b"Hello PHINS").hexdigest()
        assert result.status in ("uploaded", "processed")
        assert os.path.exists(result.storage_path)

    def test_upload_csv_extracts_metadata(self):
        result = self.svc.upload_document(
            file_name="data.csv",
            file_data_b64=_make_csv(),
            category="table",
        )
        assert result.category == "table"
        meta = result.metadata
        assert "metadata" in meta
        assert meta["metadata"].get("row_count", 0) >= 2

    def test_upload_json_extracts_metadata(self):
        result = self.svc.upload_document(
            file_name="claims.json",
            file_data_b64=_make_json_data(),
        )
        meta = result.metadata.get("metadata", {})
        assert meta.get("format") == "JSON"
        assert meta.get("type") == "array"

    def test_upload_png_image(self):
        png_data = _make_minimal_png()
        result = self.svc.upload_document(
            file_name="photo.png",
            file_data_b64=_b64_bytes(png_data),
        )
        assert result.mime_type == "image/png"
        meta = result.metadata.get("metadata", {})
        assert meta.get("format") == "PNG"
        assert meta.get("width") == 1
        assert meta.get("height") == 1

    def test_integrity_verification_passes(self):
        result = self.svc.upload_document(
            file_name="policy.txt",
            file_data_b64=_b64("Policy document content"),
        )
        check = self.svc.verify_integrity(result.document_id)
        assert check["valid"] is True
        assert check["expected_sha256"] == check["actual_sha256"]

    def test_integrity_verification_detects_corruption(self):
        result = self.svc.upload_document(
            file_name="contract.txt",
            file_data_b64=_b64("Contract terms"),
        )
        with open(result.storage_path, "wb") as f:
            f.write(b"TAMPERED DATA")
        check = self.svc.verify_integrity(result.document_id)
        assert check["valid"] is False
        assert check["expected_sha256"] != check["actual_sha256"]

    def test_duplicate_detection(self):
        data = _b64("Duplicate content")
        r1 = self.svc.upload_document(file_name="file_a.txt", file_data_b64=data)
        r2 = self.svc.upload_document(file_name="file_b.txt", file_data_b64=data)
        assert r2.duplicate_of == r1.document_id

    def test_batch_upload(self):
        files = [
            {"name": "a.txt", "data": _b64("File A")},
            {"name": "b.csv", "data": _make_csv()},
            {"name": "c.json", "data": _make_json_data()},
        ]
        results = self.svc.upload_batch(files, entity_type="test", entity_id="T-001")
        assert len(results) == 3
        for r in results:
            assert r.status != "error"

    def test_batch_upload_limit(self):
        files = [{"name": f"f{i}.txt", "data": _b64(f"content {i}")} for i in range(30)]
        with pytest.raises(ValueError, match="Batch exceeds"):
            self.svc.upload_batch(files)

    def test_list_documents(self):
        self.svc.upload_document(
            file_name="list_test.txt", file_data_b64=_b64("data"),
            entity_type="policy", entity_id="POL-001",
        )
        result = self.svc.list_documents(entity_type="policy", entity_id="POL-001")
        assert result["total"] >= 1
        assert len(result["items"]) >= 1

    def test_get_document_with_data(self):
        r = self.svc.upload_document(file_name="view_test.txt", file_data_b64=_b64("view me"))
        doc = self.svc.get_document(r.document_id, include_data=True)
        assert doc is not None
        assert doc.get("data")
        raw = base64.b64decode(doc["data"])
        assert raw == b"view me"

    def test_soft_delete(self):
        r = self.svc.upload_document(file_name="delete_me.txt", file_data_b64=_b64("bye"))
        assert self.svc.delete_document(r.document_id) is True
        doc = self.svc.get_document(r.document_id)
        if isinstance(doc, dict):
            assert doc.get("is_deleted") or doc.get("status") == "archived"

    def test_hard_delete_removes_file(self):
        r = self.svc.upload_document(file_name="hard_del.txt", file_data_b64=_b64("gone"))
        path = r.storage_path
        assert os.path.exists(path)
        self.svc.delete_document(r.document_id, hard=True)
        assert not os.path.exists(path)

    def test_statistics(self):
        self.svc.upload_document(file_name="s1.csv", file_data_b64=_make_csv(), category="table")
        self.svc.upload_document(file_name="s2.txt", file_data_b64=_b64("text"), category="general")
        stats = self.svc.get_statistics()
        assert stats["total_documents"] >= 2
        assert stats["total_size_bytes"] > 0
        assert "table" in stats["by_category"]
        assert "general" in stats["by_category"]

    def test_process_document(self):
        r = self.svc.upload_document(
            file_name="process_me.csv", file_data_b64=_make_csv(),
            skip_processing=True,
        )
        results = self.svc.process_document(r.document_id)
        assert len(results) > 0
        types = [j.job_type for j in results]
        assert "metadata_extraction" in types
        for j in results:
            assert j.status in ("completed", "failed")

    def test_process_specific_job_types(self):
        r = self.svc.upload_document(
            file_name="specific.csv", file_data_b64=_make_csv(),
            skip_processing=True,
        )
        results = self.svc.process_document(r.document_id, [
            "table_extraction",
            "integrity_check",
        ])
        assert len(results) == 2
        types = [j.job_type for j in results]
        assert "table_extraction" in types
        assert "integrity_check" in types

    def test_csv_table_extraction(self):
        r = self.svc.upload_document(
            file_name="table.csv", file_data_b64=_make_csv(),
            skip_processing=True,
        )
        results = self.svc.process_document(r.document_id, ["table_extraction"])
        assert len(results) == 1
        assert results[0].status == "completed"
        result_data = results[0].result
        assert result_data.get("row_count", 0) >= 2
        assert "headers" in result_data
        assert "name" in result_data["headers"]

    def test_ai_tagging(self):
        content = "Patient diagnosis treatment clinical medication"
        r = self.svc.upload_document(
            file_name="medical_notes.txt", file_data_b64=_b64(content),
            skip_processing=True,
        )
        results = self.svc.process_document(r.document_id, ["ai_tagging"])
        assert results[0].status == "completed"
        tags = results[0].result.get("tags", [])
        assert "medical" in tags

    def test_category_classification(self):
        assert self.svc._classify_category("scan.jpg", "image/jpeg") == "identity"
        assert self.svc._classify_category("data.csv", "text/csv") == "table"
        assert self.svc._classify_category("video.mp4", "video/mp4") == "media"
        assert self.svc._classify_category("contract.docx", "application/msword") == "legal"
        assert self.svc._classify_category("unknown.xyz", "application/octet-stream") == "general"

    def test_upload_rejects_empty_content(self):
        with pytest.raises(ValueError, match="(Missing file content|content cannot be empty)"):
            self.svc.upload_document(
                file_name="empty.txt",
                file_data_b64=_b64_bytes(b""),
            )

    def test_upload_rejects_missing_filename(self):
        with pytest.raises(ValueError, match="Missing file name"):
            self.svc.upload_document(file_name="", file_data_b64=_b64("data"))

    def test_upload_with_entity_and_customer(self):
        r = self.svc.upload_document(
            file_name="claim_doc.pdf",
            file_data_b64=_b64("pdf content"),
            entity_type="claim",
            entity_id="CLM-001",
            customer_id="CUST-001",
            uploaded_by="staff_user",
            uploaded_by_role="admin",
        )
        assert r.document_id.startswith("DOC-")
        doc = self.svc.get_document(r.document_id)
        if isinstance(doc, dict):
            assert doc.get("entity_type") == "claim"
            assert doc.get("entity_id") == "CLM-001"
            assert doc.get("customer_id") == "CUST-001"


# ── Integration Tests: HTTP API ──────────────────────────────────────────────

class TestDocumentProcessingServiceAPI:
    """Tests that exercise the HTTP endpoints."""

    @pytest.fixture(autouse=True)
    def _reset(self):
        reset_document_service()
        yield
        reset_document_service()

    def test_upload_via_api(self):
        headers = _admin_session()
        resp = requests.post(f"{BASE_URL}/api/doc-service/upload", json={
            "files": [
                {"name": "api_test.txt", "data": _b64("API upload test")},
            ],
            "entity_type": "policy",
            "entity_id": "POL-API-001",
        }, headers=headers)
        assert resp.status_code == 201
        body = resp.json()
        assert body["success"] is True
        assert len(body["uploaded"]) == 1
        assert body["uploaded"][0]["document_id"].startswith("DOC-")

    def test_upload_batch_via_api(self):
        headers = _admin_session()
        resp = requests.post(f"{BASE_URL}/api/doc-service/upload", json={
            "files": [
                {"name": "batch_a.txt", "data": _b64("A")},
                {"name": "batch_b.csv", "data": _make_csv()},
            ],
            "entity_type": "claim",
        }, headers=headers)
        assert resp.status_code == 201
        body = resp.json()
        assert len(body["uploaded"]) == 2

    def test_upload_requires_auth(self):
        resp = requests.post(f"{BASE_URL}/api/doc-service/upload", json={
            "files": [{"name": "a.txt", "data": _b64("no auth")}],
        })
        assert resp.status_code == 401

    def test_upload_requires_files(self):
        headers = _admin_session()
        resp = requests.post(f"{BASE_URL}/api/doc-service/upload", json={},
                             headers=headers)
        assert resp.status_code == 400

    def test_list_via_api(self):
        headers = _admin_session()
        requests.post(f"{BASE_URL}/api/doc-service/upload", json={
            "files": [{"name": "list_test.txt", "data": _b64("data")}],
            "entity_type": "policy",
            "entity_id": "POL-LIST-001",
        }, headers=headers)
        resp = requests.get(f"{BASE_URL}/api/doc-service/list", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert "items" in body
        assert "total" in body

    def test_view_via_api(self):
        headers = _admin_session()
        upload_resp = requests.post(f"{BASE_URL}/api/doc-service/upload", json={
            "files": [{"name": "view_api.txt", "data": _b64("view test data")}],
        }, headers=headers)
        assert upload_resp.status_code == 201, f"Upload failed: {upload_resp.text}"
        doc_id = upload_resp.json()["uploaded"][0]["document_id"]
        resp = requests.get(
            f"{BASE_URL}/api/doc-service/view?id={doc_id}&include_data=true",
            headers=headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body.get("id") or body.get("document_id")

    def test_process_via_api(self):
        headers = _admin_session()
        upload_resp = requests.post(f"{BASE_URL}/api/doc-service/upload", json={
            "files": [{"name": "process_api.csv", "data": _make_csv()}],
        }, headers=headers)
        doc_id = upload_resp.json()["uploaded"][0]["document_id"]
        resp = requests.post(f"{BASE_URL}/api/doc-service/process", json={
            "document_id": doc_id,
            "job_types": ["table_extraction", "ai_tagging"],
        }, headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert len(body["jobs"]) == 2

    def test_verify_integrity_via_api(self):
        headers = _admin_session()
        upload_resp = requests.post(f"{BASE_URL}/api/doc-service/upload", json={
            "files": [{"name": "integrity.txt", "data": _b64("check me")}],
        }, headers=headers)
        doc_id = upload_resp.json()["uploaded"][0]["document_id"]
        resp = requests.post(f"{BASE_URL}/api/doc-service/verify-integrity", json={
            "document_id": doc_id,
        }, headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["valid"] is True

    def test_delete_via_api(self):
        headers = _admin_session()
        upload_resp = requests.post(f"{BASE_URL}/api/doc-service/upload", json={
            "files": [{"name": "delete_api.txt", "data": _b64("to delete")}],
        }, headers=headers)
        doc_id = upload_resp.json()["uploaded"][0]["document_id"]
        resp = requests.post(f"{BASE_URL}/api/doc-service/delete", json={
            "document_id": doc_id,
        }, headers=headers)
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_statistics_via_api(self):
        headers = _admin_session()
        requests.post(f"{BASE_URL}/api/doc-service/upload", json={
            "files": [{"name": "stats.txt", "data": _b64("stats data")}],
        }, headers=headers)
        resp = requests.get(f"{BASE_URL}/api/doc-service/statistics", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert "total_documents" in body

    def test_processing_types_via_api(self):
        resp = requests.get(f"{BASE_URL}/api/doc-service/processing-types")
        assert resp.status_code == 200
        body = resp.json()
        assert "processing_types" in body
        type_values = [t["value"] for t in body["processing_types"]]
        assert "metadata_extraction" in type_values
        assert "table_extraction" in type_values
        assert "identity_verification" in type_values


# ── Uploads kept in the database (services.vault.objects) ────────────────────

from services.document_processing_service import DocumentStorageError  # noqa: E402
from services.vault import objects as vault_objects  # noqa: E402


@pytest.fixture
def durable_documents(monkeypatch, tmp_path):
    """A database of its own, with the durable document store on."""
    from database import init_database, reset_connection
    from security import keyring

    monkeypatch.setenv("USE_DATABASE", "true")
    monkeypatch.setenv("USE_SQLITE", "true")
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "vault-documents.sqlite"))
    monkeypatch.setenv("PHINS_TEST_MODE", "true")
    monkeypatch.delenv(vault_objects.MODE_ENV, raising=False)
    monkeypatch.setattr(vault_objects, "enabled", lambda: True)
    monkeypatch.setattr(vault_objects, "CHUNK_BYTES", 1024)
    reset_connection()
    keyring.reset_cache()
    init_database(drop_existing=True)
    yield tmp_path
    reset_connection()
    keyring.reset_cache()


def _durable_service(root) -> DocumentProcessingService:
    return DocumentProcessingService(storage_root=str(root), durable=True)


def _vault_rows(model):
    from database import get_db_session

    session = get_db_session()
    try:
        return session.query(model).all()
    finally:
        session.close()


def _sql(statement: str, **params) -> None:
    from sqlalchemy import text

    from database import get_db_session

    session = get_db_session()
    try:
        session.execute(text(statement), params)
        session.commit()
    finally:
        session.close()


LONG_FILE = bytes(range(256)) * 20  # five chunks of 1,024 bytes


def test_an_upload_is_listed_and_opens_after_the_process_and_its_disk_are_gone(durable_documents):
    first = _durable_service(durable_documents / "first")
    note = first.upload_document(file_name="note.txt", file_data_b64=_b64("Blood pressure 120/80"),
                                 customer_id="CUST-D1", uploaded_by="admin", category="medical")
    scan = first.upload_document(file_name="scan.dcm", file_data_b64=base64.b64encode(LONG_FILE).decode(),
                                 customer_id="CUST-D1", skip_processing=True)
    before = first.list_documents(customer_id="CUST-D1")
    assert [item["id"] for item in before["items"]] == [note.document_id, scan.document_id]
    assert before["items"][0]["extracted_text"] == "Blood pressure 120/80"

    # A redeploy with no volume: the process is new and the disk is empty.
    shutil.rmtree(durable_documents / "first")
    second = _durable_service(durable_documents / "second")
    after = second.list_documents(customer_id="CUST-D1")
    assert after == before
    for upload, body in ((note, b"Blood pressure 120/80"), (scan, LONG_FILE)):
        record = second.get_document(upload.document_id, include_data=True)
        assert base64.b64decode(record["data"]) == body
        assert record["sha256_checksum"] == upload.sha256 == hashlib.sha256(body).hexdigest()
        assert "integrity_warning" not in record
        assert second.verify_integrity(upload.document_id)["valid"] is True
    # The disk copy is back, under the new process's own directory.
    restored = durable_documents / "second" / "medical" / scan.file_name
    assert restored.read_bytes() == LONG_FILE


def test_a_new_process_lists_the_same_uploads_with_the_same_checksums(durable_documents):
    import subprocess
    import sys

    service = _durable_service(durable_documents / "docs")
    uploads = [service.upload_document(file_name=name, file_data_b64=base64.b64encode(body).decode(),
                                       customer_id="CUST-D2", skip_processing=True)
               for name, body in (("a.txt", b"first file"), ("b.dcm", LONG_FILE))]
    shutil.rmtree(durable_documents / "docs")
    from database import reset_connection
    reset_connection()

    # No init_database in the child: under PHINS_TEST_MODE it would drop the tables.
    child = (
        "import base64, hashlib, json\n"
        "from services.document_processing_service import get_document_service\n"
        "service = get_document_service()\n"
        "items = service.list_documents(customer_id='CUST-D2')['items']\n"
        "out = []\n"
        "for item in items:\n"
        "    raw = base64.b64decode(service.get_document(item['id'], include_data=True)['data'])\n"
        "    out.append([item['id'], item['sha256_checksum'], hashlib.sha256(raw).hexdigest()])\n"
        "print(json.dumps(out))\n"
    )
    env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
               PHINS_DOCUMENT_STORAGE=str(durable_documents / "elsewhere"))
    done = subprocess.run([sys.executable, "-c", child], capture_output=True, text=True, env=env, check=False)
    assert done.returncode == 0, done.stderr
    listed = json.loads([line for line in done.stdout.splitlines() if line.startswith("[")][-1])
    assert listed == [[upload.document_id, upload.sha256, upload.sha256] for upload in uploads]


def test_the_same_file_twice_is_one_object_and_two_records(durable_documents):
    from database.vault_models import CustomerVaultObject

    service = _durable_service(durable_documents / "docs")
    kwargs = dict(file_name="same.txt", file_data_b64=_b64("the same bytes"), skip_processing=True)
    first = service.upload_document(customer_id="CUST-D3", **kwargs)
    second = service.upload_document(customer_id="CUST-D3", **kwargs)
    other = service.upload_document(customer_id="CUST-D4", **kwargs)
    assert second.duplicate_of == first.document_id
    assert service.list_documents(customer_id="CUST-D3")["total"] == 2
    # One object for the customer who uploaded it twice, and one of their own for the other customer.
    assert sorted(row.customer_id for row in _vault_rows(CustomerVaultObject)) == ["CUST-D3", "CUST-D4"]
    assert first.sha256 == second.sha256 == other.sha256


def test_stored_bytes_are_encrypted(durable_documents):
    from database.vault_models import CustomerVaultObjectChunk

    service = _durable_service(durable_documents / "docs")
    service.upload_document(file_name="private.txt", file_data_b64=_b64("diagnosis: asthma, since 2019"),
                            customer_id="CUST-D5", skip_processing=True)
    [chunk] = _vault_rows(CustomerVaultObjectChunk)
    assert b"asthma" not in bytes(chunk.payload)


def test_sealed_bytes_that_fail_their_checksum_are_withheld_and_not_rewritten(durable_documents):
    from database.vault_models import CustomerVaultObjectChunk

    service = _durable_service(durable_documents / "docs")
    upload = service.upload_document(file_name="scan.dcm", file_data_b64=base64.b64encode(LONG_FILE).decode(),
                                     customer_id="CUST-D6", skip_processing=True)
    chunk = next(row for row in _vault_rows(CustomerVaultObjectChunk) if row.seq == 2)
    damaged = bytes(chunk.payload)[:-1] + bytes([bytes(chunk.payload)[-1] ^ 1])
    from database import get_db_session
    session = get_db_session()
    try:
        session.query(CustomerVaultObjectChunk).filter_by(object_id=chunk.object_id, seq=chunk.seq).update(
            {"payload": damaged})
        session.commit()
    finally:
        session.close()
    os.remove(upload.storage_path)

    record = service.get_document(upload.document_id, include_data=True)
    assert "data" not in record and record["integrity_warning"] is True
    report = service.verify_integrity(upload.document_id)
    assert report["valid"] is False and report["sealed_copy"] == "mismatch" and report["disk_copy"] == "missing"
    with pytest.raises(ValueError):
        service.run_enrichment(upload.document_id)
    # Reported, not repaired: the damaged row is as it was and no disk copy was written from it.
    assert [bytes(row.payload) for row in _vault_rows(CustomerVaultObjectChunk) if row.seq == 2] == [damaged]
    assert not os.path.exists(upload.storage_path)


def test_a_damaged_disk_copy_is_passed_over_for_the_sealed_copy_and_left_in_place(durable_documents):
    service = _durable_service(durable_documents / "docs")
    upload = service.upload_document(file_name="note.txt", file_data_b64=_b64("the original text"),
                                     customer_id="CUST-D7", skip_processing=True)
    with open(upload.storage_path, "wb") as handle:
        handle.write(b"somebody else's text")
    record = service.get_document(upload.document_id, include_data=True)
    assert base64.b64decode(record["data"]) == b"the original text"
    assert "integrity_warning" not in record
    report = service.verify_integrity(upload.document_id)
    assert report["valid"] is True and report["disk_copy"] == "mismatch"
    with open(upload.storage_path, "rb") as handle:
        assert handle.read() == b"somebody else's text"


def test_a_record_moved_to_another_customer_does_not_open(durable_documents):
    service = _durable_service(durable_documents / "docs")
    upload = service.upload_document(file_name="note.txt", file_data_b64=_b64("customer eight's letter"),
                                     customer_id="CUST-D8", skip_processing=True)
    _sql("UPDATE documents SET customer_id = :other WHERE id = :id", other="CUST-D9", id=upload.document_id)
    # The bytes are sealed under the customer who uploaded them, so the disk copy is not served either.
    record = service.get_document(upload.document_id, include_data=True)
    assert record["customer_id"] == "CUST-D9"
    assert "data" not in record and record["integrity_warning"] is True
    report = service.verify_integrity(upload.document_id)
    assert report["valid"] is False and report["sealed_copy"] == "other_customer" and report["disk_copy"] == "ok"

    # The customer it was moved to holding the same file does not open it: the record was sealed for another.
    service.upload_document(file_name="mine.txt", file_data_b64=_b64("customer eight's letter"),
                            customer_id="CUST-D9", skip_processing=True)
    record = service.get_document(upload.document_id, include_data=True)
    assert "data" not in record and record["integrity_warning"] is True
    assert service.verify_integrity(upload.document_id)["valid"] is False


def _as_before_the_store(document_id: str) -> None:
    """Leave a record as one written before the store: no sealed copy and no seal, only its disk file."""
    _sql("DELETE FROM customer_vault_record_seals WHERE document_id = :id", id=document_id)
    _sql("DELETE FROM customer_vault_object_chunks")
    _sql("DELETE FROM customer_vault_objects")


def test_an_upload_is_sealed_to_the_object_it_was_written_with(durable_documents):
    from database.vault_models import CustomerVaultObject, CustomerVaultRecordSeal

    service = _durable_service(durable_documents / "docs")
    first = service.upload_document(file_name="a.txt", file_data_b64=_b64("one file, filed twice"),
                                    customer_id="CUST-D20", skip_processing=True)
    second = service.upload_document(file_name="b.txt", file_data_b64=_b64("one file, filed twice"),
                                     customer_id="CUST-D20", skip_processing=True)
    [stored] = _vault_rows(CustomerVaultObject)
    assert {row.document_id: row.object_id for row in _vault_rows(CustomerVaultRecordSeal)} == {
        first.document_id: stored.id, second.document_id: stored.id}
    assert vault_objects.sealed_under(first.document_id) == stored.id
    assert vault_objects.sealed_under("DOC-NOT-THERE") is None

    assert service.delete_document(first.document_id, hard=True) is True
    assert [row.document_id for row in _vault_rows(CustomerVaultRecordSeal)] == [second.document_id]
    assert service.delete_document(second.document_id, hard=True) is True
    assert _vault_rows(CustomerVaultRecordSeal) == [] and _vault_rows(CustomerVaultObject) == []


def test_a_record_from_before_the_store_still_opens_after_another_customer_uploads_the_same_file(durable_documents):
    from database.vault_models import CustomerVaultObject

    service = _durable_service(durable_documents / "docs")
    old = service.upload_document(file_name="form.txt", file_data_b64=_b64("a blank claim form"),
                                  customer_id="CUST-D21", skip_processing=True)
    _as_before_the_store(old.document_id)

    other = service.upload_document(file_name="form.txt", file_data_b64=_b64("a blank claim form"),
                                    customer_id="CUST-D22", skip_processing=True)
    assert [row.customer_id for row in _vault_rows(CustomerVaultObject)] == ["CUST-D22"]

    record = service.get_document(old.document_id, include_data=True)
    assert base64.b64decode(record["data"]) == b"a blank claim form" and "integrity_warning" not in record
    report = service.verify_integrity(old.document_id)
    assert report["valid"] is True and report["sealed_copy"] == "none" and report["disk_copy"] == "ok"
    # The other customer's sealed copy is not read for it: with the disk file gone, the old record has nothing.
    os.remove(old.storage_path)
    assert "data" not in service.get_document(old.document_id, include_data=True)
    assert service.verify_integrity(old.document_id)["valid"] is False
    assert base64.b64decode(service.get_document(other.document_id, include_data=True)["data"]) == b"a blank claim form"


def test_a_record_whose_sealed_copy_is_gone_opens_from_its_disk_file_and_says_so(durable_documents):
    service = _durable_service(durable_documents / "docs")
    upload = service.upload_document(file_name="note.txt", file_data_b64=_b64("the only copy left"),
                                     customer_id="CUST-D23", skip_processing=True)
    _sql("DELETE FROM customer_vault_object_chunks")
    _sql("DELETE FROM customer_vault_objects")
    service.upload_document(file_name="note.txt", file_data_b64=_b64("the only copy left"),
                            customer_id="CUST-D24", skip_processing=True)

    record = service.get_document(upload.document_id, include_data=True)
    assert base64.b64decode(record["data"]) == b"the only copy left" and "integrity_warning" not in record
    report = service.verify_integrity(upload.document_id)
    assert report["valid"] is True and report["sealed_copy"] == "missing" and report["disk_copy"] == "ok"
    assert "sealed copy of the file is missing" in report["warning"]

    os.remove(upload.storage_path)
    assert "data" not in service.get_document(upload.document_id, include_data=True)
    report = service.verify_integrity(upload.document_id)
    assert report["valid"] is False and report["error"] == "The sealed copy of the file is missing"


def test_a_record_from_before_the_store_still_opens_from_its_disk_file(durable_documents):
    from database.vault_models import CustomerVaultObject

    service = _durable_service(durable_documents / "docs")
    upload = service.upload_document(file_name="old.txt", file_data_b64=_b64("filed last year"),
                                     customer_id="CUST-D13", skip_processing=True)
    _as_before_the_store(upload.document_id)
    assert _vault_rows(CustomerVaultObject) == []

    record = service.get_document(upload.document_id, include_data=True)
    assert base64.b64decode(record["data"]) == b"filed last year" and "integrity_warning" not in record
    report = service.verify_integrity(upload.document_id)
    assert report["valid"] is True and report["sealed_copy"] == "none" and report["disk_copy"] == "ok"
    # Reading it does not seal it: nothing is written on a read.
    assert _vault_rows(CustomerVaultObject) == []

    with open(upload.storage_path, "wb") as handle:
        handle.write(b"changed on disk")
    record = service.get_document(upload.document_id, include_data=True)
    assert "data" not in record and record["integrity_warning"] is True
    assert service.verify_integrity(upload.document_id)["valid"] is False


def test_an_upload_that_cannot_be_stored_is_refused_and_leaves_nothing_behind(durable_documents, monkeypatch):
    from database.models import Document
    from database.vault_models import CustomerVaultObject, CustomerVaultObjectChunk

    service = _durable_service(durable_documents / "docs")
    import security.vault
    monkeypatch.setattr(security.vault, "encrypt_bytes", lambda data: None)  # no vault key
    with pytest.raises(DocumentStorageError):
        service.upload_document(file_name="note.txt", file_data_b64=_b64("not stored"), customer_id="CUST-D10")
    assert service.list_documents(customer_id="CUST-D10") == {"items": [], "page": 1, "page_size": 50, "total": 0}
    assert not _vault_rows(Document) and not _vault_rows(CustomerVaultObject) \
        and not _vault_rows(CustomerVaultObjectChunk)
    assert not any(files for _dir, _dirs, files in os.walk(durable_documents / "docs"))


def test_a_missing_vault_key_is_an_error_and_not_an_integrity_warning(durable_documents, monkeypatch):
    service = _durable_service(durable_documents / "docs")
    upload = service.upload_document(file_name="note.txt", file_data_b64=_b64("sealed and intact"),
                                     customer_id="CUST-D14", skip_processing=True)
    os.remove(upload.storage_path)
    import security.vault
    monkeypatch.setattr(security.vault, "_get_fernet", lambda: None)
    with pytest.raises(vault_objects.VaultStoreError):
        service.get_document(upload.document_id, include_data=True)
    monkeypatch.undo()
    assert not os.path.exists(upload.storage_path)


def test_hard_delete_removes_the_bytes_only_with_the_last_record_that_holds_them(durable_documents):
    from database.vault_models import CustomerVaultObject

    service = _durable_service(durable_documents / "docs")
    kwargs = dict(file_name="same.txt", file_data_b64=_b64("held twice"), customer_id="CUST-D11",
                  skip_processing=True)
    first, second = service.upload_document(**kwargs), service.upload_document(**kwargs)
    assert service.delete_document(first.document_id) is True  # archived, still stored
    assert service.get_document(first.document_id)["is_deleted"] is True
    assert service.list_documents(customer_id="CUST-D11")["total"] == 1
    assert service.delete_document(first.document_id, hard=True) is True
    assert service.get_document(first.document_id) is None
    assert len(_vault_rows(CustomerVaultObject)) == 1
    assert base64.b64decode(service.get_document(second.document_id, include_data=True)["data"]) == b"held twice"
    assert service.delete_document(second.document_id, hard=True) is True
    assert _vault_rows(CustomerVaultObject) == []


def _document_ids():
    """What is committed in the register, read on a connection of its own."""
    from sqlalchemy import text

    from database import get_engine

    with get_engine().connect() as connection:
        return sorted(row[0] for row in connection.execute(text("SELECT id FROM documents")))


def _callers_row(row_id: str):
    from database.models import Document

    return Document(id=row_id, file_name=row_id, original_file_name="callers.txt", mime_type="text/plain",
                    file_size=1, storage_path="/nowhere", sha256_checksum="0" * 64)


def test_the_store_does_not_commit_undo_or_detach_the_work_its_caller_has_open(durable_documents, monkeypatch):
    import security.vault
    from database import get_db_session

    service = _durable_service(durable_documents / "docs")
    session = get_db_session()  # the session every caller on this thread is handed
    try:
        undone = _callers_row("DOC-CALLER-UNDONE")
        session.add(undone)
        upload = service.upload_document(file_name="note.txt", file_data_b64=_b64("stored"), customer_id="CUST-D13",
                                         skip_processing=True)
        assert base64.b64decode(service.get_document(upload.document_id, include_data=True)["data"]) == b"stored"
        assert service.list_documents(customer_id="CUST-D13")["total"] == 1
        assert service.verify_integrity(upload.document_id)["valid"] is True
        assert undone in session
        session.rollback()
        assert _document_ids() == [upload.document_id]

        kept = _callers_row("DOC-CALLER-KEPT")
        session.add(kept)
        with monkeypatch.context() as patched:
            patched.setattr(security.vault, "encrypt_bytes", lambda data: None)  # no vault key
            with pytest.raises(DocumentStorageError):
                service.upload_document(file_name="other.txt", file_data_b64=_b64("refused"),
                                        customer_id="CUST-D13", skip_processing=True)
        assert service.delete_document(upload.document_id, hard=True) is True
        assert kept in session
        session.commit()
        assert _document_ids() == ["DOC-CALLER-KEPT"]
    finally:
        session.close()


def test_an_upload_that_meets_the_delete_of_the_last_record_of_the_same_file_keeps_its_bytes(
        durable_documents, monkeypatch):
    import threading

    service = _durable_service(durable_documents / "docs")
    content = b"deleted and uploaded at the same moment"
    kwargs = dict(file_name="same.txt", file_data_b64=base64.b64encode(content).decode(), customer_id="CUST-D14",
                  skip_processing=True)
    first = service.upload_document(**kwargs)
    dropped, proceed = threading.Event(), threading.Event()
    drop = vault_objects._drop_object

    def drop_and_wait(session, key):
        drop(session, key)
        dropped.set()  # the delete has removed the bytes and has not committed
        proceed.wait(10)

    monkeypatch.setattr(vault_objects, "_drop_object", drop_and_wait)
    results = {}
    deleting = threading.Thread(
        target=lambda: results.update(deleted=service.delete_document(first.document_id, hard=True)))
    uploading = threading.Thread(target=lambda: results.update(second=service.upload_document(**kwargs)))
    deleting.start()
    assert dropped.wait(10)
    uploading.start()
    time.sleep(0.5)  # the upload has met the delete
    proceed.set()
    deleting.join(30)
    uploading.join(30)

    assert results["deleted"] is True
    second = results["second"]
    assert vault_objects.read_object("CUST-D14", second.sha256) == (vault_objects.OK, content)
    elsewhere = _durable_service(durable_documents / "elsewhere")  # no disk copy to fall back on
    assert base64.b64decode(elsewhere.get_document(second.document_id, include_data=True)["data"]) == content
    assert elsewhere.get_document(first.document_id) is None


def test_a_long_label_is_shortened_to_what_the_register_keeps_and_a_long_owner_is_refused(durable_documents):
    service = _durable_service(durable_documents / "docs")
    upload = service.upload_document(
        file_name="scan-" + "x" * 600 + ".txt", file_data_b64=_b64("long labels"),
        mime_type="text/plain; note=" + "m" * 300, document_type="t" * 150, description="d" * 5000,
        customer_id="CUST-D15", skip_processing=True)
    assert upload.mime_type == ("text/plain; note=" + "m" * 300)[:200]
    shutil.rmtree(durable_documents / "docs")
    record = _durable_service(durable_documents / "elsewhere").get_document(upload.document_id, include_data=True)
    assert record["original_file_name"] == "scan-" + "x" * 491 + ".txt"
    assert record["mime_type"] == ("text/plain; note=" + "m" * 300)[:200]
    assert record["document_type"] == "t" * 100 and record["description"] == "d" * 5000
    assert base64.b64decode(record["data"]) == b"long labels" and record["customer_id"] == "CUST-D15"

    for field, value in (("customer_id", "CUST-" + "9" * 46), ("uploaded_by", "u" * 101), ("entity_id", "E" * 121)):
        with pytest.raises(DocumentStorageError, match=field):
            service.upload_document(file_name="note.txt", file_data_b64=_b64("refused for " + field),
                                    skip_processing=True, **{field: value})
    assert _document_ids() == [upload.document_id]
    assert not any(files for _dir, _dirs, files in os.walk(durable_documents / "docs"))


def test_an_update_cannot_change_who_owns_an_upload_or_what_it_holds(durable_documents):
    service = _durable_service(durable_documents / "docs")
    upload = service.upload_document(file_name="note.txt", file_data_b64=_b64("fixed"), customer_id="CUST-D12",
                                     skip_processing=True)
    for field, value in (("customer_id", "CUST-OTHER"), ("sha256_checksum", "0" * 64), ("file_size", 1)):
        with pytest.raises(vault_objects.VaultStoreError):
            service._update_record(upload.document_id, {field: value})
    assert service.get_document(upload.document_id)["customer_id"] == "CUST-D12"


def test_the_durable_register_lists_what_the_in_memory_register_lists(durable_documents, tmp_path):
    durable = _durable_service(durable_documents / "docs")
    memory = DocumentProcessingService(storage_root=str(tmp_path / "memory"))
    assert memory._vault() is None  # a service built for one test keeps its records in memory
    uploads = [
        dict(file_name="blood_test.txt", file_data_b64=_b64("one"), customer_id="CUST-L1", category="medical"),
        dict(file_name="payslip.txt", file_data_b64=_b64("two"), customer_id="CUST-L1", category="financial"),
        dict(file_name="claim.txt", file_data_b64=_b64("three"), customer_id="CUST-L2", category="claim",
             entity_type="claim", entity_id="CLM-1", description="Blood work for the claim"),
        dict(file_name="mislaka.txt", file_data_b64=_b64("four"), customer_id="CUST-L1",
             document_type="mislaka_report", uploaded_by_role="customer"),
    ]
    for kwargs in uploads:
        durable.upload_document(skip_processing=True, **kwargs)
        memory.upload_document(skip_processing=True, **kwargs)
    durable.delete_document(durable.list_documents(customer_id="CUST-L1")["items"][1]["id"])
    memory.delete_document(memory.list_documents(customer_id="CUST-L1")["items"][1]["id"])

    def view(service, **filters):
        listing = service.list_documents(**filters)
        return [item["original_file_name"] for item in listing["items"]], listing["total"]

    for filters in (
        {}, {"customer_id": "CUST-L1"}, {"customer_id": "CUST-L2", "category": "claim"},
        {"entity_type": "claim", "entity_id": "CLM-1"}, {"status": "uploaded"}, {"status": "archived"},
        {"search_query": "BLOOD"}, {"search_query": "100%"}, {"page": 2, "page_size": 1},
        {"customer_id": "CUST-L1", "exclude_personal_mislaka": True},
    ):
        assert view(durable, **filters) == view(memory, **filters), filters
    assert durable.get_statistics("CUST-L1") == memory.get_statistics("CUST-L1")


def test_the_durable_store_follows_the_database_and_its_own_switch(monkeypatch):
    import web_portal.server as portal

    monkeypatch.setattr(portal, "USE_DATABASE", True, raising=False)
    monkeypatch.setattr(portal, "database_enabled", True, raising=False)
    monkeypatch.delenv(vault_objects.MODE_ENV, raising=False)
    assert vault_objects.enabled() is True
    monkeypatch.setenv(vault_objects.MODE_ENV, "off")
    assert vault_objects.enabled() is False
    monkeypatch.delenv(vault_objects.MODE_ENV)
    monkeypatch.setattr(portal, "database_enabled", False, raising=False)
    assert vault_objects.enabled() is False
