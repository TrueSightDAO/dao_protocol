"""KAN-317: native ``[RETAIL FIELD REPORT EVENT]`` handler for Edgar.

Port of Apps Script project ``1NpHrKJW8Q4suu6-f5gXQcbjHqUZtGOG-KcIf81M1GG8lDShm5-fLphD2``:

* ``process_retail_field_reports_telegram_logs.js`` -- the scanner
  (``processRetailFieldReportsFromTelegramChatLogs``)
* ``Code.js`` -- ``updateStoreStatus`` (:1059), ``appendStoresVisitsFieldReportRow_``
  (:792), ``linkFieldReportUrlsToDappRemarks_`` (:938), ``SPREADSHEET_ID`` (:120)

DEDUPE KEY -- the thing the first cut of this port got wrong
------------------------------------------------------------
The GAS dedupes on **the event body's own ``Update ID`` field** (``fields.update_id``,
``SFR_...``), NOT on Edgar's intake ``meta.update_id`` (``Edgar_...``)::

    var fields = parseRetailFieldReportText_(message);
    var updateId = String(fields.update_id || '').trim();
    if (!updateId) { ...skipped++; continue; }
    if (seenUpdateIds[updateId]) { skipped++; continue; }

It builds ``seenUpdateIds`` from **Stores Visits Field Reports** col G of the Hit List
workbook, so the append itself is the dedupe log. Every claim / release / open_claims /
handle below keys on ``parse(text)["update_id"]``, and an event with NO ``Update ID``
is ``NotApplicable`` -- the GAS skips those, so claiming one would strand a claim row
the cron can never clear.

The gate lives on the DESTINATION tab, so the claim must be a row appended THERE before
the intake row lands: that is the ``contributor_add`` family (KAN-314, PR #271), not
the ``intake_status`` / col-J family (KAN-315, PR #273), which only works for a cron
whose gate reads a status column of the intake row itself.

Rollout: registered with mode ``off`` like every other ported flow. See
``_log_dapp_submission_`` for the ONE helper still unported -- do not arm before it.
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


def append_stores_visits_field_report_row_(params: dict) -> str:
    """``appendStoresVisitsFieldReportRow_`` (Code.js:792) -- the exact 14-cell layout.

    ``[nowIso, attachmentId, store_key, shop_name, email, hit_list_row, update_id,
    digital_signature, filename_original, mime_type, github_path, github_blob_url,
    github_raw_url, remarks]``
    """
    attachment_id = str(uuid.uuid4())
    row = [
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
    sheets.append_row_raw(HIT_LIST_ID, f"{_q(REPORTS_TAB)}!A:N", row)
    return attachment_id


def link_field_report_urls_to_dapp_remarks_(
    update_id: str, digital_signature: str, raw_url: str, blob_url: str
) -> None:
    """``linkFieldReportUrlsToDappRemarks_`` (Code.js:938).

    Walks **DApp Remarks** bottom-up for the matching ``Update ID`` (and the matching
    ``Submitted By`` when both are present), then APPENDS the URL onto the existing
    cell value separated by a newline. First match wins; no-op when there is no match.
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
        if idx_raw >= 0 and raw_url:
            existing = _s(_cell(data[r], idx_raw))
            sheets.update_cell(
                HIT_LIST_ID,
                _a1(DAPP_REMARKS_TAB, row_num, idx_raw + 1),
                existing + "\n" + raw_url if existing else raw_url,
            )
        if idx_blob >= 0 and blob_url:
            existing = _s(_cell(data[r], idx_blob))
            sheets.update_cell(
                HIT_LIST_ID,
                _a1(DAPP_REMARKS_TAB, row_num, idx_blob + 1),
                existing + "\n" + blob_url if existing else blob_url,
            )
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


def _log_dapp_submission_(*args, **kwargs) -> None:
    """GAS ``logDappSubmission_`` (Code.js ~1010) -- NOT PORTED YET.

    ``updateStoreStatus`` ends by appending a row to **DApp Remarks** through that
    helper. Its row layout was not among the ranges read for this PR, and inventing a
    column order for a ledger tab is the exact defect this port exists to avoid -- so
    it is a logging no-op rather than a guess. Everything else in the scanner (the
    Hit List status/column update, the A:N field-report append, the URL fan-out) is
    ported exactly, and the dedupe gate does not depend on it.

    The flow stays ``off`` until this is filled in: read Code.js ``logDappSubmission_``
    + ``ensureDappRemarksSheet_`` and port it (follow-up filed on KAN-317).
    """
    logger.warning(
        "retail_field_report: logDappSubmission_ not ported yet -- DApp Remarks "
        "submission row skipped (%s)",
        args[0] if args else "",
    )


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
) -> None:
    """``updateStoreStatus`` (Code.js:1059) -- update one Hit List row, exact-name match.

    Faithful to the GAS: every field is written only when provided, a column the sheet
    does not have yet is created at the end, ``Status Updated By`` takes
    ``digitalSignature || submittedBy``, ``Status Updated Date`` is stamped, and the
    remarks are appended to ``Sales Process Notes`` as
    ``[<iso> | <submittedValue or "DApp">] <remarks>`` separated by a blank line.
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

        sheets.update_cell(
            HIT_LIST_ID, _a1(HIT_LIST_TAB, row_num, status_idx + 1), _text(new_status)
        )

        def put(value, idx, column_name):
            """``updateFieldIfProvided`` -- create the column when it is missing."""
            if not provided(value):
                return
            target_idx = idx
            if target_idx == -1:
                target_idx = cols.create(column_name)
                logger.info("Created '%s' column and updated value", column_name)
            sheets.update_cell(
                HIT_LIST_ID,
                _a1(HIT_LIST_TAB, row_num, target_idx + 1),
                _text(value),
            )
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
            sheets.update_cell(
                HIT_LIST_ID,
                _a1(HIT_LIST_TAB, row_num, status_updated_by_idx + 1),
                _text(submitted_value),
            )

        timestamp = _now_iso()
        sheets.update_cell(
            HIT_LIST_ID,
            _a1(HIT_LIST_TAB, row_num, status_updated_date_idx + 1),
            timestamp,
        )

        if remarks and sales_notes_idx != -1:
            existing_rows = (
                sheets.get_values(
                    HIT_LIST_ID, _a1(HIT_LIST_TAB, row_num, sales_notes_idx + 1)
                )
                or [[""]]
            )
            existing = _s(_cell(existing_rows[0], 0))
            note_line = f"[{timestamp} | {submitted_value or 'DApp'}] {remarks}"
            sheets.update_cell(
                HIT_LIST_ID,
                _a1(HIT_LIST_TAB, row_num, sales_notes_idx + 1),
                existing + "\n\n" + note_line if existing else note_line,
            )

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

    _log_dapp_submission_(
        shop_name, new_status, remarks, submitted_by, field_report_update_id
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

    submitted_by = submission_id(ctx.text)
    remarks = _s(fields.get("remarks"))
    blob_url = _s(fields.get("attachment_github_url"))
    raw_url = _s(fields.get("attachment_raw_url"))
    params = _report_params(fields, update_id, submitted_by)

    if ctx.dry_run:
        row = [_now_iso(), "<uuid>"] + [
            params[key]
            for key in (
                "store_key",
                "shop_name",
                "email",
                "hit_list_row",
                "update_id",
                "digital_signature",
                "filename_original",
                "mime_type",
                "github_path",
                "github_blob_url",
                "github_raw_url",
                "remarks",
            )
        ]
        return Plan(
            outcome="WOULD_PROCESS",
            update_id=update_id,
            shop_name=shop_name,
            new_status=new_status,
            row=row,
            reason="would update Hit List, append A:N, link DApp Remarks",
        )

    # 1. Hit List Status + Sales Process Notes.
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

    # 2. Stores Visits Field Reports A:N -- also the dedupe record for future runs.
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
