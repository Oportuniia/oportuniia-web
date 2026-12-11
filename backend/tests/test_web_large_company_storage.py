import hashlib

import pytest
from fastapi import APIRouter

import web_personal_storage as storage
import web_quarantine as quarantine
from test_web_identity import system


def test_large_company_pdf_quarantine_roundtrip_and_integrity(tmp_path, monkeypatch):
    for name, value in {
        "WEB_PERSONAL_STORAGE_BACKEND": "r2-aesgcm",
        "WEB_PERSONAL_BUCKET": "private-qa",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(storage, "encryption_key", lambda version: b"a" * 32)
    original = tmp_path / "fake-original.pdf"
    sealed = tmp_path / "sealed"
    output = tmp_path / "retrieved"
    payload_hash = hashlib.sha256()
    block = b"q" * storage.CHUNK_BYTES
    with original.open("wb") as target:
        target.write(b"%PDF-")
        payload_hash.update(b"%PDF-")
        for _ in range(80):
            target.write(block)
            payload_hash.update(block)
    row = {
        "subject_id": "qa", "document_id": "qa-doc", "storage_key": "qa/company.pdf",
        "mime": "application/pdf", "large_company_pdf": True, "size": original.stat().st_size,
        "sha256": payload_hash.hexdigest(), "quarantine_bucket": "qa-quarantine",
        "quarantine_key": "qa-object", "quarantine_version": "qa-version",
    }

    class FakeStorage:
        def put_object(self, **args):
            assert args["ContentType"] == "application/octet-stream"
            assert args["ContentLength"] == row["size"] + 28
            with sealed.open("wb") as target:
                while data := args["Body"].read(storage.CHUNK_BYTES):
                    target.write(data)

        def get_object(self, **args):
            return {"Body": sealed.open("rb")}

    class FakeQuarantine:
        def get_object(self, **args):
            assert args["VersionId"] == row["quarantine_version"]
            return {"Body": original.open("rb")}

    monkeypatch.setattr(storage, "client", lambda *args: FakeStorage())
    monkeypatch.setattr(quarantine, "client", lambda: FakeQuarantine())
    monkeypatch.setattr(quarantine, "inspect_scan", lambda row: ("qa-version", "CLEAN"))
    quarantine.promote(row)
    with sealed.open("rb") as stream:
        assert stream.read(5) != b"%PDF-"
    with output.open("w+b") as target:
        storage.read_original_into(row, target)
    digest = hashlib.sha256()
    with output.open("rb") as source:
        while data := source.read(storage.CHUNK_BYTES):
            digest.update(data)
    assert digest.hexdigest() == row["sha256"]

    with sealed.open("r+b") as target:
        target.seek(-1, 2)
        last = target.read(1)
        target.seek(-1, 2)
        target.write(bytes([last[0] ^ 1]))
    from cryptography.exceptions import InvalidTag
    with output.open("w+b") as target, pytest.raises(InvalidTag):
        storage.read_original_into(row, target)


def test_large_scan_status_is_read_only(system, monkeypatch):
    from test_web_identity import login

    client, db, mail = system
    login(client, mail)
    subject = db.raw.web_users.find_one({"email": "one@example.com"})["subject_id"]
    db.raw.web_personal_documents.insert_one({
        "subject_id": subject, "document_id": "large-qa", "scan_provider": "AWS_GUARDDUTY",
        "scan_state": "QUARANTINED", "large_company_pdf": True,
    })
    monkeypatch.setattr(quarantine, "configured", lambda: True)

    async def unexpected(*args):
        pytest.fail("A browser polling request must not run the large-file worker")

    monkeypatch.setattr(quarantine, "reconcile_document", unexpected)
    router = APIRouter(prefix="/api")
    quarantine.register_quarantine_routes(router, db)
    client.app.include_router(router)
    path = "/api/investor/personal-documents/large-qa/scan-status"
    for _ in range(3):
        response = client.post(path)
        assert response.status_code == 200
        assert response.json()["scan_state"] == "QUARANTINED"
    assert "scan_checked_at" not in db.raw.web_personal_documents.find_one({"document_id": "large-qa"})
