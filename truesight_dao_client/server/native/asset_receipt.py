#!/usr/bin/env python3
"""[ASSET RECEIPT EVENT] native in Edgar (KAN-305).

Port of ``tokenomics/google_app_scripts/asset_receipt_ingest/Code.gs``
``processAssetReceiptsFromTelegramChatLogs_`` (Code.gs:71). The GAS cron scans
'Telegram Chat Logs' col G for rows whose FIRST non-empty line carries the
[ASSET RECEIPT EVENT] tag, dedupes on Telegram Chat Logs col A (update_id)
against the 'Asset Receipts' audit tab -- ``loadKnownIds_`` (Code.gs:234), the
read is Code.gs:241 (``getRange(1, 1, lastRow, 7)``, col A is the key), the skip
is Code.gs:125 (``if (knownIds[updateId]) continue``) -- then, per event:

  1. creates a Currencies rate row (col A name, col B landed USD per unit)
     unless the currency is a "(Test ...)" currency -- the QA GUARD at
     Code.gs:178 skips the rate row and still writes the offchain leg;
  2. appends one POSITIVE leg to the main ledger's 'offchain transactions':
     A=now, B=description, C=fund handler, D=quantity, E=currency, G='N'
     (F left blank -- this is not a revenue row);
  3. writes the audit row that is also the dedupe key:
     [update_id, iso, currency, amount, fund_handler, offchain_row, status].

REFUSAL (new in this port; GAS never had it). The shipment ledgers' Transactions
cols C/E/F carry STRICT data validation against Entities/State (lesson
2026-12-21: a ``setValues`` that fails validation leaves a half-written A:B row
and retries every run). So the Fund Handler must be in the main ledger's
'Entities' tab, and a currency that already exists in 'Currencies' must carry a
non-empty State, BEFORE anything is written; otherwise the event is refused with
a 'REFUSED: ...' audit row and no ledger leg at all.

PARITY GAPS deliberately NOT ported in this PR (all three are read-side extras
that cannot be derived from the submission text alone):
  * ``findPairedContributionUnitCost_`` -- unit cost falls back to the landed
    cost in the description, then to the raw amount (Code.gs:~160-170);
  * ``fillEmptyCurrencyCells_`` -- col D/E fill-through on an existing
    Currencies row;
  * ``sortCurrencies_`` -- the GAS cron re-sorts the Currencies tab; a native
    writer only appends.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, register

logger = logging.getLogger("dao_protocol.native.asset_receipt")

FLOW = "asset_receipt"
TAG = "[ASSET RECEIPT EVENT]"
GAS_ACTION = "processAssetReceiptsFromTelegramChatLogs"

# Code.gs:36-41
OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
CHAT_LOGS_TAB = "Telegram Chat Logs"
AUDIT_TAB = "Asset Receipts"
CURRENCIES_TAB = "Currencies"
OFFCHAIN_TAB = "offchain transactions"
ENTITIES_TAB = "Entities"

CLAIMED_MARK = "CLAIMED: Edgar native (KAN-305)"
RELEASED_MARK = "RELEASED to Apps Script (KAN-305)"

AUDIT_HEADERS = [
    "Telegram Update ID",
    "Timestamp",
    "Currency",
    "Amount",
    "Fund Handler",
    "Offchain Row",
    "Status",
]

TEST_CURRENCY_RE = re.compile(r"(\(test| test | test$)", re.IGNORECASE)
LABEL_RE = re.compile(r"^-\s*([A-Za-z][A-Za-z0-9_\s()/-]*):\s*(.*)$")
_AMOUNT_RE = re.compile(r"[\d.]+")
LANDED_COST_RE = re.compile(r"landed cost[^0-9]*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
CONTINUATION_RE = re.compile(r"^\s{2,}\S")


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> str:
    return str(row[idx]).strip() if 0 <= idx < len(row) and row[idx] is not None else ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def first_non_empty_line(text: str) -> str:
    """The tag is anchored to the first non-empty line (Code.gs:~136).

    A bare substring search anywhere in the text false-matches e.g.
    [CONTRIBUTION EVENT] rows that merely mention the tag in prose.
    """
    for line in str(text or "").split("\n"):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def is_asset_receipt(text: str) -> bool:
    return TAG in first_non_empty_line(text)


@dataclass
class Event:
    """One parsed submission; mirrors parseAssetReceiptFields_ (Code.gs)."""

    currency: str = ""
    amount_raw: str = ""
    description: str = ""
    fund_handler: str = ""
    product_image: str = ""
    landing_page: str = ""

    @property
    def quantity(self) -> float | None:
        """Event 'Amount' is the QUANTITY of units received, not a USD price."""
        if not self.amount_raw:
            return None
        try:
            return float(self.amount_raw)
        except ValueError:
            return None


def parse(text: str) -> Event:
    """parseAssetReceiptFields_: label lines before the '--------' signature block."""
    event = Event()
    body = str(text or "").split("--------")[0]
    lines = body.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line or TAG in line:
            continue
        match = LABEL_RE.match(line)
        if not match:
            continue
        label = match.group(1).strip().lower()
        value = match.group(2).strip()
        if label == "currency":
            event.currency = value
        elif label == "amount":
            found = _AMOUNT_RE.search(value)
            event.amount_raw = found.group(0) if found else value
        elif label == "description":
            parts = [value]
            while i < len(lines) and CONTINUATION_RE.match(lines[i]):
                parts.append(lines[i].strip())
                i += 1
            event.description = "\n".join(parts)
        elif label == "fund handler":
            event.fund_handler = value
        elif label == "product image":
            event.product_image = value
        elif label == "landing page":
            event.landing_page = value
    return event


def is_test_currency(name: str) -> bool:
    """QA GUARD (Code.gs:178): a (Test ...) currency never gets a rate row."""
    return bool(TEST_CURRENCY_RE.search(str(name or "")))


def parse_landed_cost_from_description(text: str) -> float | None:
    match = LANDED_COST_RE.search(str(text or ""))
    return float(match.group(1)) if match else None


def _audit_rows() -> list:
    return sheets.get_values(OPS_SHEET_ID, f"{_q(AUDIT_TAB)}!A:G") or []


def known_update_ids() -> set[str]:
    """The GAS dedupe set: 'Asset Receipts' col A, header row skipped."""
    return {_cell(row, 0) for i, row in enumerate(_audit_rows()) if i and _cell(row, 0)}


def audit_row_for(update_id: str) -> int | None:
    """1-based sheet row of the audit entry for ``update_id``, or None."""
    want = str(update_id or "").strip()
    if not want:
        return None
    for i, row in enumerate(_audit_rows()):
        if i and _cell(row, 0) == want:
            return i + 1
    return None


def _tab_rows(tab: str) -> list:
    return sheets.get_values(MAIN_LEDGER_ID, f"{_q(tab)}!A:Z") or []


def entities() -> set[str]:
    """Every non-empty cell of the main ledger's 'Entities' tab, case-folded.

    Col C of the managed ledgers' Transactions tab validates against this list,
    so membership is checked before a write rather than discovered by Sheets
    (a validation failure leaves a half-written A:B row -- lesson 2026-12-21).
    """
    names: set[str] = set()
    for row in _tab_rows(ENTITIES_TAB):
        for cell in row:
            value = str(cell).strip()
            if value:
                names.add(value.casefold())
    return names


def currency_states() -> dict[str, str]:
    """Currencies col A (case-folded name) -> its State cell.

    The header is located by name so a banner row above it cannot shift the map;
    a tab with no 'State' heading yields an empty map (in that case nothing is
    verifiable, and an existing row is refused rather than written blind).
    """
    rows = _tab_rows(CURRENCIES_TAB)
    header_i = None
    state_c = None
    for i, row in enumerate(rows):
        for c, cell in enumerate(row):
            if str(cell).strip().lower() == "state":
                header_i, state_c = i, c
                break
        if header_i is not None:
            break
    if state_c is None:
        return {}
    out: dict[str, str] = {}
    for row in rows[header_i + 1 :]:
        name = _cell(row, 0)
        if name:
            out[name.casefold()] = _cell(row, state_c)
    return out


@dataclass
class Plan:
    """What one submission writes. Returned in every mode (shadow evidence)."""

    update_id: str = ""
    currency: str = ""
    amount_raw: str = ""
    fund_handler: str = ""
    description: str = ""
    quantity: float = 0.0
    unit_cost: float = 0.0
    outcome: str = ""
    reason: str = ""
    offchain_row_number: int = 0
    audit_row: list = field(default_factory=list)
    offchain_row: list = field(default_factory=list)
    currency_rate_row: list = field(default_factory=list)
    refused: list = field(default_factory=list)
    notes: list = field(default_factory=list)


def _audit(plan: Plan, now: str, status: str) -> list:
    return [
        plan.update_id,
        now,
        plan.currency,
        plan.amount_raw,
        plan.fund_handler,
        plan.offchain_row_number or "",
        status,
    ]


def _close(plan: Plan, now: str, status: str) -> Plan:
    plan.outcome = status
    plan.reason = status
    plan.audit_row = _audit(plan, now, status)
    return plan


def refusal_reasons(event: Event) -> list[str]:
    """Why this write would fail Sheets data validation -- checked BEFORE writing."""
    reasons: list[str] = []
    if event.fund_handler.casefold() not in entities():
        reasons.append(
            f"Fund Handler {event.fund_handler!r} is not in the {ENTITIES_TAB} tab of the "
            f"main ledger -- a write to '{OFFCHAIN_TAB}' col C would fail data validation"
        )
    states = currency_states()
    key = event.currency.casefold()
    if not is_test_currency(event.currency) and key in states and not states[key]:
        reasons.append(
            f"Currency {event.currency!r} exists in {CURRENCIES_TAB} with an empty State -- "
            f"a write to '{OFFCHAIN_TAB}' col E would fail data validation"
        )
    return reasons


def _next_offchain_row() -> int:
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(OFFCHAIN_TAB)}!A:A") or []
    return len(rows) + 1


def build_plan(event: Event, update_id: str, now: str) -> Plan:
    """Decide, and describe every cell / leg, without writing anything."""
    plan = Plan(
        update_id=update_id,
        currency=event.currency,
        amount_raw=event.amount_raw,
        fund_handler=event.fund_handler,
        description=event.description or f"Asset receipt: {event.currency}",
    )
    if not event.currency or not event.amount_raw or not event.fund_handler:
        return _close(plan, now, "SKIPPED: missing fields")
    quantity = event.quantity
    if quantity is None or quantity <= 0:
        return _close(plan, now, "SKIPPED: invalid amount")
    plan.quantity = quantity
    reasons = refusal_reasons(event)
    if reasons:
        plan.outcome = "REFUSED"
        plan.reason = "; ".join(reasons)
        plan.refused.extend(reasons)
        plan.audit_row = _audit(plan, now, "REFUSED: " + plan.reason)
        return plan
    plan.unit_cost = parse_landed_cost_from_description(event.description) or quantity
    if is_test_currency(event.currency):
        plan.notes.append(
            f"QA GUARD: skipped Currencies rate row for test currency {event.currency!r}"
        )
    elif event.currency.casefold() not in currency_states():
        plan.currency_rate_row = [event.currency, plan.unit_cost]
    plan.offchain_row_number = _next_offchain_row()
    plan.offchain_row = [
        now,
        plan.description,
        event.fund_handler,
        quantity,
        event.currency,
        "",
        "N",
    ]
    plan.audit_row = _audit(plan, now, "OK")
    plan.outcome = "OK"
    return plan


def claim(meta: IntakeMeta) -> None:
    """Publish the cron's dedupe key (audit col A = update_id) before the leg."""
    update_id = str(meta.update_id or "").strip()
    if not update_id or audit_row_for(update_id) is not None:
        return
    sheets.append_row_raw(
        OPS_SHEET_ID,
        f"{_q(AUDIT_TAB)}!A:G",
        [update_id, _now_iso(), "", "", "", "", CLAIMED_MARK],
    )


def release(meta: IntakeMeta) -> None:
    """Blank col A so the Apps Script cron processes this submission instead."""
    row = audit_row_for(meta.update_id)
    if row is None:
        logger.warning("asset_receipt: no claim row to release for %s", meta.update_id)
        return
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {"range": f"{_q(AUDIT_TAB)}!A{row}", "values": [[""]]},
            {"range": f"{_q(AUDIT_TAB)}!G{row}", "values": [[RELEASED_MARK]]},
        ],
    )


def _write_audit(plan: Plan) -> None:
    """Complete the claim row if there is one, else append a fresh audit row."""
    row = audit_row_for(plan.update_id) if plan.update_id else None
    if row is None:
        sheets.append_row_raw(OPS_SHEET_ID, f"{_q(AUDIT_TAB)}!A:G", plan.audit_row)
        return
    sheets.batch_update(
        OPS_SHEET_ID,
        [{"range": f"{_q(AUDIT_TAB)}!C{row}:G{row}", "values": [list(plan.audit_row[2:7])]}],
    )


def handle(ctx: NativeContext) -> Plan:
    """Compute the plan; in ``on`` mode write it and close the claim row."""
    event = parse(ctx.text)
    update_id = ctx.intake.update_id if ctx.intake is not None else ""
    plan = build_plan(event, update_id, _now_iso())
    if ctx.dry_run:
        return plan
    if plan.audit_row:
        _write_audit(plan)
    if plan.currency_rate_row:
        sheets.append_row_raw(MAIN_LEDGER_ID, f"{_q(CURRENCIES_TAB)}!A:B", plan.currency_rate_row)
    if plan.offchain_row:
        sheets.append_row_raw(MAIN_LEDGER_ID, f"{_q(OFFCHAIN_TAB)}!A:G", plan.offchain_row)
    for note in plan.notes:
        logger.info("asset_receipt: %s", note)
    for refusal in plan.refused:
        logger.info("asset_receipt: REFUSED -- %s", refusal)
    return plan


def dedupe_key(text: str) -> str:
    event = parse(text)
    return "|".join(part for part in (event.currency, event.amount_raw, event.fund_handler) if part)


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=MAIN_LEDGER_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        replaces_actions=(GAS_ACTION,),
    )
)
