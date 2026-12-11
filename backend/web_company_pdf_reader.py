"""WEB adapter for the bounded company PDF reader from APP 2996abf."""
from contextlib import closing
import json
import math
import sys

from admission_pdf_blocks import iter_blocks, MAX_PAGES

MAX_TEXT = 8 * 1024 * 1024
MAX_SCORES = 500_000


def evaluate_blocks(path, expected, profile, company, *, reader=None, engine=None):
    if reader is None:
        from admission_document_reader import read_bytes, create_engine
        reader = read_bytes
        if engine is None:
            engine = create_engine(identity_mode=False)
    from admission_company_evidence import evaluate_company
    pages = []
    chars = score_count = 0
    score_sum = 0.0
    next_page = 1
    # The generator's final hash check MUST complete before evaluation.
    with closing(iter_blocks(path, expected, limit=7 * 1024 * 1024)) as blocks:
        for block in blocks:
            if block.first != next_page or not block.first <= block.last <= MAX_PAGES:
                raise ValueError('company_page_coverage')
            text, scores = reader(block.data, profile, engine, True, True)
            observed = text.split('\f')
            if len(observed) != block.last - block.first + 1:
                raise ValueError('company_page_coverage')
            # Until blank-page detection is validated, an empty observation is
            # reviewable, never silently counted as legible evidence.
            if any(not page.strip() for page in observed):
                raise ValueError('company_page_unreadable')
            chars += len(text)
            if chars > MAX_TEXT:
                raise ValueError('company_text_limit')
            block_score_count = 0
            for score in scores:
                value = float(score)
                if not math.isfinite(value) or not 0 <= value <= 1:
                    raise ValueError('company_invalid_confidence')
                score_sum += value
                score_count += 1
                block_score_count += 1
                if score_count > MAX_SCORES:
                    raise ValueError('company_score_limit')
            if not block_score_count:
                raise ValueError('company_page_unreadable')
            pages.extend(observed)
            next_page = block.last + 1
    if not pages or not score_count:
        raise ValueError('company_page_unreadable')
    result = evaluate_company('\f'.join(pages), score_sum / score_count, profile, company)
    return result


if __name__ == '__main__':
    data = sys.stdin.buffer.read(16385)
    if len(data) > 16384:
        raise ValueError('company_reader_input_limit')
    job = json.loads(data)
    print(json.dumps(evaluate_blocks(job['path'], job['sha256'], job['profile'], job['company'])))
