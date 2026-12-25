"""[KAN-320 part 2] ``[RESERVATION SETTLEMENT EVENT]`` native in Edgar.

Port of ``processReservationSettlementTelegramLogs`` (``Reservation Settlement
Telegram Logs.js``, project ``1dsWecVw...``) for one submission. Part 1
(``reservation.py``) booked the cash leg and set the QR to RESERVED; settlement is
the goods-collected half. It books the two NON-revenue legs of the sale on the QR's
ledger, in ONE append so they land together:

    -1 <inventory type>          off the QR's current holder (col U)
    +1 Cacao Tree To Be Planted  to "SunMint Tree Planting Contract - <agl>", Liability

Both rows are A date | B message | C contributor | D amount (NUMBER) | E type |
F category | G TRUE, and their message is ``rsvSafeRemark_``-cleaned so no
sale/sold/purchase/payment token can make them count as revenue.

Then the QR Code Sales row is completed (J = SOLD, L = QR owner email || buyer email,
R = the exact remarks), the QR is set to SOLD with a sold date, and the DAO group
gets the ``rsvNotifySaleCompletion_`` notice.

Write order is the money guard (same as part 1): legs, then the QR Code Sales row.
Once J is no longer the claim marker, ``release()`` refuses to hand the event back,
so a failure after the legs land can never let Apps Script book them a second time.
A failed legs append raises before anything is booked.

Deliberate differences / flags
==============================
* The notice names the holder only. The Apps Script falls back to the BUYER EMAIL
  when the QR has no holder, which would post an email to the DAO group.
* Like the Apps Script, a QR whose ledger cannot be resolved is still set to SOLD
  and its remarks say ``NOT BOOKED`` (flagged for Gary, unchanged).
* Like the Apps Script, there is no authority check beyond a verified signature.
* The treasury-cache notify is left to the publisher's cron (as in part 1).
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

from ..sheets import base as sheets
from . import reservation as rsv
from .base import (
    FlowSpec,
    IntakeMeta,
    NativeContext,
    NotApplicable,
    managed_ledger_key,
    register,
)

logger = logging.getLogger("dao_protocol.native.reservation_settlement")

FLOW = "reservation_settlement"
TAG = "[RESERVATION SETTLEMENT EVENT]"
GAS_ACTION = "processReservationSettlementTelegramLogs"

STATUS_SOLD = "SOLD"
QR_INVENTORY_TYPE = 8  # I (getAgroverseInventoryType)
QR_HOLDER = 20  # U Manager Name (RSV_QR_MANAGER_COL)
QR_SOLD_DATE = 26  # AA (SOLD_DATE_COL)
SHEET_TZ = ZoneInfo("America/Los_Angeles")

TREE_CONTRACT = "SunMint Tree Planting Contract - "
TREE_TYPE = "Cacao Tree To Be Planted"
LIABILITY = "Liability"
DEFAULT_AGL = "agl4"
AGL_PREFIXES = ("https://agroverse.shop/", "https://truesight.me/sunmint/")

CLAIMED_BY = "Edgar native (KAN-320 settlement) - claimed"
RELEASED_BY = "Edgar native (KAN-320 settlement) - released to Apps Script"
REMARK_MISSING = "IGNORED: [RESERVATION SETTLEMENT EVENT] QR missing or not found."
REMARK_NOT_RESERVED = "IGNORED: QR {qr} is {status}, not RESERVED - nothing to settle."

TOKEN_ENV = "DAO_PROTOCOL_TELEGRAM_API_TOKEN"
DAO_GROUP_CHAT_ID = "-1002190388985"

_REVENUE_WORDS = re.compile(r"\b(sales?|sold|purchase|payment)\b", re.I)


def safe_remark(value: str) -> str:
    """``rsvSafeRemark_``: strip revenue keywords, collapse whitespace."""
    return re.sub(r"\s+", " ", _REVENUE_WORDS.sub("", str(value or ""))).strip()


def agl_contract_name(url: str) -> str:
    """``rsvExtractAglContractName_``."""
    u = str(url or "")
    for prefix in AGL_PREFIXES:
        if u.startswith(prefix):
            return u[len(prefix) :]
    return ""


@dataclass
class Settlement:
    qr_code: str = ""
    buyer_email: str = ""
    note: str = ""


def parse_event(message: str) -> Settlement | None:
    """``rsvParseSettlementEvent_``; None when the tag is absent."""
    msg = str(message or "")
    if not re.search(r"\[RESERVATION SETTLEMENT EVENT\]", msg, re.I):
        return None
    return Settlement(
        qr_code=rsv._field(msg, "QR Code"),
        buyer_email=rsv._optional(rsv._field(msg, "Buyer Email")),
        note=rsv._optional(rsv._field(msg, "Note")),
    )


@dataclass
class Plan:
    """Everything one settlement would write. Built read-only (shadow safe)."""

    outcome: str = ""  # IGNORED | SOLD
    remark: str = ""
    settlement: Settlement = field(default_factory=Settlement)
    message: str = ""
    sales_date: str = ""
    holder: str = ""
    inventory_type: str = ""
    agl: str = ""
    owner_email: str = ""
    ledger: dict = field(default_factory=dict)
    leg_rows: str = ""
    qr_cells: dict = field(default_factory=dict)
    sales_row: list = field(default_factory=list)


def _remarks(plan: Plan) -> str:
    if plan.outcome != STATUS_SOLD:
        return plan.remark
    text = (
        f"SETTLEMENT: goods legs rows {plan.leg_rows or 'NOT BOOKED'}"
        f" (-1 {plan.inventory_type} off {plan.holder}; +1 {TREE_TYPE} liability)"
    )
    if plan.settlement.note:
        text += f"; note: {safe_remark(plan.settlement.note)}"
    return text + "; QR -> SOLD, buyer notified."


def _sales_row(meta: IntakeMeta, plan: Plan) -> list:
    """``rsvAppendQrSalesRow_`` A..R."""
    row = [""] * rsv.SALES_WIDTH
    row[0] = meta.update_id
    row[rsv.QS_MESSAGE_ID] = meta.message_id
    row[rsv.QS_MESSAGE] = plan.message
    row[rsv.QS_DATE] = plan.sales_date
    row[rsv.QS_STATUS] = plan.outcome
    row[rsv.QS_OWNER_EMAIL] = plan.owner_email if plan.outcome == STATUS_SOLD else ""
    row[rsv.QS_REMARKS] = _remarks(plan)
    return row


def leg_values(plan: Plan) -> list:
    """``rsvBookGoodsLegs_`` rows; D is a NUMBER, G the boolean TRUE."""
    msg = rsv._text(safe_remark(plan.message))
    return [
        [
            plan.sales_date,
            msg,
            rsv._text(plan.holder),
            -1,
            rsv._text(plan.inventory_type),
            "",
            True,
        ],
        [plan.sales_date, msg, rsv._text(TREE_CONTRACT + plan.agl), 1, TREE_TYPE, LIABILITY, True],
    ]


def build_plan(meta: IntakeMeta, now: datetime | None = None) -> Plan:
    """Compute the plan for one intake row. READ-ONLY."""
    message = meta.text or ""
    plan = Plan(
        message=message, sales_date=rsv._cell(rsv._chat_log_row(meta.message_id), rsv.CL_DATE)
    )
    event = parse_event(message)
    qr_rows = rsv._qr_rows() if event and event.qr_code else []
    idx = rsv._qr_row_index(qr_rows, event.qr_code) if qr_rows else None
    if idx is None:
        plan.outcome, plan.remark = rsv.STATUS_IGNORED, REMARK_MISSING
        return plan
    plan.settlement = event
    qr_row = qr_rows[idx]
    status = rsv._cell(qr_row, rsv.QR_STATUS).upper()
    if status != rsv.STATUS_RESERVED:
        plan.outcome = rsv.STATUS_IGNORED
        plan.remark = REMARK_NOT_RESERVED.format(qr=event.qr_code, status=status or "blank")
        return plan
    plan.outcome = STATUS_SOLD
    plan.holder = rsv._cell(qr_row, QR_HOLDER)
    plan.inventory_type = rsv._cell(qr_row, QR_INVENTORY_TYPE)
    plan.agl = agl_contract_name(rsv._cell(qr_row, rsv.QR_LEDGER)) or DEFAULT_AGL
    plan.owner_email = rsv._cell(qr_row, rsv.QR_OWNER_EMAIL) or event.buyer_email
    spreadsheet_id = rsv._ledger_spreadsheet_id(rsv.qr_ledger_url(qr_row))
    tab = rsv.ledger_tab(spreadsheet_id) if spreadsheet_id else ""
    if tab:
        plan.ledger = {"spreadsheet_id": spreadsheet_id, "tab": tab}
    else:
        logger.warning(
            "reservation_settlement: no ledger for QR %s -- legs NOT BOOKED", event.qr_code
        )
    stamp = (now or datetime.now(timezone.utc)).astimezone(SHEET_TZ).strftime("%Y-%m-%d %H:%M:%S")
    r = idx + 1
    plan.qr_cells = {
        f"{rsv._col(rsv.QR_STATUS)}{r}": STATUS_SOLD,
        f"{rsv._col(QR_SOLD_DATE)}{r}": stamp,
    }
    return plan


def _book_legs(plan: Plan) -> str:
    """Append both legs in ONE call; '' when there is no ledger. Raises on failure."""
    if not plan.ledger:
        return ""
    response = sheets.append_rows(
        plan.ledger["spreadsheet_id"],
        f"{rsv._q(plan.ledger['tab'])}!A:G",
        leg_values(plan),
        key_path=managed_ledger_key(),
    )
    return ",".join(str(n) for n in sheets.appended_rows(response))


def _notify(plan: Plan) -> None:
    """``rsvNotifySaleCompletion_`` (holder only, never the buyer email). Never raises."""
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        logger.info("reservation_settlement: %s unset; notice skipped", TOKEN_ENV)
        return
    text = (
        f"{plan.settlement.qr_code}\n\n Transactions for QR code by {plan.holder} have been "
        "completed and recorded in the offchain transactions sheet. \n\n"
        "Review here: http://truesight.me/physical-assets/"
    )
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": DAO_GROUP_CHAT_ID, "text": text},
            timeout=30,
        )
    except Exception:
        logger.exception("reservation_settlement: notice failed")


def handle(ctx: NativeContext) -> Plan:
    """Compute the plan; in `on` mode write it into the claimed stub row."""
    if ctx.intake is None:
        raise RuntimeError("reservation_settlement: no intake meta -- nothing to complete")
    meta = ctx.intake
    plan = build_plan(meta)
    if ctx.dry_run:
        return plan
    row = _stub_row(meta)
    if row is None:
        raise RuntimeError(f"reservation_settlement: claim row for {meta.update_id} vanished")
    if plan.outcome == STATUS_SOLD:
        plan.leg_rows = _book_legs(plan)
    plan.sales_row = _sales_row(meta, plan)
    # Fill the stub NOW: once J is no longer CLAIMED_BY, release() will not hand the
    # event back, so a later failure cannot make Apps Script book the legs again.
    sheets.batch_update(
        rsv.OPS_SHEET_ID,
        [{"range": f"{rsv._q(rsv.SALES_TAB)}!A{row}:R{row}", "values": [plan.sales_row]}],
    )
    if plan.qr_cells:
        sheets.batch_update(
            rsv.MAIN_LEDGER_ID,
            [
                {"range": f"{rsv._q(rsv.QR_TAB)}!{a1}", "values": [[v]]}
                for a1, v in plan.qr_cells.items()
            ],
        )
        _notify(plan)
    logger.info(
        "reservation_settlement: %s %s (row %s)", plan.outcome, plan.settlement.qr_code, row
    )
    return plan


# --- claim / release / open_claims (KAN-312) -------------------------------------------


def _stub_row(meta: IntakeMeta) -> int | None:
    return rsv._stub_row(meta.update_id, meta.message_id)


def claim(meta: IntakeMeta) -> None:
    """Append the stub whose col B (message id) the cron dedupes on, J = CLAIMED_BY."""
    message_id = str(meta.message_id or "").strip()
    if not message_id:
        raise NotApplicable("reservation_settlement: no message id to claim")
    if any(rsv._cell(r, rsv.QS_MESSAGE_ID) == message_id for r in rsv._sales_rows()[1:]):
        raise NotApplicable(
            f"reservation_settlement: message {message_id} is already on {rsv.SALES_TAB}"
        )
    row = [""] * rsv.SALES_WIDTH
    row[0] = meta.update_id
    row[rsv.QS_MESSAGE_ID] = meta.message_id
    row[rsv.QS_STATUS] = CLAIMED_BY
    sheets.append_row_raw(rsv.OPS_SHEET_ID, f"{rsv._q(rsv.SALES_TAB)}!A:R", row)


def release(meta: IntakeMeta) -> None:
    """Hand the submission to the cron: blank A/B, J = RELEASED_BY. Only our own claim."""
    row = _stub_row(meta)
    if row is None:
        logger.warning("reservation_settlement: no claim row to release for %s", meta.update_id)
        return
    if rsv._cell(rsv._sales_rows()[row - 1], rsv.QS_STATUS) != CLAIMED_BY:
        logger.error(
            "reservation_settlement: NOT releasing %s (row %s) -- already completed; "
            "re-exposing it could book the goods legs twice",
            meta.update_id,
            row,
        )
        return
    sheets.batch_update(
        rsv.OPS_SHEET_ID,
        [
            {"range": f"{rsv._q(rsv.SALES_TAB)}!A{row}:B{row}", "values": [["", ""]]},
            {"range": f"{rsv._q(rsv.SALES_TAB)}!J{row}", "values": [[RELEASED_BY]]},
        ],
    )


def open_claims() -> list[str]:
    """KAN-312: update ids whose stub is still exactly CLAIMED."""
    return [
        rsv._cell(r, 0)
        for i, r in enumerate(rsv._sales_rows())
        if i and rsv._cell(r, rsv.QS_STATUS) == CLAIMED_BY and rsv._cell(r, 0)
    ]


def dedupe_key(text: str) -> str:
    """Stable non-PII dedupe key: the QR code being settled."""
    event = parse_event(text)
    return event.qr_code if event else ""


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=rsv.OPS_SHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
