#!/usr/bin/env python3
"""[INVENTORY MOVEMENT] handled natively in Edgar (KAN-283).

Python port of both phases of ``processTelegramChatLogs`` in tokenomics
``google_app_scripts/1wONDeDw.../process_movement_telegram_logs.js``:

* phase 1 -- ``processTelegramChatLogsToInventoryMovement``: scan
  ``Telegram Chat Logs``, skip rows already recorded, parse the event and append one
  row per movement to the ``Inventory Movement`` tab (:func:`handle` / :func:`claim`);
* phase 2 -- ``processInventoryMovementToLedgers``: turn an ``Inventory Movement``
  row into the offchain transactions / offchain asset location legs and stamp it
  ``PROCESSED`` (:func:`settle_ledgers` / :func:`resolve_ledger`).

**Coexistence with the GAS cron.** While the window is open both sides can see the
same ``Inventory Movement`` tab and GAS takes a ``LockService`` lock that serialises
GAS against *itself* only, so nothing stops Edgar and the cron from booking the same
legs. Three rules keep that from happening:

1. **The completed row is written with a NON-``NEW`` status**
   (:data:`STATUS_PROCESSING`), and phase 2's filter is ``col N == 'NEW'``
   (``process_movement_telegram_logs.js`` L1343-1349), so the GAS sweep skips every
   row Edgar owns. Writing ``NEW`` would hand Edgar's row straight back to the cron;
2. **Edgar settles only the row it just wrote** (:func:`settle_ledgers` takes
   ``only_row``; a real settle without it raises). Edgar is NOT a second phase-2
   runner: rows the cron created stay the cron's until the cutover;
3. **The legs are APPENDED, never written positionally** (:func:`_append_leg`). A
   positional ``batch_update`` at ``A{first}`` is computed from a prior read, so any
   writer that appends in between is silently overwritten; the row numbers stamped in
   col O come from the ``updatedRange`` the append returns, so they are true by
   construction.

Arming the flow (``DAO_PROTOCOL_NATIVE_INVENTORY_MOVEMENT``) is a governor decision;
this module is written to be safe alongside the cron, not to replace it on its own.

The dedupe marker (the reason for the claim/release pair): phase 1 builds
``existingUpdateIds`` from **column A of ``Inventory Movement``** and skips a Telegram
Chat Logs row whose col A update id is already there. There is NO tracking tab for
this flow. So:

1. :func:`claim` appends a placeholder row to ``Inventory Movement`` carrying only
   col A = the update id, BEFORE Edgar appends the intake row, so the cron's
   ``existingUpdateIds.includes(update_id)`` is already true and it skips the event.
   The id is written as a NUMBER when numeric, because ``Array.includes`` is strict
   and Telegram Chat Logs col A is numeric -- a text cell would not match and the
   cron would process the event a second time;
2. :func:`handle` resolves the Telegram Chat Logs row from ``ctx.intake.message_id``
   and completes the claimed row (cols A-N, the exact ``newRow`` the script writes);
3. :func:`release` blanks that row again so the cron picks the event up.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

import requests

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, managed_ledger_key, register

logger = logging.getLogger("dao_protocol.native.inventory_movement")

FLOW = "inventory_movement"
EVENT_TAG = "[INVENTORY MOVEMENT]"
GAS_ACTION = "processTelegramChatLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
CHAT_LOGS_TAB = "Telegram Chat Logs"
INVENTORY_TAB = "Inventory Movement"

MOVEMENT_ROW_WIDTH = 14  # A..N -- the exact newRow the Apps Script appends
STATUS_NEW = "NEW"
#: Edgar writes the completed row with a status the GAS phase-2 filter skips.
#: processInventoryMovementToLedgers() sweeps every row whose col N is exactly
#: ``NEW`` (process_movement_telegram_logs.js L1343-1349) under a LockService lock
#: that serialises GAS against itself only -- not against Edgar. Writing NEW here
#: would open a window in which BOTH sides book the same legs.
STATUS_PROCESSING = "PROCESSING (Edgar native)"
STATUS_PROCESSED = "PROCESSED"
#: Statuses phase 2 considers unsettled.
PENDING_STATUSES = (STATUS_NEW, STATUS_PROCESSING)

# Telegram Chat Logs column indexes the script copies, 0-based.
CHAT_UPDATE_ID = 0  # A
CHAT_ROOM_ID = 1  # B
CHAT_ROOM_NAME = 2  # C
CHAT_MESSAGE_ID = 3  # D
CHAT_CONTRIBUTOR = 4  # E
CHAT_CONTRIBUTION = 6  # G
CHAT_STATUS_DATE = 11  # L
CHAT_IS_GOVERNOR = 18  # S  YES = global ledger authority (Edgar)
CHAT_IS_SENTINEL = 19  # T  TRUE = AI agent, governor-equivalent (Edgar)

_NUMBER = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)")


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


# --- parsing (port of processInventoryReport's field extraction) --------------


@dataclass
class InventoryReport:
    """What one [INVENTORY MOVEMENT] message says (JS: the returned object)."""

    manager_name: str = ""
    recipient_name: str = ""
    item: str = ""
    qr_code: str | None = None
    quantity: float = 0.0
    currency: str = ""
    original_currency: str = ""
    ledger_prefix: str | None = None
    attached_filename: str = ""
    destination: str = ""
    error: str = ""


def _find(lines: list[str], prefix: str) -> str | None:
    """JS ``lines.find(line => line.startsWith(prefix))``."""
    for line in lines:
        if line.startswith(prefix):
            return line
    return None


def _parse_float(raw: str) -> float:
    """JS ``parseFloat`` -- leading number, NaN when there is none."""
    match = _NUMBER.match(raw)
    return float(match.group(0)) if match else float("nan")


def parse(report_text: str | None, qr_currency: str | None = None) -> InventoryReport:
    """Port of ``processInventoryReport``'s parsing half.

    ``qr_currency`` stands in for the script's ``lookupQRCode(qrCode).currency``:
    the caller resolves the QR code's currency and passes it in, so this function
    stays pure. Same error strings, same order of checks, same ``parseFloat``.
    """
    if not report_text or not isinstance(report_text, str):
        return InventoryReport(error="Invalid or empty report text")
    lines = [line.strip() for line in report_text.split("\n")]
    if not lines[0].startswith(EVENT_TAG):
        return InventoryReport(error="Invalid report format: Missing [INVENTORY MOVEMENT] header")
    manager = _find(lines, "- Manager Name:")
    recipient = _find(lines, "- Recipient Name:")
    item = _find(lines, "- Inventory Item:")
    qr_code = _find(lines, "- QR Code:")
    quantity_line = _find(lines, "- Quantity:")
    if not manager or not recipient or not quantity_line:
        return InventoryReport(error="Invalid report format: Missing required fields")

    report = InventoryReport(
        manager_name=manager.replace("- Manager Name:", "").strip(),
        recipient_name=recipient.replace("- Recipient Name:", "").strip(),
        item=item.replace("- Inventory Item:", "").strip() if item else "",
        qr_code=qr_code.replace("- QR Code:", "").strip() if qr_code else None,
        quantity=_parse_float(quantity_line.replace("- Quantity:", "").strip()),
    )
    # GAS L1068-1071: the two attachment lines are read straight off the text.
    attached = _find(lines, "- Attached Filename:")
    destination = _find(lines, "- Destination Inventory File Location:")
    report.attached_filename = (
        attached.replace("- Attached Filename:", "").strip() if attached else ""
    )
    report.destination = (
        destination.replace("- Destination Inventory File Location:", "").strip()
        if destination
        else ""
    )
    # The QR code's own currency wins over the typed Inventory Item.
    report.currency = qr_currency or report.item
    prefix_match = _LEDGER_PREFIX_RE.match(report.currency)
    if prefix_match:
        report.ledger_prefix = prefix_match.group(1).strip()
    # JS L1103: const originalCurrency = currency.replace(/^\[[^\]]+\]\s*/, '')
    report.original_currency = _LEDGER_PREFIX_STRIP_RE.sub("", report.currency)
    if not report.currency:
        report.error = "Invalid report format: Missing inventory item or QR code"
        return report
    if report.quantity != report.quantity or report.quantity <= 0:
        report.error = "Invalid quantity: Must be a positive number"
    return report


# --- sheet helpers -------------------------------------------------------------


class InventoryMovementSkip(RuntimeError):
    """Native declines this event AFTER the claim was written.

    Raising (rather than returning a ``skipped:`` Plan) is load-bearing: the
    runner only calls ``spec.release`` from its ``except Exception`` branch, so a
    returned skip would leave the dedupe marker in ``Inventory Movement`` col A
    with nothing booked -- and the GAS cron skips any update id already in col A
    (process_movement_telegram_logs.js L1016/L1048). The event would be lost.
    """


@dataclass
class Plan:
    """What one submission writes. Returned in every mode (shadow evidence)."""

    update_id: str = ""
    chat_row: int | None = None
    movement_row: int | None = None
    cells: dict[str, object] = field(default_factory=dict)
    outcome: str = ""
    ledgers: list = field(default_factory=list)
    side_effects: list = field(default_factory=list)


def _update_id_cell(update_id: str) -> object:
    """Write a numeric update id as a number -- ``Array.includes`` is strict.

    Telegram Chat Logs col A is numeric, so a text cell in ``Inventory Movement``
    col A would not satisfy the cron's ``existingUpdateIds.includes(updateId)`` and
    the event would be processed twice.
    """
    return int(update_id) if update_id.isdigit() else update_id


def _movement_row_for(update_id: str) -> int | None:
    """1-based row in ``Inventory Movement`` whose col A is ``update_id``, or None."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(INVENTORY_TAB)}!A1:A") or []
    for offset in range(len(rows) - 1, -1, -1):
        if rows[offset] and str(rows[offset][0]).strip() == str(update_id).strip():
            return offset + 1
    return None


def _chat_row_for(message_id: str) -> tuple[int, list | None]:
    """(1-based row, values) of the Telegram Chat Logs row whose col D is ``message_id``."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A1:T") or []
    for offset in range(len(rows) - 1, -1, -1):
        row = rows[offset]
        if len(row) > CHAT_MESSAGE_ID and str(row[CHAT_MESSAGE_ID]).strip() == message_id:
            return offset + 1, list(row)
    return 0, None


def _chat_cell(row: list, index: int) -> object:
    return row[index] if index < len(row) and row[index] is not None else ""


NO_FILE_ATTACHED = "No file attached"


def _file_ids_for_chat_row(chat_row_number: int) -> list[str]:
    """Telegram file ids that belong to the message at ``chat_row_number``.

    Port of GAS L1056: the ids live in col O of the row *before* the
    ``[INVENTORY MOVEMENT]`` row, comma separated (one id per attached photo).
    Read narrowly -- one cell -- because the rest of the tab is fetched by
    :func:`_chat_row_for` already.
    """
    if chat_row_number <= 1:
        return []
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!O{chat_row_number - 1}") or []
    raw = rows[0][0] if rows and rows[0] else ""
    return [part.strip() for part in str(raw).split(",") if part.strip()]


def attachment_upload_pending(file_ids: list[str], report: InventoryReport) -> bool:
    """True when GAS would upload files for this event (GAS L1074).

    GAS: ``if (fileIdsString && attachedFilename && destination &&
    destination !== 'No file attached')``. This slice has no GitHub uploader, and
    it does not need one for Edgar-origin events -- the multipart bytes are
    uploaded by Edgar's ingest before the row exists (verified: rows 732/733/799
    carry col-O-less rows with GitHub-present assets). So when the gate is open
    the upload has *not* happened, and native must hand the event back instead of
    booking a row that points at a missing file.
    """
    if not file_ids or not report.attached_filename:
        return False
    return bool(report.destination) and report.destination != NO_FILE_ATTACHED


MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
SHIPMENT_TAB = "Shipment Ledger Listing"
RESOLVED_URL_COL = 27

# --- ledger routing (port of the currencySource block in processInventoryReport) ---

# JS: currency.match(/^\[([^\]]+)\]\s*(.+)$/) -- an explicit [AGL13] prefix.
_LEDGER_PREFIX_RE = re.compile(r"^\[([^\]]+)\]\s*(.+)$")
# JS: currency.replace(/^\[[^\]]+\]\s*/, '') -- what col J is written from.
_LEDGER_PREFIX_STRIP_RE = re.compile(r"^\[[^\]]+\]\s*")
# JS: /\b(?:agl|sef|pp)[\s\-]*(\d+)\b/gi -- a ledger named inline in the item text.
_LEDGER_TOKEN_RE = re.compile(r"\b(?:agl|sef|pp)[\s\-]*(\d+)\b", re.IGNORECASE)
# JS: /^(?:agl|sef|pp)[\s\-]*(\d+)$/i -- how a catalog row's name is normalised.
_LEDGER_NAME_RE = re.compile(r"^(?:agl|sef|pp)[\s\-]*(\d+)$", re.IGNORECASE)
OFFCHAIN_URL = f"https://docs.google.com/spreadsheets/d/{MAIN_LEDGER_ID}/edit"
OFFCHAIN_NAME = "offchain"


@dataclass
class LedgerResolution:
    """Where a movement's money is booked -- cols L and M of the Inventory Movement row."""

    ledger_name: str = ""
    ledger_url: str = ""
    reason: str = ""
    error: str = ""


def _offchain(reason: str) -> LedgerResolution:
    return LedgerResolution(ledger_name=OFFCHAIN_NAME, ledger_url=OFFCHAIN_URL, reason=reason)


CONTRIBUTORS_TAB = "Contributors contact information"
CONTRIBUTORS_START_ROW = 5  # GAS CONTRIBUTORS_DATA_START_ROW (row 4 is the header)
CONTRIBUTORS_NAME_COL = 0  # A
QR_MANAGER_COL = 20  # U -- Manager Name
QR_MANAGER_COL_LETTER = chr(ord("A") + QR_MANAGER_COL)

QR_TAB = "Agroverse QR codes"
QR_CODE_COL = 0  # A
QR_LEDGER_COL = 2  # C  -- the ledger shortcut
QR_CURRENCY_COL = 8  # I  -- Currency / Inventory Type


@dataclass
class QrRecord:
    """What ``lookupQRCode()`` returns for one QR code (L490-518)."""

    qr_code: str = ""
    currency: str = ""
    ledger_shortcut: str = ""
    row: int = 0


def lookup_qr(qr_code: str | None) -> QrRecord | None:
    """One QR code's currency + ledger shortcut, or ``None`` when unknown.

    Port of ``lookupQRCode`` (process_movement_telegram_logs.js L490-518): the
    same QA/currency/ledger columns, the same header skip (the script starts at
    row 1, so reading from A2 is the same window).
    """
    wanted = str(qr_code or "").strip()
    if not wanted:
        return None
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(QR_TAB)}!A2:AB") or []
    for i, row in enumerate(rows):
        if _cell(row, QR_CODE_COL).strip() == wanted:
            return QrRecord(
                qr_code=wanted,
                currency=_cell(row, QR_CURRENCY_COL).strip(),
                ledger_shortcut=_cell(row, QR_LEDGER_COL).strip(),
                row=i + 2,  # the read starts at A2, so index i is sheet row i+2
            )
    return None


@dataclass
class RecipientAdd:
    """What ``addNewRecipient()`` would do -- the decision, before any write."""

    name: str = ""
    exists: bool = False
    row: int | None = None


def plan_recipient_add(recipient_name: str | None, column: list) -> RecipientAdd:
    """``recipientExists()`` + ``addNewRecipient()``'s row pick, as one decision.

    Case-insensitive on column A, and the target is the FIRST EMPTY cell at or
    after row 5 -- not the end of the tab (L645-660 fills gaps, and a gap is
    what the script would write into).
    """
    name = str(recipient_name or "").strip()
    if not name:
        return RecipientAdd()
    wanted = name.lower()
    data = column[CONTRIBUTORS_START_ROW - 1 :]
    for row in data:
        if _cell(row, CONTRIBUTORS_NAME_COL).strip().lower() == wanted:
            return RecipientAdd(name=name, exists=True)
    for offset, row in enumerate(data):
        if not _cell(row, CONTRIBUTORS_NAME_COL).strip():
            return RecipientAdd(name=name, row=CONTRIBUTORS_START_ROW + offset)
    return RecipientAdd(name=name, row=max(len(column) + 1, CONTRIBUTORS_START_ROW))


def plan_side_effects(report: InventoryReport, qr: QrRecord | None) -> list[dict]:
    """The two writes GAS makes for a NEW, authorized movement (L1128-1150).

    Pure: returns the ``batch_update`` payload. Neither write is fatal -- the
    script only Logger.log's a warning if one fails, so the caller may too.
    """
    effects: list[dict] = []
    recipient = str(report.recipient_name or "").strip()
    if recipient:
        column = sheets.get_values(MAIN_LEDGER_ID, f"{_q(CONTRIBUTORS_TAB)}!A:A") or []
        add = plan_recipient_add(recipient, column)
        if add.row is not None:
            effects.append(
                {
                    "range": f"{_q(CONTRIBUTORS_TAB)}!A{add.row}",
                    "values": [[add.name]],
                }
            )
        if qr is not None and qr.row:
            effects.append(
                {
                    "range": f"{_q(QR_TAB)}!{QR_MANAGER_COL_LETTER}{qr.row}",
                    "values": [[recipient]],
                }
            )
    return effects


def ledger_catalog() -> list[list]:
    """The getLedgerConfigsFromWix() stand-in: Shipment Ledger Listing (name, resolved URL)."""
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(SHIPMENT_TAB)}!A2:AB") or []
    return [[_cell(row, 0), _cell(row, RESOLVED_URL_COL)] for row in rows if _cell(row, 0)]


def resolve_ledger(
    currency: str, catalog: list, ledger_prefix: str | None = None
) -> LedgerResolution:
    """Port of the currencySource selection -- [LEDGER] prefix, then the routing guard.

    Pure: the catalog is passed in, so every branch is testable without Sheets.
    """
    if ledger_prefix:
        wanted = ledger_prefix.strip()
        for row in catalog or []:
            name = str(_cell(row, 0)).strip()
            if name == wanted or name.lower() == wanted.lower():
                url = str(_cell(row, 1)).strip()
                if url:
                    return LedgerResolution(ledger_name=name, ledger_url=url)
                break
        return _offchain(f"ledger {wanted} not in the catalog")

    found = ["agl" + digits for digits in _LEDGER_TOKEN_RE.findall(str(currency or ""))]
    if not found:
        return _offchain("no ledger named")
    by_id: dict[str, list] = {}
    for row in catalog or []:
        match = _LEDGER_NAME_RE.match(str(_cell(row, 0)).lower().strip())
        if match and "agl" + match.group(1) in found:
            by_id[str(_cell(row, 0)).lower().strip()] = row
    if not by_id:
        return _offchain("ledger not in the catalog")
    if len(by_id) > 1:
        return LedgerResolution(
            error="ambiguous: names multiple ledgers ("
            + ", ".join(by_id)
            + ") without a [LEDGER] prefix"
        )
    row = next(iter(by_id.values()))
    name = str(_cell(row, 0)).strip()
    if name.lower() == "agl4":
        return _offchain("agl4 is booked offchain")
    url = str(_cell(row, 1)).strip()
    if not url:
        return LedgerResolution(error=f"ledger {name} named but no ledger_url configured")
    return LedgerResolution(ledger_name=name, ledger_url=url)


_QR_URL_LEDGER_RE = re.compile(r"/(agl\d+|sef\d+|pp\d+)", re.IGNORECASE)
_LEDGER_ID_RE = re.compile(r"(agl\d+|sef\d+|pp\d+)", re.IGNORECASE)
_AGL_NUMBER_RE = re.compile(r"agl\s*(\d+)", re.IGNORECASE)


def _shortcut_matches(name: str, url: str, shortcut: str) -> bool:
    """The five matching strategies of process_movement_telegram_logs.js L762-809."""
    config_name = name.lower().strip()
    short = shortcut.lower().strip()
    if config_name == short:  # 1 exact name
        return True
    if short in url.lower():  # 2 ledger URL contains the shortcut
        return True
    if re.sub(r"[\s\-_]", "", config_name) == re.sub(r"[\s\-_]", "", short):  # 3 normalised
        return True
    number = _AGL_NUMBER_RE.search(short)  # 4 AGL number
    if number:
        config_number = _AGL_NUMBER_RE.search(config_name)
        if config_number and config_number.group(1) == number.group(1):
            return True
    url_id = _QR_URL_LEDGER_RE.search(short)  # 5 identifier from a shortcut URL
    if url_id:
        config_id = _LEDGER_ID_RE.search(config_name)
        if config_id and config_id.group(1).lower() == url_id.group(1).lower():
            return True
    return False


def resolve_qr_shortcut(shortcut: str, catalog: list) -> LedgerResolution:
    """Route by a QR record's ledger shortcut (GAS L752-838).

    The shortcut is usually a URL (``https://agroverse.shop/agl8``), so it is matched to
    the catalog with the script's five strategies -- NOT as a ``[LEDGER]`` name. AGL4
    with a QR code is booked offchain; an unmatched shortcut falls back to offchain.
    """
    for row in catalog or []:
        name = str(_cell(row, 0)).strip()
        url = str(_cell(row, 1)).strip()
        if name and _shortcut_matches(name, url, shortcut):
            if not url:
                break
            if name.lower() == "agl4":
                return _offchain("agl4 with a QR code is booked offchain")
            return LedgerResolution(ledger_name=name, ledger_url=url)
    return _offchain(f"QR ledger shortcut {shortcut} not in the catalog")


def build_movement_row(chat_row: list, report: InventoryReport, ledger: LedgerResolution) -> list:
    """The script's newRow: cols A-G copied from the chat log, H-N from the event."""
    return [
        _chat_cell(chat_row, CHAT_UPDATE_ID),  # A Telegram Update ID
        _chat_cell(chat_row, CHAT_ROOM_ID),  # B Telegram Chatroom ID
        _chat_cell(chat_row, CHAT_ROOM_NAME),  # C Telegram Chatroom Name
        _chat_cell(chat_row, CHAT_MESSAGE_ID),  # D Telegram Message ID
        _chat_cell(chat_row, CHAT_CONTRIBUTOR),  # E Contributor Name
        _chat_cell(chat_row, CHAT_CONTRIBUTION),  # F Contribution Made
        _chat_cell(chat_row, CHAT_STATUS_DATE),  # G Status Date
        report.manager_name,  # H Sender Name (authorized manager)
        report.recipient_name,  # I Recipient Name
        report.original_currency,  # J Currency (JS originalCurrency: no [AGL#] prefix)
        report.quantity,  # K Amount
        ledger.ledger_name,  # L ledger name
        ledger.ledger_url,  # M ledger url
        STATUS_PROCESSING,  # N Status -- NOT NEW: see STATUS_PROCESSING
    ]


# --- claim / complete / release ------------------------------------------------


def claim(meta: IntakeMeta) -> None:
    """Write the cron's dedupe marker (col A = update id) before the intake row exists."""
    row = [""] * MOVEMENT_ROW_WIDTH
    row[0] = _update_id_cell(meta.update_id)
    sheets.append_row_raw(OPS_SHEET_ID, f"{_q(INVENTORY_TAB)}!A:N", row)


def _movement_row_values(row_number: int) -> list:
    """A..N values of one ``Inventory Movement`` row ([] when the read is empty)."""
    values = sheets.get_values(OPS_SHEET_ID, f"{_q(INVENTORY_TAB)}!A{row_number}:N{row_number}")
    return list(values[0]) if values else []


def _row_status(values: list) -> str:
    """Col N of a movement row, stripped -- '' when the cell is blank.

    ``MOV_STATUS`` is defined with the rest of the Inventory Movement column map
    (below); module-level names resolve at call time, so this reads it fine.
    """
    if len(values) <= MOV_STATUS:
        return ""
    return str(values[MOV_STATUS] or "").strip()


def _completed_movement_row(update_id: str) -> int | None:
    """1-based row already BOOKED for this update id (col A match, col N non-blank)."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(INVENTORY_TAB)}!A1:N") or []
    for offset in range(len(rows) - 1, -1, -1):
        row = rows[offset]
        if not row or str(row[0]).strip() != str(update_id).strip():
            continue
        if _row_status(list(row)):
            return offset + 1
    return None


def release(meta: IntakeMeta) -> None:
    """Blank the claim stub so the Apps Script cron processes this submission.

    NEVER un-marks a row ``handle()`` already completed. ``claim()`` writes ONLY
    col A, so a blank col N is the fingerprint of our own stub; a non-blank col N
    means someone completed the row (STATUS_PROCESSING / STATUS_PROCESSED written
    here, or NEW / PROCESSED written by the cron). Blanking A:N there would erase
    a booked movement -- the legs are already in the ledger, and with the col A
    marker gone the cron would process the same update id again and book them a
    second time. The release-side half of KAN-280 / #239; #236 makes the same
    point for tree planting.
    """
    row = _movement_row_for(meta.update_id)
    if row is None:
        logger.warning("inventory_movement: no claim row to release for %s", meta.update_id)
        return
    status = _row_status(_movement_row_values(row))
    if status:
        logger.warning(
            "inventory_movement: NOT releasing row %s for %s -- already completed "
            "(col N = %r); blanking it would let the cron book the legs twice",
            row,
            meta.update_id,
            status,
        )
        return
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {
                "range": f"{_q(INVENTORY_TAB)}!A{row}:N{row}",
                "values": [[""] * MOVEMENT_ROW_WIDTH],
            }
        ],
    )


# --- authorization (port of inventoryMovementStatusFromTelegramRow_ L179-205) --

GOVERNORS_TAB = "Governors"
SIGNATURES_TAB = "Contributors Digital Signatures"
SIG_NAME = 0  # A  Contributor Name
SIG_STATUS = 3  # D  Status
SIG_KEY = 4  # E  Digital Signature
GOVERNOR_HEADER = "governor"

# The script's TRUSTED_AGENTS, lowercased -- compared through _norm_auth_name.
TRUSTED_AGENTS = frozenset(
    {"autopilot@agroverse.shop", "admin+sophia@truesight.me", "sophia truesight"}
)

# /My Digital Signature:\s*([\s\S]*?)(?:\n\s*Request Transaction ID:|This submission
#  was generated using|$)/i  -- the DApp submit block, PEM or raw SPKI.
_SIGNATURE_RE = re.compile(
    r"My Digital Signature:\s*([\s\S]*?)"
    r"(?:\n\s*Request Transaction ID:|This submission was generated using|$)",
    re.IGNORECASE,
)


def _norm_auth_name(name: object) -> str:
    """``normalizeAuthName_``: trim, collapse whitespace runs, lowercase."""
    return re.sub(r"\s+", " ", str(name if name is not None else "").strip()).lower()


def _auth_names_match(a: object, b: object) -> bool:
    """``authNamesMatch_``: equal after normalisation -- and never on empty."""
    left = _norm_auth_name(a)
    return left != "" and left == _norm_auth_name(b)


def _governor_names() -> set[str]:
    """Normalised col-A names of the ``Governors`` tab, below its header row.

    The script scans every row, banner included, so its own header text ("Board
    of Governors") counts as a governor. Reading only below the ``Governor``
    header cannot accept a name the script would refuse -- it only ever tightens.
    """
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(GOVERNORS_TAB)}!A:A")
    header_at = next(
        (i for i, row in enumerate(rows) if _norm_auth_name(_chat_cell(row, 0)) == GOVERNOR_HEADER),
        None,
    )
    body = rows if header_at is None else rows[header_at + 1 :]
    names: set[str] = set()
    for row in body:
        name = _norm_auth_name(_chat_cell(row, 0))
        if name:
            names.add(name)
    return names


def extract_public_key(contribution: str | None) -> str | None:
    """``extractPublicKeyFromSignedContribution_``: the signature block, verbatim."""
    if not contribution or not isinstance(contribution, str):
        return None
    match = _SIGNATURE_RE.search(contribution)
    return match.group(1).strip() if match else None


def _signer_name(digital_signature: str) -> str | None:
    """``findContributorNameByDigitalSignature_``: col A of the ACTIVE match.

    A key that matches a non-ACTIVE row resolves to nobody -- the script returns
    an error there rather than the name, so a retired key cannot authorize.
    """
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(SIGNATURES_TAB)}!A:E")
    wanted = str(digital_signature).strip()
    for row in rows[1:]:  # row 1 is the header
        key = str(_chat_cell(row, SIG_KEY)).strip()
        if key and key == wanted:
            status = str(_chat_cell(row, SIG_STATUS)).strip().upper()
            if status == "ACTIVE":
                return str(_chat_cell(row, SIG_NAME))
            return None
    return None


def _approved_by(contribution: str) -> str | None:
    """``extractApprovedBy_``: the ``- Approved By:`` line, if there is one."""
    for line in contribution.split("\n"):
        stripped = line.strip()
        if stripped.startswith("- Approved By:"):
            return stripped.replace("- Approved By:", "").strip()
    return None


def authorize(chat_row: list, contribution: str, manager_name: str | None) -> tuple[bool, str]:
    """May this movement be recorded? Governor ruling of 2026-12-22, verbatim:

        "a GOVERNOR or SENTINEL may move anybody's inventory. Every other member may
        move ONLY inventory they manage: the signer's contributor name must equal
        the row's Manager Name. Anything else -> status 'unauthorized', no ledger
        legs written. Keep the trusted-agent path only when the 'Approved by' is a
        governor (that is a governor's authority); otherwise refuse."

    So the accept paths, in the script's order (``inventoryMovementStatusFromTelegramRow_
    L179-205``): the chat-log governor flag, the sentinel flag, an ACTIVE signer who is
    a registered governor, an ACTIVE signer whose name equals the row's Manager Name,
    and a trusted agent whose ``- Approved By:`` names a governor. Anything else is
    the script's ``unauthorized`` -- refused before any ledger leg is written.
    """
    if str(_chat_cell(chat_row, CHAT_IS_GOVERNOR)).strip().upper() == "YES":
        return True, "chat log Is Governor = YES"
    if str(_chat_cell(chat_row, CHAT_IS_SENTINEL)).strip().upper() == "TRUE":
        return True, "chat log Is Sentinel = TRUE"
    key = extract_public_key(contribution)
    if not key:
        return False, "no digital signature in the contribution"
    signer = _signer_name(key)
    if not signer:
        return False, "signature does not match an ACTIVE contributor"
    if _norm_auth_name(signer) in _governor_names():
        return True, f"{signer} is a registered governor"
    if _auth_names_match(signer, manager_name):
        return True, f"{signer} signed as the warehouse manager"
    if _norm_auth_name(signer) in TRUSTED_AGENTS:
        approved = _approved_by(contribution)
        if approved and _norm_auth_name(approved.split("|")[0]) in _governor_names():
            return True, f"trusted agent {signer} approved by {approved.split('|')[0].strip()}"
    return False, f"{signer} is not a governor, the manager, or an approved trusted agent"


def handle(ctx: NativeContext) -> Plan:
    """Complete the claimed ``Inventory Movement`` row from the intake row's content."""
    if ctx.intake is None:
        raise InventoryMovementSkip("no intake row to complete")
    plan = Plan(update_id=ctx.intake.update_id)
    chat_row_number, chat_row = _chat_row_for(ctx.intake.message_id)
    if chat_row is None:
        raise InventoryMovementSkip("Telegram Chat Logs row not found")
    plan.chat_row = chat_row_number
    contribution = _chat_cell(chat_row, CHAT_CONTRIBUTION)
    if not isinstance(contribution, str) or not contribution.strip().startswith(EVENT_TAG):
        raise InventoryMovementSkip("not an [INVENTORY MOVEMENT] row")
    report = parse(contribution)
    if report.error:
        raise InventoryMovementSkip(report.error)
    allowed, auth_reason = authorize(chat_row, contribution, report.manager_name)
    if not allowed:
        raise InventoryMovementSkip(f"unauthorized: {auth_reason}")
    # B3 -- a named QR code overrides the typed Inventory Item and routes the
    # ledger through its own ledger_shortcut (GAS L726-753). An unknown QR is
    # REFUSED here; the script only Logger.log's a warning and falls back to the
    # typed item, which would book a real movement against an inventory item
    # nobody can point at a physical bag for.
    qr_ledger_shortcut = ""
    qr: QrRecord | None = None
    if report.qr_code:
        qr = lookup_qr(report.qr_code)
        if qr is None:
            raise InventoryMovementSkip(f"unknown QR code: {report.qr_code}")
        qr_ledger_shortcut = qr.ledger_shortcut
        # Re-parse with the QR's currency so ``currency`` and ``original_currency``
        # come from the bag, not the free-text item. The second parse cannot
        # error: currency is either the same typed item or the QR's own non-empty
        # currency, and quantity is unchanged.
        report = parse(contribution, qr_currency=qr.currency or None)
    if qr_ledger_shortcut:
        ledger = resolve_qr_shortcut(qr_ledger_shortcut, ledger_catalog())
    else:
        ledger = resolve_ledger(report.currency, ledger_catalog(), report.ledger_prefix)
    if ledger.error:
        raise InventoryMovementSkip(f"routing guard: {ledger.error}")
    movement_row_number = _movement_row_for(ctx.intake.update_id)
    if movement_row_number is None:
        raise InventoryMovementSkip("claim row vanished")
    booked_row_number = _completed_movement_row(ctx.intake.update_id)
    if booked_row_number is not None:
        # NOTHING TO WRITE: another row already carries this update id AND a
        # status, so the movement is booked -- the cron got there first, or an
        # earlier native run did. Writing now would leave two movement rows for
        # one event and settle the same legs twice. Release OUR stub so it does
        # not sit in the tab as a second, blank-stub copy of the update id; the
        # completed row still holds col A, so the cron's own existingUpdateIds
        # dedupe (process_movement_telegram_logs.js L1016/L1048) keeps skipping
        # it. This is #239's release-on-DUPLICATE, done inside the handler
        # because the duplicate is keyed on the intake update id -- which
        # seen(text) cannot see.
        plan.movement_row = movement_row_number
        plan.outcome = f"duplicate: already booked at row {booked_row_number}"
        if not ctx.dry_run:
            release(ctx.intake)
        logger.info(
            "inventory_movement: %s already booked at row %s -- released stub row %s",
            ctx.intake.update_id,
            booked_row_number,
            movement_row_number,
        )
        return plan
    file_ids = _file_ids_for_chat_row(chat_row_number)
    if attachment_upload_pending(file_ids, report):
        raise InventoryMovementSkip(
            f"attachment upload pending for {len(file_ids)} file id(s) -- GAS L1074 owns this"
        )
    row = build_movement_row(chat_row, report, ledger)
    plan.movement_row = movement_row_number
    plan.cells = {
        f"{'ABCDEFGHIJKLMN'[i]}{movement_row_number}": value for i, value in enumerate(row)
    }
    plan.outcome = "recorded"
    # Planned here (not in the write block) so a dry run still reports them --
    # the only read is the Contributors column, so this mutates nothing.
    plan.side_effects = plan_side_effects(report, qr)
    if ctx.dry_run:
        return plan
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {
                "range": f"{_q(INVENTORY_TAB)}!A{movement_row_number}:N{movement_row_number}",
                "values": [row],
            }
        ],
    )
    logger.info("inventory_movement: recorded %s", plan.update_id)
    plan.ledgers = settle_ledgers(datetime.now(timezone.utc), only_row=movement_row_number)
    # B2 -- the recipient + QR-manager side effects (GAS L1128-1150). The
    # movement is already booked, so a failure here is logged and NOT raised:
    # raising would make the runner release a row that is genuinely recorded.
    try:
        if plan.side_effects:
            sheets.batch_update(MAIN_LEDGER_ID, plan.side_effects)
    except Exception as exc:
        logger.warning("inventory_movement: side effects failed: %s", exc)
    return plan


def dedupe_key(text: str) -> str:
    return parse(text).qr_code or ""


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(EVENT_TAG,),
        spreadsheet_id=OPS_SHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        replaces_actions=(GAS_ACTION,),
    )
)


# --- phase 2 (port of processInventoryMovementToLedgers) ----------------------

OFFCHAIN_SHEET_NAME = "offchain transactions"
AGL_SHEET_NAME = "Transactions"
OFFCHAIN_LEDGER = "offchain"
ASSET_MARKER = "Assets"

# Shipment Ledger Listing, 0-based: col L = unresolved URL, col AB = resolved URL.
LEDGER_URL_COL = 11

# Inventory Movement cols, 0-based.
MOV_UPDATE_ID = 0
MOV_CONTRIBUTION = 5
MOV_STATUS_DATE = 6
MOV_SENDER = 7
MOV_RECIPIENT = 8
MOV_CURRENCY = 9
MOV_AMOUNT = 10
MOV_LEDGER_NAME = 11
MOV_LEDGER_URL = 12
MOV_STATUS = 13
MOV_RECORD_ROWS = 14

_SHEET_ID_IN_URL = re.compile(r"/d/([^/]+)")


def _cell(row: list, idx: int) -> object:
    return row[idx] if 0 <= idx < len(row) and row[idx] is not None else ""


def spreadsheet_id_from_url(url: str) -> str:
    """JS ``url.match(/\\/d\\/([^\\/]+)/)?.[1] || ''``."""
    match = _SHEET_ID_IN_URL.search(url or "")
    return match.group(1) if match else ""


def resolve_ledger_url(url: str) -> str:
    """Port of ``resolveRedirect``'s Shipment Ledger Listing lookup (col L -> col AB).

    Deliberately does NOT port the HTTP-redirect fallback: the listing's col AB
    already carries the resolved URL and production ``Inventory Movement`` rows
    carry full ``docs.google.com`` URLs, so the sheet path is the one that fires.
    """
    target = (url or "").strip()
    if not target:
        return ""
    if _SHEET_ID_IN_URL.search(target):
        return target
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(SHIPMENT_TAB)}!A2:AB") or []
    for row in rows:
        if str(_cell(row, LEDGER_URL_COL)).strip() == target:
            resolved = str(_cell(row, RESOLVED_URL_COL)).strip()
            if resolved:
                return resolved
    return ""


@dataclass
class LedgerRow:
    """One ``Inventory Movement`` row that phase 2 settled, or refused."""

    row: int
    update_id: str = ""
    outcome: str = ""
    spreadsheet_id: str = ""
    sheet_name: str = ""
    first: int = 0
    rows: list = field(default_factory=list)
    cells: dict[str, object] = field(default_factory=dict)


def _refuse(row: int, update_id: str, message: str) -> LedgerRow:
    """Mark col N ``ERROR: ...`` rather than leaving the row NEW (as the script does)."""
    return LedgerRow(
        row=row,
        update_id=update_id,
        outcome=f"error: {message}",
        cells={f"N{row}": f"ERROR: {message}"},
    )


def _settle_row(row_number: int, row: list, now: datetime) -> LedgerRow:
    """Decide the double-entry legs for one pending row. Pure -- writes are _apply_ledger's."""
    update_id = str(_cell(row, MOV_UPDATE_ID)).strip()
    amount = _parse_float(str(_cell(row, MOV_AMOUNT)).strip())
    recipient = str(_cell(row, MOV_RECIPIENT)).strip()
    currency = str(_cell(row, MOV_CURRENCY)).strip()
    if not update_id or not recipient or not currency or not amount > 0:
        return LedgerRow(row=row_number, update_id=update_id, outcome="skipped: incomplete row")
    ledger_name = str(_cell(row, MOV_LEDGER_NAME)).strip()
    ledger_url = str(_cell(row, MOV_LEDGER_URL)).strip()
    if ledger_name == OFFCHAIN_LEDGER:
        spreadsheet_id, sheet_name = MAIN_LEDGER_ID, OFFCHAIN_SHEET_NAME
    else:
        resolved = resolve_ledger_url(ledger_url)
        if ledger_url and not resolved:
            return _refuse(row_number, update_id, "Could not resolve ledger URL")
        spreadsheet_id, sheet_name = spreadsheet_id_from_url(resolved), AGL_SHEET_NAME
    if not spreadsheet_id:
        return _refuse(row_number, update_id, "Invalid ledger URL")

    marker = "" if ledger_name == OFFCHAIN_LEDGER else ASSET_MARKER
    contribution = _cell(row, MOV_CONTRIBUTION)
    status_date = _cell(row, MOV_STATUS_DATE)
    double_entry = [
        [status_date, contribution, _cell(row, MOV_SENDER), -amount, currency, marker],
        [status_date, contribution, recipient, amount, currency, marker],
    ]
    # No col O here: the row numbers are only known once the legs are APPENDED.
    return LedgerRow(
        row=row_number,
        update_id=update_id,
        outcome="recorded",
        spreadsheet_id=spreadsheet_id,
        sheet_name=sheet_name,
        rows=double_entry,
    )


_UPDATED_RANGE_RE = re.compile(r"![A-Z]+(\d+)")


def _updated_range_of(result: dict | None) -> str:
    """The landed range of a ``values.append`` response.

    The Sheets API nests it as ``updates.updatedRange``; a bare top-level
    ``updatedRange`` is accepted too. Reading only the top level left col O as
    ``0,0`` on every native movement even though the legs landed.
    """
    result = result or {}
    return (result.get("updates") or {}).get("updatedRange") or result.get("updatedRange", "")


def _row_number_of(updated_range: str) -> int:
    """First 1-based row of an ``append`` ``updatedRange`` (``'Tab'!A42:F42`` -> 42)."""
    match = _UPDATED_RANGE_RE.search(updated_range or "")
    return int(match.group(1)) if match else 0


# --- B4: the ledger tab's own data validation gates the leg values -----------

#: (1-based column of a leg row, the named range the tab validates it against).
#: B = Contributor -> "Entities"; E = Currency -> "State".
VALIDATED_LEG_COLUMNS = ((2, "Entities"), (5, "State"))


# --- B5: the "movement booked" Telegram alert -------------------------------

#: The alert chat (same room the GAS posts the movement notice into).
TELEGRAM_CHAT_ID = "-1002190388985"
TELEGRAM_TOKEN_ENV = "DAO_PROTOCOL_TELEGRAM_API_TOKEN"


def _telegram_token() -> str:
    """The Telegram bot token, or '' -- absent means the alert is skipped."""
    return os.environ.get(TELEGRAM_TOKEN_ENV, "").strip()


def notify(plan: LedgerRow) -> None:
    """Post the "movement booked" alert, and skip it when no token is configured.

    Mirrors the GAS alert, including its top token guard: with no
    ``DAO_PROTOCOL_TELEGRAM_API_TOKEN`` in the environment the notice is skipped and
    logged, never raised -- the legs are already booked and a notification must not
    turn a successful settle into a failure.
    """
    token = _telegram_token()
    if not token:
        logger.info(
            "inventory_movement: alert for %s skipped: no Telegram token configured",
            plan.update_id,
        )
        return
    text = (
        "\U0001f4e6 Inventory Movement Booked\n\n"
        f"Inventory Movement Row: {plan.row}\n"
        f"Telegram Update ID: {plan.update_id}\n"
        f"Ledger: {plan.sheet_name}\n"
        f"Legs: {plan.cells.get(f'O{plan.row}')}\n"
    )
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=30,
        )
    except Exception:
        logger.exception("inventory_movement: alert for %s failed", plan.update_id)


def _col_letter(index: int) -> str:
    return chr(64 + index)


def _allowed_values(spreadsheet_id: str, rule: dict, fallback_range: str) -> set[str] | None:
    """The values a strict rule permits, or None when that cannot be determined.

    ``ONE_OF_LIST`` carries its items inline; ``ONE_OF_RANGE`` carries only the
    range's NAME, so it has to be resolved against the spreadsheet's named ranges.
    An empty result means "unreadable", which is NOT a refusal.
    """
    condition = rule.get("condition") or {}
    values = [str(v.get("userEnteredValue", "")).strip() for v in condition.get("values", [])]
    if condition.get("type") == "ONE_OF_LIST":
        inline = {v for v in values if v}
        return inline or None
    allowed = set(
        sheets.named_range_values(
            spreadsheet_id,
            values[0] if values else fallback_range,
            key_path=_ledger_key(spreadsheet_id),
        )
    )
    return allowed or None


def _ledger_key(spreadsheet_id: str) -> str | None:
    """Key for reading/writing a target ledger (KAN-285, as in #265).

    Edgar's default SA can edit only MAIN and AGL16; every other managed ledger is
    written through the agroverse-ledger-manager key. MAIN keeps the default SA.
    """
    return None if spreadsheet_id == MAIN_LEDGER_ID else managed_ledger_key()


def _leg_validation_refusal(spreadsheet_id: str, sheet_name: str, legs: list[list]) -> str:
    """Refuse the whole write when a STRICT data validation would reject a leg value.

    The Sheets API REJECTS a USER_ENTERED write whose value a strict rule forbids, so
    without this check the first leg lands and the second raises -- a half-booked pair
    that needs manual repair. Every leg is therefore checked here BEFORE any append.

    Three rules keep this from over-blocking:

    * a column with no rule is not a refusal;
    * a NON-strict rule is a UI warning only (the value is still written) -- never a
      refusal;
    * a rule whose allowed values cannot be determined is not a refusal either.
    """
    rules = sheets.data_validations(
        spreadsheet_id, sheet_name, key_path=_ledger_key(spreadsheet_id)
    )
    for column, range_name in VALIDATED_LEG_COLUMNS:
        rule = rules.get(column)
        if not rule or not rule.get("strict"):
            continue
        allowed = _allowed_values(spreadsheet_id, rule, range_name)
        if allowed is None:
            continue
        for leg in legs:
            value = str(leg[column - 1]).strip() if len(leg) >= column else ""
            if value and value not in allowed:
                return (
                    f"{sheet_name} column {_col_letter(column)} ({range_name}) data "
                    f"validation rejects {value!r}"
                )
    return ""


def _append_leg(plan: LedgerRow, leg: list) -> int:
    """APPEND one leg row. Never a positional write.

    A positional ``batch_update`` at ``A{first}`` is computed from a prior read, so
    anything else appending to that ledger tab in between (the GAS cron, another
    ledger writer) gets silently overwritten -- a known failure mode on these sheets.
    ``values.append`` with INSERT_ROWS is atomic and the returned ``updatedRange``
    tells us where the row actually landed.
    """
    result = sheets.append_row_raw(
        plan.spreadsheet_id,
        f"{_q(plan.sheet_name)}!A:F",
        leg,
        key_path=_ledger_key(plan.spreadsheet_id),
    )
    landed = _updated_range_of(result)
    logger.info("inventory_movement: appended leg into %s -> %s", plan.sheet_name, landed)
    return _row_number_of(landed)


def _apply_ledger(plan: LedgerRow) -> None:
    """Append the legs to the target ledger, then stamp N/O on the Inventory Movement row.

    Failure after the Inventory Movement row is written:

    * NO leg landed -> put the row back to ``NEW`` so the GAS phase 2 retries it;
    * a leg landed but the pair is incomplete -> ``ERROR: ...`` and log for manual
      repair (a retry would double-book the leg that did land).
    """
    if plan.rows:
        refusal = _leg_validation_refusal(plan.spreadsheet_id, plan.sheet_name, plan.rows)
        if refusal:
            plan.outcome = f"skipped: {refusal}"
            plan.cells = {f"N{plan.row}": f"ERROR: {refusal}"}
            logger.error(
                "inventory_movement: %s refused BEFORE any leg was appended -- %s",
                plan.update_id,
                refusal,
            )
        else:
            landed: list[int] = []
            failure = ""
            for leg in plan.rows:
                try:
                    landed.append(_append_leg(plan, leg))
                except Exception as exc:  # noqa: BLE001 -- any append failure is a ledger failure
                    failure = f"{type(exc).__name__}: {exc}"
                    break
            if failure:
                plan.outcome = f"error: {failure}"
                if landed:
                    plan.cells = {f"N{plan.row}": f"ERROR: {failure}"}
                    logger.error(
                        "inventory_movement: %s HALF-BOOKED into %s (legs at rows %s) -- "
                        "manual repair needed",
                        plan.update_id,
                        plan.sheet_name,
                        landed,
                    )
                else:
                    plan.cells = {f"N{plan.row}": STATUS_NEW}
                    logger.warning(
                        "inventory_movement: %s not booked (%s) -- row reset to NEW for the GAS retry",
                        plan.update_id,
                        failure,
                    )
            else:
                plan.first = landed[0]
                plan.cells = {
                    f"N{plan.row}": STATUS_PROCESSED,
                    f"O{plan.row}": f"{landed[0]},{landed[-1]}",
                }
    if plan.cells:
        sheets.batch_update(
            OPS_SHEET_ID,
            [
                {"range": f"{_q(INVENTORY_TAB)}!{a1}", "values": [[value]]}
                for a1, value in plan.cells.items()
            ],
        )
    if plan.outcome == "recorded":
        logger.info(
            "inventory_movement: settled %s into %s rows %s",
            plan.update_id,
            plan.sheet_name,
            plan.cells.get(f"O{plan.row}"),
        )
        notify(plan)


def settle_ledgers(
    now: datetime, dry_run: bool = False, only_row: int | None = None
) -> list[LedgerRow]:
    """Port of ``processInventoryMovementToLedgers``, scoped to Edgar's OWN row.

    A real settle MUST name the row :func:`handle` just wrote. Sweeping every
    ``NEW`` row would make Edgar a second, unsynchronised phase-2 runner over rows
    the GAS cron created -- the two sweeps would race. Rows GAS created stay GAS's
    for the duration of the 7-day window; ``only_row=None`` is allowed for a
    ``dry_run`` (a read-only content comparison) only.
    """
    if not dry_run and only_row is None:
        raise ValueError(
            "settle_ledgers: only_row is required for a real settle -- Edgar books "
            "the row it claimed, never a row the GAS cron created (pass dry_run=True "
            "to decide every pending row without writing)"
        )
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(INVENTORY_TAB)}!A1:O") or []
    settled: list[LedgerRow] = []
    for offset, row in enumerate(rows):
        if only_row is not None and offset + 1 != only_row:
            continue
        if str(_cell(row, MOV_STATUS)).strip() not in PENDING_STATUSES:
            continue
        plan = _settle_row(offset + 1, row, now)
        if not dry_run:
            _apply_ledger(plan)
        settled.append(plan)
    return settled
