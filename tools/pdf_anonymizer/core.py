"""PDF inspection and permanent redaction primitives."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pymupdf as fitz

PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PAN", re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b", re.I)),
    ("Email", re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)),
    ("Phone", re.compile(r"(?<!\d)(?:\+91[ -]?)?[6-9]\d{9}(?!\d)")),
    ("Folio / account", re.compile(r"(?i)\b(?:folio(?:\s*(?:no|number))?|account\s*(?:no|number)|client\s*id)\s*[:#-]?\s*[A-Z0-9/-]{5,}")),
    ("DP / demat", re.compile(r"(?i)\b(?:DP\s*ID|demat(?:\s*account)?|beneficiary\s*account)\s*[:#-]?\s*[A-Z0-9/-]{8,}")),
)


@dataclass(frozen=True)
class SuggestedRedaction:
    page_index: int
    label: str
    text: str
    rect: fitz.Rect


@dataclass(frozen=True)
class Redaction:
    page_index: int
    rect: fitz.Rect
    replacement: str = ""


def inspect_pdf(path: str | Path) -> tuple[int, list[SuggestedRedaction]]:
    suggestions: list[SuggestedRedaction] = []
    with fitz.open(path) as doc:
        for page_index, page in enumerate(doc):
            text = page.get_text("text")
            for label, pattern in PATTERNS:
                for match in pattern.finditer(text):
                    value = match.group(0).strip()
                    for found in page.search_for(value):
                        rect = fitz.Rect(found)
                        if not any(
                            old.page_index == page_index and old.rect.intersects(rect)
                            for old in suggestions
                        ):
                            suggestions.append(SuggestedRedaction(page_index, label, value, rect))
        return len(doc), suggestions


def _text_in_rect(page: fitz.Page, rect: fitz.Rect) -> str:
    return " ".join(
        str(word[4])
        for word in page.get_text("words")
        if fitz.Rect(word[:4]).intersects(rect)
    )


def redact_pdf(source: str | Path, destination: str | Path, redactions: list[Redaction]) -> list[str]:
    """Permanently redact selected regions and verify the removed text layer."""
    src, dst = Path(source), Path(destination)
    if src.resolve() == dst.resolve():
        raise ValueError("Choose a new output path; the source PDF is never overwritten.")
    if not redactions:
        raise ValueError("Select at least one region to redact.")

    removed_regions: list[tuple[int, fitz.Rect, str, str]] = []
    with fitz.open(src) as doc:
        for item in redactions:
            if not 0 <= item.page_index < len(doc):
                raise ValueError("A redaction refers to a missing page.")
            page = doc[item.page_index]
            rect = fitz.Rect(item.rect) & page.rect
            if rect.is_empty or rect.is_infinite:
                continue
            text = _text_in_rect(page, rect)
            if text:
                removed_regions.append((item.page_index, rect, text, item.replacement))
            page.add_redact_annot(rect, fill=(0, 0, 0), cross_out=False)

        for page in doc:
            page.apply_redactions(images=2, graphics=1, text=0)

        # Add optional synthetic replacement only after the original content is removed.
        for item in redactions:
            if item.replacement:
                rect = fitz.Rect(item.rect) & doc[item.page_index].rect
                if not rect.is_empty:
                    inserted = doc[item.page_index].insert_textbox(
                        rect, item.replacement,
                        fontsize=max(5, min(10, rect.height * 0.65)),
                        fontname="helv", color=(1, 1, 1), align=fitz.TEXT_ALIGN_CENTER,
                    )
                    if inserted < 0:
                        raise ValueError(
                            "Replacement text does not fit the selected region. "
                            "Make the selection larger or use shorter replacement text."
                        )

        for page in doc:
            for link in page.get_links():
                page.delete_link(link)
            for annot in list(page.annots() or []):
                page.delete_annot(annot)
        for name in doc.embfile_names():
            doc.embfile_del(name)
        doc.set_metadata({})
        dst.parent.mkdir(parents=True, exist_ok=True)
        doc.save(dst, garbage=4, deflate=True, clean=True)

    residual: list[str] = []
    with fitz.open(dst) as exported:
        for page_index, rect, _, replacement in removed_regions:
            value = exported[page_index].get_textbox(rect).strip()
            if value != replacement.strip():
                residual.append(value)
    if residual:
        dst.unlink(missing_ok=True)
        raise RuntimeError(
            "Verification failed: text remains inside a selected region. "
            "The output was deleted; adjust the redaction region and retry."
        )
    return [value for _, _, value, _ in removed_regions]
