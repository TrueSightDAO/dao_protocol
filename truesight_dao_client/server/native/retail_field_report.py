"""KAN-317: native ``[RETAIL FIELD REPORT EVENT]`` handler for Edgar.

Port of Apps Script project ``1NpHrKJW8Q4suu6-f5gXQcbjHqUZtGOG-KcIf81M1GG8lDShm5-fLphD2``:

* ``process_retail_field_reports_telegram_logs.js`` -- the scanner
  (``processRetailFieldReportsFromTelegramChatLogs``)
* ``Code.js`` -- ``updateStoreStatus`` (:1059), ``appendStoresVisitsFieldReportRow_``
  (:792), ``ensureDappRemarksSheet_`` (:890), ``linkFieldReportUrlsToDappRemarks_``
  (:938), ``logDappSubmission_`` (:994), ``SPREADSHEET_ID`` (:120)

DEDUPE KEY -- the thing the first cut of this port got wrong
------------------------------------------------------------
The GAS dedupes on **the event body's own ``Update ID`` field** (``fields.update_id``,
``SFR_...``), NOT on Edgar's intake ``meta.update_id`` (``Edgar_...``)::

    var fields = parseRetailFieldReportText_(message);
    var updateId = String(fields.update_id || '').trim();
    if (!updateId) { ...skipped++; continue; }
    if (seenUpdateIds[updateId]) { skipped++; continue; }

It builds ``seenUpdateIds`` from **Stores Visits Field Reports** col G of the Hit List
workbook, so the report row itself IS the dedupe log. Every claim / release /
open_claims / handle below keys on ``parse(text)["update_id"]``, and an event with NO
``Update ID`` is ``NotApplicable`` -- the GAS skips those, so claiming one would strand
a claim row the cron can never clear.

The gate lives on the DESTINATION tab, so the claim must be a row appended THERE before
the intake row lands: that is the ``contributor_add`` family (KAN-314, PR #271), not
the ``intake_status`` / col-J family (KAN-315, PR #273), which only works for a cron
whose gate reads a status column of the intake row itself.

CLAIM -> REPORT, no second row
------------------------------
``claim`` appends a bare marker row (col G only). ``handle`` FILLS that same row with
the 14 cells in ONE ``batch_update`` instead of appending again -- otherwise every
event would leave a stranded claim row beside its report. Only when no row carries the
update id at all does ``handle`` append; a row that already holds a report makes the
event ``NotApplicable`` (the GAS ``if (seenUpdateIds[updateId]) continue``).

WRITE SHAPE
-----------
The GAS issues one ``setValue`` per cell. Here the Hit List cell writes of
``update_store_status`` (and the two DApp Remarks link cells) are collected into a
single ``sheets.batch_update``; only the header-creation writes stay separate, which is
what the GAS ``sheet.getRange(1, ...).setValue(header)`` calls are anyway.

Rollout: registered with mode ``off`` like every other ported flow.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger(__name__)

FLOW = "retail_field_report"
TAG = "[RETAIL FIELD REPORT EVENT]"
GAS_ACTION = "processRetailFieldReportsFromTelegramChatLogs"

# Code.js:120 -- hard-coded, exactly like the GAS. No env var, no guessing.
HIT_LIST_ID = "1eiqZr3LW-qEI6Hmy0Vrur_8flbRwxwA7jXVrbUnHbvc"
HIT_LIST_TAB = "Hit List"
REPORTS_TAB = "Stores Visits Field Reports"
DAPP_REMARKS_TAB = "DApp Remarks"

# ensureDappRemarksSheet_ (Code.js:890)
DAPP_BASE_HEADERS = [
    "Submission ID",
    "Shop Name",
    "Status",
    "Remarks",
    "Submitted By",
    "Submitted At",
    "Processed",
    "Processed At",
]
DAPP_LINK_HEADERS = ["Update ID", "Attachment Raw URL", "Attachment GitHub URL"]

# appendStoresVisitsFieldReportRow_ appends exactly 14 cells (A:N); the scanner reads
# the dedupe id back as index 6 -> col G.
REPORTS_WIDTH = 14
DEDUP_COL = 6
REMARKS_MAX = 2000

_LINE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_\s/\-]*):\s*(.*)$")
_SIG_RE = re.compile(r"My Digital Signature:\s*([^\n\r]+)")


# --------------------------------------------------------------------------- helpers


def _s(value: object) -> str:
    return "" if value is None else str(value).strip()


def _text(value: object) -> object:
    """A string Sheets would read as a formula is written as text."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _col_letter(index: int) -> str:
    """1-based column number -> A1 letters (1 -> A, 27 -> AA)."""
    letters = ""
    number = int(index)
    while number > 0:
        number, rem = divmod(number - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _a1(tab: str, row: int, col1: int) -> str:
    return f"{_q(tab)}!{_col_letter(col1)}{row}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _cell(row, index: int):
    try:
        return row[index]
    except (IndexError, TypeError):
        return ""


# --------------------------------------------------------------------------- parsing


def parse(text: str) -> dict:
    """``parseRetailFieldReportText_`` -- label to value, body only.

    Stops at the ``--------`` signature separator, strips the dao_client
    ``- Label: Value`` bullet, lower-cases and snake-cases the label.
    """
    out: dict = {}
    if not text:
        return out
    body = str(text).split("--------", 1)[0] or str(text)
    for raw in body.splitlines():
        line = (raw or "").strip()
        if not line:
            continue
        if line.startswith(TAG):
            continue
        if line.startswith("-"):
            line = line[1:].strip()
        m = _LINE_RE.match(line)
        if not m:
            continue
        out[m.group(1).strip().lower().replace(" ", "_")] = m.group(2).strip()
    return out


def signature(text: str) -> str:
    """``extractMyDigitalSignatureFromText_`` -- lives after the separator."""
    m = _SIG_RE.search(text or "")
    return m.group(1).strip() if m else ""


def derive_github_path(blob_url: str) -> str:
    """``deriveGithubPathFromBlobUrl_`` -- repo-relative attachment path."""
    if not blob_url:
        return ""
    return re.sub(
        r"^https://github\.com/[^/]+/[^/]+/(?:blob|tree)/[^/]+/", "", str(blob_url)
    )


def submission_id(text: str) -> str:
    """``digitalSignature || fields.my_digital_signature || fields.digital_signature``."""
    fields = parse(text)
    return (
        signature(text)
        or _s(fields.get("my_digital_signature"))
        or _s(fields.get("digital_signature"))
    )


def dedupe_key(text: str) -> str:
    """Stable NON-PII id for the shadow log: the event body's ``Update ID``."""
    return _s(parse(text).get("update_id"))


# --------------------------------------------------------------------------- reports tab


def _reports_rows() -> list:
    return sheets.get_values(HIT_LIST_ID, f"{_q(REPORTS_TAB)}!A:N") or []


def _find_row(update_id: str) -> int | None:
    """1-based row of the row already carrying this ``update_id`` in col G."""
    for i, row in enumerate(_reports_rows()[1:]):
        if _s(_cell(row, DEDUP_COL)) == update_id:
            return i + 2
    return None


def _is_claim(row: list) -> bool:
    """A claim row has col G set and every other cell of A:N blank."""
    return all(not _s(_cell(row, i)) for i in range(REPORTS_WIDTH) if i != DEDUP_COL)


def _report_row_values(params: dict, attachment_id: str) -> list:
    """The literal 14-cell A:N array of ``appendStoresVisitsFieldReportRow_`` (:792).

    ``[nowIso, attachmentId, store_key, shop_name, email, hit_list_row, update_id,
    digital_signature, filename_original, mime_type, github_path, github_blob_url,
    github_raw_url, remarks]``
    """
    return [
        _now_iso(),
        attachment_id,
        _text(_s(params.get("store_key"))),
        _text(_s(params.get("shop_name"))),
        _text(_s(params.get("email"))),
        _text(_s(params.get("hit_list_row"))),
        _text(_s(params.get("update_id"))),
        _text(_s(params.get("digital_signature"))),
        _text(_s(params.get("filename_original"))),
        _text(_s(params.get("mime_type"))),
        _text(_s(params.get("github_path"))),
        _text(_s(params.get("github_blob_url"))),
        _text(_s(params.get("github_raw_url"))),
        _text(_s(params.get("remarks"))),
    ]


def append_stores_visits_field_report_row_(params: dict) -> str:
    """``appendStoresVisitsFieldReportRow_`` (Code.js:792) -- exact 14-cell layout."""
    attachment_id = str(uuid.uuid4())
    sheets.append_row_raw(
        HIT_LIST_ID,
        f"{_q(REPORTS_TAB)}!A:N",
        _report_row_values(params, attachment_id),
    )
    return attachment_id


def fill_stores_visits_field_report_row_(row_num: int, params: dict) -> str:
    """Fill OUR claim row with the 14 cells -- ONE batch_update, never a second row."""
    attachment_id = str(uuid.uuid4())
    sheets.batch_update(
        HIT_LIST_ID,
        [
            {
                "range": f"{_q(REPORTS_TAB)}!A{row_num}:N{row_num}",
                "values": [_report_row_values(params, attachment_id)],
            }
        ],
    )
    return attachment_id


def _ensure_dapp_remarks_sheet() -> list:
    """``ensureDappRemarksSheet_`` (Code.js:890) -- create the tab, add link headers.

    Returns the header names (``dappRemarksHeaderNames_``).
    """
    exists = True
    try:
        rows = sheets.get_values(HIT_LIST_ID, f"{_q(DAPP_REMARKS_TAB)}!A1:AZ") or []
    except Exception:  # noqa: BLE001 -- the tab does not exist yet
        rows = []
        exists = False

    if not exists:
        sheets.sheets_service().spreadsheets().batchUpdate(
            spreadsheetId=HIT_LIST_ID,
            body={
                "requests": [
                    {"addSheet": {"properties": {"title": DAPP_REMARKS_TAB}}}
                ]
            },
        ).execute()
        headers = list(DAPP_BASE_HEADERS) + list(DAPP_LINK_HEADERS)
        sheets.append_row_raw(
            HIT_LIST_ID, f"{_q(DAPP_REMARKS_TAB)}!A1", headers
        )
        return headers

    headers = [_s(h) for h in (rows[0] if rows else [])]
    next_col = max((len(r) for r in rows), default=0) + 1
    for link_header in DAPP_LINK_HEADERS:
        if link_header not in headers:
            sheets.update_cell(
                HIT_LIST_ID, _a1(DAPP_REMARKS_TAB, 1, next_col), link_header
            )
            headers.append(link_header)
            next_col += 1
    return headers


def log_dapp_submission_(
    shop_name: str,
    status: str,
    remarks: str,
    submitted_by: str,
    processed,
    update_id: str,
    attach_raw: str,
    attach_blob: str,
) -> str:
    """``logDappSubmission_`` (Code.js:994) -- append the DApp Remarks submission row.

    The row is built by walking the live header row: a header that has no entry in the
    colMap is left blank. ``processed === null`` -> ``Processed = 'Status Applied'``
    with no timestamp, which is how ``updateStoreStatus`` calls it (:1217) -- that
    ``Update ID`` is what ``linkFieldReportUrlsToDappRemarks_`` later matches on.
    """
    headers = _ensure_dapp_remarks_sheet()
    if not headers:
        raise RuntimeError("DApp Remarks sheet has no header row")

    submission_id = str(uuid.uuid4())
    submitted_at = _now_iso()
    processed_at = ""
    if processed is True:
        processed_flag = "Yes"
        processed_at = submitted_at
    elif processed is None:
        processed_flag = "Status Applied"
    else:
        processed_flag = "No"

    col_map = {
        "Submission ID": submission_id,
        "Shop Name": shop_name or "",
        "Status": status or "",
        "Remarks": remarks or "",
        "Submitted By": submitted_by or "",
        "Submitted At": submitted_at,
        "Processed": processed_flag,
        "Processed At": processed_at,
        "Update ID": _s(update_id),
        "Attachment Raw URL": _s(attach_raw),
        "Attachment GitHub URL": _s(attach_blob),
    }
    row = [
        _text(col_map[header]) if header in col_map else "" for header in headers
    ]
    sheets.append_row_raw(
        HIT_LIST_ID,
        f"{_q(DAPP_REMARKS_TAB)}!A:{_col_letter(len(headers))}",
        row,
    )
    return submission_id


def link_field_report_urls_to_dapp_remarks_(
    update_id: str, digital_signature: str, raw_url: str, blob_url: str
) -> None:
    """``linkFieldReportUrlsToDappRemarks_`` (Code.js:938).

    Walks **DApp Remarks** bottom-up for the matching ``Update ID`` (and the matching
    ``Submitted By`` when both are present), then APPENDS the URL onto the existing
    cell value separated by a newline. First match wins; no-op when there is no match.
    Both cells go out in ONE batch_update.
    """
    update_id = _s(update_id)
    raw_url = _s(raw_url)
    blob_url = _s(blob_url)
    if not update_id:
        return

    data = sheets.get_values(HIT_LIST_ID, f"{_q(DAPP_REMARKS_TAB)}!A:AZ") or []
    if not data:
        return
    headers = [_s(h) for h in data[0]]
    if "Update ID" not in headers:
        return
    idx_update = headers.index("Update ID")
    idx_raw = headers.index("Attachment Raw URL") if "Attachment Raw URL" in headers else -1
    idx_blob = (
        headers.index("Attachment GitHub URL")
        if "Attachment GitHub URL" in headers
        else -1
    )
    idx_sig = headers.index("Submitted By") if "Submitted By" in headers else -1
    if idx_raw < 0 and idx_blob < 0:
        return

    sig_needle = _s(digital_signature)
    for r in range(len(data) - 1, 0, -1):
        if _s(_cell(data[r], idx_update)) != update_id:
            continue
        if sig_needle and idx_sig >= 0:
            row_sig = _s(_cell(data[r], idx_sig))
            if row_sig and row_sig != sig_needle:
                continue
        row_num = r + 1
        updates = []
        if idx_raw >= 0 and raw_url:
            existing = _s(_cell(data[r], idx_raw))
            updates.append(
                {
                    "range": _a1(DAPP_REMARKS_TAB, row_num, idx_raw + 1),
                    "values": [[existing + "\n" + raw_url if existing else raw_url]],
                }
            )
        if idx_blob >= 0 and blob_url:
            existing = _s(_cell(data[r], idx_blob))
            updates.append(
                {
                    "range": _a1(DAPP_REMARKS_TAB, row_num, idx_blob + 1),
                    "values": [[existing + "\n" + blob_url if existing else blob_url]],
                }
            )
        if updates:
            sheets.batch_update(HIT_LIST_ID, updates)
        return


# --------------------------------------------------------------------------- hit list


class _Columns:
    """The GAS ``headers.indexOf(...)`` + create-at-the-end-column pattern."""

    def __init__(self, headers: list):
        self.headers = [_s(h) for h in headers]
        self.width = len(self.headers)

    def index(self, name: str) -> int:
        return self.headers.index(name) if name in self.headers else -1

    def create(self, name: str) -> int:
        """Write the header cell at the end of row 1; return its zero-based index."""
        idx = self.width
        self.headers.append(name)
        self.width += 1
        sheets.update_cell(HIT_LIST_ID, _a1(HIT_LIST_TAB, 1, self.width), name)
        return idx


def update_store_status(
    shop_name: str,
    new_status: str,
    digital_signature: str,
    remarks: str,
    submitted_by: str,
    new_shop_type: str = "",
    new_instagram: str = "",
    owner_name: str = "",
    contact_person: str = "",
    email: str = "",
    cell_phone: str = "",
    phone: str = "",
    website: str = "",
    follow_up_date: str = "",
    visit_date: str = "",
    contact_date: str = "",
    contact_method: str = "",
    field_report_update_id: str = "",
    deferred_until: str = "",
) -> str:
    """``updateStoreStatus`` (Code.js:1059) -- update one Hit List row, exact-name match.

    Faithful to the GAS: every field is written only when provided, a column the sheet
    does not have yet is created at the end, ``Status Updated By`` takes
    ``digitalSignature || submittedBy``, ``Status Updated Date`` is stamped, and the
    remarks are appended to ``Sales Process Notes`` as
    ``[<iso> | <submittedValue or "DApp">] <remarks>`` separated by a blank line.

    The per-cell ``setValue`` calls are collected into ONE ``batch_update`` (header
    creations excepted -- those stay immediate, as the GAS writes them immediately).
    Returns the DApp Remarks submission id.
    """
    data = sheets.get_values(HIT_LIST_ID, f"{_q(HIT_LIST_TAB)}!A1:AZ") or []
    if len(data) < 2:
        raise RuntimeError("update_store_status: no data found in Hit List")

    cols = _Columns(data[0])
    shop_name_idx = cols.index("Shop Name")
    status_idx = cols.index("Status")
    shop_type_idx = cols.index("Shop Type")
    instagram_idx = cols.index("Instagram")
    owner_name_idx = cols.index("Owner Name")
    contact_person_idx = cols.index("Contact Person")
    email_idx = cols.index("Email")
    cell_phone_idx = cols.index("Cell Phone")
    phone_idx = cols.index("Phone")
    website_idx = cols.index("Website")
    follow_up_date_idx = cols.index("Follow Up Date")
    visit_date_idx = cols.index("Visit Date")
    contact_date_idx = cols.index("Contact Date")
    contact_method_idx = cols.index("Contact Method")
    sales_notes_idx = cols.index("Sales Process Notes")
    deferred_until_idx = cols.index("Deferred Until")

    status_updated_by_idx = cols.index("Status Updated By")
    if status_updated_by_idx == -1:
        status_updated_by_idx = cols.create("Status Updated By")
        logger.info("Created 'Status Updated By' column")

    status_updated_date_idx = cols.index("Status Updated Date")
    if status_updated_date_idx == -1:
        status_updated_date_idx = cols.create("Status Updated Date")
        logger.info("Created 'Status Updated Date' column")

    if shop_name_idx == -1 or status_idx == -1:
        raise RuntimeError("update_store_status: required columns not found")

    def provided(value) -> bool:
        return bool(value) and value not in (None, "")

    found = False
    for i in range(1, len(data)):
        if _s(_cell(data[i], shop_name_idx)) != _s(shop_name):
            continue
        row_num = i + 1
        writes: list = []

        def write(col1: int, value) -> None:
            writes.append(
                {"range": _a1(HIT_LIST_TAB, row_num, col1), "values": [[_text(value)]]}
            )

        write(status_idx + 1, new_status)

        def put(value, idx, column_name):
            """``updateFieldIfProvided`` -- create the column when it is missing."""
            if not provided(value):
                return
            target_idx = idx
            if target_idx == -1:
                target_idx = cols.create(column_name)
                logger.info("Created '%s' column and updated value", column_name)
            write(target_idx + 1, value)
            logger.info("Updated %s for %s to %s", column_name, shop_name, value)

        put(new_shop_type, shop_type_idx, "Shop Type")
        put(new_instagram, instagram_idx, "Instagram")
        put(owner_name, owner_name_idx, "Owner Name")
        put(contact_person, contact_person_idx, "Contact Person")
        put(email, email_idx, "Email")
        put(cell_phone, cell_phone_idx, "Cell Phone")
        put(phone, phone_idx, "Phone")
        put(website, website_idx, "Website")
        put(follow_up_date, follow_up_date_idx, "Follow Up Date")
        put(visit_date, visit_date_idx, "Visit Date")
        put(contact_date, contact_date_idx, "Contact Date")
        put(contact_method, contact_method_idx, "Contact Method")
        put(deferred_until, deferred_until_idx, "Deferred Until")

        submitted_value = _s(digital_signature) or _s(submitted_by)
        if submitted_value:
            write(status_updated_by_idx + 1, submitted_value)

        timestamp = _now_iso()
        write(status_updated_date_idx + 1, timestamp)

        if remarks and sales_notes_idx != -1:
            existing_rows = (
                sheets.get_values(
                    HIT_LIST_ID, _a1(HIT_LIST_TAB, row_num, sales_notes_idx + 1)
                )
                or [[""]]
            )
            existing = _s(_cell(existing_rows[0], 0))
            note_line = f"[{timestamp} | {submitted_value or 'DApp'}] {remarks}"
            write(
                sales_notes_idx + 1,
                existing + "\n\n" + note_line if existing else note_line,
            )

        if writes:
            sheets.batch_update(HIT_LIST_ID, writes)

        found = True
        logger.info(
            "Updated status for %s to %s by %s",
            shop_name,
            new_status,
            digital_signature or "unknown",
        )
        break

    if not found:
        raise RuntimeError(f'update_store_status: shop "{shop_name}" not found')

    # Code.js:1217 -- null processed => 'Status Applied' with no timestamp.
    return log_dapp_submission_(
        shop_name,
        new_status,
        remarks,
        digital_signature or submitted_by,
        None,
        _s(field_report_update_id),
        "",
        "",
    )


# --------------------------------------------------------------------------- claim


def _body_update_id(text: str) -> str:
    """The ``SFR_...`` Update ID from the event BODY -- never Edgar's meta id."""
    return _s(parse(text).get("update_id"))


def claim(meta: IntakeMeta) -> None:
    """Append the col-G marker row the Apps Script cron dedupes on, before intake."""
    update_id = _body_update_id(meta.text)
    if not update_id:
        raise NotApplicable(
            "retail_field_report: the event body carries no Update ID -- the Apps "
            "Script scanner skips these, so there is nothing to claim"
        )
    if _find_row(update_id) is not None:
        raise NotApplicable(
            f"retail_field_report: update id {update_id} is already on {REPORTS_TAB}"
        )
    row = [""] * REPORTS_WIDTH
    row[DEDUP_COL] = update_id
    sheets.append_row_raw(HIT_LIST_ID, f"{_q(REPORTS_TAB)}!A:N", row)


def release(meta: IntakeMeta) -> None:
    """Blank OUR still-open claim so Apps Script processes the event; never a result."""
    update_id = _body_update_id(meta.text)
    if not update_id:
        return
    number = _find_row(update_id)
    if number is None:
        logger.info("retail_field_report: no claim to release for %s", update_id)
        return
    rows = _reports_rows()
    row = rows[number - 2] if number - 2 < len(rows) else []
    if not _is_claim(row):
        logger.info(
            "retail_field_report: row %s for %s already carries a report; not releasing",
            number,
            update_id,
        )
        return
    sheets.batch_update(
        HIT_LIST_ID,
        [
            {
                "range": f"{_q(REPORTS_TAB)}!A{number}:N{number}",
                "values": [[""] * REPORTS_WIDTH],
            }
        ],
    )


def open_claims() -> list[str]:
    """Update ids whose col-G row is still a bare claim (for the KAN-312 sweeper)."""
    return [
        _s(_cell(row, DEDUP_COL))
        for row in _reports_rows()[1:]
        if _s(_cell(row, DEDUP_COL)) and _is_claim(row)
    ]


# --------------------------------------------------------------------------- handle


@dataclass
class Plan:
    outcome: str = ""
    update_id: str = ""
    shop_name: str = ""
    new_status: str = ""
    attachment_id: str = ""
    row: list = field(default_factory=list)
    report_row: int | None = None
    reason: str = ""


def _report_params(fields: dict, update_id: str, submitted_by: str) -> dict:
    """The ``params`` object the scanner hands to appendStoresVisitsFieldReportRow_."""
    blob_url = _s(fields.get("attachment_github_url"))
    raw_url = _s(fields.get("attachment_raw_url"))
    return {
        "shop_name": _s(fields.get("shop_name")),
        "store_key": _s(fields.get("store_key")),
        "email": _s(fields.get("email")),
        "hit_list_row": "",
        "update_id": update_id,
        "digital_signature": submitted_by,
        "filename_original": _s(fields.get("attachment_filename")),
        "mime_type": _s(fields.get("attachment_mime_type")),
        "github_path": derive_github_path(blob_url),
        "github_blob_url": blob_url,
        "github_raw_url": raw_url or blob_url,
        "remarks": _s(fields.get("remarks"))[:REMARKS_MAX],
    }


def handle(ctx: NativeContext) -> Plan:
    """Run (or plan) ONE ``[RETAIL FIELD REPORT EVENT]``, GAS scanner step for step."""
    fields = parse(ctx.text)
    update_id = _s(fields.get("update_id"))
    if not update_id:
        raise NotApplicable(
            "retail_field_report: no Update ID in the event body -- scanner skips it"
        )

    shop_name = _s(fields.get("shop_name"))
    new_status = _s(fields.get("new_status"))
    if not shop_name or not new_status:
        raise NotApplicable(
            f"retail_field_report: {update_id} has no shop_name or new_status; "
            "the scanner skips it"
        )

    # The GAS gate: seenUpdateIds[updateId] -> skip. A row that already carries a
    # report is a result; a bare col-G row is OUR claim and must be filled in place.
    claim_row = _find_row(update_id)
    if claim_row is not None:
        rows = _reports_rows()
        existing = rows[claim_row - 2] if claim_row - 2 < len(rows) else []
        if not _is_claim(existing):
            raise NotApplicable(
                f"retail_field_report: update id {update_id} already has a report row "
                f"(row {claim_row}) on {REPORTS_TAB}"
            )

    submitted_by = submission_id(ctx.text)
    remarks = _s(fields.get("remarks"))
    blob_url = _s(fields.get("attachment_github_url"))
    raw_url = _s(fields.get("attachment_raw_url"))
    params = _report_params(fields, update_id, submitted_by)

    if ctx.dry_run:
        return Plan(
            outcome="WOULD_PROCESS",
            update_id=update_id,
            shop_name=shop_name,
            new_status=new_status,
            row=_report_row_values(params, "<uuid>"),
            report_row=claim_row,
            reason=(
                f"would update Hit List, fill claim row {claim_row} with A:N, "
                "log the DApp Remarks row and link URLs"
                if claim_row
                else "would update Hit List, append A:N, log DApp Remarks, link URLs"
            ),
        )

    # 1. Hit List Status + Sales Process Notes + the DApp Remarks submission row.
    update_store_status(
        shop_name,
        new_status,
        signature(ctx.text),
        remarks,
        submitted_by,
        _s(fields.get("shop_type")),
        _s(fields.get("instagram")),
        _s(fields.get("owner_name")),
        _s(fields.get("contact_person")),
        _s(fields.get("email")),
        _s(fields.get("cell_phone")),
        _s(fields.get("phone")),
        _s(fields.get("website")),
        _s(fields.get("follow_up_date")),
        _s(fields.get("visit_date")),
        _s(fields.get("contact_date")),
        _s(fields.get("contact_method")),
        update_id,
        _s(fields.get("deferred_until")),
    )

    # 2. Stores Visits Field Reports A:N -- the report AND the dedupe record.
    if claim_row is not None:
        attachment_id = fill_stores_visits_field_report_row_(claim_row, params)
    else:
        attachment_id = append_stores_visits_field_report_row_(params)

    # 3. Copy the URLs onto the matching DApp Remarks row (no-op when no match).
    link_field_report_urls_to_dapp_remarks_(
        update_id, submitted_by, raw_url or blob_url, blob_url or raw_url
    )

    return Plan(
        outcome="PROCESSED",
        update_id=update_id,
        shop_name=shop_name,
        new_status=new_status,
        attachment_id=attachment_id,
        report_row=claim_row,
    )


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=HIT_LIST_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
