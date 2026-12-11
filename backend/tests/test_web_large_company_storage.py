import hashlib

import pytest

import web_personal_storage as storage
import web_quarantine as quarantine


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
