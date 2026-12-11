"""Legal matrices and authenticated signatures on issued WEB collaboration contracts."""
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from pymongo.errors import DuplicateKeyError
from web_identity import resolve_session
from fastapi import Depends, Request
from fastapi.responses import FileResponse
from investor_access import authenticated_subject, fail, future, PRIVATE_HEADERS

VERSION = "2026-11-07"
ROOT = Path(__file__).resolve().parent / "legal_templates"
DOCUMENTS = {
    "recognition": ("MATRIZ_RECONOCIMIENTO_INVERSOR_COLABORADOR_20261107.pdf", "Reconocimiento inversor–colaborador"),
    "contract": ("CONTRATO_COLABORADOR_ACTUALIZADO_20261107.pdf", "Contrato de colaboración externa"),
}


class ContractAcceptance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    approved_revision: str = Field(min_length=1, max_length=100)
    accepted: bool


def contract_text(profile, issued_at):
    profile = {key: " ".join(value.split()) for key, value in profile.items() if isinstance(value, str)}
    company = profile["subject_type"] == "PJ"
    name = profile.get("company_name" if company else "full_name")
    tax_id = profile.get("company_tax_id" if company else "tax_id")
    address = " ".join(profile.get(key, "") for key in (
        "fiscal_address", "fiscal_address_number", "fiscal_address_postal_code", "municipality", "province"
    )).strip()
    if not all((name, tax_id, address, profile.get("fiscal_address"))):
        fail("complete_clean_and_contrasted_dossier_required", 409)
    if company and not all(profile.get(key) for key in ("representative", "representative_id", "representative_position")):
        fail("complete_clean_and_contrasted_dossier_required", 409)
    representative = (
        f"Representante: {profile['representative']}. DNI/NIE: {profile['representative_id']}. "
        f"Facultades declaradas y revisadas: {profile['representative_position']}."
        if company else "Firma en nombre propio."
    )
    template = (ROOT / "CONTRATO_COLABORADOR_ACTUALIZADO_20261107.md").read_text(encoding="utf-8")
    fields = {
        "En Barcelona, a ____________________.": f"En Barcelona, a {issued_at.date().isoformat()}.",
        "De otra parte, nombre o razón social ____________________________________________.": f"De otra parte, {name}.",
        "DNI/NIE/NIF ____________________. Domicilio fiscal ________________________________.": f"DNI/NIE/NIF: {tax_id}. Domicilio fiscal: {address}.",
        "En su caso, representante __________________________________, DNI/NIE ____________, con facultades suficientes en virtud de __________________________________________.": representative,
        "{{FIRMAS_CONTRATO}}": "La evidencia de cada firma se conserva por separado y se vincula a la huella de este documento.",
    }
    for placeholder, value in fields.items():
        if placeholder not in template:
            raise ValueError("collaboration_contract_template_changed")
        template = template.replace(placeholder, value, 1)
    return template


async def require_document_intake(db, subject):
    user = await db.web_users.find_one({"subject_id": subject}, {"collaboration_request": 1}) or {}
    if user.get("collaboration_request", {}).get("state") == "PENDING":
        fail("collaboration_application_pending", 409)


async def issued_contract(db, user):
    subject = user["subject_id"]
    if user.get("account_kind") != "colaborador" or user.get("role") == "superadmin":
        fail("collaborator_documents_only", 403)
    await require_document_intake(db, subject)
    review = await db.web_access_reviews.find_one({
        "subject_id": subject, "dossier_status": "APPROVED", "revoked": False,
        "reviewer_subject_id": {"$type": "string"},
    })
    if not review or not future(review.get("valid_until")) or review["reviewer_subject_id"] == subject:
        fail("collaboration_review_required", 409)
    version = review["profile_version"]
    draft = await db.web_profile_drafts.find_one({"subject_id": subject, "revision": review["profile_revision"]})
    decision = await db.web_review_decisions.find_one({"subject_id": subject, "decision_id": version, "decision": "APPROVE"})
    snapshot = await db.web_verified_profiles.find_one({"subject_id": subject, "version": version})
    if not draft or not decision or not snapshot:
        fail("collaboration_review_required", 409)
    from web_dossier import expired
    ids = set(decision.get("reviewed_document_ids", []))
    documents = await db.web_personal_documents.find({
        "subject_id": subject, "document_id": {"$in": list(ids)}, "scan_state": "CLEAN",
        "review_state": "APPROVED", "deleted": {"$ne": True}, "review_decision_id": version,
    }).to_list(20)
    if not ids or {document["document_id"] for document in documents} != ids or any(expired(document) for document in documents):
        fail("collaboration_review_required", 409)
    if snapshot["profile"].get("subject_type") == "PJ" and not any(
        "representation" in document.get("document_kinds", [])
        for document in documents
    ):
        fail("collaboration_review_required", 409)
    text = contract_text(snapshot["profile"], decision["at"])
    content_hash = sha256(text.encode("utf-8")).hexdigest()
    return {"version": VERSION, "approved_revision": version, "content_hash": content_hash, "text": text}


def register_collaborator_document_routes(router, db):
    @router.get("/collaborator/contract")
    async def own_contract(request: Request):
        user, _ = await resolve_session(request, db, check_csrf=False)
        contract = await issued_contract(db, user)
        acceptance = await db.web_collaborator_acceptances.find_one({
            "subject_id": user["subject_id"], "content_hash": contract["content_hash"],
            "approved_revision": contract["approved_revision"],
        }, {"_id": 0, "accepted_at": 1})
        return {**contract, "signature": acceptance}

    @router.post("/collaborator/contract/sign")
    async def sign_contract(payload: ContractAcceptance, request: Request):
        user, _ = await resolve_session(request, db)
        contract = await issued_contract(db, user)
        if not payload.accepted:
            fail("registration_requirements_missing", 422)
        if payload.content_hash != contract["content_hash"] or payload.approved_revision != contract["approved_revision"]:
            fail("legal_version_changed", 409)
        subject = user["subject_id"]
        key = f"{subject}:{contract['approved_revision']}:{contract['content_hash']}"
        event = {"_id": key, "subject_id": subject, **contract,
                 "accepted_at": datetime.now(timezone.utc), "channel": "authenticated_web",
                 "signer_email": user["email"]}
        try:
            await db.web_collaborator_acceptances.insert_one(event)
        except DuplicateKeyError:
            event = await db.web_collaborator_acceptances.find_one({"_id": key, "subject_id": subject})
            if not event:
                raise
        return {"accepted": True, "accepted_at": event["accepted_at"], "content_hash": event["content_hash"]}

    async def collaborator(subject=Depends(authenticated_subject)):
        user = await db.web_users.find_one({"subject_id": subject, "active": True}) or {}
        # Self-declared account kind grants access only to a blank matrix, not money or files of others.
        if user.get("account_kind") != "colaborador" and user.get("role") != "superadmin":
            fail("collaborator_documents_only", 403)
        return subject

    @router.get("/collaborator/legal-templates")
    async def catalog(subject=Depends(collaborator)):
        return {"version": VERSION, "items": [
            {"id": key, "title": title, "url": "/api/collaborator/legal-templates/" + key}
            for key, (_, title) in DOCUMENTS.items()
        ]}

    @router.get("/collaborator/legal-templates/{document_id}")
    async def download(document_id: str, subject=Depends(collaborator)):
        if document_id not in DOCUMENTS:
            fail("document_not_found", 404)
        name, _ = DOCUMENTS[document_id]
        return FileResponse(ROOT / name, media_type="application/pdf", filename=name, headers=PRIVATE_HEADERS)
