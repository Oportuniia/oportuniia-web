"""Private document storage. R2 receives only authenticated ciphertext.

Per-record backend/key version preserves existing KMS objects and supports key
rotation without rewriting historical documents. No public or presigned URLs.
"""
import base64
import hashlib
import os
from contextlib import closing
from tempfile import TemporaryFile
from urllib.parse import urlparse

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAX_BYTES = 20 * 1024 * 1024
COMPANY_PDF_MAX_BYTES = 150 * 1024 * 1024
CHUNK_BYTES = 1024 * 1024


def backend():
    return os.getenv('WEB_PERSONAL_STORAGE_BACKEND', 's3-kms')


def key_id():
    value = os.getenv('WEB_PERSONAL_KEY_ID', 'V1')
    if not value.isalnum() or len(value) > 20:
        raise ValueError('invalid_document_key_version')
    return value


def encryption_key(version):
    if not version.isalnum() or len(version) > 20:
        raise ValueError('invalid_document_key_version')
    key = base64.b64decode(os.environ['WEB_PERSONAL_ENCRYPTION_KEY_' + version], validate=True)
    if len(key) != 32:
        raise ValueError('invalid_document_key')
    return key


def ready():
    if os.getenv('WEB_PERSONAL_UPLOADS_ENABLED') != 'true' or not os.getenv('WEB_PERSONAL_BUCKET'):
        return False
    if backend() == 's3-kms':
        return bool(os.getenv('WEB_PERSONAL_KMS_KEY_ID'))
    if backend() != 'r2-aesgcm':
        return False
    try:
        encryption_key(key_id())
        endpoint = urlparse(os.environ['WEB_PERSONAL_R2_ENDPOINT'])
        return (endpoint.scheme == 'https' and bool(endpoint.hostname)
                and bool(os.getenv('WEB_PERSONAL_R2_ACCESS_KEY_ID'))
                and bool(os.getenv('WEB_PERSONAL_R2_SECRET_ACCESS_KEY')))
    except (KeyError, ValueError):
        return False


def client(storage_backend=None):
    import boto3
    if (storage_backend or backend()) == 'r2-aesgcm':
        return boto3.client('s3', endpoint_url=os.environ['WEB_PERSONAL_R2_ENDPOINT'], region_name='auto',
                            aws_access_key_id=os.environ['WEB_PERSONAL_R2_ACCESS_KEY_ID'],
                            aws_secret_access_key=os.environ['WEB_PERSONAL_R2_SECRET_ACCESS_KEY'])
    return boto3.client('s3')


def aad(row):
    return ('OPORTUNIIA_PERSONAL_V1\0' + row['subject_id'] + '\0' + row['document_id']
            + '\0' + row['storage_key']).encode()


def encrypt(data, row):
    nonce = os.urandom(12)
    return nonce + AESGCM(encryption_key(row['encryption_key_id'])).encrypt(nonce, data, aad(row))


def decrypt(data, row):
    if len(data) < 28 or len(data) > MAX_BYTES + 28:
        raise ValueError('invalid_document_ciphertext')
    return AESGCM(encryption_key(row['encryption_key_id'])).decrypt(data[:12], data[12:], aad(row))


def write(data, row):
    row['storage_backend'] = backend()
    row['storage_bucket'] = os.environ['WEB_PERSONAL_BUCKET']
    options = {}
    body, mime = data, row['mime']
    if backend() == 'r2-aesgcm':
        row['encryption_key_id'] = key_id()
        body, mime = encrypt(data, row), 'application/octet-stream'
    elif backend() == 's3-kms':
        options = dict(ServerSideEncryption='aws:kms', SSEKMSKeyId=os.environ['WEB_PERSONAL_KMS_KEY_ID'])
    else:
        raise ValueError('unsupported_document_storage')
    client().put_object(Bucket=row['storage_bucket'], Key=row['storage_key'], Body=body,
                        ContentType=mime, **options)


def read(row):
    storage_backend = row.get('storage_backend', 's3-kms')
    obj = client(storage_backend).get_object(Bucket=row.get('storage_bucket') or os.environ['WEB_PERSONAL_BUCKET'], Key=row['storage_key'])
    data = obj['Body'].read(MAX_BYTES + 29)
    if storage_backend == 'r2-aesgcm':
        data = decrypt(data, row)
    elif storage_backend != 's3-kms':
        raise ValueError('unsupported_document_storage')
    if len(data) > MAX_BYTES or hashlib.sha256(data).hexdigest() != row['sha256']:
        raise ValueError('document_integrity_failure')
    return data

def copy_verified(source, target, row, transform=None):
    """Copy the exact original into a private destination and verify its digest."""
    remaining = row['size']
    limit = COMPANY_PDF_MAX_BYTES if row.get('large_company_pdf') and row['mime'] == 'application/pdf' else MAX_BYTES
    if not 0 < remaining <= limit:
        raise ValueError('document_size_limit')
    digest = hashlib.sha256()
    while remaining:
        block = source.read(min(remaining, CHUNK_BYTES))
        if not block:
            raise ValueError('document_integrity_failure')
        remaining -= len(block)
        data = transform.update(block) if transform is not None else block
        digest.update(data)
        target.write(data)
    if transform is not None:
        transform.finalize_with_tag(source.read(16))
    if source.read(1) or digest.hexdigest() != row['sha256']:
        raise ValueError('document_integrity_failure')
    target.seek(0)


def write_original(source, row):
    """Upload a seekable verified original, preserving the existing storage formats."""
    row['storage_backend'] = backend()
    row['storage_bucket'] = os.environ['WEB_PERSONAL_BUCKET']
    location = dict(Bucket=row['storage_bucket'], Key=row['storage_key'])
    if row['storage_backend'] == 's3-kms':
        client().put_object(**location, Body=source, ContentLength=row['size'], ContentType=row['mime'],
                            ServerSideEncryption='aws:kms', SSEKMSKeyId=os.environ['WEB_PERSONAL_KMS_KEY_ID'])
        return
    if row['storage_backend'] != 'r2-aesgcm':
        raise ValueError('unsupported_document_storage')
    row['encryption_key_id'] = key_id()
    nonce = os.urandom(12)
    encryptor = Cipher(algorithms.AES(encryption_key(row['encryption_key_id'])), modes.GCM(nonce)).encryptor()
    encryptor.authenticate_additional_data(aad(row))
    with TemporaryFile() as sealed:
        sealed.write(nonce)
        while block := source.read(CHUNK_BYTES):
            sealed.write(encryptor.update(block))
        sealed.write(encryptor.finalize())
        sealed.write(encryptor.tag)
        sealed.seek(0)
        client().put_object(**location, Body=sealed, ContentLength=row['size'] + 28,
                            ContentType='application/octet-stream')


def read_original_into(row, target):
    storage_backend = row.get('storage_backend', 's3-kms')
    obj = client(storage_backend).get_object(Bucket=row.get('storage_bucket') or os.environ['WEB_PERSONAL_BUCKET'],
                                              Key=row['storage_key'])
    with closing(obj['Body']) as source:
        decryptor = None
        if storage_backend == 'r2-aesgcm':
            nonce = source.read(12)
            decryptor = Cipher(algorithms.AES(encryption_key(row['encryption_key_id'])), modes.GCM(nonce)).decryptor()
            decryptor.authenticate_additional_data(aad(row))
        elif storage_backend != 's3-kms':
            raise ValueError('unsupported_document_storage')
        copy_verified(source, target, row, decryptor)
