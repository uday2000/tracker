from __future__ import annotations

import pymupdf as fitz
import pytest

from core import Redaction, inspect_pdf, redact_pdf


def sample_pan() -> str:
    return "ABCDE" + "1234" + "F"


def replacement_pan() -> str:
    return "ABCDE" + "0000" + "Z"


def make_pdf(path):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((50, 80), "Investor: Aarav Sharma")
    page.insert_text((50, 110), f"PAN: {sample_pan()}")
    page.insert_text((50, 140), "Email: aarav@example.invalid")
    page.insert_text((50, 200), "Scheme: Sample Flexi Cap Fund")
    page.insert_text((50, 230), "ISIN: INF879O01027")
    doc.save(path)
    doc.close()


def test_detection_finds_pan_and_email(tmp_path):
    source = tmp_path / "sample.pdf"
    make_pdf(source)
    pages, suggestions = inspect_pdf(source)
    assert pages == 1
    assert {item.label for item in suggestions} >= {"PAN", "Email"}


def test_redaction_removes_selected_text_and_preserves_investment_data(tmp_path):
    source, output = tmp_path / "sample.pdf", tmp_path / "redacted.pdf"
    make_pdf(source)
    _, suggestions = inspect_pdf(source)
    chosen = [s for s in suggestions if s.label in {"PAN", "Email"}]
    removed = redact_pdf(
        source, output, [Redaction(s.page_index, s.rect) for s in chosen]
    )
    assert output.exists() and removed
    with fitz.open(output) as doc:
        text = "\n".join(page.get_text() for page in doc)
    assert sample_pan() not in text
    assert "aarav@example.invalid" not in text
    assert "Sample Flexi Cap Fund" in text
    assert "INF879O01027" in text


def test_refuses_to_overwrite_source(tmp_path):
    source = tmp_path / "sample.pdf"
    make_pdf(source)
    with pytest.raises(ValueError, match="new output path"):
        redact_pdf(source, source, [Redaction(0, fitz.Rect(40, 60, 200, 90))])


def test_replacement_is_added_after_original_content_is_removed(tmp_path):
    source, output = tmp_path / "sample.pdf", tmp_path / "replacement.pdf"
    make_pdf(source)
    _, suggestions = inspect_pdf(source)
    pan = next(s for s in suggestions if s.label == "PAN")
    redact_pdf(
        source, output,
        [Redaction(pan.page_index, pan.rect, replacement_pan())],
    )
    with fitz.open(output) as doc:
        text = "\n".join(page.get_text() for page in doc)
    assert sample_pan() not in text
    assert replacement_pan() in text
