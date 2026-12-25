#!/usr/bin/env python3
"""[KAN-317] [STORE ADD EVENT] native port.

Python port of ``processStoreAddsFromTelegramChatLogs`` in tokenomics
``google_app_scripts/find_nearby_stores/process_store_adds_telegram_logs.gs``
(mirrored as google_app_scripts/1NpHrKJW8Q4suu6-f5gXQcbjHqUZtGOG-KcIf81M1GG8lDShm5-fLphD2/
process_store_adds_telegram_logs.js) plus ``addNewStore`` from that project's
``Code.js`` (:1273), for the one submission Edgar just received.

What Apps Script does for one event
===================================
1. ``parseStoreAddEventText_``: split on ``--------``, strip a leading ``-``, then
   ``Label: value`` into lowercased snake_case keys (``shop_name``, ``address``,
   ``city``, ``state``, ``shop_type``, ``status``, ``referred_by``, ``notes`` ...).
2. ``shop_name`` missing -> ``error``; none of address/city/state -> ``error``
   (``createStoreKey_`` would refuse).
3. ``addNewStore``: ensure ``Store Key`` plus the 14 weekday opening-hour columns and
   ``Google listing`` exist as headers; key = the ``__``-joined ``normalizeForKey_``
   of name/address/city/state; scan the Hit List comparing the stored key (falling
   back to a recomputed one and BACKFILLING the blank cell); a case-insensitive
   match -> ``duplicate`` with the colliding row number, else append a full-width row
   and write the AU/AV COUNTIFS touch-count formulas.
4. ``logDappSubmission_`` appends the DApp Remarks audit row with ``Processed=Yes``.
5. One ``Store Adds`` row records the outcome for that Telegram update id.

Dedupe gate -- a DESTINATION tab, not an intake column
======================================================
The cron builds ``seenUpdateIds`` from **Store Adds col B (``telegram_update_id``)**
and never reads Telegram Chat Logs col J, so this port uses the ``contributor_add``
claim-row pattern rather than ``intake_status``: :func:`claim` appends the Store Adds
row carrying the update id with status ``EDGAR CLAIMED`` BEFORE the intake row
exists, so the still-on Apps Script cron skips the event; :func:`handle` fills that
same row in ONE batch_update; :func:`release` blanks it only while it is still a
bare claim, handing the event back to Apps Script unchanged. The shadow-log
``dedupe_key`` is the event BODY's ``Request Transaction ID``, never Edgar's meta
update id.

Deliberate differences from Apps Script
=======================================
* No scan window (``STORE_ADD_SCAN_BATCH``): Edgar hands us the one event, so there
  is no window for it to fall off the end of.
* A missing ``Store Adds`` / ``DApp Remarks`` tab is never silently created.
* Every write is behind ``ctx.dry_run`` and batched into ``batch_update`` calls.
* TODO(KAN-317): ``extractMyDigitalSignatureFromText_`` lives in another file of the
  same GAS project; :func:`_submitted_by` reads the ``My Digital Signature:`` line
  directly and falls back to Edgar's verified submitter name.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import uuid4

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.store_add")

FLOW = "store_add"
TAG = "[STORE ADD EVENT]"
GAS_ACTION = "processStoreAddsFromTelegramChatLogs"

# Hit List workbook -- a CONSTANT (Code.js:120), never an env var.
HIT_LIST_SPREADSHEET_ID = "1eiqZr3LW-qEI6Hmy0Vrur_8flbRwxwA7jXVrbUnHbvc"
HIT_LIST_SHEET = "Hit List"
DAPP_REMARKS_SHEET = "DApp Remarks"

# Telegram compilation workbook: sibling of Telegram Chat Logs, home of Store Adds.
TELEGRAM_SPREADSHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
STORE_ADDS_SHEET = "Store Adds"

HIT_LIST_OPENING_HOUR_HEADERS = (
    "Monday Open",
    "Monday Close",
    "Tuesday Open",
    "Tuesday Close",
    "Wednesday Open",
    "Wednesday Close",
    "Thursday Open",
    "Thursday Close",
    "Friday Open",
    "Friday Close",
    "Saturday Open",
    "Saturday Close",
    "Sunday Open",
    "Sunday Close",
)
GOOGLE_LISTING_HEADER = "Google listing"
HIT_LIST_COL_AU = 47
HIT_LIST_COL_AV = 48
HIT_LIST_SCAN_RANGE = "A1:BZ"

STORE_ADDS_HEADERS = (
    "created_at_utc",
    "telegram_update_id",
    "telegram_message_id",
    "status",
    "shop_name",
    "address",
    "city",
    "state",
    "shop_type",
    "hit_list_row",
    "existing_store_shop_name",
    "submitted_by",
    "referred_by",
    "notes",
    "error_message",
)
STORE_ADDS_WIDTH = len(STORE_ADDS_HEADERS)
# Zero-based column indexes on Store Adds.
D_UPDATE_ID = 1
D_STATUS = 3

CLAIMED = "EDGAR CLAIMED"
ADDED = "added"
DUPLICATE = "duplicate"
ERROR = "error"

DAPP_REMARKS_BASE_HEADERS = (
    "Submission ID",
    "Shop Name",
    "Status",
    "Remarks",
    "Submitted By",
    "Submitted At",
    "Processed",
    "Processed At",
)
DAPP_REMARKS_LINK_HEADERS = ("Update ID", "Attachment Raw URL", "Attachment GitHub URL")

_APOS = "'"


# --------------------------------------------------------------------------- utils


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> object:
    return row[idx] if 0 <= idx < len(row) and row[idx] is not None else ""


def _s(value: object) -> str:
    return str(value if value is not None else "").strip()


def _text(value: object) -> object:
    """A string Sheets would read as a formula is written as text."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return _APOS + value
    return value


def _now() -> str:
    """``new Date().toISOString()``."""
    moment = datetime.now(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _col_letter(n: int) -> str:
    out = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out or "A"


def _update_id(ctx: NativeContext) -> str:
    return _s(ctx.intake.update_id) if ctx.intake is not None else ""


def _message_id(ctx: NativeContext) -> str:
    return _s(ctx.intake.message_id) if ctx.intake is not None else ""


# --------------------------------------------------------------------------- store key


_WS_RE = re.compile(r"\s+")
_NON_KEY_RE = re.compile(r"[^a-z0-9\-]")


def normalize_for_key(value: object) -> str:
    """``normalizeForKey_`` (Code.js): trim, lower, ws -> dash, strip non [a-z0-9-]."""
    if value is None or value == "":
        return ""
    return _NON_KEY_RE.sub("", _WS_RE.sub("-", str(value).strip().lower()))


def create_store_key(*parts: object) -> str:
    """``createStoreKey_`` (Code.js): the ``__``-joined normalized parts."""
    return "__".join(p for p in (normalize_for_key(x) for x in parts) if p)


# --------------------------------------------------------------------------- parsing


@dataclass(frozen=True)
class Parsed:
    fields: dict = field(default_factory=dict)
    error: str = ""


_LABEL_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_\s/\-]*):\s*(.*)$")


def parse(text: str) -> Parsed:
    """``parseStoreAddEventText_``: the ``--------`` body into snake_case keys."""
    raw = str(text or "")
    if TAG not in raw:
        return Parsed(error="Missing event tag.")
    body = raw.split("--------", 1)[0] or raw
    fields: dict = {}
    for line in re.split(r"\r?\n", body):
        line = line.strip()
        if not line:
            continue
        if line.startswith(TAG):
            continue
        if line.startswith("-"):
            line = line[1:].strip()
        match = _LABEL_RE.match(line)
        if not match:
            continue
        key = _WS_RE.sub("_", match.group(1).strip().lower())
        fields[key] = match.group(2).strip()
    return Parsed(fields=fields)


_SIG_RE = re.compile(r"My Digital Signature:\s*(\S+)")


def _submitted_by(text: str, ctx: NativeContext) -> str:
    """``extractMyDigitalSignatureFromText_`` (see module TODO)."""
    match = _SIG_RE.search(str(text or ""))
    if match:
        return match.group(1).strip()
    if ctx.submitter is not None and ctx.submitter.name:
        return ctx.submitter.name
    if ctx.intake is not None and ctx.intake.contributor_name:
        return ctx.intake.contributor_name
    return ""


# --------------------------------------------------------------------------- Store Adds


def store_adds_row(
    *,
    update_id: str = "",
    message_id: str = "",
    status: str = "",
    shop_name: str = "",
    address: str = "",
    city: str = "",
    state: str = "",
    shop_type: str = "",
    hit_list_row: object = "",
    existing_store_shop_name: str = "",
    submitted_by: str = "",
    referred_by: str = "",
    notes: str = "",
    error_message: str = "",
) -> list:
    """``appendStoreAddRow_``: one row aligned with STORE_ADDS_HEADERS."""
    return [
        _now(),
        _s(update_id),
        _s(message_id),
        _s(status),
        _text(shop_name),
        _text(address),
        _text(city),
        _text(state),
        _text(shop_type),
        "" if hit_list_row is None else str(hit_list_row),
        _text(existing_store_shop_name),
        _text(submitted_by),
        _text(referred_by),
        _text(notes),
        _text(error_message),
    ]


def _store_adds_rows() -> list:
    return sheets.get_values(TELEGRAM_SPREADSHEET_ID, f"{_q(STORE_ADDS_SHEET)}!A2:O") or []


def _claimed_row(update_id: str) -> int | None:
    """Sheet row of OUR open claim for ``update_id`` (the last one, if two)."""
    rows = _store_adds_rows()
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        if _s(_cell(row, D_UPDATE_ID)) == update_id and _s(_cell(row, D_STATUS)) == CLAIMED:
            return i + 2
    return None


def claim(meta: IntakeMeta) -> None:
    """Append the Store Adds row Apps Script dedupes on, before the intake row."""
    update_id = _s(meta.update_id)
    if not update_id:
        raise NotApplicable("no update id to claim")
    if any(_s(_cell(row, D_UPDATE_ID)) == update_id for row in _store_adds_rows()):
        raise NotApplicable(f"update id {update_id} is already on {STORE_ADDS_SHEET}")
    sheets.append_row_raw(
        TELEGRAM_SPREADSHEET_ID,
        f"{_q(STORE_ADDS_SHEET)}!A:{_col_letter(STORE_ADDS_WIDTH)}",
        store_adds_row(update_id=update_id, message_id=_s(meta.message_id), status=CLAIMED),
    )


def release(meta: IntakeMeta) -> None:
    """Blank OUR still-open claim so Apps Script processes the event; never a result."""
    row = _claimed_row(_s(meta.update_id))
    if row is None:
        logger.info("store_add: no open claim to release for %s", meta.update_id)
        return
    sheets.batch_update(
        TELEGRAM_SPREADSHEET_ID,
        [
            {
                "range": (f"{_q(STORE_ADDS_SHEET)}!A{row}:{_col_letter(STORE_ADDS_WIDTH)}{row}"),
                "values": [[""] * STORE_ADDS_WIDTH],
            }
        ],
    )


def open_claims() -> list:
    """Update ids still carrying the claim marker (KAN-312)."""
    return [
        _s(_cell(row, D_UPDATE_ID))
        for row in _store_adds_rows()
        if _s(_cell(row, D_STATUS)) == CLAIMED and _s(_cell(row, D_UPDATE_ID))
    ]


# --------------------------------------------------------------------------- Hit List


def _read_grid() -> tuple:
    grid = (
        sheets.get_values(HIT_LIST_SPREADSHEET_ID, f"{_q(HIT_LIST_SHEET)}!{HIT_LIST_SCAN_RANGE}")
        or []
    )
    if not grid:
        raise RuntimeError('store_add: "Hit List" has no header row')
    headers = [_s(h) for h in grid[0]]
    width = max(len(row) for row in grid)
    return grid, headers, width


def _index_of(headers: list, name: str) -> int:
    try:
        return headers.index(name)
    except ValueError:
        return -1


def _missing_header_writes(headers: list, width: int) -> list:
    """The header cells ``addNewStore`` would add (Store Key, hours, Google listing)."""
    present = {h for h in headers if h}
    wanted = ["Store Key", *HIT_LIST_OPENING_HOUR_HEADERS, GOOGLE_LISTING_HEADER]
    missing = [h for h in wanted if h not in present]
    writes = []
    col = width + 1
    for header in missing:
        writes.append(
            {
                "range": f"{_q(HIT_LIST_SHEET)}!{_col_letter(col)}1",
                "values": [[header]],
            }
        )
        col += 1
    return writes


def _scan(grid: list, headers: list, store_key: str) -> tuple:
    """The ``addNewStore`` duplicate scan: (key backfills, first matching row)."""
    shop_i = _index_of(headers, "Shop Name")
    if shop_i < 0:
        raise RuntimeError('store_add: required column "Shop Name" not found on the Hit List')
    addr_i = _index_of(headers, "Address")
    city_i = _index_of(headers, "City")
    state_i = _index_of(headers, "State")
    status_i = _index_of(headers, "Status")
    key_i = _index_of(headers, "Store Key")

    backfills = []
    match = None
    wanted = store_key.lower()
    for i in range(1, len(grid)):
        row = grid[i]
        row_shop = _cell(row, shop_i)
        if not _s(row_shop):
            continue
        stored = _s(_cell(row, key_i)) if key_i >= 0 else ""
        fallback = create_store_key(
            row_shop, _cell(row, addr_i), _cell(row, city_i), _cell(row, state_i)
        )
        if not stored and fallback and key_i >= 0:
            backfills.append(
                {
                    "range": f"{_q(HIT_LIST_SHEET)}!{_col_letter(key_i + 1)}{i + 1}",
                    "values": [[fallback]],
                }
            )
            stored = fallback
        normalized = (stored or fallback or "").strip().lower()
        if normalized and normalized == wanted:
            match = (i + 1, _s(row_shop), _s(_cell(row, status_i)))
            break
    return backfills, match


def _last_row_number() -> int:
    """Last populated row on the Hit List (GAS ``sheet.getLastRow()``).

    TODO(KAN-317): this counts non-blank col A (Shop Name) cells; a trailing row with
    content only in other columns would read low.
    """
    values = sheets.get_values(HIT_LIST_SPREADSHEET_ID, f"{_q(HIT_LIST_SHEET)}!A:A") or []
    last = 0
    for i, row in enumerate(values):
        if _s(_cell(row, 0)):
            last = i + 1
    return last


def touch_count_formula(row: int, status: str) -> str:
    """``hitListSentTouchCountFormula_`` (Code.js): COUNTIFS on Email Agent Follow Up."""
    tab = f"{_APOS}Email Agent Follow Up{_APOS}"
    return (
        f'=IF($AD{row}<>"", COUNTIFS({tab}!$C:$C, $AD{row}, {tab}!$J:$J, "{status}"), '
        f'IF($K{row}<>"", COUNTIFS({tab}!$E:$E, LOWER($K{row}), {tab}!$J:$J, "{status}"), 0))'
    )


def _build_row(
    headers: list,
    header_index: dict,
    fields: dict,
    *,
    shop_name: str,
    address: str,
    city: str,
    state: str,
    shop_type: str,
    store_status: str,
    remarks: str,
    submitted_by: str,
    store_key: str,
) -> list:
    """The full-width row ``addNewStore`` appends."""
    row = [""] * len(headers)

    def setv(header: str, value: object) -> None:
        idx = header_index.get(header)
        if idx is None or idx < 0 or value is None:
            return
        row[idx] = value

    now = _now()
    submitted = submitted_by or "DApp"
    base_note = f"Added via DApp on {now} by {submitted}."
    sales_notes = []
    if remarks:
        sales_notes.append(f"[{now} | {submitted}] {remarks}")
    sales_notes.append(f"[{now} | {submitted}] Added via DApp.")

    setv("Shop Name", _text(shop_name))
    setv("Status", _text(store_status))
    setv("Priority", "Medium")
    setv("Address", _text(address))
    setv("City", _text(city))
    setv("State", _text(state))
    setv("Shop Type", _text(shop_type))
    setv("Phone", _text(_s(fields.get("phone"))))
    setv("Email", _text(_s(fields.get("email"))))
    setv("Website", _text(_s(fields.get("website"))))
    setv("Instagram", _text(_s(fields.get("instagram"))))
    setv("Notes", _text(base_note))
    setv("Sales Process Notes", _text("\n".join(sales_notes)))
    # The GAS processor passes no latitude/longitude, so both stay blank (as they do there).
    setv("Latitude", "")
    setv("Longitude", "")
    setv("Contact Date", "")
    setv("Contact Method", "")
    setv("Status Updated By", _text(submitted))
    setv("Status Updated Date", now)
    setv("Store Key", _text(store_key))

    for header in HIT_LIST_OPENING_HOUR_HEADERS:
        key = _WS_RE.sub("_", header.strip().lower())
        value = _s(fields.get(key))
        if value:
            setv(header, _text(value))

    google_listing = _s(fields.get("google_listing"))
    if google_listing:
        setv(GOOGLE_LISTING_HEADER, _text(google_listing))

    return row


def _log_dapp_submission(shop_name: str, store_status: str, remarks: str, submitted_by: str) -> str:
    """``logDappSubmission_`` (Code.js) with ``processed=true`` and blank attachment cols."""
    headers = [
        _s(h)
        for h in (
            sheets.get_values(HIT_LIST_SPREADSHEET_ID, f"{_q(DAPP_REMARKS_SHEET)}!A1:Z1") or [[]]
        )[0]
    ]
    if not [h for h in headers if h]:
        logger.warning("store_add: %s has no header row -- audit row skipped", DAPP_REMARKS_SHEET)
        return ""
    submission_id = str(uuid4())
    submitted_at = _now()
    col_map = {
        "Submission ID": submission_id,
        "Shop Name": shop_name or "",
        "Status": store_status or "",
        "Remarks": remarks or "",
        "Submitted By": submitted_by or "",
        "Submitted At": submitted_at,
        "Processed": "Yes",
        "Processed At": submitted_at,
        "Update ID": "",
        "Attachment Raw URL": "",
        "Attachment GitHub URL": "",
    }
    row = [_text(col_map[h]) if h in col_map else "" for h in headers]
    sheets.append_row_raw(
        HIT_LIST_SPREADSHEET_ID,
        f"{_q(DAPP_REMARKS_SHEET)}!A:{_col_letter(len(headers))}",
        row,
    )
    return submission_id


# --------------------------------------------------------------------------- plan


@dataclass
class Plan:
    outcome: str = ""
    status: str = ""
    notes: str = ""
    hit_list_row: int | None = None
    existing_store_shop_name: str = ""
    error_message: str = ""

    def as_dict(self) -> dict:
        return {
            "outcome": self.outcome,
            "status": self.status,
            "notes": self.notes,
            "hit_list_row": self.hit_list_row,
            "existing_store_shop_name": self.existing_store_shop_name,
            "error_message": self.error_message,
        }


# --------------------------------------------------------------------------- handle


def _fill_claim(ctx: NativeContext, row: list) -> None:
    """Complete OUR claim row in ONE write."""
    if ctx.intake is None:
        raise RuntimeError("store_add: no intake meta -- nothing claimed to complete")
    update_id = _s(ctx.intake.update_id)
    audit_row = _claimed_row(update_id)
    if audit_row is None:
        raise RuntimeError(f"store_add: claimed Store Adds row for {update_id} is gone")
    sheets.batch_update(
        TELEGRAM_SPREADSHEET_ID,
        [
            {
                "range": (
                    f"{_q(STORE_ADDS_SHEET)}!A{audit_row}:"
                    f"{_col_letter(STORE_ADDS_WIDTH)}{audit_row}"
                ),
                "values": [row],
            }
        ],
    )


def _run(ctx: NativeContext, write: bool) -> Plan:
    parsed = parse(ctx.text)
    fields = parsed.fields
    shop_name = _s(fields.get("shop_name"))
    address = _s(fields.get("address"))
    city = _s(fields.get("city"))
    state = _s(fields.get("state"))
    shop_type = _s(fields.get("shop_type"))
    store_status = _s(fields.get("status")) or "Research"
    submitted_by = _submitted_by(ctx.text, ctx)
    referred_by = _s(fields.get("referred_by"))
    notes = _s(fields.get("notes"))

    def audit(status: str, **kw) -> None:
        if not write:
            return
        row = store_adds_row(
            update_id=_update_id(ctx),
            message_id=_message_id(ctx),
            status=status,
            submitted_by=submitted_by,
            **kw,
        )
        _fill_claim(ctx, row)

    if parsed.error:
        plan = Plan(outcome=ERROR, status=ERROR, error_message=parsed.error, notes=parsed.error)
        audit(ERROR, shop_name=shop_name, error_message=parsed.error)
        return plan

    if not shop_name:
        message = "Missing required field: shop_name"
        plan = Plan(outcome=ERROR, status=ERROR, error_message=message, notes=message)
        audit(ERROR, error_message=message)
        return plan

    if not (address or city or state):
        message = (
            "At least one of address / city / state is required (createStoreKey_ rejects otherwise)"
        )
        plan = Plan(outcome=ERROR, status=ERROR, error_message=message, notes=message)
        audit(
            ERROR,
            shop_name=shop_name,
            address=address,
            city=city,
            state=state,
            shop_type=shop_type,
            error_message=message,
        )
        return plan

    store_key = create_store_key(shop_name, address, city, state)
    remarks = " -- ".join(
        p for p in (f"Referred by {referred_by}" if referred_by else "", notes) if p
    )

    grid, headers, width = _read_grid()
    header_writes = _missing_header_writes(headers, width)
    if write and header_writes:
        sheets.batch_update(HIT_LIST_SPREADSHEET_ID, header_writes)
        grid, headers, width = _read_grid()

    backfills, match = _scan(grid, headers, store_key)
    if write and backfills:
        sheets.batch_update(HIT_LIST_SPREADSHEET_ID, backfills)

    if match is not None:
        row_num, existing_shop, _existing_status = match
        message = f'Store "{existing_shop}" is already on the hit list at row {row_num}.'
        plan = Plan(
            outcome=DUPLICATE,
            status=DUPLICATE,
            notes=message,
            hit_list_row=row_num,
            existing_store_shop_name=existing_shop,
            error_message="Duplicate store detected",
        )
        audit(
            DUPLICATE,
            shop_name=shop_name,
            address=address,
            city=city,
            state=state,
            shop_type=shop_type,
            hit_list_row=row_num,
            existing_store_shop_name=existing_shop,
            referred_by=referred_by,
            notes=notes,
        )
        return plan

    header_index = {h: i for i, h in enumerate(headers) if h}
    row_num: int | None = None
    if write:
        row = _build_row(
            headers,
            header_index,
            fields,
            shop_name=shop_name,
            address=address,
            city=city,
            state=state,
            shop_type=shop_type,
            store_status=store_status,
            remarks=remarks,
            submitted_by=submitted_by,
            store_key=store_key,
        )
        sheets.append_row_raw(
            HIT_LIST_SPREADSHEET_ID,
            f"{_q(HIT_LIST_SHEET)}!A:{_col_letter(len(headers))}",
            row,
        )
        row_num = _last_row_number()
        sheets.batch_update(
            HIT_LIST_SPREADSHEET_ID,
            [
                {
                    "range": (
                        f"{_q(HIT_LIST_SHEET)}!{_col_letter(HIT_LIST_COL_AU)}{row_num}:"
                        f"{_col_letter(HIT_LIST_COL_AV)}{row_num}"
                    ),
                    "values": [
                        [
                            touch_count_formula(row_num, "warmup"),
                            touch_count_formula(row_num, "follow_up"),
                        ]
                    ],
                }
            ],
        )
        _log_dapp_submission(shop_name, store_status, remarks, submitted_by)

    message = f'Added new store "{shop_name}" to the Hit List row {row_num}.'
    plan = Plan(outcome=ADDED, status=ADDED, notes=message, hit_list_row=row_num)
    audit(
        ADDED,
        shop_name=shop_name,
        address=address,
        city=city,
        state=state,
        shop_type=shop_type,
        hit_list_row=row_num if row_num is not None else "",
        referred_by=referred_by,
        notes=notes,
    )
    return plan


def handle(ctx: NativeContext) -> Plan:
    """Add (or refuse) one claimed store and record the outcome."""
    return _run(ctx, write=not ctx.dry_run)


def dedupe_key(text: str) -> str:
    """A stable non-PII id for the shadow log: the signed Request Transaction ID."""
    match = re.search(r"Request Transaction ID:\s*(\S+)", text or "")
    return match.group(1) if match else ""


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=HIT_LIST_SPREADSHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
