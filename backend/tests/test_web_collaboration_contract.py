import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter

import web_collaborator_documents as contracts
import web_identity as identity
import web_review
from test_web_identity import PASSWORD, system


def test_collaborator_application_approval_and_signature(system, monkeypatch):
    client, db, mail = system
    router = APIRouter(prefix="/api")
    contracts.register_collaborator_document_routes(router, db)
    web_review.register_review_routes(router, db)
    client.app.include_router(router)

    email = "colaborador-qa@example.com"
    signup = client.post("/api/account/register", json={
        "name": "Persona Ficticia", "email": email, "password": PASSWORD,
        "account_kind": "colaborador", "accept_privacy": True, "accept_terms": True,
    })
    assert signup.status_code == 202
    token = re.search(r"#verify=([^\s]+)", mail[-1][2]).group(1)
    assert client.post("/api/account/verify-email", json={"token": token}).status_code == 200
    assert client.post("/api/account/login", json={"email": email, "password": PASSWORD}).status_code == 200
    client.headers["X-CSRF-Token"] = client.cookies.get(identity.CSRF_COOKIE)
    subject = db.raw.web_users.find_one({"email": email})["subject_id"]
    assert client.get("/api/collaborator/contract").json()["detail"]["code"] == "collaboration_application_pending"
    assert client.post(f"/api/staff/reviews/{subject}/collaboration-approval", json={
        "reason": "Aprobación ficticia para la prueba de integración",
    }).status_code == 403

    async def reviewer(request, database):
        return {"subject_id": "staff-qa"}

    monkeypatch.setattr(web_review, "reviewer", reviewer)
    approval = client.post(f"/api/staff/reviews/{subject}/collaboration-approval", json={
        "reason": "Aprobación ficticia para la prueba de integración",
    })
    assert approval.json() == {"approved": True}
    assert client.get("/api/collaborator/contract").json()["detail"]["code"] == "collaboration_review_required"

    profile = {"subject_type": "PF", "full_name": "Persona Ficticia", "tax_id": "00000000T",
               "fiscal_address": "Calle de Prueba", "fiscal_address_number": "1"}
    now = datetime.now(timezone.utc)
    db.raw.web_profile_drafts.insert_one({"subject_id": subject, "revision": "qa", "profile": profile})
    db.raw.web_access_reviews.insert_one({"subject_id": subject, "dossier_status": "APPROVED",
        "revoked": False, "valid_until": (now + timedelta(days=1)).isoformat(), "profile_version": "qa-result", "profile_revision": "qa", "reviewer_subject_id": "staff-qa"})
    db.raw.web_verified_profiles.insert_one({"subject_id": subject, "version": "qa-result", "profile": profile})
    db.raw.web_review_decisions.insert_one({"subject_id": subject, "decision_id": "qa-result",
        "decision": "APPROVE", "at": now, "reviewed_document_ids": ["qa-document"]})
    db.raw.web_personal_documents.insert_one({"subject_id": subject, "document_id": "qa-document",
        "scan_state": "CLEAN", "review_state": "APPROVED", "review_decision_id": "qa-result"})

    contract = client.get("/api/collaborator/contract").json()
    assert "Persona Ficticia" in contract["text"]
    assert "{{FIRMAS_CONTRATO}}" not in contract["text"]
    assert contract["signature"] is None
    acceptance = {"content_hash": contract["content_hash"], "approved_revision": contract["approved_revision"],
                  "accepted": True}
    sign = "/api/collaborator/contract/sign"
    assert client.post(sign, json={**acceptance, "content_hash": "0"*64}).status_code == 409
    assert client.post(sign, json={**acceptance, "accepted": False}).status_code == 422
    signed = client.post(sign, json=acceptance)
    assert signed.status_code == 200, signed.text
    assert client.post(sign, json=acceptance).json()["content_hash"] == signed.json()["content_hash"]
    assert db.raw.web_collaborator_acceptances.count_documents({"subject_id": subject}) == 1
    assert client.get("/api/collaborator/contract").json()["signature"] is not None
