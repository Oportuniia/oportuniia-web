"""Private PDF derivatives for the company OCR worker; never replace original.
Requires a resource-supervised worker. Native decoder allocations are not
bounded by serialized size. Input is a verified private immutable file.
"""
from dataclasses import dataclass
from contextlib import closing
from pathlib import Path
import hashlib
import math
import tempfile
import pypdfium2 as pdfium

MIB = 1024 * 1024
BLOCK_LIMIT = 10 * MIB
ORIGINAL_LIMIT = 150 * MIB
MAX_PAGES = 1000
MAX_PIXELS = 18_000_000

@dataclass(frozen=True)
class Block:
    first: int
    last: int
    data: bytes
    rasterized: bool = False

def digest(path):
    h = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(MIB), b''):
            h.update(chunk)
    return h.hexdigest()

def _copy(src, first, stop, path):
    with pdfium.PdfDocument.new() as out:
        out.import_pages(src, pages=list(range(first, stop)))
        out.save(path)

def _rasterize(src, index, path, limit):
    with closing(src[index]) as page:
        tp = page.get_textpage()
        try:
            if tp.get_text_range().strip():
                raise ValueError('oversized_page_native_text')
        finally:
            tp.close()
        width, height = page.get_size()
        if not (math.isfinite(width) and math.isfinite(height) and width > 0 and height > 0):
            raise ValueError('invalid_page_dimensions')
        scale = min(300 / 72, math.sqrt(MAX_PIXELS / (width * height)), 6000 / max(width, height))
        if scale < 150 / 72:
            raise ValueError('oversized_page_resolution')
        bitmap = page.render(scale=scale, limit_image_cache=True)
        try:
            image = bitmap.to_pil().convert('RGB')
        finally:
            bitmap.close()
        try:
            if image.width * image.height > MAX_PIXELS + 12000:
                raise ValueError('raster_pixel_limit')
            for quality in (95, 92, 90, 85):
                image.save(path, format='PDF', resolution=scale * 72, quality=quality)
                if path.stat().st_size <= limit:
                    return
        finally:
            image.close()
        raise ValueError('page_requires_review')

def iter_blocks(original, expected_sha256, limit=BLOCK_LIMIT, max_pages=20):
    """Exhaust before deciding evidence. Read at most one block into Python."""
    original = Path(original)
    if not (0 < limit <= BLOCK_LIMIT and 1 <= max_pages <= 20):
        raise ValueError('invalid_block_limits')
    if not 0 < original.stat().st_size <= ORIGINAL_LIMIT:
        raise ValueError('original_byte_limit')
    if digest(original) != expected_sha256:
        raise ValueError('document_integrity_failure')
    with tempfile.TemporaryDirectory(prefix='admission-ocr-') as tmp:
        path = Path(tmp) / 'block.pdf'
        with pdfium.PdfDocument(original) as src:
            count = len(src)
            if not 1 <= count <= MAX_PAGES:
                raise ValueError('document_page_limit')
            start = 0
            while start < count:
                end = min(start + max_pages, count)
                rasterized = False
                while True:
                    _copy(src, start, end, path)
                    if path.stat().st_size <= limit:
                        break
                    if end - start == 1:
                        _rasterize(src, start, path, limit)
                        rasterized = True
                        break
                    end = start + max(1, (end - start) // 2)
                with pdfium.PdfDocument(path) as check:
                    if len(check) != end - start:
                        raise ValueError('block_page_count_mismatch')
                with path.open('rb') as stream:
                    data = stream.read(limit + 1)
                if len(data) > limit:
                    raise ValueError('block_byte_limit')
                yield Block(start + 1, end, data, rasterized)
                del data
                start = end
        if digest(original) != expected_sha256:
            raise ValueError('document_integrity_failure')
