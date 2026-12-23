#!/usr/bin/env python3
"""[KAN-300] [DAO Inventory Expense Event] native port.

Python port of ``parseAndProcessTelegramLogs`` / ``InsertExpenseRecords`` /
``sendExpenseNotification`` in tokenomics
``google_app_scripts/19Wag9x-sjbLVgIsPh2vj90ZG7Rgq2iGaVOomAeAvtg6CdZKJHLZ9AJrC/Code.js``
("TDG - Process Vault Expense Submission Processing", line numbers below are that file).

What Apps Script does for one expense (:1092-1340)
==================================================
1. ``extractExpenseDetails`` (:564) parses the event; an unparseable one is ignored.
2. The submission's hash ``sha256("<message id>-<DAO member>-<status date>")[:16]``
   (:91) is looked up in ``Scored Expense Submissions`` col K -- THE dedupe gate: a hash
   already there means "already scored", and the row is skipped (:1150, :1188).
3. The reporter is the ACTIVE ``Contributors Digital Signatures`` owner of the signing key.
4. One ``Scored Expense Submissions`` row A:N is appended (:1205-1224). Col N is
   ``authorized`` when the chat-log Governor flag (col S) is YES, the reporter IS the
   named DAO member, the reporter is a registered governor, or a registered Sentinel
   (``computeExpenseProcessingStatus_`` :398) -- otherwise ``unauthorized`` and nothing
   else happens.
5. Authorized: one row is written to the target ledger (:779) -- ``offchain transactions``
   on the Main Ledger (5 cols) or a managed ledger's ``Transactions`` (6 cols, ``Assets``)
   -- unless that ledger's col B already cites the hash (destination guard 3, :950).
   The ledger row number goes into SES col L, and a Telegram notice is posted (:992).

Cron coexistence -- the claim
=============================
Step 2's col-K hash is the ONLY thing the Apps Script run checks, so :func:`claim` appends
the SES row itself (with the same hash and ``Processing Status = EDGAR CLAIMED``) BEFORE the
intake row exists: an Apps Script run that starts afterwards sees the hash and skips the
submission. :func:`handle` then writes the real col N, books the ledger row, fills col L
and posts the notice. :func:`release` (a failed run, or the KAN-312 sweeper) blanks the SES
row while it is still un-booked, so Apps Script processes the event as if Edgar never had;
a row whose col L is already filled is booked and is never handed back.

Deliberate differences from Apps Script
=======================================
* The Telegram-file upload branch (:1131-1170) is not ported: it reads chat-log col O,
  which only the retired Telegram bot listener ever wrote. Edgar uploads a submission's
  attachment itself in the submit route, and no Edgar intake row has a col O value.
* No treasury-cache publisher ping (:1376): Edgar holds no publish secret; the publisher's
  own 30-minute cron picks the new row up (as with KAN-302).
* A user-typed value that would be read as a FORMULA (``=``, ``+``, ``-``, ``@`` first) is
  written as text, and a hash that Sheets would read as a NUMBER (all digits, or digits
  ``e`` digits) is written as text so Apps Script's string compare still matches it.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

import requests

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, managed_ledger_key, register
from .sales_managed_ledger import resolve_redirect

logger = logging.getLogger("dao_protocol.native.inventory_expense")

FLOW = "inventory_expense"
TAG = "[DAO Inventory Expense Event]"
GAS_ACTION = "parseAndProcessTelegramLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
CHAT_LOGS_TAB = "Telegram Chat Logs"
SES_TAB = "Scored Expense Submissions"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
OFFCHAIN_TAB = "offchain transactions"
TRANSACTIONS_TAB = "Transactions"
SHIPMENT_TAB = "Shipment Ledger Listing"
GOVERNORS_TAB = "Governors"
CONTRIBUTORS_TAB = "Contributors contact information"

CHAT_ID = -1002190388985  # stored as a NUMBER by both writers
CHAT_NAME = "Edgar Direct"
SCRIPT_URL = (
    "https://github.com/TrueSightDAO/tokenomics/blob/main/google_app_scripts/"
    "tdg_asset_management/tdg_expenses_processing.gs"
)
REVIEW_LINK = "https://truesight.me/physical-transactions/expenses"

# Chat-log columns, 0-based.
CL_MESSAGE_ID = 3  # D
CL_STATUS_DATE = 11  # L
CL_GOVERNOR = 18  # S

# Scored Expense Submissions columns, 0-based (the DEST_* block, :64-78).
SES_UPDATE_ID = 0  # A
SES_MESSAGE_ID = 3  # D
SES_HASH = 10  # K
SES_LEDGER_ROW = 11  # L
SES_STATUS = 13  # N
SES_WIDTH = 14

AUTHORIZED = "authorized"
UNAUTHORIZED = "unauthorized"
CLAIMED = "EDGAR CLAIMED"

TELEGRAM_CHAT_ID = "-1002190388985"
TELEGRAM_TOKEN_ENV = "DAO_PROTOCOL_TELEGRAM_API_TOKEN"


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> object:
    return row[idx] if 0 <= idx < len(row) and row[idx] is not None else ""


def _s(value: object) -> str:
    return str(value if value is not None else "").strip()


# --------------------------------------------------------------------------- parsing


@dataclass
class Expense:
    """``extractExpenseDetails`` (:564-622)."""

    dao_member_name: str
    target_ledger: str
    inventory_type: str
    quantity: float
    description: str


def _field(text: str, label: str) -> str:
    """``_extractField`` (:548): ``- Label: value``, the value running up to the next ``-`` line."""
    m = re.search(
        "- " + re.escape(label) + r":\s*(.+?)(?=\n\s*-|\n\s*\Z|\Z)",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    return m.group(1).strip() if m else ""


_JS_FLOAT = re.compile(r"^\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)")


def js_parse_float(raw: str) -> float | None:
    """JS ``parseFloat``: the longest leading decimal; None for NaN. ``Infinity`` is NaN here."""
    m = _JS_FLOAT.match(raw or "")
    return float(m.group(1)) if m else None


_BODY = re.compile(
    r"\[DAO Inventory Expense Event\]\n([\s\S]*?)(?:\n\s*-+\s*\n\s*My Digital Signature:|\Z)",
    re.IGNORECASE,
)


def parse(message: str) -> Expense | None:
    """The event's fields, or None exactly where Apps Script's parser returns null."""
    message = (message or "").replace("\r\n", "\n").strip()
    if not re.match(r"\[DAO Inventory Expense Event\]", message, re.IGNORECASE):
        return None
    m = _BODY.search(message)
    body = m.group(1) if m else message
    member = _field(body, "DAO Member Name") or _field(message, "DAO Member Name")
    inventory_type = _field(body, "Inventory Type") or _field(body, "Item")
    quantity_raw = _field(body, "Inventory Quantity") or _field(body, "Cost")
    description = _field(body, "Description")
    if not member or not inventory_type or not quantity_raw or not description:
        return None
    quantity = js_parse_float(quantity_raw)
    if quantity is None:
        return None
    return Expense(
        dao_member_name=member,
        target_ledger=_field(body, "Target Ledger"),
        inventory_type=inventory_type,
        quantity=quantity,
        description=description,
    )


def hash_key(message_id: str, member: str, status_date: object) -> str:
    """``generateHashKey`` (:91): the first 16 hex chars of sha256("<id>-<member>-<date>")."""
    return hashlib.sha256(f"{message_id}-{member}-{status_date}".encode()).hexdigest()[:16]


_LEDGER_PREFIX = re.compile(r"^\[([^\]]+)\]\s*(.+)$")


def split_inventory_type(inventory_type: str) -> tuple[str, str]:
    """``(ledger prefix, clean type)`` -- ``[AGL16] USD`` is ``("AGL16", "USD")``."""
    m = _LEDGER_PREFIX.match(inventory_type)
    return (m.group(1), m.group(2).strip()) if m else ("", inventory_type.strip())


def _text(value: object) -> object:
    """A string Sheets would read as a formula is written as text (see module docstring)."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def _hash_cell(key: str) -> str:
    """A hash Sheets would turn into a NUMBER is written as text, so it compares as written."""
    return "'" + key if re.fullmatch(r"\d+(?:[eE]\d+)?", key) else key


def ses_row(
    meta: IntakeMeta, expense: Expense, status_date: int, key: str, status: str
) -> list:
    """The Scored Expense Submissions row A:N (:1205-1220)."""
    prefix, clean = split_inventory_type(expense.inventory_type)
    return [
        meta.update_id,  # A
        CHAT_ID,  # B
        CHAT_NAME,  # C
        meta.message_id,  # D
        _text(meta.contributor_name or ""),  # E reporter (signature-verified)
        _text(meta.text),  # F the full event text, as the intake row holds it
        status_date,  # G yyyymmdd as a number
        _text(expense.dao_member_name),  # H
        _text(clean),  # I
        -expense.quantity,  # J
        _hash_cell(key),  # K
        "",  # L ledger row, filled once booked
        _text(expense.target_ledger or prefix or ""),  # M
        status,  # N
    ]


# --------------------------------------------------------------------------- authority


def _norm(name: object) -> str:
    """``normalizeAuthName_`` (:353)."""
    return re.sub(r"\s+", " ", _s(name)).lower()


def is_governor(name: str) -> bool:
    """``isGovernorByName_`` (:376): any Governors col-A cell, trimmed, case-insensitive."""
    if not name:
        return False
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(GOVERNORS_TAB)}!A:A") or []
    wanted = name.lower()
    return any(_s(_cell(r, 0)).lower() == wanted for r in rows)


def is_sentinel(name: str) -> bool:
    """``isSentinelByName_`` (:415): the FIRST Contributors row named so has col W = TRUE."""
    if not name:
        return False
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(CONTRIBUTORS_TAB)}!A4:W") or []
    target = _norm(name)
    for row in rows:
        if not _s(_cell(row, 0)) or _norm(_cell(row, 0)) != target:
            continue
        return _s(_cell(row, 22)).upper() == "TRUE"
    return False


def processing_status(chat_row: list, reporter: str, member: str) -> tuple[str, str]:
    """``computeExpenseProcessingStatus_`` (:398), with the reason it decided."""
    if _s(_cell(chat_row, CL_GOVERNOR)).upper() == "YES":
        return AUTHORIZED, "chat log Governor = YES"
    if _norm(reporter) and _norm(reporter) == _norm(member):
        return AUTHORIZED, "reporter is the DAO member"
    if is_governor(reporter):
        return AUTHORIZED, "reporter is a registered governor"
    if is_sentinel(reporter):
        return AUTHORIZED, "reporter is a registered Sentinel"
    return UNAUTHORIZED, "reporter is not the member, a governor, or a Sentinel"


# --------------------------------------------------------------------------- ledger


@dataclass(frozen=True)
class LedgerTarget:
    name: str
    spreadsheet_id: str
    tab: str
    managed: bool


OFFCHAIN = LedgerTarget("offchain", MAIN_LEDGER_ID, OFFCHAIN_TAB, False)

_SHEET_ID_IN_URL = re.compile(r"/d/([^/]+)")
_AGL_NUMBER = re.compile(r"agl\s*(\d+)", re.IGNORECASE)
_URL_LEDGER = re.compile(r"/(agl\d+|sef\d+|pp\d+)", re.IGNORECASE)
_LEDGER_ID = re.compile(r"(agl\d+|sef\d+|pp\d+)", re.IGNORECASE)


def ledger_name_for(expense: Expense, column_m: str) -> str:
    """The target ledger name, in :810-825's priority order; '' means offchain."""
    if column_m and column_m.lower() != "offchain":
        return column_m
    if expense.target_ledger and expense.target_ledger.lower() != "offchain":
        return expense.target_ledger
    prefix, _ = split_inventory_type(expense.inventory_type)
    return prefix


def ledger_configs() -> list[tuple[str, str]]:
    """``getLedgerConfigsFromWix`` (:269): (name, resolved URL), first row per URL wins.

    ``resolveRedirect`` (:120) first maps a col-L URL to the col-AB resolved URL of the
    listing row that carries it, and only follows HTTP redirects when none does. The
    listing is read once here for both steps.
    """
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(SHIPMENT_TAB)}!A2:AB") or []
    resolved_by_url: dict[str, str] = {}
    for row in rows:
        url, resolved = _s(_cell(row, 11)), _s(_cell(row, 27))
        if url and resolved and url not in resolved_by_url:
            resolved_by_url[url] = resolved
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for row in rows:
        name, url = _s(_cell(row, 0)), _s(_cell(row, 11))
        if not name or not url or url in seen:
            continue
        seen.add(url)
        resolved = resolved_by_url.get(url) or resolve_redirect(url)
        if resolved:
            out.append((name, resolved))
        else:
            logger.warning("inventory_expense: could not resolve the URL for %s", name)
    return out


def _matches(config_name: str, target: str) -> bool:
    """The four matching strategies of :846-885."""
    config, wanted = config_name.lower().strip(), target.lower().strip()
    if config == wanted:
        return True
    if re.sub(r"[\s\-_]", "", config) == re.sub(r"[\s\-_]", "", wanted):
        return True
    number = _AGL_NUMBER.search(wanted)
    if number:
        config_number = _AGL_NUMBER.search(config)
        if config_number and config_number.group(1) == number.group(1):
            return True
    url_id = _URL_LEDGER.search(wanted)
    if url_id:
        config_id = _LEDGER_ID.search(config)
        if config_id and config_id.group(1).lower() == url_id.group(1).lower():
            return True
    return False


def resolve_target(name: str) -> LedgerTarget:
    """The ledger to book on; an unknown name falls back to offchain, as :895 does."""
    if not name:
        return OFFCHAIN
    configs = ledger_configs()
    for config_name, url in configs:
        if _matches(config_name, name):
            m = _SHEET_ID_IN_URL.search(url)
            if m:
                return LedgerTarget(config_name, m.group(1), TRANSACTIONS_TAB, True)
            break
    logger.warning("inventory_expense: ledger %r not in the Shipment Ledger Listing -- offchain", name)
    return OFFCHAIN


def ledger_row(ses: list, expense: Expense, key: str, managed: bool) -> list:
    """The row :901-922 writes -- 6 columns on a managed ledger, 5 offchain."""
    _, clean = split_inventory_type(expense.inventory_type)
    description = (
        f"{_cell(ses, 5)} reported by {CHAT_NAME} \n\n\n"
        f"Automated processing by Edgar via script: {SCRIPT_URL}\n\n"
        f"Edgar Scoring Hash Key: {key}"
    )
    row = [ses[6], _text(description), _text(expense.dao_member_name), -expense.quantity, _text(clean)]
    return row + ["Assets"] if managed else row


def existing_ledger_row(target: LedgerTarget, key: str) -> int | None:
    """Destination guard 3 (:950): the ledger row whose col B already cites the hash."""
    marker = f"Edgar Scoring Hash Key: {key}"
    rows = sheets.get_values(target.spreadsheet_id, f"{_q(target.tab)}!B:B", key_path=managed_ledger_key()) or []
    for i, row in enumerate(rows):
        if marker in _s(_cell(row, 0)):
            return i + 1
    return None


def strict_refusal(target: LedgerTarget, row: list) -> str:
    """Why Sheets would REJECT this row, or ''.

    Apps Script's ``setValues`` throws on a value outside a STRICT allowlist rule and books
    nothing (:957-960 returns null), so a row that would be rejected is not written.
    A non-strict rule only warns, and the row is written.
    """
    key = managed_ledger_key()
    for col, raw in enumerate(row):
        value = _s(raw)
        if not value:
            continue
        dv = sheets.column_data_validation(target.spreadsheet_id, target.tab, col, key_path=key)
        if not dv or not dv.get("strict"):
            continue
        cond = dv.get("condition") or {}
        values = [_s(v.get("userEnteredValue")) for v in cond.get("values") or []]
        if cond.get("type") == "ONE_OF_LIST":
            allowed = set(values)
        elif cond.get("type") == "ONE_OF_RANGE" and values:
            tab, _, rng = values[0].lstrip("=").partition("!")
            listed = sheets.get_values(
                target.spreadsheet_id, f"{_q(tab.strip().strip(chr(39)))}!{rng.replace('$', '')}", key_path=key
            ) or []
            allowed = {_s(_cell(r, 0)) for r in listed}
        else:
            continue
        if value not in allowed:
            return f"{target.tab} col {chr(65 + col)}: {value!r} is outside its strict list"
    return ""


_UPDATED_ROW = re.compile(r"![A-Z]+(\d+)")


def book(target: LedgerTarget, row: list) -> int:
    """Append the ledger row; the row number it landed on."""
    resp = sheets.append_row_raw(
        target.spreadsheet_id,
        f"{_q(target.tab)}!A:{'F' if target.managed else 'E'}",
        row,
        key_path=managed_ledger_key(),
    )
    m = _UPDATED_ROW.search(((resp or {}).get("updates") or {}).get("updatedRange", ""))
    if not m:
        raise RuntimeError(f"inventory_expense: the append to {target.tab} reported no row")
    return int(m.group(1))


# --------------------------------------------------------------------------- notify


def notification(ses: list, ses_row_number: int, ledger_row_number: int | None) -> str:
    """``sendExpenseNotification``'s text (:1002-1016), verbatim."""
    return (
        "New DAO Inventory Expense Recorded\n\n"
        f"Scored Expense Submissions Row: {ses_row_number}\n"
        f"Telegram Update ID: {_cell(ses, 0)}\n"
        f"Chatroom ID: {_cell(ses, 1)}\n"
        f"Chatroom Name: {_cell(ses, 2)}\n"
        f"Message ID: {_cell(ses, 3)}\n"
        f"Reporter Name: {_cell(ses, 4)}\n"
        f"Expense Reported:\n{_cell(ses, 5)}\n"
        f"Status Date: {_cell(ses, 6)}\n"
        f"Contributor Name: {_cell(ses, 7)}\n"
        f"Currency: {_cell(ses, 8)}\n"
        f"Amount: {_js_number(_cell(ses, 9))}\n"
        f"Hash Key: {_cell(ses, 10)}\n"
        f"Offchain Transaction Row: {ledger_row_number or 'Not recorded'}\n\n"
        f"Review here: {REVIEW_LINK}"
    )


def _js_number(value: object) -> str:
    """A float as JS prints it (``-2`` not ``-2.0``)."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def notify(text: str) -> None:
    """Post the notice; a missing token or a failed post is logged, never raised."""
    token = os.environ.get(TELEGRAM_TOKEN_ENV, "").strip()
    if not token:
        logger.info("inventory_expense: notice skipped -- no Telegram token configured")
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text},
            timeout=30,
        )
    except Exception:
        logger.exception("inventory_expense: notice failed")


# --------------------------------------------------------------------------- claim / release


def _today() -> int:
    """The status date ``telegram_raw_log.add_record`` stamps into chat-log col L."""
    return int(datetime.now(timezone.utc).strftime("%Y%m%d"))


def _ses_rows() -> list:
    return sheets.get_values(OPS_SHEET_ID, f"{_q(SES_TAB)}!A:N") or []


def _ses_row_for(update_id: str) -> tuple[int, list] | tuple[None, None]:
    """The SES row (1-based) carrying ``update_id`` in col A, last match wins."""
    rows = _ses_rows()
    for i in range(len(rows) - 1, 0, -1):
        if _s(_cell(rows[i], SES_UPDATE_ID)) == update_id:
            return i + 1, rows[i]
    return None, None


def _set(row: int, col: str, value: object) -> None:
    sheets.batch_update(OPS_SHEET_ID, [{"range": f"{_q(SES_TAB)}!{col}{row}", "values": [[value]]}])


def claim(meta: IntakeMeta) -> None:
    """Append the SES row -- the col-K hash Apps Script dedupes on -- before the intake row."""
    expense = parse(meta.text)
    if expense is None:
        raise NotApplicable("not a parseable expense event; Apps Script ignores it too")
    if not meta.contributor_name:
        raise NotApplicable("no signature-verified reporter; Apps Script resolves the key itself")
    key = hash_key(meta.message_id, expense.dao_member_name, _today())
    if any(_s(_cell(r, SES_HASH)).lstrip("'") == key for r in _ses_rows()[1:]):
        raise NotApplicable(f"hash {key} is already scored")
    sheets.append_row_raw(
        OPS_SHEET_ID, f"{_q(SES_TAB)}!A:N", ses_row(meta, expense, _today(), key, CLAIMED)
    )


def release(meta: IntakeMeta) -> None:
    """Blank OUR un-booked SES row so Apps Script scores the event; never a booked one."""
    row, values = _ses_row_for(meta.update_id)
    if row is None:
        logger.warning("inventory_expense: no SES row to release for %s", meta.update_id)
        return
    if _s(_cell(values, SES_LEDGER_ROW)) or _s(_cell(values, SES_STATUS)) != CLAIMED:
        logger.info("inventory_expense: SES row %s is resolved -- not releasing it", row)
        return
    sheets.batch_update(
        OPS_SHEET_ID, [{"range": f"{_q(SES_TAB)}!A{row}:N{row}", "values": [[""] * SES_WIDTH]}]
    )


def open_claims() -> list[str]:
    """KAN-312: update ids of SES rows still carrying the claim marker."""
    return [
        _s(_cell(r, SES_UPDATE_ID))
        for r in _ses_rows()[1:]
        if _s(_cell(r, SES_STATUS)) == CLAIMED and _s(_cell(r, SES_UPDATE_ID))
    ]


# --------------------------------------------------------------------------- handle


@dataclass
class Plan:
    outcome: str = ""
    status: str = ""
    reason: str = ""
    ledger: str = ""
    ledger_row: int | None = None
    refused: str = ""
    details: dict = field(default_factory=dict)


def _chat_row(message_id: str) -> list | None:
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!D:D") or []
    for i in range(len(rows) - 1, 0, -1):
        if _s(_cell(rows[i], 0)) == message_id:
            got = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A{i + 1}:T{i + 1}") or [[]]
            return got[0]
    return None


def handle(ctx: NativeContext) -> Plan:
    """Score, authorize, book and announce one claimed expense."""
    expense = parse(ctx.text)
    if expense is None:
        raise NotApplicable("not a parseable expense event")
    if ctx.dry_run:
        return Plan(outcome="DRY_RUN", ledger=ledger_name_for(expense, expense.target_ledger))
    if ctx.intake is None:
        raise RuntimeError("inventory_expense: no intake meta -- nothing claimed to complete")
    row, ses = _ses_row_for(ctx.intake.update_id)
    if row is None:
        raise RuntimeError(f"inventory_expense: claimed SES row for {ctx.intake.update_id} is gone")
    if _s(_cell(ses, SES_STATUS)) != CLAIMED:
        return Plan(outcome="DUPLICATE", status=_s(_cell(ses, SES_STATUS)))
    chat = _chat_row(ctx.intake.message_id)
    if chat is None:
        raise RuntimeError(f"inventory_expense: intake row {ctx.intake.message_id} not found")
    # The claim predicted the intake row's status date; a midnight crossing between the
    # two would give Apps Script a different hash. Hand the event back rather than book it.
    if _s(_cell(chat, CL_STATUS_DATE)) != _s(_cell(ses, 6)):
        raise RuntimeError("inventory_expense: intake status date differs from the claim's")
    key = _s(_cell(ses, SES_HASH)).lstrip("'")
    status, reason = processing_status(chat, _s(_cell(ses, 4)), expense.dao_member_name)
    plan = Plan(status=status, reason=reason)
    if status == UNAUTHORIZED:
        _set(row, "N", UNAUTHORIZED)
        plan.outcome = "UNAUTHORIZED"
        logger.info("inventory_expense: SES row %s unauthorized -- %s", row, reason)
        return plan

    target = resolve_target(ledger_name_for(expense, _s(_cell(ses, 12))))
    plan.ledger = target.name
    booked = existing_ledger_row(target, key)
    if booked is None:
        entry = ledger_row(ses, expense, key, target.managed)
        plan.refused = strict_refusal(target, entry)
        if plan.refused:
            logger.warning("inventory_expense: SES row %s not booked -- %s", row, plan.refused)
        else:
            booked = book(target, entry)
    plan.ledger_row = booked
    updates = [{"range": f"{_q(SES_TAB)}!N{row}", "values": [[AUTHORIZED]]}]
    if booked:
        updates.append({"range": f"{_q(SES_TAB)}!L{row}", "values": [[booked]]})
    sheets.batch_update(OPS_SHEET_ID, updates)
    plan.outcome = "PROCESSED" if booked else "NOT_BOOKED"
    ses = list(ses) + [""] * (SES_WIDTH - len(ses))
    notify(notification(ses, row, booked))
    return plan


def dedupe_key(text: str) -> str:
    """A stable non-PII id for the shadow log: the signed Request Transaction ID."""
    m = re.search(r"Request Transaction ID:\s*(\S+)", text or "")
    return m.group(1) if m else ""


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
