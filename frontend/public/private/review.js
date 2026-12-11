import {api,post,esc} from './api.js';
const host=document.querySelector('#account-content');
async function queue(){try{const result=await api('staff/reviews');host.innerHTML=result.items.length?result.items.map(row=>`<article class="card"><h2>${esc(row.profile?.full_name||'Perfil pendiente')}</h2><button class="button" data-review="${esc(row.subject_id)}">Revisar expediente</button></article>`).join(''):'<p>No hay perfiles pendientes.</p>';host.querySelectorAll('[data-review]').forEach(b=>b.onclick=()=>review(b.dataset.review))}catch(error){host.textContent=error.message+' El acceso está restringido al equipo autorizado con verificación en dos pasos.'}}
async function review(subject){try{const result=await api('staff/reviews/'+encodeURIComponent(subject));if (result.account?.collaboration_request_state === 'PENDING') {
    host.innerHTML = `<h2>Solicitud de colaboración</h2><p>${esc(result.account.name)} · ${esc(result.account.email)}</p>
      <form><label>Motivo de aprobación<textarea name="reason" minlength="20" maxlength="2000" required></textarea></label>
      <button class="button primary">Aprobar solicitud y habilitar documentación</button><p role="status"></p></form>`;
    host.querySelector('form').onsubmit = async event => {
        event.preventDefault();
        const form = event.target;
        const button = form.querySelector('button');
        button.disabled = true;
        try {
            await post('staff/reviews/' + encodeURIComponent(subject) + '/collaboration-approval', {reason: form.elements.reason.value});
            await queue();
        } catch (error) {
            form.querySelector('[role=status]').textContent = error.message;
            button.disabled = false;
        }
    };
    return;
}
host.innerHTML=`<h2>Contrastar perfil y documentación</h2><dl>${Object.entries(result.profile).filter(([k])=>k!=='consents').map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl><h3>Documentación aportada</h3>${result.documents.map(d=>`<p>${esc(d.category)} · ${esc(d.scan_state)}${d.scan_state==='CLEAN'?` · <a target="_blank" rel="noopener" href="/api/staff/reviews/${encodeURIComponent(subject)}/documents/${encodeURIComponent(d.document_id)}">Consultar archivo</a>`:''}</p>`).join('')}<p>Campos pendientes: ${esc(result.missing_fields.join(', ')||'Ninguno')}</p><form><label>Decisión<select name="decision"><option value="REJECT">Solicitar correcciones</option><option value="APPROVE">Aprobar perfil contrastado</option></select></label><label>Motivo y comprobaciones realizadas<textarea name="reason" required minlength="20" maxlength="2000"></textarea></label><label class="check"><input name="identity_contrasted" type="checkbox">He contrastado la identidad y la representación.</label><label class="check"><input name="dossier_contrasted" type="checkbox">He revisado y contrastado el expediente completo.</label><label class="check"><input name="pbc_cleared" type="checkbox">La revisión PBC/FT correspondiente está completada.</label><p>La aprobación no concede acceso a operaciones concretas. Los documentos en cuarentena, infectados o con análisis fallido impiden aprobar el expediente.</p><button class="button primary">Registrar decisión</button><p id="review-status" role="status"></p></form>`;host.querySelector('form').onsubmit=async e=>{e.preventDefault();const f=e.target;const button=f.querySelector('button');button.disabled=true;try{await post('staff/reviews/'+encodeURIComponent(subject),{expected_revision:result.revision,decision:f.elements.decision.value,reason:f.elements.reason.value,reviewed_document_ids:result.documents.map(d=>d.document_id),identity_contrasted:f.elements.identity_contrasted.checked,dossier_contrasted:f.elements.dossier_contrasted.checked,pbc_cleared:f.elements.pbc_cleared.checked});await queue()}catch(error){document.querySelector('#review-status').textContent=error.message}finally{button.disabled=false}}}catch(error){host.textContent=error.message}}
queue();
