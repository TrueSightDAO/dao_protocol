"""Book an AGL4 [SALES EVENT] onto the main DAO ledger, native in Edgar (KAN-290).

Port of ``processTokenizedTransactions`` in tokenomics
``google_app_scripts/1wmgYPwfRDxpiboa8OH-C6Ndovklf8HaJY305n7dhRzs7BmUBQg7fL_sZ/
sales_update_main_dao_offchain_ledger.js`` (the SALES_AGL4 webhook), for the one sale this
submission captured. For a ``QR Code Sales`` row whose col G names the agl4 ledger it
appends the script's three ``offchain transactions`` legs::

    [date, message, sold-by,            -1,    inventory type,            '', TRUE]
    [date, message, cash collector,     price, 'USD',                     '', TRUE]
    [date, message, 'SunMint Tree Planting Contract - agl4', 1, 'Cacao Tree To Be Planted', '', TRUE]

then writes the leg row numbers into col K (as TEXT) and sets col J = ``TOKENIZED``.

Coexistence. The script takes any row whose col J is blank. So this flow only books a sale
that :mod:`.sales_capture` captured natively AND handed over: when this flow is ``on`` and
the sale is agl4, capture writes col J = :data:`BOOKING_MARKER` instead of blank, so the
script never sees the row as bookable -- there is no window in which both could book it.
A row without the marker (captured by the script, or another ledger) is not this flow's:
:func:`handle` raises :class:`NotNativelyCaptured`, the flow counts as failed, and the
script's webhook fires exactly as before.

The three legs go out in ONE ``values.append`` (``append_rows``), anchored after the last
row, and the landed row numbers are read back from the append response, so the legs are
contiguous, never half-written, and col K is exact even if another writer appends at the
same moment. If the write fails, col J goes back to blank and the error propagates: the
flow fails, and the script's webhook books the sale instead.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field

import requests

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.sales_main_ledger")

FLOW = "sales_main_ledger"
TAG = "[SALES EVENT]"
GAS_ACTION = "processTokenizedTransactions"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
SALES_TAB = "QR Code Sales"
OFFCHAIN_TAB = "offchain transactions"

AGL4 = "https://agroverse.shop/agl4"
TREE_CONTRACT = "SunMint Tree Planting Contract - agl4"
TREE_CURRENCY = "Cacao Tree To Be Planted"

# QR Code Sales (0-based)
QS_UPDATE_ID = 0  # A
QS_MESSAGE_ID = 1  # B
QS_MESSAGE = 2  # C
QS_CONTRIBUTOR = 3  # D
QS_QR = 4  # E
QS_PRICE = 5  # F
QS_LEDGER = 6  # G
QS_DATE = 7  # H
QS_INVENTORY = 8  # I
QS_STATUS = 9  # J
QS_LINES = 10  # K
QS_SOLD_BY = 15  # P
QS_CASH = 16  # Q

BOOKING_MARKER = "EDGAR BOOKING (KAN-290)"
STATUS_TOKENIZED = "TOKENIZED"

TELEGRAM_TOKEN_ENV = "DAO_PROTOCOL_TELEGRAM_API_TOKEN"
TELEGRAM_CHAT_ID = "-1002190388985"  # the script's fixed completion chat


class NotNativelyCaptured(NotApplicable):
    """This submission's sale was not handed to this flow: the Apps Script books it."""


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> str:
    return str(row[idx]).strip() if 0 <= idx < len(row) and row[idx] is not None else ""


def _raw(row: list, idx: int):
    return row[idx] if 0 <= idx < len(row) else ""


def normalize_agroverse_url(raw: object) -> str:
    """``normalizeAgroverseUrl_``: a deep link names the same ledger as its short form."""
    s = ("" if raw is None else str(raw)).strip().lower()
    if not s or s == "na":
        return ""
    m = re.search(r"agroverse\.shop/(?:shipments/)?([a-z]+\d+)", s)
    return f"https://agroverse.shop/{m.group(1)}" if m else s


def is_agl4(raw: object) -> bool:
    return normalize_agroverse_url(raw) == AGL4


def _who(row: list, idx: int) -> str:
    """``cashProceedsContributorForLedger_`` / ``soldByContributorForLedger_``: P or Q, else D."""
    return _cell(row, idx) or str(_raw(row, QS_CONTRIBUTOR) or "")


def legs_for(row: list) -> list[list]:
    """The script's ``rowsToInsert`` for one QR Code Sales row."""
    date = _raw(row, QS_DATE) or ""
    message = _raw(row, QS_MESSAGE) or ""
    price = _raw(row, QS_PRICE) or 0
    inventory = _raw(row, QS_INVENTORY) or ""
    return [
        [date, message, _who(row, QS_SOLD_BY), -1, inventory, "", True],
        [date, message, _who(row, QS_CASH), price, "USD", "", True],
        [date, message, TREE_CONTRACT, 1, TREE_CURRENCY, "", True],
    ]


@dataclass
class Plan:
    outcome: str = ""  # DRY_RUN | TOKENIZED
    sales_row: int | None = None
    qr_code: str = ""
    legs: list = field(default_factory=list)
    lines: str = ""


def _sales_rows() -> list:
    return sheets.get_values(OPS_SHEET_ID, f"{_q(SALES_TAB)}!A:Q") or []


def _row_for(update_id: str, message_id: str) -> tuple[int, list] | tuple[None, None]:
    rows = _sales_rows()
    for i in range(len(rows) - 1, 0, -1):
        r = rows[i]
        if _cell(r, QS_UPDATE_ID) == update_id and _cell(r, QS_MESSAGE_ID) == message_id:
            return i + 1, r
    return None, None


def _set(row: int, col: str, value) -> None:
    sheets.batch_update(
        OPS_SHEET_ID, [{"range": f"{_q(SALES_TAB)}!{col}{row}", "values": [[value]]}]
    )


def _notify(qr_code: str, contributor: str) -> None:
    """``sendTransactionCompletionNotification``. Skipped when no token is configured."""
    token = os.environ.get(TELEGRAM_TOKEN_ENV, "").strip()
    if not token or not qr_code:
        return
    text = (
        f"{qr_code}\n\n Transactions for QR code by {contributor} have been completed and "
        "recorded in the offchain transactions sheet. \n\nReview here: http://truesight.me/physical-assets/"
    )
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text},
            timeout=30,
        )
    except Exception:
        logger.exception("sales_main_ledger: Telegram notification failed")


def handle(ctx: NativeContext) -> Plan:
    """Book the sale this submission captured, if capture handed it to this flow."""
    if ctx.intake is None:
        raise NotNativelyCaptured("sales_main_ledger: no intake meta")
    number, row = _row_for(ctx.intake.update_id, ctx.intake.message_id)
    if row is None:
        raise NotNativelyCaptured("sales_main_ledger: no QR Code Sales row for this submission")
    plan = Plan(sales_row=number, qr_code=_cell(row, QS_QR), legs=legs_for(row))
    if ctx.dry_run:
        plan.outcome = "DRY_RUN"
        return plan
    if _cell(row, QS_STATUS) != BOOKING_MARKER or not is_agl4(_raw(row, QS_LEDGER)):
        raise NotNativelyCaptured(
            f"sales_main_ledger: row {number} was not handed over (J={_cell(row, QS_STATUS)!r})"
        )
    try:
        response = sheets.append_rows(MAIN_LEDGER_ID, f"{_q(OFFCHAIN_TAB)}!A:G", plan.legs)
        landed = sheets.appended_rows(response)
        if len(landed) != len(plan.legs):
            raise RuntimeError(f"append reported rows {landed!r} for {len(plan.legs)} legs")
    except Exception:
        # Nothing (or nothing provable) was booked: hand the row to the script's webhook.
        _set(number, "J", "")
        raise
    plan.lines = ",".join(str(n) for n in landed)
    sheets.update_cell_raw(OPS_SHEET_ID, f"{_q(SALES_TAB)}!K{number}", plan.lines)
    _set(number, "J", STATUS_TOKENIZED)
    plan.outcome = STATUS_TOKENIZED
    _notify(plan.qr_code, _who(row, QS_CASH))
    logger.info("sales_main_ledger: row %s TOKENIZED at %s", number, plan.lines)
    return plan


def open_claims() -> list[str]:
    """KAN-312: update ids of rows still carrying the hand-over marker (never booked)."""
    return [
        _cell(r, QS_UPDATE_ID)
        for i, r in enumerate(_sales_rows())
        if i and _cell(r, QS_STATUS) == BOOKING_MARKER and _cell(r, QS_UPDATE_ID)
    ]


def release(meta: IntakeMeta) -> None:
    """KAN-312: blank col J of an unbooked hand-over so the Apps Script tokenizer books it."""
    rows = _sales_rows()
    for i in range(len(rows) - 1, 0, -1):
        if _cell(rows[i], QS_UPDATE_ID) == meta.update_id:
            if _cell(rows[i], QS_STATUS) == BOOKING_MARKER:
                _set(i + 1, "J", "")
            return
    logger.warning("sales_main_ledger: no row to release for %s", meta.update_id)


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=MAIN_LEDGER_ID,
        handler=handle,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
