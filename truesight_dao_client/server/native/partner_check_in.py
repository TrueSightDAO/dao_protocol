#!/usr/bin/env python3
"""[KAN-317] [PARTNER CHECK-IN EVENT] native port.

Python port of ``processPartnerCheckInsFromTelegramChatLogs`` in tokenomics
``google_app_scripts/find_nearby_stores/process_partner_check_in_telegram_logs.gs``
(mirrored as google_app_scripts/1NpHrKJW8Q4suu6-f5gXQcbjHqUZtGOG-KcIf81M1GG8lDShm5-fLphD2/
process_partner_check_in_telegram_logs.js), for the one submission Edgar just received.

What Apps Script does for one event
===================================
1. ``parsePartnerCheckInText_``: split on ``--------`` (falling back to the whole text
   when the body is empty), strip a leading ``-``, then ``Label: value`` into keys that
   are lowercased with BOTH whitespace and hyphens folded to ``_`` -- so
   ``Check-in Date`` becomes ``check_in_date`` (the Kelly Springer 2026-05-12 fix; the
   hyphen-free key silently returned undefined downstream).
2. Skip, writing NO row, when there is no ``Update ID``, or when BOTH ``Partner ID``
   and ``Contributor Name`` are empty. Either one alone is enough: operator partners
   are DAO Partners rows with an empty col A by convention (e.g. "Wayne - UX.APP"),
   so rejecting on a missing partner_id would drop them.
3. ``Submitted By`` = ``extractMyDigitalSignatureFromText_`` (the ``My Digital
   Signature:`` line) falling back to the ``My Digital Signature`` field. It is written
   to BOTH ``Digital Signature`` (col L) and ``Submitted By`` (col M).
4. ``appendPartnerCheckInRow_``: append one 14-column row A-N to **Partner Check-ins**
   on the Main Ledger. ``Notes`` is sliced to 2000 chars.

Row layout (Partner Check-ins, A-N)
===================================
A Submitted At | B Partner ID | C Contributor Name | D Check-in Date | E Method |
F Stock Status | G Restock Needed | H Restock Quantity | I Next Check-in Date |
J Notes | K Update ID | L Digital Signature | M Submitted By | N Restock SKU

Dedupe gate -- col K (Update ID) of the DESTINATION tab
======================================================
The cron builds ``seenUpdateIds`` from **Partner Check-ins col K (zero-based 10)** and
never reads Telegram Chat Logs col J, so this port uses the ``store_add`` /
``contributor_add`` claim-row pattern rather than ``intake_status``: :func:`claim`
appends the Partner Check-ins row carrying the update id BEFORE the intake row exists,
so the still-on Apps Script cron skips the event; :func:`handle` completes that same
row in ONE batch_update; :func:`release` blanks it only while it is still a bare
claim, handing the event back to Apps Script unchanged.

Deliberate differences from Apps Script
=======================================
* No scan window (``PARTNER_CHECK_IN_SCAN_BATCH``): Edgar hands us the one event, so
  there is no window for it to fall off the end of.
* A missing ``Partner Check-ins`` tab is never silently created, even though
  ``ensurePartnerCheckInsSheet_`` would create it (with bolded headers). The header
  list is published here as :data:`PARTNER_CHECK_INS_HEADERS` for the operator.
* Every write is behind ``ctx.dry_run`` -- a dry run computes the exact row and
  claims nothing.
* Apps Script's per-row try/catch (``errors++`` / ``Logger.log``) has no meaning here:
  a raise out of :func:`handle` is the error report.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger(__name__)

FLOW = "partner_check_in"
TAG = "[PARTNER CHECK-IN EVENT]"
GAS_ACTION = "processPartnerCheckInsFromTelegramChatLogs"

MAIN_LEDGER_SPREADSHEET_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
PARTNER_CHECK_INS_SHEET = "Partner Check-ins"

#: The header row ``ensurePartnerCheckInsSheet_`` writes. Documented, never created.
PARTNER_CHECK_INS_HEADERS = [
    "Submitted At",
    "Partner ID",
    "Contributor Name",
    "Check-in Date",
    "Method",
    "Stock Status",
    "Restock Needed",
    "Restock Quantity",
    "Next Check-in Date",
    "Notes",
    "Update ID",
    "Digital Signature",
    "Submitted By",
    "Restock SKU",
]
PARTNER_CHECK_INS_WIDTH = len(PARTNER_CHECK_INS_HEADERS)  # 14 -> cols A-N

# Zero-based column indexes, mirroring appendPartnerCheckInRow_'s ordering exactly.
C_SUBMITTED_AT = 0
C_PARTNER_ID = 1
C_CONTRIBUTOR_NAME = 2
C_CHECK_IN_DATE = 3
C_METHOD = 4
C_STOCK_STATUS = 5
C_RESTOCK_NEEDED = 6
C_RESTOCK_QUANTITY = 7
C_NEXT_CHECK_IN_DATE = 8
C_NOTES = 9
C_UPDATE_ID = 10  # col K -- the GAS dedupe column
C_DIGITAL_SIGNATURE = 11
C_SUBMITTED_BY = 12
C_RESTOCK_SKU = 13

NOTES_MAX_CHARS = 2000  # .slice(0, 2000)

# TODO(envoy): the open-claim sentinel. Apps Script has no claim concept -- its only
# dedupe is "Update ID already in col K" -- so the marker has to sit in the one
# column a real result row always fills with a timestamp (col A, Submitted At),
# transposing the store_add / contributor_add ``status=CLAIMED`` pattern. Confirm the
# sentinel spelling against the sibling flows before this ships.
CLAIMED = "EDGAR CLAIMED"

RECORDED = "recorded"
SKIPPED = "skipped"
ERROR = "error"


# --------------------------------------------------------------------------- helpers


def _s(value: object) -> str:
    return "" if value is None else str(value)


def _cell(row: object, index: int) -> str:
    if row is None or index < 0:
        return ""
    try:
        return _s(row[index])
    except (IndexError, KeyError, TypeError):
        return ""


_FORMULA_PREFIXES = ("=", "+", "-", "@")


def _text(value: object) -> str:
    """Sheets-safe cell text: trimmed, and a leading formula char neutralised."""
    text = _s(value).strip()
    if text[:1] in _FORMULA_PREFIXES:
        return "'" + text
    return text


def _now() -> str:
    """``new Date().toISOString()``."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _q(sheet_name: str) -> str:
    return "'" + str(sheet_name).replace("'", "''") + "'"


def _col_letter(index: int) -> str:
    letters = ""
    n = int(index)
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def _rng(row: int | None = None) -> str:
    last = _col_letter(PARTNER_CHECK_INS_WIDTH)
    if row is None:
        return f"{_q(PARTNER_CHECK_INS_SHEET)}!A:{last}"
    return f"{_q(PARTNER_CHECK_INS_SHEET)}!A{row}:{last}{row}"


# --------------------------------------------------------------------------- parsing


@dataclass(frozen=True)
class Parsed:
    fields: dict = field(default_factory=dict)
    error: str = ""


_LABEL_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_\s/\-]*):\s*(.*)$")
_KEY_RE = re.compile(r"[\s\-]+")
_SIGNATURE_RE = re.compile(r"My Digital Signature:\s*([^\n\r]+)")


def parse(text: str) -> Parsed:
    """``parsePartnerCheckInText_``: the ``--------`` body into snake_case keys."""
    raw = str(text or "")
    if not raw:
        return Parsed()
    if TAG not in raw:
        return Parsed(error="Missing event tag.")
    body = raw.split("--------", 1)[0] or raw
    fields: dict = {}
    for line in re.split(r"\r?\n", body):
        line = (line or "").strip()
        if not line:
            continue
        if line.startswith(TAG):
            continue
        if line[0] == "-":
            line = line[1:].strip()
        match = _LABEL_RE.match(line)
        if not match:
            continue
        # Fold whitespace AND hyphens to underscores -> "Check-in Date" is check_in_date.
        key = _KEY_RE.sub("_", match.group(1).strip().lower())
        fields[key] = match.group(2).strip()
    return Parsed(fields=fields)


def signature(text: str) -> str:
    """``extractMyDigitalSignatureFromText_``."""
    match = _SIGNATURE_RE.search(str(text or ""))
    return match.group(1).strip() if match else ""


# --------------------------------------------------------------------------- the row


def check_in_row(
    *,
    partner_id: str = "",
    contributor_name: str = "",
    check_in_date: str = "",
    method: str = "",
    stock_status: str = "",
    restock_needed: str = "",
    restock_quantity: str = "",
    next_check_in_date: str = "",
    notes: str = "",
    update_id: str = "",
    digital_signature: str = "",
    submitted_by: str = "",
    restock_sku: str = "",
    submitted_at: str = "",
) -> list:
    """``appendPartnerCheckInRow_``: one 14-column row A-N."""
    return [
        submitted_at or _now(),
        _text(partner_id),
        _text(contributor_name),
        _text(check_in_date),
        _text(method),
        _text(stock_status),
        _text(restock_needed),
        _text(restock_quantity),
        _text(next_check_in_date),
        _text(_s(notes)[:NOTES_MAX_CHARS]),
        _text(update_id),
        _text(digital_signature),
        _text(submitted_by),
        _text(restock_sku),
    ]


# --------------------------------------------------------------------------- sheet access


def _rows() -> list:
    """Data rows of ``Partner Check-ins`` (header on row 1, so the range starts at A2)."""
    return (
        sheets.get_values(
            MAIN_LEDGER_SPREADSHEET_ID,
            f"{_q(PARTNER_CHECK_INS_SHEET)}!A2:{_col_letter(PARTNER_CHECK_INS_WIDTH)}",
        )
        or []
    )


def _is_open_claim(row: object) -> bool:
    return _cell(row, C_SUBMITTED_AT).strip() == CLAIMED


def _claimed_row(update_id: str) -> int | None:
    """Sheet row of OUR open claim for ``update_id`` (the last one, if two)."""
    rows = _rows()
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        if _cell(row, C_UPDATE_ID).strip() == update_id and _is_open_claim(row):
            return i + 2
    return None


def _claim_update_id(meta: IntakeMeta) -> str:
    """The GAS dedupe key for this intake: the event BODY's ``Update ID`` field.

    TODO(envoy): ``claim`` is only handed the IntakeMeta. If IntakeMeta carries the
    event text we key on the body's ``Update ID`` (the value Apps Script compares
    against col K); otherwise we fall back to Edgar's meta update id. Confirm which
    attribute (if any) exposes the text.
    """
    text = _s(getattr(meta, "text", ""))
    if text:
        body_id = _s(parse(text).fields.get("update_id")).strip()
        if body_id:
            return body_id
    return _s(getattr(meta, "update_id", "")).strip()


# --------------------------------------------------------------------------- claim row


def claim(meta: IntakeMeta) -> None:
    """Append the Partner Check-ins row Apps Script dedupes on, before the intake row."""
    update_id = _claim_update_id(meta)
    if not update_id:
        raise NotApplicable("no update id to claim")
    if any(_cell(row, C_UPDATE_ID).strip() == update_id for row in _rows()):
        raise NotApplicable(f"update id {update_id} is already on {PARTNER_CHECK_INS_SHEET}")
    sheets.append_row_raw(
        MAIN_LEDGER_SPREADSHEET_ID,
        _rng(),
        check_in_row(update_id=update_id, submitted_at=CLAIMED),
    )


def _blank_claim(update_id: str) -> None:
    """Blank OUR still-open claim; never touches a completed result row."""
    row = _claimed_row(update_id)
    if row is None:
        logger.info("partner_check_in: no open claim to release for %s", update_id)
        return
    sheets.batch_update(
        MAIN_LEDGER_SPREADSHEET_ID,
        [{"range": _rng(row), "values": [[""] * PARTNER_CHECK_INS_WIDTH]}],
    )


def release(meta: IntakeMeta) -> None:
    """Blank OUR still-open claim so Apps Script processes the event; never a result."""
    update_id = _claim_update_id(meta)
    if not update_id:
        logger.info("partner_check_in: no update id to release")
        return
    _blank_claim(update_id)


def open_claims() -> list:
    """Update ids still carrying the claim marker."""
    return [
        _cell(row, C_UPDATE_ID).strip()
        for row in _rows()
        if _is_open_claim(row) and _cell(row, C_UPDATE_ID).strip()
    ]


# --------------------------------------------------------------------------- plan


@dataclass
class Plan:
    outcome: str = ""
    update_id: str = ""
    partner_id: str = ""
    contributor_name: str = ""
    row: list | None = None
    error_message: str = ""

    def as_dict(self) -> dict:
        return {
            "outcome": self.outcome,
            "update_id": self.update_id,
            "partner_id": self.partner_id,
            "contributor_name": self.contributor_name,
            "row": list(self.row) if self.row else [],
            "error_message": self.error_message,
        }


# --------------------------------------------------------------------------- handle


def _meta_update_id(ctx: NativeContext) -> str:
    return _s(ctx.intake.update_id).strip() if ctx.intake is not None else ""


def _write(row: list, update_id: str) -> None:
    """Complete OUR claim row in ONE write; append if the claim row has vanished."""
    audit_row = _claimed_row(update_id)
    if audit_row is None:
        logger.warning(
            "partner_check_in: no open claim row for %s -- appending the result row instead",
            update_id,
        )
        sheets.append_row_raw(MAIN_LEDGER_SPREADSHEET_ID, _rng(), row)
        return
    sheets.batch_update(
        MAIN_LEDGER_SPREADSHEET_ID,
        [{"range": _rng(audit_row), "values": [row]}],
    )


def handle(ctx: NativeContext) -> Plan:
    """Record one claimed partner check-in exactly as Apps Script would, or skip it."""
    write = not ctx.dry_run
    parsed = parse(ctx.text)
    fields = parsed.fields

    if parsed.error:
        # Apps Script never picks up a row without the tag, so this can only happen
        # when the flow is handed a body that does not carry it.
        return Plan(outcome=ERROR, error_message=parsed.error)

    update_id = _s(fields.get("update_id")).strip() or _meta_update_id(ctx)
    partner_id = _s(fields.get("partner_id")).strip()
    contributor_name = _s(fields.get("contributor_name")).strip()

    def skip(reason: str) -> Plan:
        # Apps Script writes NO row for a skipped event (skipped++, continue). Hand any
        # claim back so the still-on cron reaches the same verdict from the same data.
        if write and update_id and _claimed_row(update_id) is not None:
            _blank_claim(update_id)
        logger.info(
            "partner_check_in: skipped %s (%s)", update_id or "<no update id>", reason
        )
        return Plan(
            outcome=SKIPPED,
            update_id=update_id,
            partner_id=partner_id,
            contributor_name=contributor_name,
        )

    if not update_id:
        return skip("no Update ID")
    if not partner_id and not contributor_name:
        return skip("missing both partner_id and contributor_name")

    # Submitted By is the signature line, falling back to the signature field, and it
    # is written to BOTH Digital Signature (col L) and Submitted By (col M).
    submitted_by = signature(ctx.text) or _s(fields.get("my_digital_signature")).strip()

    row = check_in_row(
        partner_id=partner_id,
        contributor_name=contributor_name,
        check_in_date=_s(fields.get("check_in_date")),
        method=_s(fields.get("method")),
        stock_status=_s(fields.get("stock_status")),
        restock_needed=_s(fields.get("restock_needed")),
        restock_quantity=_s(fields.get("restock_quantity")),
        next_check_in_date=_s(fields.get("next_check_in_date")),
        notes=_s(fields.get("notes")),
        update_id=update_id,
        digital_signature=submitted_by,
        submitted_by=submitted_by,
        restock_sku=_s(fields.get("restock_sku")),
    )
    if write:
        _write(row, update_id)
    return Plan(
        outcome=RECORDED,
        update_id=update_id,
        partner_id=partner_id,
        contributor_name=contributor_name,
        row=row,
    )


def dedupe_key(text: str) -> str:
    """A stable non-PII id for the shadow log: the body's ``Update ID``.

    Unlike store_add (which keys on the body's ``Request Transaction ID``), the
    Partner Check-ins dedupe column IS the payload's own ``Update ID`` field.
    """
    update_id = _s(parse(text).fields.get("update_id")).strip()
    if update_id:
        return update_id
    match = re.search(r"Request Transaction ID:\s*(\S+)", text or "")
    return match.group(1) if match else ""


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=MAIN_LEDGER_SPREADSHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
