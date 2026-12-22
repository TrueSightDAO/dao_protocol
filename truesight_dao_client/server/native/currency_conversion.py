#!/usr/bin/env python3
"""[KAN-304] [CURRENCY CONVERSION EVENT] native port.

Python port of ``parseAndProcessCurrencyConversionLogs`` / ``processNewCurrencyConversions``
in tokenomics
``google_app_scripts/1orWgdGckts55owiYOysR_y4sde52T_eUmrtDGAEkb4YV5DlUfJ0JZC5J/CurrencyConversion.js``
(845 lines).

Cron coexistence: WHICH marker, and why it is that marker
========================================================
The Apps Script cron has TWO readers that can notice the same submission, so a claim has
to satisfy both or the cron replays an event Edgar already booked:

1. ``CurrencyConversion.js:371`` -- ``if (row[CC_STATUS_COL] !== 'NEW') continue;`` with
   ``CC_STATUS_COL = 13`` (col N) declared at ``CurrencyConversion.js:75``. THE row gate:
   any status other than the literal ``'NEW'`` makes the processing cron skip the row.
   **This is the marker this module claims.**
2. ``CurrencyConversion.js:597`` -- ``currencyConversionRecordExists(updateId, messageId)``
   (defined :252-268, scanning cols A+B of the ``Currency Conversion`` tab) gates the
   ingest append at ``:312``. A row already carrying this submission's update id +
   message id makes GAS's own ingest a no-op, so no second intake row can be minted.

Both readers key off the SAME artefact -- the ``Currency Conversion`` intake row. So
:func:`claim` appends that row itself with ``Status = EDGAR CLAIMED``: one marker that
silences both readers, and a value the :371 filter provably skips (it is not ``'NEW'``).
:func:`release` resets that cell to the literal ``'NEW'``, handing the row back to the
Apps Script cron exactly as GAS's own ingest would have left it.

Ledger writes (checklist item 4)
================================
GAS appends both legs -- ``transactionsSheet.appendRow(debitRow)`` at :484 and
``appendRow(creditRow)`` at :499 -- i.e. values.append, never a positional batch_update
at a computed row. The only computed-row writes are number-FORMAT masks on column D
(:492, :505); they are not value writes. Amounts are ``Number()``-coerced behind a
``Number.isFinite`` guard (:466-470), and GAS asserts the append actually grew the sheet
(:479-488, :503) -- the 2026-05-11 defect was status=PROCESSED with ledger_lines
'3297,3297' while the target sheet was untouched. All three are mirrored here.

handle() outcomes -- nothing may leave the claim and do nothing (item 2)
=======================================================================
Every path either writes what GAS writes for that outcome, or RAISES so the runner's
``_release`` hands the event back to Apps Script.

============================  ===============================  ======================
outcome                       GAS                              here
============================  ===============================  ======================
amounts/currencies invalid    FAILED (:395, :401)              FAILED, same cell
source == target currency     FAILED (:401)                    FAILED, same cell
Conversion Date not yyyyMMdd  chat-log fallback (:604-608)     raises -> release
managed-ledger submission     validated vs Ledger Listing      raises -> release
target tab missing            FAILED (:440)                    raises -> release
append did not grow the tab   FAILED (:522)                    raises -> release
Request Tx ID already in tab  PROCESSED + lines (:457-461)     same, outcome DUPLICATE
row already PROCESSED/FAILED  skipped (:371)                   nothing written, NOTHING
                                                               released (:func:`release`)
happy path                    2 appends, PROCESSED (:484-516)  same
anything else unexpected      FAILED (:522)                    raises -> release
============================  ===============================  ======================

``release()`` is the undo of ``claim()``, not a reset button. It only ever resets a row
that is still ``EDGAR CLAIMED`` -- a row ``handle()`` already resolved (PROCESSED, or
FAILED, which is GAS's own terminal outcome) is never put back to ``'NEW'``, because that
would re-expose an already-booked event to the Apps Script cron and double-post it
(#236/#239). A row already at ``'NEW'`` is a no-op, so release is idempotent.

Still released to Apps Script (each RAISES so the cron keeps the work), tracked as the
PR #241 follow-up tickets: the managed-ledger branch (validation against the Shipment
Ledger Listing + the 6-column ``Transactions`` legs), the :604-608 chat-log status-date
fallback for a non-8-digit Conversion Date, the signature->name FALLBACK lookup (:589
``findContributorByDigitalSignature``) for a caller that passes no verified name, and the
canonical-currency list fetch (:88 currencies.json -- :func:`parse` returns the raw
trimmed label and NEVER an upper-cased guess: see the 2026-09-18 'BRAZILIAN REIS'
incident at :79-87).
"""

from __future__ import annotations

import time
import json
import urllib.request
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, register

logger = logging.getLogger("dao_protocol.native.currency_conversion")

FLOW = "currency_conversion"
TAG = "[CURRENCY CONVERSION EVENT]"
# The GAS webhook action, and the cron function that backstops it.
GAS_ACTION = "parseAndProcessCurrencyConversionLogs"
GAS_PROCESSOR = "processNewCurrencyConversions"
CLAIMED_BY = "Edgar native (KAN-304)"

# Ops spreadsheet == GAS TELEGRAM_LOGS_URL.
OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
CHAT_LOGS_TAB = "Telegram Chat Logs"
INTAKE_TAB = "Currency Conversion"

# Main ledger == GAS OFFCHAIN_LEDGER_URL (:58).
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
OFFCHAIN_TAB = "offchain transactions"
TRANSACTIONS_TAB = "Transactions"  # managed-ledger tab

# Chat-log columns (the shared TELEGRAM_* consts the sibling GAS scripts declare).
CL_UPDATE_ID_COL = 0  # A
CL_MESSAGE_ID_COL = 3  # D
CL_MESSAGE_COL = 6  # G
CL_STATUS_DATE_COL = 9  # J

# Status vocabulary. GAS acts on the literal 'NEW' and nothing else (:371).
STATUS_NEW = "NEW"
STATUS_PROCESSED = "PROCESSED"  # :509
STATUS_FAILED = "FAILED"  # :522, :395, :401, :426, :440
STATUS_CLAIMED = "EDGAR CLAIMED"  # NOT 'NEW' -> the :371 filter skips the row

# Currency Conversion intake tab, 0-based (the CC_* block, :62-76).
CC_UPDATE_ID_COL = 0  # A  Telegram Update ID
CC_MESSAGE_ID_COL = 1  # B  Telegram Message ID
CC_LOG_MESSAGE_COL = 2  # C  the full event text
CC_REPORTER_NAME_COL = 3  # D  Reporter Name (validated via signature)
CC_WAREHOUSE_MANAGER_COL = 4  # E  Entity for BOTH legs
CC_LEDGER_NAME_COL = 5  # F
CC_LEDGER_URL_COL = 6  # G  empty for offchain
CC_SOURCE_CURRENCY_COL = 7  # H
CC_SOURCE_AMOUNT_COL = 8  # I
CC_TARGET_CURRENCY_COL = 9  # J
CC_TARGET_AMOUNT_COL = 10  # K
CC_CONVERSION_DATE_COL = 11  # L  yyyyMMdd
CC_DESCRIPTION_COL = 12  # M
CC_STATUS_COL = 13  # N  <- the dedupe marker the cron filters on (:75, :371)
CC_LEDGER_LINES_COL = 14  # O  "debitRow,creditRow", TEXT format (:510-516)
INTAKE_WIDTH = 15

_ASSETS = "Assets"


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> str:
    return str(row[idx]).strip() if 0 <= idx < len(row) and row[idx] is not None else ""


def _num(raw: object) -> float:
    """Sheets hands numbers back as strings -- parseFloat, and None when unparseable."""
    text = str(raw if raw is not None else "").replace(",", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_message(raw: str) -> str:
    """CRLF / unicode dashes / NBSP -> what the Apps Script line regexes expect."""
    m = str(raw or "")
    m = re.sub(r"^\ufeff", "", m)
    m = m.replace("\r\n", "\n").replace("\r", "\n")
    m = re.sub(r"[\u2013\u2014\u2212\u2010\u2011]", "-", m)
    return m.replace("\u00a0", " ")


def _first(text: str, pattern: str) -> str:
    m = re.search(pattern, text, re.IGNORECASE)
    return m.group(1).strip() if m else ""


@dataclass
class Event:
    """One [CURRENCY CONVERSION EVENT], parsed with the GAS regexes (:173-246)."""

    ledger_name: str = ""
    ledger_url: str = ""
    warehouse_manager: str = ""
    source_currency: str = ""
    source_amount: float | None = None
    target_currency: str = ""
    target_amount: float | None = None
    implied_rate: str = ""
    conversion_date: str = ""
    description: str = ""
    attached_filename: str = ""
    file_location: str = ""
    digital_signature: str = ""
    request_transaction_id: str = ""

    @property
    def offchain(self) -> bool:
        """True for a Main Ledger submission -- no Ledger URL, or Ledger: offchain."""
        return self.ledger_name.lower() == "offchain" or not self.ledger_url  # :413-416


# ============================================================================
# B3 -- canonical currency labels (``canonicalizeCurrency_``, :84-135)
# ============================================================================
CANONICAL_CURRENCIES_URL = (
    "https://raw.githubusercontent.com/TrueSightDAO/agroverse-inventory/main/currencies.json"
)
CANONICAL_CURRENCIES_CACHE_KEY = "canonical_currencies_v1"
CANONICAL_CURRENCIES_TTL = 3600  # :109 -- GAS script cache, 1 hour
_CANONICAL_CACHE: dict = {}


class CanonicalCurrencyUnavailable(RuntimeError):
    """The canonical list could not be fetched. RAISED, not swallowed."""


def _fetch_canonical_currencies() -> list:
    """GET currencies.json. Raises on any non-200 -- see :func:`canonicalize_currency`."""
    req = urllib.request.Request(CANONICAL_CURRENCIES_URL, headers={"User-Agent": "dao_protocol"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        status = getattr(resp, "status", 200)
        if status != 200:  # :99-105
            raise RuntimeError(f"canonical currencies fetch returned HTTP {status}")
        data = json.loads(resp.read().decode("utf-8"))
    arr = data if isinstance(data, list) else data.get("currencies", [])  # :101
    return [str(x).strip() for x in arr if str(x).strip()]  # :102


def canonical_currencies(now=None) -> list:
    """The canonical list, cached for an hour (:90-111)."""
    t = time.time() if now is None else float(now)
    hit = _CANONICAL_CACHE.get("list")
    if hit is not None and (t - float(_CANONICAL_CACHE.get("at", 0.0))) < CANONICAL_CURRENCIES_TTL:
        return hit
    items = _fetch_canonical_currencies()
    _CANONICAL_CACHE["list"] = items
    _CANONICAL_CACHE["at"] = t
    return items


def canonicalize_currency(raw, now=None) -> str:
    """``canonicalizeCurrency_`` (:121-135) -- case-insensitive exact match against the
    canonical list. An unmatched value is returned raw-trimmed and NEVER upper-cased:
    upper-casing mints a distinct label and splits the case-sensitive 'off chain asset
    balance' rollup (the 2026-09-18 'BRAZILIAN REIS' incident, :84-87).

    Deviation from GAS, per Envoy review B3: GAS logs a fetch failure and stores the raw
    label. Here a fetch failure RAISES so the runner releases the event to Apps Script
    instead of writing an un-canonicalised label onto a real ledger row.
    """
    trimmed = str("" if raw is None else raw).strip()
    if not trimmed:  # :123 -- no fetch for a blank cell
        return trimmed
    try:
        items = canonical_currencies(now)
    except Exception as exc:
        raise CanonicalCurrencyUnavailable(
            f"canonical currency list unavailable, refusing to write {trimmed!r}: {exc}"
        ) from exc
    low = trimmed.lower()  # :126-129
    for item in items:
        if str(item).lower() == low:
            return str(item)
    logger.warning(  # :130
        'Currency "%s" is not in the canonical list; storing raw value (no case change).',
        trimmed,
    )
    return trimmed


def parse(text: str) -> Event:
    """Same fields from the same regexes as ``parseCurrencyConversionMessage``."""
    m = normalize_message(text)
    return Event(
        ledger_name=_first(m, r"-\s+Ledger:\s*([^\n]+)"),
        # [ \t]* (not \s*) so an EMPTY Ledger URL matches '' instead of eating the
        # next line -- the DApp emits the field blank for Main Ledger submissions (:198).
        ledger_url=_first(m, r"-\s+Ledger URL:[ \t]*([^\n]*)"),
        warehouse_manager=_first(m, r"-\s+Warehouse Manager:\s*([^\n]+)"),
        source_currency=_first(m, r"-\s+Source Currency:\s*([^\n]+)"),
        source_amount=_num(_first(m, r"-\s+Source Amount:\s*\$?([0-9,]*\.?[0-9]+)")),
        target_currency=_first(m, r"-\s+Target Currency:\s*([^\n]+)"),
        target_amount=_num(_first(m, r"-\s+Target Amount:\s*\$?([0-9,]*\.?[0-9]+)")),
        implied_rate=_first(m, r"-\s+Implied Rate:\s*([^\n]+)"),
        conversion_date=_first(m, r"-\s+Conversion Date:\s*([^\n]+)"),
        description=_first(m, r"-\s+Description:\s*([^\n]+)"),
        attached_filename=_first(m, r"-\s+Attached Filename:\s*([^\n]+)"),
        file_location=_first(m, r"-\s+Destination Currency Conversion File Location:\s*([^\n]+)"),
        digital_signature=_first(
            m, r"My Digital Signature:\s*([\s\S]*?)(?:\n\s*Request Transaction ID:|$)"
        ),
        request_transaction_id=_first(m, r"Request Transaction ID:\s*([^\n]+)"),
    )


def extract_request_transaction_id(message: str) -> str:
    """``extractRequestTransactionId_`` (:138-141)."""
    return _first(normalize_message(message), r"Request Transaction ID:\s*([^\n]+)")


@dataclass
class Leg:
    """One ledger leg: the exact row GAS appends."""

    spreadsheet_id: str
    tab: str
    values: list


@dataclass
class Plan:
    event: Event
    outcome: str = ""  # \"\" | DRY_RUN | PROCESSED | DUPLICATE | FAILED | UNSUPPORTED
    description: str = ""
    legs: list = field(default_factory=list)
    refused: str = ""
    unsupported: str = ""
    ledger_lines: str = ""
    generated_at: str = ""


def build_plan(event: Event, text: str, now: str, reporter: str = "") -> Plan:
    """Decide what this event becomes. Pure -- reads nothing, writes nothing."""
    plan = Plan(event=event, description=text, generated_at=now)

    # :395 / :401 -- an unusable row is marked FAILED, never left at 'NEW'.
    if not event.source_currency or not event.target_currency:
        plan.refused = "Invalid amounts/currencies"
        return plan
    if not event.source_amount or event.source_amount <= 0:
        plan.refused = "Invalid amounts/currencies"
        return plan
    if not event.target_amount or event.target_amount <= 0:
        plan.refused = "Invalid amounts/currencies"
        return plan
    if event.source_currency == event.target_currency:
        plan.refused = f"Source and target currencies must differ (got {event.source_currency})"
        return plan
    if not re.fullmatch(r"\d{8}", event.conversion_date or ""):
        # :604-608 falls back to the Telegram chat-log status date; not ported, so the
        # claim is released rather than guessing a date onto a real ledger row.
        plan.unsupported = "Conversion Date is not yyyyMMdd (chat-log fallback not ported)"
        return plan
    if not event.offchain:
        plan.unsupported = "managed-ledger validation is not ported (KAN-304 follow-up)"
        return plan

    # :466-470 -- Number() + finiteness. A text-typed amount silently drops out of
    # every SUM on the destination tab (offchain transactions row 2811).
    debit = float(event.source_amount) * -1
    credit = float(event.target_amount)
    if debit != debit or credit != credit:
        plan.refused = "Non-numeric amount"

    # :387 / :612 -- warehouseManager || reporterName. Older submissions carry no
    # Warehouse Manager; dropping them would lose the debit/credit holder entirely.
    warehouse = (event.warehouse_manager or reporter or "").strip()
    # :475-477 / :496-498 -- managed 'Transactions' has 6 cols (Category="Assets"),
    # Main Ledger 'offchain transactions' has 5 (no Category).
    plan.legs = [
        Leg(
            MAIN_LEDGER_ID,
            OFFCHAIN_TAB,
            [event.conversion_date, text, warehouse, debit, event.source_currency],
        ),
        Leg(
            MAIN_LEDGER_ID,
            OFFCHAIN_TAB,
            [event.conversion_date, text, warehouse, credit, event.target_currency],
        ),
    ]
    return plan


def _intake_rows() -> list:
    return sheets.get_values(OPS_SHEET_ID, f"{_q(INTAKE_TAB)}!A:O") or []


def _intake_row_for(update_id: str, message_id: str) -> int | None:
    """The intake row for this submission -- the pair GAS dedupes on (:263-264)."""
    want_u = str(update_id or "").strip()
    want_m = str(message_id or "").strip()
    if not want_u and not want_m:
        return None
    for i, row in enumerate(_intake_rows()):
        if not i:
            continue
        if _cell(row, CC_UPDATE_ID_COL) == want_u and _cell(row, CC_MESSAGE_ID_COL) == want_m:
            return i + 1
    return None


def _set_status(row: int, status: str) -> None:
    """Flip the intake row's Status cell. The row is RESOLVED (scanned), not computed."""
    sheets.batch_update(
        OPS_SHEET_ID,
        [{"range": f"{_q(INTAKE_TAB)}!N{row}", "values": [[status]]}],
    )


def _row_reporter(row: int) -> str:
    """What column D currently holds for this intake row ("" when blank/out of range)."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(INTAKE_TAB)}!A:O") or []
    if row < 1 or row > len(rows):
        return ""
    return _cell(rows[row - 1], CC_REPORTER_NAME_COL)


def _fill_reporter(row: int, name: str) -> None:
    """Write the contributor name Edgar already VERIFIED into column D (review B2).

    Apps Script resolves the reporter from the digital signature itself at :589; Edgar has
    already authenticated the signer, so the name is passed through and never re-derived.
    A blank name, or a cell that already holds one, is left alone -- this only fills a hole.
    """
    if not name or _row_reporter(row):
        return
    sheets.batch_update(OPS_SHEET_ID, [{"range": f"{_q(INTAKE_TAB)}!D{row}", "values": [[name]]}])


def _intake_row_values(event: Event, text: str, meta: IntakeMeta, status: str) -> list:
    """Exactly GAS's ``rowToAppend`` (:294-310), with our claim status in col N."""
    return [
        meta.update_id,
        meta.message_id,
        text,
        str(meta.contributor_name or "").strip(),  # D the VERIFIED reporter (review B2)
        event.warehouse_manager or str(meta.contributor_name or "").strip(),  # :612
        event.ledger_name,
        event.ledger_url,
        event.source_currency,
        event.source_amount,
        event.target_currency,
        event.target_amount,
        event.conversion_date,
        event.description,
        status,
        "",
    ]


def _set_ledger_lines(row: int, lines: str) -> None:
    """Write the audit line numbers as RAW text, mirroring GAS's setNumberFormat('@').

    :510-516 -- '3298,3299' written USER_ENTERED lands as the number 32983299 under en-US
    thousands-separator parsing, and the audit row stops pointing at recoverable lines.
    """
    sheets.update_cell_raw(OPS_SHEET_ID, f"{_q(INTAKE_TAB)}!O{row}", lines)


def _row_status(row: int) -> str:
    """Status cell (col N) of a 1-based intake row."""
    rows = _intake_rows()
    if not 0 < row <= len(rows):
        return ""
    return _cell(rows[row - 1], CC_STATUS_COL)


def claim(meta: IntakeMeta) -> None:
    """Publish the :371 marker BEFORE any ledger write.

    Appending the intake row ourselves is what makes the claim cover BOTH cron readers:
    :597 (``currencyConversionRecordExists``, keyed on update id + message id) then makes
    GAS's own ingest a no-op, and :371 skips the row because its status is not the literal
    ``'NEW'``. When GAS's own ingest already minted the row and left it at ``'NEW'`` the
    cron can still pick it up, so in THAT case the claim is the cell flip. Anything we
    cannot parse is RAISED, which leaves the event to Apps Script.
    """
    event = parse(meta.text)
    # :205/:211 -- GAS stores the CANONICAL label in the intake row.
    event.source_currency = canonicalize_currency(event.source_currency)
    event.target_currency = canonicalize_currency(event.target_currency)
    plan = build_plan(event, meta.text, _now_iso())
    if plan.refused:
        raise RuntimeError(
            f"currency_conversion: refusing to claim an unusable row -- {plan.refused}"
        )
    if plan.unsupported:
        raise RuntimeError(f"currency_conversion: {plan.unsupported}")
    row = _intake_row_for(meta.update_id, meta.message_id)
    if row is not None:
        status = _row_status(row)
        if status == STATUS_NEW:
            # GAS's ingest got there first and left it 'NEW' -- the cron would still take
            # it. Flip the cell: that IS the claim (CurrencyConversion.js:371).
            _set_status(row, STATUS_CLAIMED)
            logger.info("currency_conversion: flipped GAS row %s NEW -> CLAIMED", row)
        else:
            logger.info(
                "currency_conversion: intake row %s for %s already %r -- nothing to claim",
                row,
                meta.update_id,
                status,
            )
        return
    sheets.append_row_raw(
        OPS_SHEET_ID,
        f"{_q(INTAKE_TAB)}!A:O",
        _intake_row_values(event, meta.text, meta, STATUS_CLAIMED),
    )


def release(meta: IntakeMeta) -> None:
    """Hand the row back to the Apps Script cron -- but ONLY our own un-finished claim.

    Release is the undo of :func:`claim`, not a reset button. A row ``handle()`` already
    resolved (PROCESSED, or FAILED, which is GAS's own terminal outcome at :395/:401/:426/
    :440) must NEVER go back to ``'NEW'``: that would re-expose an already-booked event to
    the cron and double-post it (#236/#239). So only STATUS_CLAIMED is releasable, and a
    row that is already NEW is a no-op (release is idempotent).
    """
    row = _intake_row_for(meta.update_id, meta.message_id)
    if row is None:
        logger.warning("currency_conversion: no intake row to release for %s", meta.update_id)
        return
    status = _row_status(row)
    if status == STATUS_NEW:
        return
    if status != STATUS_CLAIMED:
        logger.info(
            "currency_conversion: NOT releasing row %s -- status is %r, already resolved "
            "by handle(); un-marking it would re-expose a booked event to the cron",
            row,
            status,
        )
        return
    _set_status(row, STATUS_NEW)


def find_existing_ledger_lines(spreadsheet_id: str, tab: str, request_id: str) -> str:
    """``findExistingLedgerLines_`` (:149-164) -- col B Description already cites this id."""
    if not request_id:
        return ""
    rows = sheets.get_values(spreadsheet_id, f"{_q(tab)}!B:B") or []
    hits = [str(i + 1) for i, row in enumerate(rows) if i and request_id in _cell(row, 0)]
    return ",".join(hits)


# --------------------------------- ledger append eligibility (Envoy review B1, 2026-12-21)
# A target column's OWN data-validation rule decides what we may write -- there is no
# static allowlist here on purpose, so a governor tightening or loosening a column is
# picked up with no code change:
#   strict == true   Sheets REJECTS any value outside the list. GAS's setValues/appendRow
#                    then leaves a HALF-WRITTEN A:B row that retries on every run, and
#                    append_row_raw (valueInputOption=RAW) would instead slip an unlisted
#                    entity past the validator entirely -- neither is acceptable, so the
#                    leg is REFUSED before anything is written.
#   strict unset     Sheets only WARNS and stores the value (that is how the Main Ledger's
#                    'offchain transactions' C and E are configured). Refusing there DROPS
#                    a conversion Apps Script would have booked, so write the row and log
#                    a warning.
# Measured live 2026-12-21: the shipment ledgers' Transactions!C/E/F are strict (against
# Entities!A and States!A/C); the Main Ledger's offchain C/E are not.
STRICT_COLON = "column's data validation is STRICT"


@dataclass(frozen=True)
class ColumnRule:
    """One column's allowlist validation: where the list lives, and whether it is strict."""

    source_tab: str
    source_range: str
    strict: bool


def _split_source(source: str) -> tuple[str, str]:
    """``=Entities!$A$2:$A$1745`` / ``='Contributors contact information'!$A$4:$A$1218``."""
    tab, _, rng = source.lstrip("=").partition("!")
    return tab.strip().strip("'"), rng.replace("$", "")


def _column_rule(spreadsheet_id: str, tab: str, col: int, cache: dict) -> ColumnRule | None:
    """The allowlist rule on one target column, or None when the column has none."""
    key = ("rule", spreadsheet_id, tab, col)
    if key in cache:
        return cache[key]
    cache[key] = None
    dv = sheets.column_data_validation(spreadsheet_id, tab, col)
    cond = (dv or {}).get("condition") or {}
    if cond.get("type") != "ONE_OF_RANGE":
        return None  # no rule, or a rule that is not an allowlist (numbers/dates/text)
    source = ((cond.get("values") or [{}])[0] or {}).get("userEnteredValue") or ""
    src_tab, src_range = _split_source(str(source))
    if src_tab and src_range:
        cache[key] = ColumnRule(src_tab, src_range, bool((dv or {}).get("strict")))
    return cache[key]


def _allowed(spreadsheet_id: str, rule: ColumnRule, cache: dict) -> set[str]:
    """The values the rule's source range allows, read once per handle() call."""
    key = ("list", spreadsheet_id, rule.source_tab, rule.source_range)
    if key not in cache:
        rows = sheets.get_values(spreadsheet_id, f"{_q(rule.source_tab)}!{rule.source_range}")
        cache[key] = {_cell(row, 0) for row in (rows or []) if _cell(row, 0)}
    return cache[key]


def check_leg(leg: Leg, cache: dict | None = None) -> tuple[str, list[str]]:
    """``(refusal, warnings)`` for one leg against its target columns' LIVE rules."""
    cache = {} if cache is None else cache
    warnings: list[str] = []
    for col, raw in enumerate(leg.values):
        value = str(raw if raw is not None else "").strip()
        if not value:
            continue  # a blank cell is not validated
        rule = _column_rule(leg.spreadsheet_id, leg.tab, col, cache)
        if rule is None or value in _allowed(leg.spreadsheet_id, rule, cache):
            continue
        letter = chr(ord("A") + col)
        detail = (
            f"{leg.tab} col {letter}: {value!r} is not in "
            f"{rule.source_tab}!{rule.source_range} on that spreadsheet"
        )
        if rule.strict:
            return (
                f"{detail} -- that {STRICT_COLON}, so the write would be rejected (Apps "
                f"Script leaves a half-written A:B row and retries every run); this leg "
                f"is refused before it is written"
            ), warnings
        warnings.append(
            f"{detail} -- that column's validation is NOT strict, so Sheets stores the "
            f"value with a warning; writing it anyway"
        )
    return "", warnings


def check_legs(plan: Plan, cache: dict | None = None) -> None:
    """Refuse the plan on a STRICT mismatch; log a warning on a non-strict one."""
    cache = {} if cache is None else cache
    for leg in plan.legs:
        refusal, warnings = check_leg(leg, cache)
        for text in warnings:
            logger.warning("currency_conversion: %s", text)
        if refusal:
            plan.refused = refusal
            return


def _append_leg_verified(leg: Leg) -> int:
    """Append one leg and assert the tab actually grew (:479-488, :503).

    The 2026-05-11 defect: status PROCESSED with ledger_lines '3297,3297' while the target
    sheet was untouched -- a silent permission failure booked as success.
    """
    before = len(sheets.get_values(leg.spreadsheet_id, f"{_q(leg.tab)}!A:A") or [])
    sheets.append_row_raw(
        leg.spreadsheet_id, f"{_q(leg.tab)}!A:{'F' if len(leg.values) > 5 else 'E'}", leg.values
    )
    after = len(sheets.get_values(leg.spreadsheet_id, f"{_q(leg.tab)}!A:A") or [])
    if after <= before:
        raise RuntimeError(
            f"append_row_raw did not grow {leg.tab} -- last row stayed at {before}. "
            "Possible silent permission failure on the destination ledger."
        )
    return after


def handle(ctx: NativeContext) -> Plan:
    """Compute the plan; in write mode append both legs and complete the intake row."""
    event = parse(ctx.text)
    # :205/:211 -- canonicalizeCurrency_ runs BEFORE any write.
    event.source_currency = canonicalize_currency(event.source_currency)
    event.target_currency = canonicalize_currency(event.target_currency)
    plan = build_plan(
        event,
        ctx.text,
        _now_iso(),
        reporter=str(ctx.intake.contributor_name or "").strip() if ctx.intake else "",
    )
    if plan.unsupported:
        raise RuntimeError(f"currency_conversion: {plan.unsupported}")
    # Never append a row the target column's STRICT data validation would reject, and
    # warn on a non-strict mismatch (Envoy review B1). Runs before the dry-run return too,
    # so a dry run REPORTS the refusal instead of claiming the legs are writable.
    check_legs(plan)
    if ctx.dry_run:
        plan.outcome = "DRY_RUN"
        return plan
    if ctx.intake is None:
        raise RuntimeError(
            "currency_conversion: no intake meta -- refusing to write legs with no "
            "resolvable intake row to flip (the claim would be held and dropped)"
        )
    row = _intake_row_for(ctx.intake.update_id, ctx.intake.message_id)
    if row is None:
        raise RuntimeError(f"currency_conversion: intake row for {ctx.intake.update_id} vanished")
    _fill_reporter(row, ctx.intake.contributor_name or "")
    current = _row_status(row)
    if current in (STATUS_PROCESSED, STATUS_FAILED):
        # Somebody already resolved this submission -- a prior Edgar run, or the Apps
        # Script cron. Nothing to write, and NOTHING to release: flipping it back to
        # 'NEW' would re-expose a booked event (#236/#239).
        plan.outcome = "DUPLICATE"
        logger.info(
            "currency_conversion: row %s is already %r -- nothing to write, nothing to release",
            row,
            current,
        )
        return plan
    if plan.refused:
        # :395/:401 -- mirror GAS's write for this outcome rather than do nothing.
        plan.outcome = "FAILED"
        _set_status(row, STATUS_FAILED)
        logger.info("currency_conversion: row %s FAILED -- %s", row, plan.refused)
        return plan

    # :457-461 -- belt: this event's Request Transaction ID is already in the target tab,
    # so the pair was written by a prior run (or a duplicate intake row). Do not re-append.
    existing = find_existing_ledger_lines(
        MAIN_LEDGER_ID,
        OFFCHAIN_TAB,
        event.request_transaction_id or extract_request_transaction_id(ctx.text),
    )
    if existing:
        plan.ledger_lines = existing
        plan.outcome = "DUPLICATE"
        _set_status(row, STATUS_PROCESSED)
        _set_ledger_lines(row, existing)
        logger.info("currency_conversion: row %s already at line(s) %s; skipping", row, existing)
        return plan

    lines = []
    for leg in plan.legs:
        lines.append(str(_append_leg_verified(leg)))
    plan.ledger_lines = ",".join(lines)
    plan.outcome = "PROCESSED"
    _set_status(row, STATUS_PROCESSED)
    _set_ledger_lines(row, plan.ledger_lines)
    logger.info("currency_conversion: row %s PROCESSED, lines %s", row, plan.ledger_lines)
    return plan


def dedupe_key(text: str) -> str:
    """A stable NON-PII id for the shadow/parity join: the signed Request Transaction ID."""
    event = parse(text)
    return event.request_transaction_id or ""


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=OPS_SHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        replaces_actions=(GAS_ACTION,),
    )
)


# --------------------------------------------------------------- parity (checklist 7)


def _norm_cell(value: object) -> str:
    """Compare a Sheets cell with ours across the two writers' representations.

    Sheets hands back ``'100.00'``, ``'2026-12-21'``, a ``datetime`` for a typed date cell,
    or the float itself -- all of which GAS and this port can produce for the same field.
    """
    if isinstance(value, float):
        return f"{value:.8f}".rstrip("0").rstrip(".")
    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    try:
        return f"{float(text.replace(',', '')):.8f}".rstrip("0").rstrip(".")
    except ValueError:
        pass
    # typed date cell -> yyyyMMdd (the time part, when present, is not part of the key)
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})(?:[ T].*)?", text)
    return f"{m.group(1)}{m.group(2)}{m.group(3)}" if m else " ".join(text.split())


def compare_leg(planned: list, actual: list) -> list:
    """Field-by-field diff of one planned ledger row against the row GAS actually wrote.

    Returns [] when they agree. Column 1 (the log message) is compared whitespace-collapsed
    because the two writers can disagree on trailing newlines without changing meaning.
    """
    mismatches = []
    for idx, want in enumerate(planned):
        got = actual[idx] if idx < len(actual) else ""
        if _norm_cell(want) != _norm_cell(got):
            mismatches.append(f"col{idx + 1}: planned={want!r} gas={got!r}")
    return mismatches
