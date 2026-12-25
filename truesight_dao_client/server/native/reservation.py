"""KAN-320: [RESERVATION EVENT] ported natively into Edgar.

Port of `Reservation Telegram Logs.js` (processReservationTelegramLogs) for ONE event:
a reservation books the CASH leg only and flips the QR to RESERVED. Per event it:

* parses the `- Label: value` fields (sale price as a NUMBER);
* books the cash leg (rsvBookCashLeg_ semantics): A date | B message | C custodian
  (Payment Collected By) | D amount | E currency | F category, D numeric never text;
* sets the QR to RESERVED with NO sold date (a reservation is not a sale);
* writes the buyer email onto the QR Owner Email column when one was given;
* writes the 18-column A..R QR Code Sales row, J = status, R = the exact remarks.

Spec Ruled #1/#2: a reservation never writes an inventory or a liability leg -- both are
deferred to settlement, and the remark says so.

Coexistence with the cron (it dedupes on QR Code Sales col B = Telegram message id):
claim() appends a stub row carrying the update id (A), the message id (B) and CLAIMED_BY
in the status column J. The cron skips the message (col B) and the booking stages skip
the row (they only take a blank J). handle() completes that same row in place; release()
blanks A/B and sets J to RELEASED_BY so the cron appends its own row instead.

Write order -- money first, then the record that stops a second booking
-----------------------------------------------------------------------
The runner releases a claim on ANY handler exception, and ``release`` only hands back a
stub whose J is still ``CLAIMED_BY``. So the moment the cash leg lands, the QR Code Sales
row is filled (J = RESERVED); only then is the QR sheet touched. A failure after the cash
leg can therefore never re-expose the event to Apps Script and book the money twice. (The
GAS order is cash leg -> QR status -> owner email -> sales row.)

Deliberate differences from Apps Script
---------------------------------------
* rsvResolveRedirect_ references ``RSV_SHIPMENT_LISTING_SHEET_NAME``, which is defined
  nowhere, so in GAS the listing lookup always throws and falls through to the HTTP
  redirect walk. Here it is :func:`sales_managed_ledger.resolve_redirect`, the native port
  of the same ``resolveRedirect`` (listing L -> AB, then HTTP + JS redirects).
* Ledger I/O uses ``managed_ledger_key()``, like every native ledger writer.
* No authority check -- the GAS has none either. Flagged on KAN-320, not changed here.
* notifyTreasuryCachePublisher_('process_reservation') is left to the publisher's own
  30-minute safety cron (same call as sales_capture).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, managed_ledger_key, register
from .sales_managed_ledger import resolve_redirect

logger = logging.getLogger("dao_protocol.native.reservation")

FLOW = "reservation"
TAG = "[RESERVATION EVENT]"
GAS_ACTION = "processReservationTelegramLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
CHAT_LOGS_TAB = "Telegram Chat Logs"
SALES_TAB = "QR Code Sales"
QR_TAB = "Agroverse QR codes"
AGL_TX_TAB = "Transactions"
MAIN_LEDGER_TAB = "offchain transactions"

# Telegram Chat Logs source columns
CL_MESSAGE_ID = 3  # D
CL_MESSAGE = 6  # G
CL_DATE = 11  # L

# QR Code Sales destination columns
QS_MESSAGE_ID = 1  # B (dedupe)
QS_MESSAGE = 2  # C
QS_QR = 4  # E
QS_DATE = 7  # H
QS_STATUS = 9  # J
QS_OWNER_EMAIL = 11  # L
QS_REMARKS = 17  # R
SALES_WIDTH = 18  # A..R (RSV_DEST_APPEND_COLS)

# Agroverse QR codes columns
QR_CODE = 0  # A
QR_LEDGER = 2  # C
QR_STATUS = 3  # D
QR_OWNER_EMAIL = 11  # L


STATUS_RESERVED = "RESERVED"
STATUS_IGNORED = "IGNORED"
CURRENCY_USD = "USD"
CATEGORY_ASSETS = "Assets"

CLAIMED_BY = "Edgar native (KAN-320) - claimed"
RELEASED_BY = "Edgar native (KAN-320) - released to Apps Script"

REMARK_MISSING = "IGNORED: [RESERVATION EVENT] missing QR Code or Sale Price after parse."
REMARK_QR_NOT_FOUND = "IGNORED: QR {qr} not found in Agroverse QR codes (mint first)."

_LABEL_LEAK_RE = re.compile(r"^[A-Z][A-Za-z0-9 /&()_-]{0,60}:")
_NONE_RE = re.compile(r"^(\(none\)|none)$", re.I)
_PRICE_RE = re.compile(r"\d+\.?\d*|\.\d+")


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _text(value: object) -> object:
    """A string Sheets would read as a formula is written as text."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def _cell(row: list, idx: int) -> str:
    return str(row[idx]).strip() if 0 <= idx < len(row) and row[idx] is not None else ""


def _looks_like_label_leak(raw: str) -> bool:
    """``looksLikeLabelLeak_`` (Parse Telegram ChatLogs.js:604), verbatim."""
    v = str(raw if raw is not None else "").strip()
    if not v:
        return False
    if v[0] == "-":
        return True
    if "@" in v:
        return False
    return bool(_LABEL_LEAK_RE.match(v)) and v.index(":") != len(v) - 1


def _optional(raw: str) -> str:
    """``normalizeSalesEventOptionalField``: blank, ``none`` and ``(none)`` -> ''."""
    t = str(raw or "").strip()
    return "" if not t or _NONE_RE.match(t) else t


def _field(message: str, label: str) -> str:
    """Extract a `- Label: value` line from a payload; '' when absent.

    The separator before the capture group is NON-NEWLINE whitespace only, so an EMPTY
    field cannot swallow the next line into the value (rsvParseField_).
    """
    pattern = r"-\s*" + re.escape(label) + r"\s*:[^\S\n]*([^\n]*)"
    match = re.search(pattern, message or "", re.I)
    raw = match.group(1).strip() if match else ""
    return "" if _looks_like_label_leak(raw) else raw


def _price(value: str):
    """``parseFloat(String(raw).replace(/[^0-9.]/g, ''))``; '' when NaN.

    parseFloat reads the longest numeric PREFIX, so ``1.2.3`` is 1.2 and ``.5`` is 0.5.
    """
    match = _PRICE_RE.match(re.sub(r"[^0-9.]", "", value or ""))
    if not match:
        return ""
    number = float(match.group(0))
    return int(number) if number.is_integer() else number


@dataclass
class Reservation:
    """The parsed [RESERVATION EVENT] payload."""

    buyer: str = ""
    buyer_email: str = ""
    qr_code: str = ""
    payment_collected_by: str = ""
    currency: str = CURRENCY_USD
    sale_price: object = ""
    note: str = ""
    attached_filename: str = ""
    submission_source: str = ""


def parse_event(message: str) -> Reservation | None:
    """Parse a [RESERVATION EVENT] payload; None when the tag is absent."""
    msg = str(message or "")
    if not re.search(r"\[RESERVATION EVENT\]", msg, re.I):
        return None
    return Reservation(
        buyer=_field(msg, "Buyer"),
        buyer_email=_optional(_field(msg, "Buyer Email")),
        qr_code=_field(msg, "QR Code"),
        payment_collected_by=_field(msg, "Payment Collected By"),
        currency=(_field(msg, "Currency") or CURRENCY_USD).upper(),
        sale_price=_price(_field(msg, "Sale Price")),
        note=_optional(_field(msg, "Note")),
        attached_filename=_optional(_field(msg, "Attached Filename")),
        submission_source=_optional(_field(msg, "Submission Source")),
    )


# --- sheet reads ---------------------------------------------------------------------


def _rows(spreadsheet_id: str, a1: str) -> list:
    return sheets.get_values(spreadsheet_id, a1) or []


def _sales_rows() -> list:
    return _rows(OPS_SHEET_ID, f"{_q(SALES_TAB)}!A:R")


def _qr_rows() -> list:
    return _rows(MAIN_LEDGER_ID, f"{_q(QR_TAB)}!A:AI")


def _qr_row_index(qr_rows: list, code: str) -> int | None:
    for i, row in enumerate(qr_rows):
        if i and _cell(row, QR_CODE) == code:
            return i
    return None


def _chat_log_row(message_id: str) -> list:
    rows = _rows(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A:L")
    for row in reversed(rows):
        if _cell(row, CL_MESSAGE_ID) == str(message_id).strip():
            return row
    return []


def _stub_row(update_id: str, message_id: str) -> int | None:
    """1-based QR Code Sales row of our claim stub (A = update id, B = message id)."""
    rows = _sales_rows()
    for i in range(len(rows) - 1, 0, -1):
        if _cell(rows[i], 0) == update_id and _cell(rows[i], QS_MESSAGE_ID) == message_id:
            return i + 1
    return None


_SHEETS_URL_RE = re.compile(r"docs\.google\.com/spreadsheets")


def qr_ledger_url(qr_row: list) -> str:
    """``rsvResolveQrLedgerUrl_``: a docs URL in col C, else col L, else resolve C || L."""
    c = _cell(qr_row, QR_LEDGER)
    l_value = _cell(qr_row, QR_OWNER_EMAIL)
    if _SHEETS_URL_RE.search(c):
        return c
    if _SHEETS_URL_RE.search(l_value):
        return l_value
    want = c or l_value
    return resolve_redirect(want) if want else ""


def ledger_tab(spreadsheet_id: str) -> str:
    """``getSheetByName('Transactions') || getSheetByName('offchain transactions')``."""
    for tab in (AGL_TX_TAB, MAIN_LEDGER_TAB):
        try:
            sheets.sheet_id(spreadsheet_id, tab, key_path=managed_ledger_key())
        except KeyError:
            continue
        return tab
    return ""


def _ledger_spreadsheet_id(url: str) -> str:
    match = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", url or "")
    return match.group(1) if match else ""


# --- the plan --------------------------------------------------------------------------


@dataclass
class Plan:
    """Everything one [RESERVATION EVENT] would write. Built read-only (shadow safe)."""

    outcome: str = ""  # "" | IGNORED | RESERVED
    remark: str = ""
    reservation: Reservation = field(default_factory=Reservation)
    message: str = ""
    sales_date: str = ""
    ledger: dict = field(default_factory=dict)
    cash_leg_row: object = ""
    qr_cells: dict = field(default_factory=dict)
    sales_row: list = field(default_factory=list)


def _num_str(value) -> str:
    """JS string concatenation of the price: _price already made whole numbers ints."""
    return str(value)


def _remarks(plan: Plan) -> str:
    """The exact remarks string processReservationTelegramLogs writes to col R."""
    if plan.outcome != STATUS_RESERVED:
        return plan.remark
    ev = plan.reservation
    row_no = plan.cash_leg_row
    text = "RESERVATION: cash leg " + (f"row {row_no}" if row_no else "NOT BOOKED")
    text += f"; {ev.currency} {_num_str(ev.sale_price)} collected by {ev.payment_collected_by}"
    if ev.note:
        text += f"; note: {ev.note}"
    text += "; inventory + liability legs deferred to settlement."
    return text


def _sales_row(meta: IntakeMeta, plan: Plan) -> list:
    """The 18-column A..R QR Code Sales row (rsvAppendQrSalesRow_)."""
    row = [""] * SALES_WIDTH
    row[0] = meta.update_id
    row[QS_MESSAGE_ID] = meta.message_id
    row[QS_MESSAGE] = plan.message
    row[QS_DATE] = plan.sales_date
    row[QS_STATUS] = plan.outcome
    # rsvAppendQrSalesRow_ gets the buyer email only on the RESERVED path ('' if ignored).
    row[QS_OWNER_EMAIL] = plan.reservation.buyer_email if plan.outcome == STATUS_RESERVED else ""
    row[QS_REMARKS] = _remarks(plan)
    return row


def _cash_leg_values(plan: Plan) -> list:
    """The 6-column ledger row rsvBookCashLeg_/rsvAppendLedgerRow_ writes.

    D is the sale price as a NUMBER, never a string -- the ledger sums this column.
    """
    ev = plan.reservation
    return [
        plan.sales_date or "",
        _text(plan.message),
        _text(ev.payment_collected_by),
        ev.sale_price,
        ev.currency or CURRENCY_USD,
        CATEGORY_ASSETS,
    ]


def _book_cash_leg(plan: Plan):
    """Append the cash leg; return the 1-based row written, or '' when not booked.

    A failing append RAISES: nothing was booked, so the runner may safely release.
    """
    target = plan.ledger
    if not target:
        return ""
    response = sheets.append_row_raw(
        target["spreadsheet_id"],
        f"{_q(target['tab'])}!A:F",
        _cash_leg_values(plan),
        key_path=managed_ledger_key(),
    )
    written = sheets.appended_rows(response)
    return written[0] if written else ""


def build_plan(meta: IntakeMeta) -> Plan:
    """Compute the plan for one intake row. READ-ONLY: appends nothing."""
    message = meta.text or ""
    chat_row = _chat_log_row(meta.message_id)
    plan = Plan(message=message, sales_date=_cell(chat_row, CL_DATE))
    event = parse_event(message)
    if event is None or not event.qr_code or event.sale_price == "":
        plan.outcome = STATUS_IGNORED
        plan.remark = REMARK_MISSING
    else:
        plan.reservation = event
        qr_rows = _qr_rows()
        idx = _qr_row_index(qr_rows, event.qr_code)
        if idx is None:
            plan.outcome = STATUS_IGNORED
            plan.remark = REMARK_QR_NOT_FOUND.format(qr=event.qr_code)
        else:
            plan.outcome = STATUS_RESERVED
            spreadsheet_id = _ledger_spreadsheet_id(qr_ledger_url(qr_rows[idx]))
            tab = ledger_tab(spreadsheet_id) if spreadsheet_id else ""
            if tab:
                plan.ledger = {"spreadsheet_id": spreadsheet_id, "tab": tab}
            else:
                logger.warning(
                    "reservation: no ledger for QR %s -- cash leg NOT BOOKED",
                    event.qr_code,
                )
            qr_row = idx + 1
            # D only: a reservation stamps NO sold date (AA stays untouched).
            plan.qr_cells = {f"{_col(QR_STATUS)}{qr_row}": STATUS_RESERVED}
            if event.buyer_email:
                plan.qr_cells[f"{_col(QR_OWNER_EMAIL)}{qr_row}"] = event.buyer_email
    plan.sales_row = _sales_row(meta, plan)
    return plan


def _col(index0: int) -> str:
    """0-based column index -> A1 letters."""
    n = index0 + 1
    letters = ""
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def handle(ctx: NativeContext) -> Plan:
    """Compute the plan; in `on` mode write it into the claimed stub row."""
    if ctx.intake is None:
        raise RuntimeError("reservation: no intake meta -- nothing to complete")
    meta = ctx.intake
    plan = build_plan(meta)
    if ctx.dry_run:
        return plan
    row = _stub_row(meta.update_id, meta.message_id)
    if row is None:
        raise RuntimeError(f"reservation: claim row for {meta.update_id} vanished")
    if plan.outcome == STATUS_RESERVED:
        plan.cash_leg_row = _book_cash_leg(plan)
        plan.sales_row = _sales_row(meta, plan)
    # Fill the stub NOW: once J is no longer CLAIMED_BY, release() refuses to hand the
    # event back, so a later failure cannot make Apps Script book the cash leg again.
    sheets.batch_update(
        OPS_SHEET_ID,
        [{"range": f"{_q(SALES_TAB)}!A{row}:R{row}", "values": [plan.sales_row]}],
    )
    if plan.qr_cells:
        sheets.batch_update(
            MAIN_LEDGER_ID,
            [{"range": f"{_q(QR_TAB)}!{a1}", "values": [[v]]} for a1, v in plan.qr_cells.items()],
        )
    logger.info("reservation: %s %s (row %s)", plan.outcome, plan.reservation.qr_code, row)
    return plan


# --- claim / release / open_claims (KAN-312) -------------------------------------------


def claim(meta: IntakeMeta) -> None:
    """Append the stub whose col B (message id) the cron dedupes on, J = CLAIMED_BY."""
    message_id = str(meta.message_id or "").strip()
    if not message_id:
        raise NotApplicable("reservation: no message id to claim")
    if any(_cell(r, QS_MESSAGE_ID) == message_id for r in _sales_rows()[1:]):
        raise NotApplicable(f"reservation: message {message_id} is already on {SALES_TAB}")
    row = [""] * SALES_WIDTH
    row[0] = meta.update_id
    row[QS_MESSAGE_ID] = meta.message_id
    row[QS_STATUS] = CLAIMED_BY
    sheets.append_row_raw(OPS_SHEET_ID, f"{_q(SALES_TAB)}!A:R", row)


def release(meta: IntakeMeta) -> None:
    """Hand the submission to the cron: blank A/B, J = RELEASED_BY. Only our own claim."""
    rows = _sales_rows()
    row = None
    for i in range(len(rows) - 1, 0, -1):
        if _cell(rows[i], 0) == meta.update_id:
            row = i + 1
            break
    if row is None:
        logger.warning("reservation: no claim row to release for %s", meta.update_id)
        return
    if _cell(rows[row - 1], QS_STATUS) != CLAIMED_BY:
        logger.error(
            "reservation: NOT releasing %s (row %s) -- already completed; re-exposing "
            "it could reserve the bag twice",
            meta.update_id,
            row,
        )
        return
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {"range": f"{_q(SALES_TAB)}!A{row}:B{row}", "values": [["", ""]]},
            {"range": f"{_q(SALES_TAB)}!J{row}", "values": [[RELEASED_BY]]},
        ],
    )


def open_claims() -> list[str]:
    """KAN-312: update ids whose stub is still exactly CLAIMED."""
    return [
        _cell(r, 0)
        for i, r in enumerate(_sales_rows())
        if i and _cell(r, QS_STATUS) == CLAIMED_BY and _cell(r, 0)
    ]


def dedupe_key(text: str) -> str:
    """Stable non-PII dedupe key: the QR code this payload reserves."""
    event = parse_event(text)
    return event.qr_code if event else ""


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=OPS_SHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
