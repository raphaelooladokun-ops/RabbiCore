"""Bulk client-folder upload (admin/file_room_admin/super_admin): turn a
CSV or Excel export of an existing paper register into the client_folder
catalogue in one action — the master list of what folders/files physically
exist per client, independent of file_register's own check-out/return
movement log. build_template_xlsx gives the downloadable .xlsx template
(with dropdown validation on Category/Status) that keeps a filled-in
upload uniform; parse_upload reads either format it comes back as.

One row per folder — a client with several folders repeats across several
rows, same shape as the CSV a real file-room register would naturally
export. Client is matched to an existing record where possible; anything
that doesn't match cleanly is flagged in the preview rather than silently
guessed at (same convention as core/bulk_import.py's own job upload), and
the preview always renders before anything is written to the database.
Category/Date Opened/Status are each best-effort normalised and never
block a row on their own — only the client match gets the full "needs
review" treatment, since it's the one relationship that has to be right."""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime

import openpyxl
from openpyxl.styles import Font
from openpyxl.worksheet.datavalidation import DataValidation

from core import models

# Canonical column keys, matched against the CSV header case-insensitively
# with whitespace around "/" collapsed — tolerant of "Folder / File Name"
# vs "Folder/File Name" etc.
COL_CLIENT = "client"
COL_FOLDER_NAME = "folder/file name"
COL_CATEGORY = "category"
COL_LOCATION = "location"
COL_DATE_OPENED = "date opened"
COL_STATUS = "status"
COL_NOTES = "notes"

_REQUIRED = [COL_CLIENT, COL_FOLDER_NAME]
_OPTIONAL = [COL_CATEGORY, COL_LOCATION, COL_DATE_OPENED, COL_STATUS, COL_NOTES]
_ALL_COLS = _REQUIRED + _OPTIONAL
_EXPECTED_HEADER = "Client, Folder/File Name, Category, Location, Date Opened, Status, Notes"

# Category matches the same pillar vocabulary used everywhere else in the
# app (job.category / service_catalogue.pillar), so a folder can later be
# filtered the same way a job can.
_CATEGORY_MAP = {"cac": "cac", "immigration": "immigration", "cit": "cit", "state": "state", "other": "other"}
_DATE_FORMATS = ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y")


class FolderImportError(Exception):
    pass


def _normalize_header(h: str) -> str:
    h = re.sub(r"\s*/\s*", "/", h.strip().lower())
    return re.sub(r"\s+", " ", h)


def _decode(raw_bytes: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise FolderImportError("Could not read this file as text — is it a valid CSV?")


def parse_csv(raw_bytes: bytes) -> list[dict]:
    """Returns one dict per non-blank row, keyed by the canonical column
    names above (never the CSV's own header spelling). Only Client and
    Folder/File Name need to actually be present as columns — the other
    five are each optional at the header level, not just per-cell: a
    simpler register that never tracked, say, Location doesn't need an
    empty column just to satisfy the importer."""
    reader = csv.DictReader(io.StringIO(_decode(raw_bytes)))
    if not reader.fieldnames:
        raise FolderImportError("The file has no header row.")

    header_map = {_normalize_header(h): h for h in reader.fieldnames}
    missing = [c for c in _REQUIRED if c not in header_map]
    if missing:
        raise FolderImportError(
            f"Missing expected column(s): {', '.join(missing)}. "
            f"Expected columns: {_EXPECTED_HEADER}."
        )

    rows = []
    for raw in reader:
        row = {}
        for canon in _ALL_COLS:
            orig = header_map.get(canon)
            row[canon] = (raw.get(orig) or "").strip() if orig else ""
        if any(row.values()):
            rows.append(row)
    return rows


def _cell_to_text(value) -> str:
    """openpyxl hands back a real date/datetime for a cell Excel recognised
    as one — normalise it to plain ISO text so the rest of the pipeline
    (which only ever sees CSV-shaped strings) doesn't need to know this
    row came from a workbook rather than a text file."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def parse_xlsx(raw_bytes: bytes) -> list[dict]:
    """Same shape and column rules as parse_csv, reading the first sheet
    of an .xlsx workbook instead — this is the format build_template_xlsx
    produces, so a filled-in template can be uploaded back unchanged."""
    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    except Exception as e:
        raise FolderImportError("Could not read this file as an Excel workbook — is it a valid .xlsx?") from e

    ws = wb.worksheets[0]
    rows_iter = ws.iter_rows(values_only=True)
    try:
        header_row = next(rows_iter)
    except StopIteration:
        raise FolderImportError("The file has no header row.")

    header = [str(h).strip() if h is not None else "" for h in header_row]
    header_map = {_normalize_header(h): h for h in header if h}
    missing = [c for c in _REQUIRED if c not in header_map]
    if missing:
        raise FolderImportError(
            f"Missing expected column(s): {', '.join(missing)}. "
            f"Expected columns: {_EXPECTED_HEADER}."
        )
    col_index = {canon: header.index(orig) for canon, orig in header_map.items()}

    rows = []
    for raw_row in rows_iter:
        row = {}
        for canon in _ALL_COLS:
            idx = col_index.get(canon)
            value = raw_row[idx] if idx is not None and idx < len(raw_row) else None
            row[canon] = _cell_to_text(value)
        if any(row.values()):
            rows.append(row)
    return rows


def parse_upload(filename: str, raw_bytes: bytes) -> list[dict]:
    """Picks parse_csv or parse_xlsx by the uploaded file's extension —
    the one entry point the view calls, so it doesn't need to know which
    format the admin actually filled in."""
    if filename.lower().endswith(".xlsx"):
        return parse_xlsx(raw_bytes)
    return parse_csv(raw_bytes)


_TEMPLATE_HEADERS = ["Client", "Folder/File Name", "Category", "Location", "Date Opened", "Status", "Notes"]
_TEMPLATE_EXAMPLE_ROWS = [
    ["Afro De Wood Nigeria Limited", "Main client file", "CAC", "Cabinet 3, Shelf B", "15/01/2024", "Active", ""],
    ["Afro De Wood Nigeria Limited", "IMM — E-CERPAC sub-file", "Immigration", "", "", "Active", "Expatriate quota renewal"],
]
_TEMPLATE_CATEGORY_OPTIONS = '"CAC,Immigration,CIT,State,Other"'
_TEMPLATE_STATUS_OPTIONS = '"Active,Archived,Closed"'
_TEMPLATE_DATA_ROWS = 300  # generous — covers a real register in one paste, dropdowns included


def build_template_xlsx() -> bytes:
    """The uniform, fillable counterpart to _EXPECTED_HEADER: the exact
    header row, two example rows, and dropdown data validation on
    Category/Status so a filled-in template can't drift from the five
    recognised categories or three statuses — the same vocabulary
    _match_category/_match_status already enforce on upload, just caught
    in Excel itself before the file ever comes back."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Folder register"

    ws.append(_TEMPLATE_HEADERS)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in _TEMPLATE_EXAMPLE_ROWS:
        ws.append(row)

    widths = [28, 30, 14, 20, 14, 12, 30]
    for col_letter, width in zip("ABCDEFG", widths):
        ws.column_dimensions[col_letter].width = width

    last_row = 1 + _TEMPLATE_DATA_ROWS
    category_validation = DataValidation(type="list", formula1=_TEMPLATE_CATEGORY_OPTIONS, allow_blank=True)
    status_validation = DataValidation(type="list", formula1=_TEMPLATE_STATUS_OPTIONS, allow_blank=True)
    ws.add_data_validation(category_validation)
    ws.add_data_validation(status_validation)
    category_validation.add(f"C2:C{last_row}")
    status_validation.add(f"F2:F{last_row}")

    notes = wb.create_sheet("Read me")
    notes.column_dimensions["A"].width = 100
    notes_lines = [
        "How to fill in the Folder register sheet",
        "",
        "Client and Folder/File Name are the only required columns — leave the rest "
        "blank if you don't track them.",
        "",
        "One row per folder/file — a client with several folders repeats across several rows.",
        "",
        "Client must match an existing client's name exactly to attach to that client; "
        "anything that doesn't match creates a new client record on import, so check spelling "
        "against the client list before typing a new one.",
        "",
        "Category: pick from the dropdown — CAC, Immigration, CIT, State, or Other.",
        "Status: pick from the dropdown — Active, Archived, or Closed. Leave blank for Active.",
        "Date Opened: use DD/MM/YYYY (e.g. 15/01/2024).",
        "",
        "Delete the two example rows before uploading, or just add your own rows below them — "
        "both are fine, example rows import as real folders if left in.",
        "",
        "Save this file and upload it as-is (.xlsx) — CSV works too, if that's easier to produce "
        "from your own system.",
    ]
    for line in notes_lines:
        notes.append([line])
    notes["A1"].font = Font(bold=True, size=13)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _find_client(name: str, clients: list) -> dict | None:
    if not name:
        return None
    lname = name.lower()
    for c in clients:
        if c["name"].lower() == lname:
            return c
    return None


def _match_category(text: str) -> tuple[str | None, bool]:
    """(category_or_None, recognized) — blank is always "recognized" (just
    no category given); a non-blank value that doesn't match one of the
    five known pillars is flagged in the preview but never blocks the row,
    since it's a soft/optional field."""
    if not text:
        return None, True
    key = text.strip().lower()
    if key in _CATEGORY_MAP:
        return _CATEGORY_MAP[key], True
    return None, False


def _parse_date(text: str) -> tuple[object | None, bool]:
    if not text:
        return None, True
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date(), True
        except ValueError:
            continue
    return None, False


def _match_status(text: str) -> str:
    key = text.strip().lower()
    return key if key in models.FOLDER_STATUSES else "active"


def build_preview(rows: list[dict], clients: list) -> list[dict]:
    """One entry per CSV row: the raw fields plus whatever this row
    resolved to. client_confidence other than 'exact' is what the view
    flags for manual review before commit; category/date issues are
    surfaced as a soft count only."""
    preview = []
    for i, row in enumerate(rows):
        client = _find_client(row[COL_CLIENT], clients)
        category, cat_ok = _match_category(row[COL_CATEGORY])
        opened_date, date_ok = _parse_date(row[COL_DATE_OPENED])
        preview.append({
            "index": i,
            "raw": row,
            "client": client,
            "will_create_client": client is None and bool(row[COL_CLIENT]),
            "category": category,
            "category_recognized": cat_ok,
            "opened_date": opened_date,
            "date_recognized": date_ok,
            "status": _match_status(row[COL_STATUS]),
        })
    return preview


def commit_import(resolved_rows: list[dict], actor_id: int) -> dict:
    """resolved_rows: each {"client_name", "folder_name", "category",
    "location", "opened_date", "status", "notes"} — the view's final
    choice per row after any manual override. Creates at most one client
    per distinct new name, then one client_folder row per row with both a
    client name and a folder name; a row missing either is skipped and
    counted, never silently dropped without a trace."""
    client_cache: dict[str, int] = {c["name"].lower(): c["id"] for c in models.list_clients()}

    folders_created = 0
    clients_created = 0
    skipped = 0
    for row in resolved_rows:
        name = (row.get("client_name") or "").strip()
        folder_name = (row.get("folder_name") or "").strip()
        if not name or not folder_name:
            skipped += 1
            continue

        key = name.lower()
        if key not in client_cache:
            new_client = models.create_client(name)
            client_cache[key] = new_client["id"]
            clients_created += 1
        client_id = client_cache[key]

        models.create_client_folder(
            client_id, folder_name,
            category=row.get("category"), location=row.get("location") or None,
            opened_date=row.get("opened_date"), status=row.get("status") or "active",
            notes=row.get("notes") or None, created_by=actor_id,
        )
        folders_created += 1

    return {"folders_created": folders_created, "clients_created": clients_created, "skipped": skipped}
