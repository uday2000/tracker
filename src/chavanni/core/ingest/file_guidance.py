"""Structured guidance when no parser fits a file (issue #37).

Only column headings made of fixed words are ever shown; all other cells, other rows and sheet
names stay private. At most the first 50 rows are read for this message.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass
from typing import Any
from xml.etree import ElementTree as ET

from chavanni.core.ingest.models import IngestionError
from chavanni.core.log_redaction import redact_text

MAX_GUIDANCE_ROWS = 50
XLSX_MAX_UNPACKED_BYTES = 100 * 1024 * 1024
XLSX_MAX_ROWS = 200_000
XLSX_MAX_COLUMNS = 16_384
XLSX_MAX_USED_COLUMNS = 256


@dataclass(frozen=True, slots=True)
class SupportedFormat:
    """One format Chavanni can read, with where the user downloads it."""

    name: str
    format: str
    download: str

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "format": self.format, "download": self.download}


@dataclass(frozen=True, slots=True)
class FileInspection:
    """What an unrecognised file looks like, without row contents or sheet names."""

    kind: str  # csv | excel | pdf | locked_pdf | other
    kind_label: str
    columns: tuple[str, ...] = ()
    other_columns: int = 0
    brand: str | None = None
    header_row_index: int | None = None
    delimiter: str | None = None
    # The qualifying header cells only, reusable by #40 without exposing anything else.
    raw_columns: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class UnknownFileInfo:
    """The structured answer for a file no parser fits."""

    inspection: FileInspection
    supported: tuple[SupportedFormat, ...]
    recommended: tuple[SupportedFormat, ...]
    message: str

    @property
    def kind(self) -> str:
        return self.inspection.kind

    @property
    def kind_label(self) -> str:
        return self.inspection.kind_label

    @property
    def columns(self) -> tuple[str, ...]:
        return self.inspection.columns

    @property
    def other_columns(self) -> int:
        return self.inspection.other_columns

    @property
    def brand(self) -> str | None:
        return self.inspection.brand


SUPPORTED_FORMATS: tuple[SupportedFormat, ...] = (
    SupportedFormat(
        "Chavanni CSV",
        "CSV",
        "Download the Chavanni CSV template on Inbox & Sync → Download CSV template and fill in "
        "one row per transaction (works for EPF, PPF and any broker).",
    ),
    SupportedFormat(
        "Zerodha Console tradebook",
        "CSV or XLSX",
        "Zerodha Console → Reports → Tradebook, choose Segment: Equity, and export CSV or XLSX.",
    ),
    SupportedFormat(
        "HDFC Securities Equity Trade Report",
        "AGTS CSV",
        (
            "Export the Equity Trade Report / AGTS CSV from HDFC Securities. This is a securities "
            "tradebook, not an HDFC Bank account statement."
        ),
    ),
    SupportedFormat(
        "CAMS / KFintech mutual fund CAS",
        "Password-protected PDF",
        "Request a Detailed CAS PDF from CAMS, KFintech or MFCentral (not Summary), and save its "
        "password in Settings → Security & Secrets.",
    ),
    SupportedFormat(
        "NSDL / CDSL demat CAS",
        "Password-protected PDF",
        "Download the monthly consolidated demat CAS PDF from NSDL or CDSL.",
    ),
    SupportedFormat(
        "CDSL Easi DPC9 / CSV",
        "DPC9 or CSV",
        "CDSL Easi → Transaction-cum-Holding CSV, or download the DPC9 transaction file.",
    ),
)

_BY_NAME = {f.name: f for f in SUPPORTED_FORMATS}
_KNOWN_BRANDS = (
    "Groww",
    "Zerodha",
    "Upstox",
    "ICICI Direct",
    "HDFC Securities",
    "Kotak Securities",
    "Angel One",
    "5paisa",
    "Paytm Money",
    "INDmoney",
    "Motilal Oswal",
    "Axis Direct",
    "SBI Securities",
    "CAMS",
    "KFintech",
    "NSDL",
    "CDSL",
)
_ARTICLE = {
    "csv": "a",
    "excel": "an",
    "pdf": "a",
    "locked_pdf": "a",
    "damaged_pdf": "a",
    "other": "an",
}

# Every word of a cell must be one of these for the cell to be shown as a column heading.
COLUMN_WORDS = frozenset(
    """
    account accounts address amount amounts asset avg average balance bo boid buy cap category
    client code counter credit current date dates datetime day debit description detail details
    dt earmarked entry exch exchange execution executed folio folios free from fund funds
    holding holdings id ids in instrument isin locked market name names narration nav no number
    numbers order orders out pan particular particulars party pledged price prices qty quantity
    quantities rate rates remarks sale script scrip security segment sell series settlement
    share shares side status stock stocks sub symbol symbols time timestamp to total trade trading
    txn type types unit units value values
    """.split()
)
# Letters and digits of every script, so that a word that isn't in the list is never skipped.
_WORD_RE = re.compile(r"[^\W_]+")
_LONG_DIGITS = re.compile(r"\d{6,}")


def mask_column_name(name: object) -> str:
    """Mask PANs and personal numbers in a header/sheet name; never called on row values."""
    text = " ".join(str(name or "").split())
    text = redact_text(text)
    return _LONG_DIGITS.sub(lambda m: "******" + m.group(0)[-4:], text)


def _brand_in(texts: list[str]) -> str | None:
    joined = " ".join(t for t in texts if t).lower()
    for brand in _KNOWN_BRANDS:
        if brand.lower() in joined:
            return brand
    return None


def _is_column_cell(cell: str) -> bool:
    words = _WORD_RE.findall(str(cell).strip().lower())
    return bool(words) and all(word in COLUMN_WORDS for word in words)


def _header_from_rows(rows: list[list[str]]) -> tuple[tuple[str, ...], int, int | None]:
    """The row with the most column-word cells (at least two); never other row text."""
    best: tuple[int, int, tuple[str, ...], int] | None = None
    for row_index, row in enumerate(rows, start=1):
        cells = [str(c).strip() for c in row if str(c).strip()]
        qualifying = [c for c in cells if _is_column_cell(c)]
        if len(qualifying) < 2:
            continue
        columns = tuple(mask_column_name(c) for c in qualifying)
        candidate = (len(columns), -row_index, columns, len(cells) - len(qualifying))
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    if best is None:
        return (), 0, None
    _, negative_row, columns, other = best
    return columns, other, -negative_row


def _pdf_inspect(raw_bytes: bytes, filename: str) -> FileInspection:
    locked = False
    damaged = False
    try:
        import pypdfium2 as pdfium

        try:
            doc = pdfium.PdfDocument(io.BytesIO(raw_bytes), password="")
        except Exception as exc:  # noqa: BLE001 - pdfium raises PdfiumError with message
            if "PASSWORD" in str(exc).upper():
                locked = True
            else:
                damaged = True
            doc = None
        if doc is not None:
            try:
                pages = len(doc)
                if pages <= 0:
                    damaged = True
                else:
                    for idx in range(pages):
                        page = doc[idx]
                        try:
                            text = page.get_textpage()
                            text.close()
                        finally:
                            page.close()
            except Exception:  # noqa: BLE001 - a page that cannot load means the PDF is damaged
                damaged = True
            finally:
                doc.close()
    except Exception:  # noqa: BLE001 - a damaged PDF is still a PDF for guidance
        pass
    if locked:
        kind, label = "locked_pdf", "locked PDF document"
    elif damaged:
        kind, label = "damaged_pdf", "damaged PDF document"
    else:
        kind, label = "pdf", "PDF document"
    return FileInspection(kind=kind, kind_label=label, brand=_brand_in([filename]))


def decode_csv_text(raw_bytes: bytes, max_bytes: int | None = None) -> str:
    """Decode CSV bytes safely: UTF-8, UTF-16 with or without a byte-order mark, or Latin-1."""
    data = raw_bytes if max_bytes is None else raw_bytes[:max_bytes]
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16", errors="strict")
        except UnicodeDecodeError:
            pass
    if b"\x00" in data[:400]:
        probe = data[:400]
        even = probe[0:400:2].count(0)
        odd = probe[1:400:2].count(0)
        # UTF-16-LE puts the zero high byte at odd offsets for ASCII; BE at even offsets.
        order = ("utf-16-le", "utf-16-be") if odd >= even else ("utf-16-be", "utf-16-le")
        for encoding in order:
            chunk = data[: len(data) - (len(data) % 2)]
            try:
                return chunk.decode(encoding, errors="strict")
            except UnicodeDecodeError:
                continue
    try:
        return data.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        pass
    return data.decode("latin-1", errors="replace")


def _decode_csv_head(raw_bytes: bytes) -> str:
    return decode_csv_text(raw_bytes, max_bytes=2 * 1024 * 1024)


def detect_csv_delimiter(text: str) -> str:
    """Pick the delimiter that gives the widest, most consistent set of rows."""
    sample = "\n".join(text.splitlines()[:40])
    best: tuple[tuple[int, int, int, int], str] | None = None
    for index, delimiter in enumerate((",", ";", "\t", "|")):
        try:
            rows = list(csv.reader(io.StringIO(sample, newline=""), delimiter=delimiter))
        except csv.Error:
            continue
        widths = [
            sum(1 for c in r if str(c).strip())
            for r in rows
            if any(str(c).strip() for c in r)
        ]
        if not widths:
            continue
        wide = max(widths)
        counts = sorted(((widths.count(w), w) for w in set(widths)), reverse=True)
        common = counts[0][0]
        score = (wide, common, sum(1 for w in widths if w >= 2), -index)
        if best is None or score > best[0]:
            best = (score, delimiter)
    return best[1] if best else ","


def _looks_like_date_cell(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if re.match(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:$|[T ])", stripped):
        return True
    if re.match(r"^\d{1,2}[./-]\d{1,2}[./-]\d{2,4}$", stripped):
        return True
    return bool(
        re.match(
            r"^\d{1,2}[- /][A-Za-z]{3,9}[- /]\d{2,4}$|^[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{2,4}$",
            stripped,
        )
    )


def _looks_numeric_cell(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    cleaned = re.sub(r"^[₹$]\s*", "", stripped).replace(",", "")
    if re.fullmatch(r"\(?[+-]?\d+(?:\.\d+)?\)?", cleaned):
        return True
    return bool(re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)%", stripped))


_HEADING_KEYWORDS = frozenset(
    """
    date type name isin ticker symbol quantity qty units price rate nav amount value fees fee
    brokerage charges stt folio account scheme fund stock trade transaction order id total gst
    stamp
    """.split()
)


def header_row_score(cells: list[str]) -> int | None:
    """Score one row as a possible heading row; None when it cannot be a heading."""
    nonempty = [c.strip() for c in cells if c.strip()]
    if len(nonempty) < 2:
        return None
    text_cells = 0
    keyword_cells = 0
    numeric = 0
    for cell in nonempty:
        if not any(ch.isalpha() for ch in cell):
            numeric += 1
            continue
        if _looks_like_date_cell(cell) or _looks_numeric_cell(cell):
            numeric += 1
            continue
        text_cells += 1
        low = cell.casefold()
        tokens = re.findall(r"[^\W_]+", low)
        joined = "".join(tokens)
        if set(tokens) & _HEADING_KEYWORDS or joined in ("buysell", "transactiontype", "ordertype"):
            keyword_cells += 1
    if text_cells == 0:
        return None
    score = keyword_cells * 5 + text_cells * 2 - numeric * 3
    return score if score > 0 else None


def find_heading_row(rows: list[list[str]]) -> int | None:
    """Index (0-based) of the best heading row among the first 100 rows."""
    best_index: int | None = None
    best_score: int | None = None
    for idx, row in enumerate(rows[:100]):
        score = header_row_score(row)
        if score is None:
            continue
        if best_score is None or score > best_score:
            best_score = score
            best_index = idx
    return best_index


def xlsx_unpacked_size(raw_bytes: bytes) -> int:
    """Total uncompressed size declared by the zip entries (checked before reading)."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            return sum(max(0, int(info.file_size)) for info in zf.infolist())
    except (zipfile.BadZipFile, OSError, ValueError):
        return 0


def xlsx_sheet_info(raw_bytes: bytes) -> list[dict[str, Any]]:
    """Sheet names, hidden state and XML paths in workbook order."""
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        names = set(zf.namelist())
        rel_map: dict[str, str] = {}
        rels_path = "xl/_rels/workbook.xml.rels"
        if rels_path in names:
            with zf.open(rels_path) as fh:
                for _, elem in ET.iterparse(fh, events=("end",)):
                    if _local(elem.tag) == "Relationship":
                        rid = elem.attrib.get("Id")
                        target = elem.attrib.get("Target")
                        if rid and target:
                            rel_map[rid] = (
                                target.lstrip("/")
                                if target.startswith("/")
                                else "xl/" + target.lstrip("./")
                            )
                    elem.clear()
        sheets: list[dict[str, Any]] = []
        if "xl/workbook.xml" in names:
            with zf.open("xl/workbook.xml") as fh:
                for _, elem in ET.iterparse(fh, events=("end",)):
                    if _local(elem.tag) == "sheet":
                        rid = next(
                            (
                                v
                                for k, v in elem.attrib.items()
                                if k.endswith("}id") or k == "r:id"
                            ),
                            None,
                        )
                        path = rel_map.get(rid or "", "")
                        if path and path not in names:
                            path = ""
                        sheets.append(
                            {
                                "name": elem.attrib.get("name", ""),
                                "hidden": elem.attrib.get("state", "visible")
                                in ("hidden", "veryHidden"),
                                "path": path,
                            }
                        )
                    elem.clear()
        if not sheets:
            paths = sorted(
                n for n in names if n.startswith("xl/worksheets/") and n.endswith(".xml")
            )
            sheets = [
                {"name": f"Sheet {i + 1}", "hidden": False, "path": path}
                for i, path in enumerate(paths)
            ]
        return sheets


def _xlsx_col_number(letters: str) -> int:
    col = 0
    for ch in letters.upper():
        if "A" <= ch <= "Z":
            col = col * 26 + (ord(ch) - 64)
    return col


_XLSX_CELL_REF_RE = re.compile(r"^([A-Za-z]+)([0-9]+)$")
_XLSX_ROW_REF_RE = re.compile(r"^[0-9]+$")


def _xlsx_has_value(cell: ET.Element) -> bool:
    for child in cell:
        tag = _local(child.tag)
        if tag == "v" and (child.text or "").strip():
            return True
        if tag == "is":
            if any((t.text or "").strip() for t in child.iter() if _local(t.tag) == "t"):
                return True
    return False


def xlsx_sheet_scan(raw_bytes: bytes, sheet_path: str) -> tuple[int, int, int, int]:
    """Return (highest used row, highest column ref, highest used column, uncached formulas).

    Row and column limits are checked from the references as the XML is read. A row or cell
    reference that is not a plain row/column address (for example 2e7) is refused with a clear
    message. Cells without an address are counted left to right as the format defines. A
    formatted empty cell in the last spreadsheet row (1,048,576) does not count as a used row;
    cells with values, formulas or inline text do. ``used_col`` counts only cells that have a
    value, including formatted inline text runs, so a sheet with a blank styled cell far to the
    right still reads only its real columns. Invalid XML raises ElementTree.ParseError so the
    caller can turn it into one plain read error.
    """
    if not sheet_path:
        return 0, 0, 0, 0
    max_row = 0
    max_col = 0
    used_col = 0
    row_seen = 0
    current_row = 0
    col_cursor = 0
    formulas = 0
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf, zf.open(sheet_path) as fh:
        for event, elem in ET.iterparse(fh, events=("start", "end")):
            name = _local(elem.tag)
            if event == "start":
                if name == "row":
                    row_seen += 1
                    ref = elem.attrib.get("r", "")
                    if ref:
                        if not _XLSX_ROW_REF_RE.fullmatch(ref):
                            raise IngestionError(
                                "Could not read the Excel file: the sheet has an invalid row "
                                f"number {ref!r}."
                            )
                        current_row = int(ref)
                    else:
                        current_row = row_seen
                    col_cursor = 0
                continue
            if name == "c":
                ref = elem.attrib.get("r", "")
                if ref:
                    match = _XLSX_CELL_REF_RE.fullmatch(ref)
                    if match is None:
                        raise IngestionError(
                            "Could not read the Excel file: the sheet has an invalid cell "
                            f"reference {ref!r}."
                        )
                    letters, digits = match.group(1), match.group(2)
                    col_number = _xlsx_col_number(letters)
                    max_col = max(max_col, col_number)
                    col_cursor = col_number
                    cell_row = int(digits)
                else:
                    col_cursor += 1
                    col_number = col_cursor
                    max_col = max(max_col, col_number)
                    cell_row = current_row
                has_value = _xlsx_has_value(elem)
                if has_value:
                    used_col = max(used_col, col_number)
                has_formula = any(_local(ch.tag) == "f" for ch in elem)
                if has_formula:
                    values = [ch for ch in elem if _local(ch.tag) == "v"]
                    if not any((ch.text or "").strip() for ch in values):
                        formulas += 1
                if has_value or has_formula:
                    max_row = max(max_row, cell_row)
                elem.clear()
            elif name == "row":
                elem.clear()
            if max_row > XLSX_MAX_ROWS or max_col > XLSX_MAX_COLUMNS:
                return max_row, max_col, used_col, formulas
    return max_row, max_col, used_col, formulas


def _csv_rows_for(text: str, delimiter: str) -> list[list[str]]:
    rows: list[list[str]] = []
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
        for row in reader:
            if not any(str(cell).strip() for cell in row):
                continue
            rows.append([str(cell).strip() for cell in row])
            if len(rows) >= MAX_GUIDANCE_ROWS:
                break
    except csv.Error:
        pass
    return rows


def _csv_inspect(raw_bytes: bytes, filename: str) -> FileInspection:
    text = _decode_csv_head(raw_bytes)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    delimiter = detect_csv_delimiter(text)
    rows = _csv_rows_for(text, delimiter)
    columns, other, header_row = _header_from_rows(rows)
    if header_row is not None:
        return FileInspection(
            kind="csv",
            kind_label="CSV file",
            columns=columns,
            other_columns=other,
            brand=_brand_in([filename]),
            header_row_index=header_row,
            delimiter=delimiter,
            raw_columns=columns,
        )
    return FileInspection(
        kind="csv",
        kind_label="CSV file",
        brand=_brand_in([filename]),
        delimiter=delimiter,
    )


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _xlsx_rows(raw_bytes: bytes, limit: int = MAX_GUIDANCE_ROWS) -> list[list[str]]:
    """Read at most `limit` non-empty rows from the first sheet(s) without openpyxl's full parse."""
    rows: list[list[tuple[str, object]]] = []
    needed_shared: set[int] = set()
    try:
        sheet_paths = [str(s["path"]) for s in xlsx_sheet_info(raw_bytes) if s.get("path")]
    except Exception:  # noqa: BLE001 - damaged workbook still gets guidance
        return []
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        names = set(zf.namelist())
        for path in sheet_paths:
            if len(rows) >= limit:
                break
            with zf.open(path) as f:
                for _, elem in ET.iterparse(f, events=("end",)):
                    if _local(elem.tag) != "row":
                        continue
                    cells: list[tuple[int, tuple[str, object]]] = []
                    col_cursor = 0
                    for c in elem:
                        if _local(c.tag) != "c":
                            continue
                        ref = c.attrib.get("r", "")
                        letters = "".join(ch for ch in ref if ch.isalpha()).upper()
                        col = 0
                        for ch in letters:
                            col = col * 26 + (ord(ch) - 64)
                        if col <= 0:
                            col_cursor += 1
                            col = col_cursor
                        else:
                            col_cursor = col
                        cell_type = c.attrib.get("t", "")
                        value: object = ""
                        if cell_type == "inlineStr":
                            value = "".join(t.text or "" for t in c.iter() if _local(t.tag) == "t")
                        else:
                            v = next((ch for ch in c if _local(ch.tag) == "v"), None)
                            raw_v = v.text if v is not None and v.text is not None else ""
                            if cell_type == "s":
                                try:
                                    idx = int(raw_v)
                                except ValueError:
                                    idx = -1
                                if idx >= 0:
                                    needed_shared.add(idx)
                                value = ("shared", idx)
                            else:
                                value = raw_v
                        cells.append((col, value))
                    cells.sort(key=lambda item: item[0])
                    row_cells = [val for _, val in cells if val != ""]
                    if row_cells:
                        rows.append(row_cells)
                        if len(rows) >= limit:
                            elem.clear()
                            break
                    elem.clear()
        shared: dict[int, str] = {}
        if needed_shared and "xl/sharedStrings.xml" in names:
            max_needed = max(needed_shared)
            with zf.open("xl/sharedStrings.xml") as f:
                index = 0
                for _, elem in ET.iterparse(f, events=("end",)):
                    if _local(elem.tag) != "si":
                        continue
                    if index in needed_shared:
                        shared[index] = "".join(
                            t.text or "" for t in elem.iter() if _local(t.tag) == "t"
                        )
                    index += 1
                    elem.clear()
                    if index > max_needed:
                        break
    out: list[list[str]] = []
    for row in rows:
        out_row: list[str] = []
        for value in row:
            if isinstance(value, tuple):
                out_row.append(shared.get(int(value[1]), "") if value[0] == "shared" else "")
            else:
                out_row.append(str(value))
        out.append(out_row)
    return out


def _excel_inspect(raw_bytes: bytes, filename: str) -> FileInspection:
    rows: list[list[str]] = []
    try:
        rows = _xlsx_rows(raw_bytes)
    except Exception:  # noqa: BLE001 - damaged or unusual workbook still gets guidance
        rows = []
    columns, other, header_row = _header_from_rows(rows)
    return FileInspection(
        kind="excel",
        kind_label="Excel workbook",
        columns=columns,
        other_columns=other,
        brand=_brand_in([filename]),
        header_row_index=header_row,
        raw_columns=columns,
    )


def inspect_in_child(kind: str, raw_bytes: bytes, filename: str) -> FileInspection:
    """The part of `inspect_file` that opens a PDF or workbook; runs in the limited child."""
    return _pdf_inspect(raw_bytes, filename) if kind == "pdf" else _excel_inspect(raw_bytes, filename)


def _inspect_limited(kind: str, raw_bytes: bytes, filename: str) -> FileInspection:
    from chavanni.core.ingest.child_jobs import decode_scalar
    from chavanni.core.ingest.limited_child import PDF_REFUSAL, XLSX_REFUSAL, run_limited_job
    from chavanni.core.ingest.models import ChildBusyError, ChildTimeoutError

    try:
        value = run_limited_job(
            "inspect_file",
            raw_bytes,
            options={"kind": kind, "filename": filename},
            refusal_message=PDF_REFUSAL if kind == "pdf" else XLSX_REFUSAL,
        )
        return FileInspection(**decode_scalar(value))
    except (ChildBusyError, ChildTimeoutError):
        raise
    except (IngestionError, TypeError):
        # Too large to look into: the kind of file is still known, its columns are not.
        label = "PDF document" if kind == "pdf" else "Excel workbook"
        return FileInspection(kind=kind, kind_label=label, brand=_brand_in([filename]))


def inspect_file(raw_bytes: bytes, filename: str) -> FileInspection:
    """What the bytes and name look like, using magic/content rather than the extension alone."""
    name = filename or ""
    lower = name.lower()
    head = raw_bytes[:64].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith(b"%PDF-") or lower.endswith(".pdf"):
        return _inspect_limited("pdf", raw_bytes, name)
    if head.startswith(b"PK\x03\x04") or lower.endswith(".xlsx"):
        return _inspect_limited("excel", raw_bytes, name)
    if head.startswith(b"\xd0\xcf\x11\xe0") or lower.endswith(".xls"):
        return FileInspection(kind="excel", kind_label="Excel workbook")
    if lower.endswith((".csv", ".txt")):
        return _csv_inspect(raw_bytes, name)
    sample = raw_bytes[:4096]
    if sample and b"\x00" not in sample and any(sep in sample for sep in (b",", b"\t", b";")):
        return _csv_inspect(raw_bytes, name)
    return FileInspection(kind="other", kind_label="file")


def _recommended_for(inspection: FileInspection) -> tuple[SupportedFormat, ...]:
    cols = " ".join(inspection.raw_columns).lower()
    if inspection.kind in ("pdf", "locked_pdf", "damaged_pdf"):
        return (
            _BY_NAME["CAMS / KFintech mutual fund CAS"],
            _BY_NAME["NSDL / CDSL demat CAS"],
            _BY_NAME["Chavanni CSV"],
        )
    if inspection.kind in ("csv", "excel"):
        if any(word in cols for word in ("folio", "scheme", "nav", "amfi")):
            return (
                _BY_NAME["CAMS / KFintech mutual fund CAS"],
                _BY_NAME["Chavanni CSV"],
            )
        return (
            _BY_NAME["Chavanni CSV"],
            _BY_NAME["Zerodha Console tradebook"],
        )
    return SUPPORTED_FORMATS


def _looks_like_note(inspection: FileInspection) -> str | None:
    cols = {c.strip().lower() for c in inspection.columns}
    if {"quantity available", "average price", "unrealized p&l"} <= cols or {
        "present value",
        "unrealized p&l pct",
    } <= cols:
        return "Its columns look like a holdings snapshot, not a tradebook."
    if {"entry date", "exit date"} <= cols or {"buy value", "sell value"} <= cols:
        return "Its columns look like a tax P&L report, not a tradebook."
    return None


def build_unknown_file_info(raw_bytes: bytes, filename: str) -> UnknownFileInfo:
    inspection = inspect_file(raw_bytes, filename)
    supported = SUPPORTED_FORMATS
    recommended = _recommended_for(inspection)
    parts: list[str] = []
    if str(filename).lower().endswith(".xls"):
        parts.append(
            "Legacy .xls format is not supported directly. Please download/save as .xlsx or .csv."
        )
    if inspection.kind == "other" and not parts:
        parts.append("Unrecognized file format.")
    if inspection.brand:
        parts.append(f"This looks like a {inspection.brand} export ({inspection.kind_label}).")
    else:
        label = inspection.kind_label
        parts.append(f"This looks like {_ARTICLE.get(inspection.kind, 'a')} {label}.")
    note = _looks_like_note(inspection)
    if note:
        parts.append(note)
    if inspection.columns:
        others = (
            f" (and {inspection.other_columns} other"
            f"{'s' if inspection.other_columns != 1 else ''})"
            if inspection.other_columns
            else ""
        )
        parts.append("Columns found: " + ", ".join(inspection.columns) + others + ".")
    elif inspection.kind in ("csv", "excel"):
        parts.append("No column headings were found.")
    elif inspection.kind == "locked_pdf":
        parts.append("It is locked with a password.")
    elif inspection.kind == "damaged_pdf":
        parts.append(
            "Download it again from the source and import the new file."
        )
    elif inspection.kind == "pdf":
        parts.append("It does not look like a CAMS/KFintech or NSDL/CDSL CAS statement.")
    if inspection.kind in ("csv", "excel"):
        parts.append('You can import this file in the Inbox with "Match the columns yourself".')
    parts.append(
        "Supported formats: "
        + "; ".join(f"{f.name} ({f.format}) — {f.download}" for f in supported)
    )
    parts.append(
        "To import this data instead, download: "
        + "; ".join(f"{f.name}: {f.download}" for f in recommended)
    )
    message = " ".join(parts)
    return UnknownFileInfo(
        inspection=inspection,
        supported=supported,
        recommended=recommended,
        message=message,
    )


class UnknownFileError(IngestionError):
    """No parser fits; carries the structured guidance as well as a plain message."""

    def __init__(self, info: UnknownFileInfo) -> None:
        self.info = info
        super().__init__(info.message)

    def detail(self) -> dict[str, Any]:
        info = self.info
        return {
            "code": "unknown_file",
            "message": redact_text(str(self)),
            "file_kind": info.kind,
            "file_kind_label": info.kind_label,
            "brand": info.brand,
            "columns": list(info.columns),
            "other_columns": info.other_columns,
            "can_match_columns": info.kind in ("csv", "excel"),
            "supported_formats": [f.as_dict() for f in info.supported],
            "recommended_downloads": [f.as_dict() for f in info.recommended],
        }


def unknown_file_error(raw_bytes: bytes, filename: str) -> UnknownFileError:
    return UnknownFileError(build_unknown_file_info(raw_bytes, filename))


def is_unknown_file_error(exc: BaseException) -> bool:
    return isinstance(exc, UnknownFileError)


__all__ = [
    "COLUMN_WORDS",
    "MAX_GUIDANCE_ROWS",
    "SUPPORTED_FORMATS",
    "FileInspection",
    "SupportedFormat",
    "UnknownFileError",
    "UnknownFileInfo",
    "XLSX_MAX_COLUMNS",
    "XLSX_MAX_ROWS",
    "XLSX_MAX_UNPACKED_BYTES",
    "XLSX_MAX_USED_COLUMNS",
    "build_unknown_file_info",
    "decode_csv_text",
    "detect_csv_delimiter",
    "find_heading_row",
    "header_row_score",
    "inspect_file",
    "is_unknown_file_error",
    "mask_column_name",
    "unknown_file_error",
    "xlsx_sheet_info",
    "xlsx_sheet_scan",
    "xlsx_unpacked_size",
]
