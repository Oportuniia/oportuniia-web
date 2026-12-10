import {post} from './api.js';

const limit = 20 * 1024 * 1024;
const quarantineHost = 'oportuniia-document-quarantine-257719178923.s3.eu-north-1.amazonaws.com';

export async function uploadPersonalDocument(file, category, mode) {
  if (mode !== 'external-quarantine') {
    const form = new FormData();
    form.append('file', file);
    form.append('category', category);
    return post('investor/personal-documents', form);
  }
  if (!file.size || file.size > limit) throw Error('El documento debe ocupar como máximo 20 MB.');
  if (!['application/pdf', 'image/jpeg', 'image/png'].includes(file.type)) {
    throw Error('Adjunta un PDF o una imagen JPG o PNG.');
  }
  const hash = await crypto.subtle.digest('SHA-256', await file.arrayBuffer());
  const sha256 = Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('');
  const intent = await post('investor/personal-documents/upload-intent', {
    category, mime: file.type, size: file.size, sha256, filename: file.name,
  });
  const target = new URL(intent.upload.url);
  if (target.protocol !== 'https:' || target.host !== quarantineHost || target.username || target.password) {
    throw Error('No se pudo confirmar el destino seguro del documento.');
  }
  const form = new FormData();
  for (const [name, value] of Object.entries(intent.upload.fields)) form.append(name, value);
  form.append('file', file);
  const response = await fetch(target, {method: 'POST', body: form, credentials: 'omit', redirect: 'error'});
  if (!response.ok) throw Error('La custodia segura no ha recibido el documento. Inténtalo de nuevo.');
  return {document_id: intent.document_id, scan_state: intent.scan_state};
}
