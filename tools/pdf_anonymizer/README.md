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

1. Open a PDF; pages are rendered locally.
2. Review suggested PAN, email, phone, folio/account, and demat matches.
3. Select suggestions and/or drag rectangles over any other sensitive content.
4. Optionally supply replacement text; blank means permanently remove.
5. Export to a new PDF. The source is never overwritten.
6. Run the Chavanni parser compatibility check on the export.

Redaction annotations are applied to the PDF content; they are not visual overlays. The export is rewritten with garbage collection and compression, and document metadata, links, annotations, and embedded files are removed.

## Important

- This is a local fixture-preparation aid, not a certified sanitiser. Inspect every exported page visually and review the verification report before sharing.
- Detection is heuristic and may miss names, addresses, nominees, unusual identifiers, image-only text, and non-standard layouts. Manually inspect every page.
- Redacting image content may affect scanned pages. Review them at full resolution.
- Parser success does not prove anonymisation is complete; successful redaction may also remove issuer markers needed by the parser.
- Parser compatibility is not a privacy certification. Keep the original private and export to a new file.
- Prefer fabricated test data. Never attach real investor statements to issue trackers.

## Tests

```bash
uv run pytest
uv run ruff check .
```

Tests create synthetic PDFs in memory; no real investor documents are included.
