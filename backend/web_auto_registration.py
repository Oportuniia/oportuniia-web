"""Automatic website registration based on server-read document consistency.
Does not verify authenticity or grant operation-specific/AML permissions.
Browser declarations can never create the trusted evidence used here.
"""
import asyncio
import base64
import json
import logging
import os
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime,timedelta,timezone
from pathlib import Path
from pymongo.errors import DuplicateKeyError
from investor_access import missing_profile_fields
from web_dossier import expired
from web_personal_storage import read
from web_document_reader import READER_VERSION

def server_read(row,profile):
    from web_document_processing import document_processing_slot
    with document_processing_slot:
        return _server_read(row,profile)

def _server_read(row,profile):
    if (profile.get('subject_type') == 'PJ' and row.get('mime') == 'application/pdf'
            and (row.get('large_company_pdf') or row.get('category') == 'company_representation')):
        from bounded_reader import run_reader

        with tempfile.TemporaryDirectory(prefix='web-company-document-') as folder:
            original = Path(folder) / 'original.pdf'
            from web_personal_storage import read_original_into
            with original.open('w+b') as target:
                read_original_into(row, target)
            payload = bytearray(json.dumps({
                'path': str(original),
                'sha256': row['sha256'],
                'profile': {'full_name': profile['representative'], 'tax_id': profile['representative_id']},
                'company': {'name': profile['company_name'], 'tax_id': profile['company_tax_id']},
            }), 'utf-8')
            output = run_reader([sys.executable, str(Path(__file__).with_name('web_company_pdf_reader.py'))],
                                payload, env={**os.environ, 'OPENBLAS_NUM_THREADS': '1',
                                'OMP_NUM_THREADS': '1', 'MKL_NUM_THREADS': '1', 'MALLOC_ARENA_MAX': '2'},
                                timeout=300)
        result = json.loads(output)
        fields = {'legible', 'company_matches', 'fiscal', 'constitution', 'representation', 'ambiguous'}
        if set(result) != fields or any(type(value) is not bool for value in result.values()):
            raise ValueError('invalid_company_reader_output')
        return {**result, 'reader_version': READER_VERSION}
    raw = read(row)
    payload=json.dumps({'data':base64.b64encode(raw).decode(),'profile':profile}).encode()
    result=subprocess.run([sys.executable,str(Path(__file__).with_name('web_document_reader.py'))],input=payload,
        stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=120,check=True,
        env={**os.environ,'OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1','MKL_NUM_THREADS':'1','MALLOC_ARENA_MAX':'2'})
    if len(result.stdout)>16000:raise ValueError('reader_output_limit')
    return json.loads(result.stdout)

def qualifies(results,company):
    clean=[r for r in results if r.get('legible') and not r.get('fictitious')]
    identity=any(all(r.get(k) for k in ('identity','name_matches','number_matches','birth_matches','expiry_read_and_valid')) for r in clean)
    return identity and (not company or any(r.get('fiscal') and r.get('company_matches') for r in clean))

async def process_profile(db,draft,lease_token=None):
    subject=draft['subject_id'];revision=draft.get('revision');profile=draft.get('profile',{})
    if not revision or missing_profile_fields(profile):return 'WAITING_DETAILS'
    user=await db.web_users.find_one({'subject_id':subject,'active':True,'email_verified':True})
    if not user or user.get('role')=='superadmin':return 'SKIPPED'
    collaboration = user.get('account_kind') == 'colaborador'
    if collaboration and user.get('collaboration_request', {}).get('state') == 'PENDING':
        return 'COLLABORATION_APPLICATION_PENDING'
    from web_access_restrictions import blocked
    if await blocked(db,user,profile):return "EXCEPTION"
    current=await db.web_access_reviews.find_one({'subject_id':subject}) or {}
    if current.get('revoked') and current.get('automatic_recheck_revision')!=revision:return 'EXCEPTION'
    if current.get('profile_revision')==revision and not current.get('revoked') and current.get('dossier_status')=='APPROVED':return 'ALREADY_APPROVED'
    docs=await db.web_personal_documents.find({'subject_id':subject,'scan_state':'CLEAN','deleted':{'$ne':True}}).sort('created_at',-1).to_list(10)
    results=[];ids=[];seen=set()
    for doc in docs:
        if expired(doc):continue
        if doc.get('sha256') in seen:continue
        seen.add(doc.get('sha256'))
        evidence=doc.get('server_reading',{})
        if evidence.get('profile_revision')!=revision or evidence.get('sha256')!=doc.get('sha256') or evidence.get('reader_version')!=READER_VERSION:
            failures=doc.get('server_read_failures',0) if doc.get('server_read_failure_version')==READER_VERSION else 0
            if failures>=2:continue
            try:result=await asyncio.to_thread(server_read,doc,profile)
            except Exception:
                await db.web_personal_documents.update_one({'_id':doc['_id']},{'$set':{'server_read_failures':failures+1,'server_read_failure_version':READER_VERSION,'server_read_state':'RETRY_OR_EXCEPTION'}})
                continue
            evidence={**result,'profile_revision':revision,'sha256':doc['sha256'],'at':datetime.now(timezone.utc)}
            await db.web_personal_documents.update_one({'_id':doc['_id'],'sha256':doc['sha256']},{'$set':{'server_reading':evidence,'server_read_state':'COMPLETE'}})
        results.append(evidence);ids.append(doc['document_id'])
        if not collaboration and profile.get('subject_type') != 'PJ' and qualifies(results, False):
            break
    if collaboration:
        return 'MANUAL_COLLABORATOR_REVIEW_REQUIRED'
    if not qualifies(results,profile.get('subject_type')=='PJ'):
        from web_registration_feedback import correction_codes
        await db.web_profile_drafts.update_one({'subject_id':subject,'revision':revision},{'$set':{'automatic_state':'NEEDS_CORRECTION_OR_EXCEPTION','automatic_issues':correction_codes(results,profile.get('subject_type')=='PJ')}})
        return 'EXCEPTION'
    stamp=datetime.now(timezone.utc);decision='automatic:'+subject+':'+revision
    if lease_token and not await db.web_job_leases.find_one({'_id':'automatic-registration','token':lease_token,'until':{'$gt':stamp}}):
        return 'LEASE_LOST'
    # Stable identity and revision prevent duplicate events. Access checks compare
    # the saved revision on every request, so later edits invalidate this result.
    if not await db.web_users.find_one({'subject_id': subject, 'active': True, 'purge_started_at': {'$exists': False}}):
        return 'EXCEPTION'
    latest=await db.web_profile_drafts.find_one({'subject_id':subject,'revision':revision,'state':'PENDING_REVIEW'})
    if not latest or await blocked(db,user,profile):return 'EXCEPTION'
    await db.web_registration_decisions.update_one({'_id':decision},{'$setOnInsert':{'subject_id':subject,'revision':revision,'at':stamp,'basis':'SERVER_DOCUMENT_CONSISTENCY','authenticity_verified':False,'documents':ids}},upsert=True)
    await db.web_verified_profiles.update_one({'subject_id':subject,'version':decision},{'$setOnInsert':{'profile':profile,'created_at':stamp,'verification_basis':'SERVER_DOCUMENT_CONSISTENCY'}},upsert=True)
    # Do not overwrite an administrative hold established while OCR was running.
    latest=await db.web_profile_drafts.find_one({'subject_id':subject,'revision':revision,'state':'PENDING_REVIEW'})
    if not latest or await blocked(db,user,profile):return 'EXCEPTION'
    try:
        await db.web_access_reviews.update_one({'subject_id':subject,'$or':[
            {'revoked':{'$ne':True}}, {'automatic_recheck_revision':revision}]},
            {'$set':{'profile_version':decision,'profile_revision':revision,'profile_complete':True,'documents_complete':True,'identity_status':'VERIFIED','dossier_status':'APPROVED','pbc_status':'PENDING','revoked':False,'valid_until':(stamp+timedelta(days=90)).isoformat(),'verification_basis':'SERVER_DOCUMENT_CONSISTENCY','authenticity_verified':False},
             '$unset':{'automatic_recheck_revision':''}},upsert=True)
    except DuplicateKeyError:return 'EXCEPTION'
    await db.web_profile_drafts.update_one({'subject_id':subject,'revision':revision},{'$set':{'state':'REVIEWED','automatic_state':'APPROVED','automatic_issues':[]}})
    for document_id,evidence in zip(ids,results):
        kinds=[]
        if qualifies([evidence],False):kinds.append('representative_identity' if profile.get('subject_type')=='PJ' else 'identity')
        if profile.get('subject_type')=='PJ' and evidence.get('legible') and evidence.get('fiscal') and evidence.get('company_matches') and not evidence.get('fictitious'):kinds.append('company_tax_document')
        if kinds:
            await db.web_personal_documents.update_one({'subject_id':subject,'document_id':document_id,'scan_state':'CLEAN','deleted':{'$ne':True}},{'$set':{'review_state':'APPROVED','dossier_state':'FILED','document_kinds':kinds,'review_decision_id':decision,'operational_evidence':True}})
    await db.web_notifications.update_one({'id':decision},{'$setOnInsert':{'subject_id':subject,'title':'Alta aprobada','body':'La documentación coincide con tu perfil. Tu alta está aprobada. Los permisos de cada operación se gestionan por separado.','read':False,'created_at':stamp}},upsert=True)
    return 'APPROVED'

async def renew_lease(db,token):
    while True:
        await asyncio.sleep(30)
        result=await db.web_job_leases.update_one({'_id':'automatic-registration','token':token},
            {'$set':{'until':datetime.now(timezone.utc)+timedelta(minutes=3)}})
        if not result.matched_count:raise RuntimeError('registration_lease_lost')

async def run(db):
    stamp=datetime.now(timezone.utc);token=str(uuid.uuid4())
    try:
        claimed=await db.web_job_leases.update_one({'_id':'automatic-registration','$or':[{'until':{'$lte':stamp}},{'until':{'$exists':False}}]}, {'$set':{'until':stamp+timedelta(minutes=3),'token':token}},upsert=True)
    except DuplicateKeyError:return
    if not (claimed.modified_count or claimed.upserted_id):return
    heartbeat=asyncio.create_task(renew_lease(db,token))
    try:
        drafts=await db.web_profile_drafts.find({'state':'PENDING_REVIEW'}).sort('auto_checked_at',1).to_list(1)
        for draft in drafts:
            try:
                result=await process_profile(db,draft,lease_token=token)
                status={'auto_last_result':result,'auto_error_type':None}
            except Exception as error:
                # A malformed old profile must not starve every later account.
                status={'auto_last_result':'PROCESSING_ERROR','auto_error_type':type(error).__name__}
            await db.web_profile_drafts.update_one({'subject_id':draft['subject_id'],'revision':draft.get('revision')},{'$set':{'auto_checked_at':stamp,**status}})
            logging.getLogger(__name__).warning('registration_check result=%s reader=%s error=%s',status['auto_last_result'],READER_VERSION,status['auto_error_type'])
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat,return_exceptions=True)
        await db.web_job_leases.update_one({'_id':'automatic-registration','token':token},{'$set':{'until':datetime.now(timezone.utc)}})

async def worker(db):
    while True:
        try:await run(db)
        except Exception:logging.getLogger(__name__).exception('registration_worker_failed')
        await asyncio.sleep(30)
