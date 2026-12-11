// Same SHA-256 implementation and 1 MiB slices as APP's admission upload.
import {sha256} from './vendor/noble-hashes-1.8.0/sha2.mjs';

const MIB = 1024 * 1024;

export async function hashDocument(file) {
    if (!Number.isSafeInteger(file.size) || file.size <= 0 || file.size > 150 * MIB) {
        throw new Error('Tamaño de archivo no válido.');
    }
    const hash = sha256.create();
    try {
        for (let offset = 0; offset < file.size; offset += MIB) {
            const end = Math.min(file.size, offset + MIB);
            const bytes = new Uint8Array(await file.slice(offset, end).arrayBuffer());
            if (bytes.length !== end - offset) throw new Error('Lectura incompleta del archivo.');
            hash.update(bytes);
        }
        return Array.from(hash.digest(), byte => byte.toString(16).padStart(2, '0')).join('');
    } finally {
        hash.destroy();
    }
}
