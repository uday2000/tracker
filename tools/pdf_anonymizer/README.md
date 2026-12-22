# Chavanni PDF Anonymizer

A standalone, local-only desktop utility inside Tracker. It uses PyMuPDF for PDF inspection and permanent redaction, PySide6 for the desktop UI, and Chavanni's existing CAS parser for an optional post-export compatibility check.

## Run

Requires Python 3.12+ and uv.

```bash
cd tools/pdf_anonymizer
uv sync
uv run python app.py
```

This tool has its own dependency environment. It installs PyMuPDF and Qt for the utility without adding either to the main Tracker application's dependencies.

## Workflow

1. Choose **Open PDF…**. Pages are rendered locally; use **Page** to move through the document.
2. Review suggested matches. Dashed amber rectangles show detected text regions; detection is heuristic.
3. Tick suggestions and choose **Add checked suggestions**. To cover content not detected, drag a rectangle over it directly on the page. Queued regions have solid red outlines.
4. To undo a selection, choose it in **Queued regions** and click **Remove selected queued region**.
5. Leave **Replacement text** blank to remove content. For synthetic fixtures, enter made-up replacement text; the original is removed first and the replacement is inserted in the selected region.
6. Choose **Permanently redact and export…** and save to a new file. The source is never overwritten. The utility verifies selected text is no longer extractable inside selected regions; a failed output is deleted.
7. Reopen the export independently and inspect every page at normal and high zoom, including images and page edges. Optionally choose **Check parser compatibility…** to see whether Chavanni can still parse it.

Redaction annotations are applied to the PDF content; they are not visual overlays. The export is rewritten with garbage collection and compression, and document metadata, links, annotations, and embedded files are removed.

## Important

- This is a local fixture-preparation aid, not a certified sanitiser. Inspect every exported page visually and review the verification report before sharing.
- Detection is heuristic and may miss names, addresses, nominees, unusual identifiers, image-only text, text converted to vector paths, and non-standard layouts. Manually inspect every page. The selection list only detects text that PyMuPDF can extract and match; it is not a full-document privacy scan.
- Redacting image content may affect scanned pages. A redaction rectangle can cover pixels in a scanned page, but text-layer verification cannot prove that sensitive pixels were removed. Review scanned pages at full resolution.
- The export check verifies only that text recorded inside selected regions is no longer extractable there. It does not inspect every unselected region, OCR hidden text in images, or certify that metadata and visual content are safe. Parser success does not prove anonymisation is complete; successful redaction may also remove issuer markers needed by the parser.
- Parser compatibility is not a privacy certification. Keep the original private and export to a new file.
- Prefer fabricated test data. Never attach real investor statements to issue trackers.

## Packaging boundary

This utility is intentionally separate from the main Chavanni app: install its own dependencies in `tools/pdf_anonymizer`. It is not included in the Windows Chavanni portable bundle and does not add PyMuPDF or PySide6 to the main application's runtime.

## Tests

```bash
uv run pytest
uv run ruff check .
```

Tests create synthetic PDFs in memory; no real investor documents are included.
