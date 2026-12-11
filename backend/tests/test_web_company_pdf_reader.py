import hashlib

import pypdfium2 as pdfium
import pytest

from web_company_pdf_reader import evaluate_blocks


def test_company_pdf_reads_all_blocks_and_checks_original_hash(tmp_path):
    original = tmp_path / "company.pdf"
    with pdfium.PdfDocument.new() as pdf:
        for index in range(120):
            pdf.new_page(595, 842, index=index).close()
        pdf.save(original)
    coverage = []

    def synthetic_reader(block, profile, engine, return_text, prefer_pdf_text):
        assert return_text and prefer_pdf_text
        with pdfium.PdfDocument(block) as pdf:
            coverage.append(len(pdf))
            text = "ESCRITURA DE CONSTITUCION DE SOCIEDAD EJEMPLO SL NIF B00000000. " * 3
            return "\f".join([text] * len(pdf)), [0.98] * len(pdf)

    profile = {"full_name": "Persona Ejemplo", "tax_id": "00000000T"}
    company = {"name": "Sociedad Ejemplo SL", "tax_id": "B00000000"}
    digest = hashlib.sha256(original.read_bytes()).hexdigest()
    result = evaluate_blocks(original, digest, profile, company, reader=synthetic_reader)
    assert sum(coverage) == 120
    assert len(coverage) > 1
    assert result["legible"] and result["constitution"] and result["company_matches"]
    with pytest.raises(ValueError):
        evaluate_blocks(original, "0" * 64, profile, company, reader=synthetic_reader)
