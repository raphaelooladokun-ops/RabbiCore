"""Bulk job upload (admin/super_admin): turn a CSV or Excel export of
legacy/external job records into real jobs in one action. Every imported
job lands as status = New, regardless of what the CSV's own Status column
says — that column (plus Period/Details and Notes) is folded into the
job's internal notes instead, as context, so nothing from the source file
is lost. Client/service/owner are matched to existing records where
possible; anything that doesn't match cleanly is flagged in the preview
rather than silently guessed at, and the preview always renders before
anything is written to the database. build_template_xlsx gives the
downloadable .xlsx template (with a live dropdown of real service/staff
names, so a name typed by hand can't drift from what actually exists);
parse_upload reads either format it comes back as."""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime

import openpyxl
from openpyxl.styles import Font
from openpyxl.worksheet.datavalidation import DataValidation

from core import models
from core.constants import SOURCE_BULK_IMPORT
from core.seed_data import PILLAR_TO_CATEGORY

# Canonical column keys, matched against the CSV header case-insensitively
# with whitespace around "/" collapsed — tolerant of "Owner / Source" vs
# "Owner/Source" etc.
COL_OWNER = "owner/source"
COL_STATUS = "status"
COL_CLIENT = "client/company"
COL_SERVICE = "service/task"
COL_PERIOD = "period/details"
COL_NOTES = "notes"

_REQUIRED = [COL_OWNER, COL_STATUS, COL_CLIENT, COL_SERVICE, COL_PERIOD, COL_NOTES]
_EXPECTED_HEADER = "Owner/Source, Status, Client/Company, Service/Task, Period/Details, Notes"


class BulkImportError(Exception):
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
    raise BulkImportError("Could not read this file as text — is it a valid CSV?")


def parse_csv(raw_bytes: bytes) -> list[dict]:
    """Returns one dict per non-blank row, keyed by the canonical column
    names above (never the CSV's own header spelling)."""
    reader = csv.DictReader(io.StringIO(_decode(raw_bytes)))
    if not reader.fieldnames:
        raise BulkImportError("The file has no header row.")

    header_map = {_normalize_header(h): h for h in reader.fieldnames}
    missing = [c for c in _REQUIRED if c not in header_map]
    if missing:
        raise BulkImportError(
            f"Missing expected column(s): {', '.join(missing)}. "
            f"Expected columns: {_EXPECTED_HEADER}."
        )

    rows = []
    for raw in reader:
        row = {canon: (raw.get(orig) or "").strip() for canon, orig in header_map.items()}
        if any(row.values()):
            rows.append(row)
    return rows


def _cell_to_text(value) -> str:
    """Every column here is freeform text, but openpyxl hands back a real
    date/datetime for a cell Excel decided looked like one (e.g. a Period
    typed as a month/year) — normalise it to text rather than let it leak
    a Python object into what build_note/title expect to be a string."""
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value).strip()


def parse_xlsx(raw_bytes: bytes) -> list[dict]:
    """Same shape and column rules as parse_csv, reading the first sheet
    of an .xlsx workbook instead — this is the format build_template_xlsx
    produces, so a filled-in template can be uploaded back unchanged."""
    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    except Exception as e:
        raise BulkImportError("Could not read this file as an Excel workbook — is it a valid .xlsx?") from e

    ws = wb.worksheets[0]
    rows_iter = ws.iter_rows(values_only=True)
    try:
        header_row = next(rows_iter)
    except StopIteration:
        raise BulkImportError("The file has no header row.")

    header = [str(h).strip() if h is not None else "" for h in header_row]
    header_map = {_normalize_header(h): h for h in header if h}
    missing = [c for c in _REQUIRED if c not in header_map]
    if missing:
        raise BulkImportError(
            f"Missing expected column(s): {', '.join(missing)}. "
            f"Expected columns: {_EXPECTED_HEADER}."
        )
    col_index = {canon: header.index(orig) for canon, orig in header_map.items()}

    rows = []
    for raw_row in rows_iter:
        row = {}
        for canon in _REQUIRED:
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


_TEMPLATE_HEADERS = ["Owner/Source", "Status", "Client/Company", "Service/Task", "Period/Details", "Notes"]
_TEMPLATE_EXAMPLE_ROWS = [
    ["Tunde", "Done", "Afro De Wood Nigeria Limited", "Annual Returns Filing", "FY2023", ""],
    ["Legacy register", "In progress", "Brand New Sister Co", "Expatriate Quota Renewal", "Q1 2024", "Awaiting NIS slot"],
]
_TEMPLATE_DATA_ROWS = 300  # generous — covers a real register in one paste, dropdowns included


def build_template_xlsx() -> bytes:
    """The uniform, fillable counterpart to _EXPECTED_HEADER: the exact
    header row, two example rows, and a live dropdown on Service/Task and
    Owner/Source — built from the real service catalogue and active staff
    at download time — so a name typed by hand can't drift from what
    build_preview will actually try to match against. Client/Company and
    Status are deliberately left free text: a new client is a normal,
    expected outcome of this import, and Status has no fixed vocabulary
    (see the module docstring)."""
    services = models.list_service_catalogue()
    staff = [s for s in models.list_staff(active_only=True) if s["role"] != "client"]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Job register"

    ws.append(_TEMPLATE_HEADERS)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in _TEMPLATE_EXAMPLE_ROWS:
        ws.append(row)

    widths = [20, 16, 28, 28, 16, 30]
    for col_letter, width in zip("ABCDEF", widths):
        ws.column_dimensions[col_letter].width = width

    # A hidden sheet backs the two dropdowns — Excel's inline list syntax
    # caps out at 255 characters, and the service catalogue alone is
    # already well past that, so a range reference is the only option.
    lists_ws = wb.create_sheet("Lists")
    lists_ws.sheet_state = "hidden"
    lists_ws["A1"] = "Service/Task"
    lists_ws["B1"] = "Owner/Source"
    for i, s in enumerate(services, start=2):
        lists_ws.cell(row=i, column=1, value=s["name"])
    for i, s in enumerate(staff, start=2):
        lists_ws.cell(row=i, column=2, value=s["name"])

    last_row = 1 + _TEMPLATE_DATA_ROWS
    if services:
        service_validation = DataValidation(
            type="list", formula1=f"=Lists!$A$2:$A${1 + len(services)}", allow_blank=True,
        )
        ws.add_data_validation(service_validation)
        service_validation.add(f"D2:D{last_row}")
    if staff:
        owner_validation = DataValidation(
            type="list", formula1=f"=Lists!$B$2:$B${1 + len(staff)}", allow_blank=True,
        )
        ws.add_data_validation(owner_validation)
        owner_validation.add(f"A2:A{last_row}")

    notes = wb.create_sheet("Read me")
    notes.column_dimensions["A"].width = 100
    notes_lines = [
        "How to fill in the Job register sheet",
        "",
        "All six columns are expected — Owner/Source, Status, Client/Company, Service/Task, "
        "Period/Details, Notes — but any individual cell can be left blank.",
        "",
        "Every imported row becomes one job with status New — Status, Period/Details and Notes "
        "are never applied as the job's real status; they're folded into the job's internal notes "
        "as context so nothing from the source register is lost.",
        "",
        "Owner/Source: pick from the dropdown — the real list of active staff. Leave blank for unassigned.",
        "Service/Task: pick from the dropdown — the real service catalogue. Leave blank if it doesn't "
        "map to one; you can set it after import.",
        "Client/Company: type the name. Matches an existing client exactly where possible; anything "
        "that doesn't match creates a new client record on import, so check spelling against the "
        "client list before typing a new one.",
        "Status, Period/Details, Notes: free text — whatever the source register already says.",
        "",
        "Delete the two example rows before uploading, or just add your own rows below them — "
        "both are fine, example rows import as real jobs if left in.",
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


def build_note(status: str, period: str, notes: str) -> str | None:
    parts = []
    if status:
        parts.append(f"Imported status: {status}")
    if period:
        parts.append(f"Period: {period}")
    if notes:
        parts.append(notes)
    return " | ".join(parts) if parts else None


def _find_client(name: str, clients: list) -> dict | None:
    if not name:
        return None
    lname = name.lower()
    for c in clients:
        if c["name"].lower() == lname:
            return c
    return None


def _find_service(text: str, services: list) -> tuple[dict | None, str]:
    """(service_or_None, confidence): 'exact' / 'fuzzy' / 'none'. Fuzzy means
    exactly one service name contains the CSV text or vice versa — still
    surfaced for review, never treated as a silent match."""
    if not text:
        return None, "none"
    ltext = text.lower()
    for s in services:
        if s["name"].lower() == ltext:
            return s, "exact"
    candidates = [s for s in services if ltext in s["name"].lower() or s["name"].lower() in ltext]
    if len(candidates) == 1:
        return candidates[0], "fuzzy"
    return None, "none"


def _find_owner(text: str, staff: list) -> tuple[dict | None, str]:
    if not text:
        return None, "none"
    ltext = text.lower()
    for s in staff:
        if s["name"].lower() == ltext:
            return s, "exact"
    candidates = [
        s for s in staff
        if s["name"].split()[0].lower() == ltext or ltext in s["name"].lower()
    ]
    if len(candidates) == 1:
        return candidates[0], "fuzzy"
    return None, "none"


def build_preview(rows: list[dict], clients: list, services: list, staff: list) -> list[dict]:
    """One entry per CSV row: the raw fields plus whatever this row resolved
    to. `service_confidence`/`owner_confidence` other than 'exact' is what
    the view flags for manual review before commit."""
    preview = []
    for i, row in enumerate(rows):
        client = _find_client(row[COL_CLIENT], clients)
        service, svc_conf = _find_service(row[COL_SERVICE], services)
        owner, owner_conf = _find_owner(row[COL_OWNER], staff)
        preview.append({
            "index": i,
            "raw": row,
            "client": client,
            "will_create_client": client is None and bool(row[COL_CLIENT]),
            "service": service,
            "service_confidence": svc_conf,
            "owner": owner,
            "owner_confidence": owner_conf,
            "note": build_note(row[COL_STATUS], row[COL_PERIOD], row[COL_NOTES]),
            "title": row[COL_SERVICE] or row[COL_CLIENT] or "Imported job",
        })
    return preview


def commit_import(resolved_rows: list[dict], actor_id: int) -> dict:
    """resolved_rows: each {"client_name", "service_code", "owner_id",
    "title", "note"} — the view's final choice per row after any manual
    override. Creates at most one client per distinct new name, then one
    job per row, every job landing as status = New. Returns a summary for
    the confirmation toast."""
    client_cache: dict[str, int] = {c["name"].lower(): c["id"] for c in models.list_clients()}

    jobs_created = 0
    clients_created = 0
    for row in resolved_rows:
        client_id = None
        name = (row.get("client_name") or "").strip()
        if name:
            key = name.lower()
            if key not in client_cache:
                new_client = models.create_client(name)
                client_cache[key] = new_client["id"]
                clients_created += 1
            client_id = client_cache[key]

        service_code = row.get("service_code")
        category = "front_office"
        if service_code:
            service = models.get_service(service_code)
            if service:
                category = PILLAR_TO_CATEGORY[service["pillar"]]

        models.create_job(
            client_id=client_id,
            category=category,
            service_type=service_code,
            title=row["title"] or "Imported job",
            description=None,
            owner_id=row.get("owner_id"),
            source=SOURCE_BULK_IMPORT,
            created_by=actor_id,
            sla_date=None,
            attributes={},
            waiting_on_client=None,
            internal_notes=row.get("note"),
        )
        jobs_created += 1

    return {"jobs_created": jobs_created, "clients_created": clients_created}
